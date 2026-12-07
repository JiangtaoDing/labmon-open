"""跨时区主机与看板时间解析全仓回归测试（Issue #843）。

覆盖 A/B/C/D 四处根因、旧 worker / 旧 naive 日志兼容、共享盘跨时区容器读写、
Agent 探针透传及 Python 3.8 AST / 零包内依赖静态守门：
- A：远端 UTC-5（EST5）写 queue.log / current + 真实 probe.py 采集 → 看板 UTC+8（Asia/Shanghai）解析，
     刚启动短任务绝不误报 noprogress，已完成任务 start_ts/end_ts 精确；
     旧 worker naive 日志 + 新探针 tz_offset 兜底、旧 worker + 旧探针（无 tz_offset）下 cur["t0"] 优先保护；
- B：config.parse_time / worker.pure.parse_iso_time / ka_log_time 对显式时区偏移（Z/z/±HH:MM/±HHMM/小数秒）、
     tz_offset 兜底与非法偏移拒绝；
- C：共享盘跨时区容器读写 current（保持 6 列空白兼容）与 _fs_skew() 不将 13h 时区差误算为 NFS 偏差；
- D：worker add 写 reg.json 带 added（含时区）+ added_t（epoch），reg_added / _parse_regs / _read_regs /
     collect.reg_queues 全部按 epoch 数值比较而非字典序。
"""
from __future__ import annotations

import ast
import base64
import contextlib
import datetime as dt
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixtures import kill_procs, queue_procs, write_config  # noqa: E402
from labmon import agent as AG  # noqa: E402
from labmon import collect as C  # noqa: E402
from labmon import config as K  # noqa: E402
from labmon import labmon_agent as LA  # noqa: E402
from labmon import overview as OV  # noqa: E402
from labmon import probe as PR  # noqa: E402
from labmon import projects as PJ  # noqa: E402
from labmon import worker as W  # noqa: E402
from labmon.worker import pure as WP  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
PROBE_PY = REPO / "labmon" / "probe.py"


@contextlib.contextmanager
def _tz(name: str):
    """临时切换当前进程 TZ 并调用 time.tzset()，退出时精确恢复。"""
    had = "TZ" in os.environ
    old = os.environ.get("TZ")
    os.environ["TZ"] = name
    if hasattr(time, "tzset"):
        time.tzset()
    try:
        yield
    finally:
        if had and old is not None:
            os.environ["TZ"] = old
        else:
            os.environ.pop("TZ", None)
        if hasattr(time, "tzset"):
            time.tzset()


def _run_probe_subprocess(spec: dict, tz_name: str) -> dict:
    """在独立子进程与指定 TZ 下运行真实 labmon/probe.py（模拟远端跨时区主机）。"""
    arg = base64.b64encode(json.dumps(spec).encode("utf-8")).decode("ascii")
    env = dict(os.environ, TZ=tz_name)
    r = subprocess.run(
        [sys.executable, str(PROBE_PY), arg],
        capture_output=True, text=True, env=env, timeout=30, check=True,
    )
    return json.loads(r.stdout.strip().splitlines()[-1])


class ParseTimeTimezoneTest(unittest.TestCase):
    """根因 B：config.parse_time、worker.pure.parse_iso_time 与 keepalive.ka_log_time 跨时区解析。"""

    def test_explicit_offsets_independent_of_local_tz(self):
        # 同一物理时刻：2026-12-07 05:05:03 UTC = 00:05:03-05:00 = 13:05:03+08:00 = 10:35:03+05:30
        want = dt.datetime(2026, 12, 7, 5, 5, 3, tzinfo=dt.timezone.utc).timestamp()
        samples = [
            "2026-12-07T05:05:03Z",
            "2026-12-07 05:05:03z",
            "2026-12-07 05:05:03+00:00",
            "2026-12-07 00:05:03-05:00",
            "2026-12-07T00:05:03-0500",
            "2026-12-07 13:05:03+08:00",
            "2026-12-07 13:05:03+0800",
            "2026-12-07 10:35:03+05:30",
            dt.datetime(2026, 12, 7, 0, 5, 3, tzinfo=dt.timezone(dt.timedelta(hours=-5))),
        ]
        for tz_name in ("EST5", "Asia/Shanghai", "UTC"):
            with _tz(tz_name):
                for s in samples:
                    # 显式时区偏移永远优先于本机时区与外部传入的 tz_offset
                    self.assertEqual(K.parse_time(s, tz_offset=3600), want, (tz_name, s))
                    self.assertEqual(WP.parse_iso_time(s, tz_offset=3600), want, (tz_name, s))
                    self.assertEqual(W.ka_log_time(str(s)), want, (tz_name, s))
                # 小数秒与带偏移无秒数
                self.assertAlmostEqual(K.parse_time("2026-12-07T05:05:03.250000Z"), want + 0.25, places=6)
                self.assertEqual(K.parse_time("2026-12-07 00:05-05:00"), want - 3)
                # 不带年份但带显式时区偏移
                self.assertEqual(K.parse_time("12-07 00:05:03-05:00", t=want + 60), want)

    def test_naive_fallback_to_tz_offset_and_local_tz(self):
        want_est = dt.datetime(2026, 12, 7, 5, 5, 3, tzinfo=dt.timezone.utc).timestamp()
        want_utc = dt.datetime(2026, 12, 7, 0, 5, 3, tzinfo=dt.timezone.utc).timestamp()
        with _tz("Asia/Shanghai"):
            # 无偏移时显式传 tz_offset=-18000（UTC-5）按远端时区还原
            self.assertEqual(K.parse_time("2026-12-07 00:05:03", tz_offset=-18000), want_est)
            self.assertEqual(WP.parse_iso_time("2026-12-07 00:05:03", tz_offset=-18000), want_est)
            # tz_offset=0（UTC）正确生效，不被当作 falsy 忽略
            self.assertEqual(K.parse_time("2026-12-07 00:05:03", tz_offset=0), want_utc)
            self.assertEqual(WP.parse_iso_time("2026-12-07 00:05:03", tz_offset=0), want_utc)
            # 未传 tz_offset 回退本机时区（UTC+8）
            want_sh = dt.datetime(2026, 12, 6, 16, 5, 3, tzinfo=dt.timezone.utc).timestamp()
            self.assertEqual(K.parse_time("2026-12-07 00:05:03"), want_sh)
            self.assertEqual(WP.parse_iso_time("2026-12-07 00:05:03"), want_sh)

    def test_invalid_offsets_and_dates_rejected(self):
        bad = [
            "2026-12-07 00:05:03+25:00",
            "2026-12-07 00:05:03-24:00",
            "2026-12-07 00:05:03+08:60",
            "2026-12-07 00:05:03+08",
            "2026-02-30 10:00:00+08:00",
            "2026-13-01 10:00:00Z",
            "2026-12-07 25:00:00Z",
        ]
        for s in bad:
            self.assertIsNone(K.parse_time(s), s)
            self.assertIsNone(WP.parse_iso_time(s), s)
        self.assertIsNone(K.parse_time("2026-12-07 00:05:03", tz_offset=90000))
        self.assertIsNone(WP.parse_iso_time("2026-12-07 00:05:03", tz_offset=True))

    def test_fmt_tz_time_dst_and_roundtrip(self):
        # America/New_York：夏季 EDT (-04:00) vs 冬季 EST (-05:00)
        t_summer = dt.datetime(2026, 7, 15, 16, 0, 0, tzinfo=dt.timezone.utc).timestamp()
        t_winter = dt.datetime(2026, 12, 7, 5, 5, 3, tzinfo=dt.timezone.utc).timestamp()
        with _tz("America/New_York"):
            s_sum = WP.fmt_tz_time(t_summer)
            s_win = WP.fmt_tz_time(t_winter)
            self.assertEqual(s_sum, "2026-07-15 12:00:00-04:00")
            self.assertEqual(s_win, "2026-12-07 00:05:03-05:00")
            self.assertEqual(WP.local_tz_offset(t_summer), -4 * 3600)
            self.assertEqual(WP.local_tz_offset(t_winter), -5 * 3600)
        with _tz("UTC"):
            # UTC 输出 +00:00，保证兼容 Python 3.8 datetime.fromisoformat
            self.assertEqual(WP.fmt_tz_time(t_winter), "2026-12-07 05:05:03+00:00")
        with _tz("Asia/Shanghai"):
            self.assertEqual(WP.parse_iso_time(s_sum), t_summer)
            self.assertEqual(WP.parse_iso_time(s_win), t_winter)
            self.assertEqual(K.parse_time(s_sum), t_summer)
            self.assertEqual(K.parse_time(s_win), t_winter)


class CrossTimezoneEndToEndTest(unittest.TestCase):
    """根因 A/C/D 真实上游集成测试：UTC-5 主机写入/探针采集 → UTC+8 看板解析与告警。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"LABMON_STATE": str(self.d / "board_state")})
        self.env.start()
        self.lock, self.cur = queue_procs()

    def tearDown(self):
        kill_procs(self.lock, self.cur)
        self.env.stop()
        self.tmp.cleanup()

    def _make_project(self, root: Path):
        for sub in ("jobs", "state", "logs"):
            (root / sub).mkdir(parents=True, exist_ok=True)
        (root / "jobs" / "q.txt").write_text(
            "a_done|echo ok   # est_min=10\n"
            "a_run|sleep 60   # est_min=10\n",
            encoding="utf-8",
        )
        (root / "jobs" / "q.env").write_text("QUEUE_STATE=state\nQUEUE_LOGS=logs\n", encoding="utf-8")
        (root / "state" / "lock").write_text(str(self.lock.pid), encoding="utf-8")
        (root / "logs" / "a_run.log").write_text("===== labmon 开始（GPU 0）=====\n启动中\n", encoding="utf-8")

    def test_e2e_new_worker_utc_minus_5_to_board_utc_plus_8_no_false_noprogress(self):
        """A 全链路：远端 EST5（UTC-5）用真实 worker 写带时区 queue.log/current → 远端探针 → UTC+8 看板采集。"""
        root, out = self.d / "proj_new", PJ.out_dir("proj_new")
        self._make_project(root)
        now = int(time.time())
        t_done0, t_done1, t_run0 = now - 90, now - 30, now - 8

        with _tz("EST5"):
            # 用真实 worker cur_line（带尾部 t<epoch>）与 fmt_tz_time 写出状态文件
            cur_txt = W.cur_line("a_run", self.cur.pid, t_run0, "here") + "\n"
            self.assertIn(f"t{t_run0}", cur_txt)
            (root / "state" / "current").write_text(cur_txt, encoding="utf-8")
            qlog = root / "state" / "queue.log"
            qlog.write_text(
                f"{WP.fmt_tz_time(t_done0)} 开始 a_done（GPU 0）\n"
                f"{WP.fmt_tz_time(t_done1)} 完成 a_done（耗时 1 分）\n"
                f"{WP.fmt_tz_time(t_run0)} 开始 a_run（GPU 0）\n",
                encoding="utf-8",
            )
            os.utime(qlog, (t_run0, t_run0))
            done_mark = root / "state" / "a_done.done"
            done_mark.write_text("0\n", encoding="utf-8")
            os.utime(done_mark, (t_done1, t_done1))

        cfg = K.load(write_config(self.d, root, out))
        spec = C.probe_spec(cfg, cfg["hosts"][0])
        probe_out = _run_probe_subprocess(spec, "EST5")
        self.assertEqual(probe_out.get("tz_offset"), -5 * 3600)

        with _tz("Asia/Shanghai"):
            snap = C.build(cfg, {"here": (probe_out, None)}, out)
        jobs = {j["id"]: j for j in snap["jobs"]}
        # 运行中任务：启动 8 秒，绝不被误算为 13 小时，绝不触发 noprogress
        self.assertAlmostEqual(jobs["a_run"]["start_ts"], t_run0, delta=1)
        self.assertLess(jobs["a_run"]["elapsed_min"], 2.0)
        self.assertFalse(any(a["key"].startswith("noprogress:") for a in snap["alerts"]), snap["alerts"])
        # 已完成任务：start_ts / end_ts 同样零偏移
        self.assertAlmostEqual(jobs["a_done"]["start_ts"], t_done0, delta=1)
        self.assertAlmostEqual(jobs["a_done"]["end_ts"], t_done1, delta=1)

    def test_e2e_legacy_naive_worker_with_new_probe_and_old_probe(self):
        """兼容旧 worker（naive queue.log/current）：
        1) 新 probe 带 tz_offset：运行中与已完成任务时间戳全准，无 noprogress；
        2) 旧 probe 无 tz_offset：collect.py:280 优先取 cur["t0"]，运行中任务仍不被错偏 lj["start"] 覆盖。"""
        root, out = self.d / "proj_old", PJ.out_dir("proj_old")
        self._make_project(root)
        now = int(time.time())
        t_done0, t_done1, t_run0 = now - 90, now - 30, now - 10

        with _tz("EST5"):
            s_d0 = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t_done0))
            s_d1 = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t_done1))
            s_r0 = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t_run0))
            (root / "state" / "current").write_text(f"a_run {self.cur.pid} {s_r0} here\n", encoding="utf-8")
            qlog = root / "state" / "queue.log"
            qlog.write_text(
                f"{s_d0} 开始 a_done\n"
                f"{s_d1} 完成 a_done（耗时 1 分）\n"
                f"{s_r0} 开始 a_run\n",
                encoding="utf-8",
            )
            os.utime(qlog, (t_run0, t_run0))
            done_mark = root / "state" / "a_done.done"
            done_mark.write_text("0\n", encoding="utf-8")
            os.utime(done_mark, (t_done1, t_done1))

        cfg = K.load(write_config(self.d, root, out))
        spec = C.probe_spec(cfg, cfg["hosts"][0])
        probe_new = _run_probe_subprocess(spec, "EST5")
        self.assertEqual(probe_new.get("tz_offset"), -5 * 3600)

        # 1) 新探针（带 tz_offset）+ 旧 naive 日志 → UTC+8 看板全准
        with _tz("Asia/Shanghai"):
            snap1 = C.build(cfg, {"here": (probe_new, None)}, out)
        j1 = {j["id"]: j for j in snap1["jobs"]}
        self.assertAlmostEqual(j1["a_run"]["start_ts"], t_run0, delta=1)
        self.assertAlmostEqual(j1["a_done"]["start_ts"], t_done0, delta=1)
        self.assertAlmostEqual(j1["a_done"]["end_ts"], t_done1, delta=1)
        self.assertFalse(any(a["key"].startswith("noprogress:") for a in snap1["alerts"]), snap1["alerts"])

        # 2) 旧探针（去掉 tz_offset 且保留未补偏移的原始 naive log_tail）+ 旧 naive 日志 → 运行中任务仍被 cur["t0"] 保护，绝不误报 noprogress
        probe_old = dict(probe_new)
        probe_old.pop("tz_offset", None)
        probe_old["queues"] = {
            qid: dict(qv, log_tail=(root / "state" / "queue.log").read_text(encoding="utf-8").splitlines())
            for qid, qv in probe_new["queues"].items()
        }
        out2 = PJ.out_dir("proj_old_probe")
        cfg2 = K.load(write_config(self.d, root, out2))
        with _tz("Asia/Shanghai"):
            snap2 = C.build(cfg2, {"here": (probe_old, None)}, out2)
        j2 = {j["id"]: j for j in snap2["jobs"]}
        self.assertAlmostEqual(j2["a_run"]["start_ts"], t_run0, delta=1)
        self.assertLess(j2["a_run"]["elapsed_min"], 2.0)
        self.assertFalse(any(a["key"].startswith("noprogress:") for a in snap2["alerts"]), snap2["alerts"])

    def test_e2e_legacy_naive_log_across_dst_fallback_transition(self):
        """Codex P2 回归：America/New_York 在 12 月（UTC-5）采集跨越 2026-11-01 夏令时回拨的旧版无偏移日志，
        探针按各历史行发生日期的本地夏令时规则补偏移（-04:00 vs -05:00），无论看板在同/跨时区均还原正确耗时 4.0 小时而非 3.0 小时。"""
        root, out_ny = self.d / "proj_dst", PJ.out_dir("proj_dst_ny")
        self._make_project(root)
        # 2026-10-31 23:30:00 EDT (-04:00) → 2026-11-01 02:30:00 EST (-05:00)，实际相隔 4 小时（14400s）
        t_start = dt.datetime(2026, 11, 1, 3, 30, 0, tzinfo=dt.timezone.utc).timestamp()
        t_end = dt.datetime(2026, 11, 1, 7, 30, 0, tzinfo=dt.timezone.utc).timestamp()
        qlog = root / "state" / "queue.log"
        qlog.write_text(
            "2026-10-31 23:30:00 开始 a_done\n"
            "2026-11-01 02:30:00 完成 a_done（耗时 240 分）\n",
            encoding="utf-8",
        )
        os.utime(qlog, (t_end, t_end))
        done_mark = root / "state" / "a_done.done"
        done_mark.write_text("0\n", encoding="utf-8")
        os.utime(done_mark, (t_end, t_end))
        (root / "state" / "current").write_text("", encoding="utf-8")

        cfg_ny = K.load(write_config(self.d, root, out_ny))
        spec = C.probe_spec(cfg_ny, cfg_ny["hosts"][0])
        probe_out = _run_probe_subprocess(spec, "America/New_York")
        lt = probe_out["queues"]["q"]["log_tail"]
        self.assertEqual(lt[0], "2026-10-31 23:30:00-04:00 开始 a_done")
        self.assertEqual(lt[1], "2026-11-01 02:30:00-05:00 完成 a_done（耗时 240 分）")

        for board_tz, proj_id in (("America/New_York", "proj_dst_ny"), ("Asia/Shanghai", "proj_dst_sh")):
            out = PJ.out_dir(proj_id)
            cfg = K.load(write_config(self.d, root, out))
            with _tz(board_tz):
                snap = C.build(cfg, {"here": (probe_out, None)}, out)
            j_done = next(j for j in snap["jobs"] if j["id"] == "a_done")
            self.assertEqual(j_done["start_ts"], t_start, board_tz)
            self.assertEqual(j_done["end_ts"], t_end, board_tz)
            self.assertAlmostEqual(j_done["actual_min"], 240.0, delta=0.1, msg=board_tz)

    def test_shared_disk_cross_tz_fs_skew_and_current_columns(self):
        """根因 C：共享盘上 UTC-5 容器写 queue.log 与 current（带 attempt），UTC+8 容器读：
        - _fs_skew 只算真 NFS 偏差 180s，不被 13h 时区差污染；
        - probe / read_current / is_claim / ops._read_claims 6 列位置兼容且 t0 精确；
        - 坏 current 行不崩探针。"""
        root = self.d / "shared_proj"
        self._make_project(root)
        now = int(time.time())
        t0 = now - 25

        with _tz("EST5"):
            line_shared = W.cur_line("a_run", self.cur.pid, t0, "h_west", attempt=2)
            line_plain = W.cur_line("a_plain", self.cur.pid, t0, "h_west")
            # 确认空格分列：前 4 列保持旧版 YYYY-MM-DD HH:MM:SS，host 在 p[4]，共享 attempt 在 p[5]，尾部附 t<epoch>
            parts = line_shared.split()
            self.assertEqual(len(parts), 7)
            self.assertEqual((parts[0], parts[1], parts[4], parts[5], parts[6]), ("a_run", str(self.cur.pid), "h_west", "a2", f"t{t0}"))
            # 滚动升级兼容（Codex P1 回归）：父版本固定 strptime / probe / parse_attempt 对新行全部零报错且 t0 不退化为 time.time()
            for ln, want_att in ((line_shared, 2), (line_plain, None)):
                pp = ln.split()
                legacy_t0 = time.mktime(time.strptime(" ".join(pp[2:4]), "%Y-%m-%d %H:%M:%S"))
                self.assertEqual(legacy_t0, float(t0))
                self.assertEqual(pp[4], "h_west")
                self.assertEqual(WP.parse_attempt(pp[5]) if len(pp) > 5 else None, want_att)

            (root / "state" / "current").write_text(line_shared + "\n", encoding="utf-8")
            qlog = root / "state" / "queue.log"
            qlog.write_text(f"{WP.fmt_tz_time(t0)} 开始 a_run（GPU 0）\n", encoding="utf-8")
            # 模拟 NFS 盘时钟比主机快 180 秒
            os.utime(qlog, (t0 + 180, t0 + 180))
            logf = root / "logs" / "a_run.log"
            os.utime(logf, (now + 180, now + 180))

        with _tz("Asia/Shanghai"):
            # 1) _fs_skew 在 UTC+8 读 UTC-5 写的 queue.log：只算出真 NFS 偏差 +180s
            sk = PR._fs_skew(str(root / "state" / "queue.log"))
            self.assertAlmostEqual(sk, 180.0, delta=1.0)
            # 2) probe.queue_gpu_queue 正确还原 t0（经尾部 t<epoch>）、host、attempt 与经 180s 校正的 log_mtime
            qout = PR.queue_gpu_queue({"id": "q", "root": str(root), "jobs": "jobs/q.txt", "me": "h_east"})
            self.assertAlmostEqual(qout["fs_skew"], 180.0, delta=1.0)
            c0 = qout["current"][0]
            self.assertEqual((c0["name"], c0["pid"], c0["host"], c0["attempt"]), ("a_run", self.cur.pid, "h_west", 2))
            self.assertAlmostEqual(c0["t0"], t0, delta=1.0)
            self.assertAlmostEqual(c0["log_mtime"], now, delta=3.0)
            # 3) worker read_current / is_claim / ops._read_claims 全链路兼容（含普通队列尾部 t<epoch> 不被误当 attempt）
            rc = W.read_current(str(root / "state"))
            self.assertEqual(len(rc), 1)
            self.assertEqual((rc[0][0], rc[0][1], rc[0][3], rc[0][4]), ("a_run", self.cur.pid, "h_west", 2))
            self.assertAlmostEqual(rc[0][2], t0, delta=1.0)
            self.assertTrue(W.is_claim(line_shared.split(), "a_run", self.cur.pid, "h_west", 2))
            claims, _ = W.ops._read_claims(str(root / "state"))
            self.assertEqual(claims["a_run"], ("h_west", "a2"))
            (root / "state" / "current").write_text(line_plain + "\n", encoding="utf-8")
            claims_plain, _ = W.ops._read_claims(str(root / "state"))
            self.assertEqual(claims_plain["a_plain"], ("h_west", ""))
            self.assertAlmostEqual(W.read_current(str(root / "state"))[0][2], t0, delta=1.0)
            # 4) 坏时间戳行不崩 probe.py
            (root / "state" / "current").write_text(f"a_run {self.cur.pid} bad-date bad-time h_west\n", encoding="utf-8")
            qbad = PR.queue_gpu_queue({"id": "q", "root": str(root), "jobs": "jobs/q.txt", "me": "h_west"})
            self.assertIsNone(qbad["current"][0]["t0"])

    def test_reg_json_cross_tz_write_parse_and_ranking(self):
        """根因 D：worker add 写带时区 added + 整型 added_t；reg_added / _parse_regs / _read_regs / collect.reg_queues 跨时区准确。"""
        wh = self.d / "wh"
        proj = self.d / "p_reg"
        (proj / "jobs").mkdir(parents=True)
        (proj / "jobs" / "q.txt").write_text("j1|echo 1\n", encoding="utf-8")
        (proj / "jobs" / "q.env").write_text("QUEUE_STATE=state\nQUEUE_LOGS=logs\n", encoding="utf-8")

        # 1) 在 UTC-5 执行真实 worker cli add，核对落盘 reg.json 含带时区 added 与整型 added_t
        t_add = int(dt.datetime(2026, 12, 7, 12, 0, 0, tzinfo=dt.timezone.utc).timestamp())
        with _tz("EST5"):
            old_home, old_time = W.HOME, W.time
            try:
                W.HOME = str(wh)
                fake_time = mock.Mock(wraps=time)
                fake_time.time.return_value = float(t_add)
                W.time = fake_time
                with contextlib.redirect_stdout(io.StringIO()):
                    rc = W.main(["--host", "h_west", "add", str(proj), "jobs/q.txt", "--project", "p1"])
                self.assertEqual(rc, 0)
            finally:
                W.HOME, W.time = old_home, old_time

        reg_files = list((wh / "hosts" / "h_west" / "queues").glob("*.json"))
        self.assertEqual(len(reg_files), 1)
        reg = json.loads(reg_files[0].read_text(encoding="utf-8"))
        # added 保留旧版 YYYY-MM-DD HH:MM:SS（旧 worker 滚动升级 strptime 不报错），added_t 携带无歧义 UTC epoch
        self.assertEqual(reg["added"], "2026-12-07 07:00:00")
        self.assertEqual(reg["added_t"], t_add)
        with _tz("EST5"):
            self.assertEqual(int(time.mktime(time.strptime(reg["added"], "%Y-%m-%d %H:%M:%S"))), t_add)

        # 2) 在 UTC+8 读取：reg_added / overview._parse_regs / labmon_agent._read_local_regs 均还原精确 epoch
        with _tz("Asia/Shanghai"):
            self.assertEqual(W.reg_added(reg), t_add)
            self.assertEqual(W.reg_added({"added": "2026-12-07 07:00:00-05:00"}), t_add)
            self.assertEqual(
                W.reg_added({"added": "2026-12-07 15:00:00"}),
                int(dt.datetime(2026, 12, 7, 7, 0, 0, tzinfo=dt.timezone.utc).timestamp()),
            )
            # overview._parse_regs 优先取 reg.json 的 added_t（不受陈旧 mtime 影响），旧文件回退 mtime
            raw_txt = (
                f"{OV.REG} h_west {reg_files[0].name} 1700000000\n{json.dumps(reg)}\n"
                f"{OV.REG} h_old old.json 1700000123\n{json.dumps({'root': '/r', 'jobs': 'j.txt', 'project': 'p1', 'added': '2026-11-01 10:00:00'})}\n"
            )
            parsed = OV._parse_regs(raw_txt)
            self.assertEqual(parsed["h_west"][0]["added_t"], t_add)
            self.assertEqual(parsed["h_old"][0]["added_t"], 1700000123)

            # labmon_agent._read_local_regs 同样优先取 reg.json 的 added_t，旧文件回退 st_mtime
            old_rf = wh / "hosts" / "h_west" / "queues" / "legacy.json"
            old_rf.write_text(json.dumps({"root": "/r2", "jobs": "j2.txt", "project": "p1", "added": "2026-11-01 10:00:00"}), encoding="utf-8")
            os.utime(old_rf, (1700000456, 1700000456))
            ag = object.__new__(LA.LabmonAgent)
            ag_regs = {r["key"]: r for r in ag._read_local_regs(str(wh / "hosts" / "h_west"))}
            self.assertEqual(ag_regs[reg_files[0].stem]["added_t"], t_add)
            self.assertEqual(ag_regs["legacy"]["added_t"], 1700000456)

            # 3) collect.reg_queues：两台已归还主机跨时区登记同一清单，按真实 epoch 排新旧而非字典序
            cfg = K.load(write_config(self.d, proj, PJ.out_dir("p_reg_rank")))
            cfg["id"] = "p1"
            t_east = int(dt.datetime(2026, 12, 7, 10, 0, 0, tzinfo=dt.timezone.utc).timestamp())  # 18:00+08:00（较早）
            t_west = int(dt.datetime(2026, 12, 7, 12, 0, 0, tzinfo=dt.timezone.utc).timestamp())  # 07:00-05:00（较晚）
            # 场景 3a：仅有带时区的 added 字符串（无 added_t）——旧代码字典序 "18:00" > "07:00" 会选错 h_east
            regs_str_only = [
                {"host": "h_east", "state": "returned", "queues": [
                    {"project": "p1", "root": "/shared/p1", "jobs": "jobs/q.txt", "added": "2026-12-07 18:00:00+08:00"},
                ]},
                {"host": "h_west", "state": "returned", "queues": [
                    {"project": "p1", "root": "/shared/p1", "jobs": "jobs/q.txt", "added": "2026-12-07 07:00:00-05:00"},
                ]},
            ]
            qs_a, _ = C.reg_queues(cfg, regs_str_only, {}, float(t_west + 60))
            lane_a = next(q for q in qs_a if q["root"] == "/shared/p1")
            self.assertEqual(lane_a["host"], "h_west")

            # 场景 3b：带 added_t 时直接按 epoch 数值胜出
            regs_with_t = [
                {"host": "h_east", "state": "returned", "queues": [
                    {"project": "p1", "root": "/shared/p1", "jobs": "jobs/q.txt", "added": "2026-12-07 18:00:00+08:00", "added_t": t_east},
                ]},
                {"host": "h_west", "state": "returned", "queues": [
                    {"project": "p1", "root": "/shared/p1", "jobs": "jobs/q.txt", "added": "2026-12-07 07:00:00-05:00", "added_t": t_west},
                ]},
            ]
            qs_b, _ = C.reg_queues(cfg, regs_with_t, {}, float(t_west + 60))
            lane_b = next(q for q in qs_b if q["root"] == "/shared/p1")
            self.assertEqual(lane_b["host"], "h_west")

    def test_agent_probe_for_project_preserves_tz_offset(self):
        """出站 Agent 主机：probe_for_project 映射单项目队列时保留顶层 tz_offset，供看板解析旧 naive log_tail。"""
        root, out = self.d / "proj_ag", PJ.out_dir("proj_ag")
        self._make_project(root)
        cfg = K.load(write_config(self.d, root, out))
        host = dict(cfg["hosts"][0], id="ag-west", transport="agent")
        cfg["hosts"][0] = host
        cfg["queues"][0]["host"] = "ag-west"
        now = time.time()
        fake_probe = {
            "t": now,
            "tz_offset": -18000,
            "host": "ag-west",
            "errors": [],
            "queues": {
                "q": {
                    "_key": f"{root}|jobs/q.txt",
                    "jobs": [{"name": "a_run", "est_min": 10.0}],
                    "marks": {},
                    "current": [],
                    "log_tail": [],
                },
            },
            "checks": [],
        }
        with mock.patch.object(AG, "_load_state", return_value={"last_sync": now, "probe": fake_probe}), \
             mock.patch.object(AG, "register_probe_spec"):
            got, err = AG.probe_for_project(cfg, host, now=now)
        self.assertIsNone(err)
        self.assertEqual(got["tz_offset"], -18000)


class Py38PurityGuardTest(unittest.TestCase):
    """Python 3.8 AST 与零本包依赖静态守门（worker/* 与 probe.py）。"""

    def test_worker_and_probe_py38_ast_and_no_labmon_imports(self):
        targets = sorted((REPO / "labmon" / "worker").glob("*.py")) + [PROBE_PY]
        for path in targets:
            src = path.read_text(encoding="utf-8")
            tree = ast.parse(src, filename=str(path), feature_version=(3, 8))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for al in node.names:
                        self.assertFalse(al.name == "labmon" or al.name.startswith("labmon."), f"{path}: {al.name}")
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    self.assertFalse(mod == "labmon" or mod.startswith("labmon."), f"{path}: {mod}")


if __name__ == "__main__":
    unittest.main()

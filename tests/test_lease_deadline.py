"""Issue #421 专项测试：外租短租主机 lease_until 自动接通 deadline 准入保护。
覆盖：
1. health.lease_deadline 复用 health.lease_end 解析并扣减默认 15 分钟安全缓冲；
2. overview._to_worker 仅对非 SCM 且配置了 lease_until 的主机随 sched.json 下发 lease_deadline；
3. worker sched_ovr / load_overrides / override_hit / cutoff：
   - 临近 lease_until 自动拦截预计越过截止的长任务，放行短任务与占位任务；
   - 进入到期前 15 分钟缓冲期后无条件拦截所有新任务（含短任务与无估时任务）；
   - 已手动设置更早 deadline 时取更早者且不覆盖 overrides.json；手动 deadline 更晚时仍受更早 lease_deadline 保护；
   - 推演 cutoff() 与真放行 override_hit() 口径一致；
4. pool._has_override 跳过 target="lease"，不把外租机误判为 SCM 预备续租。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HERE = os.path.join(ROOT, "tests")
for p in (ROOT, HERE):
    if p not in sys.path:
        sys.path.insert(0, p)

os.environ.setdefault("LABMON_NO_NOTIFY", "1")
os.environ.setdefault("LABMON_NO_KEYCHAIN", "1")
os.environ.setdefault("LABMON_LAN", "off")

from fixtures import worker_module  # noqa: E402
from labmon import config as CF  # noqa: E402
from labmon import health as H  # noqa: E402
from labmon import overview as O  # noqa: E402
from labmon import pool as PO  # noqa: E402


class LeaseDeadlineHealthAndOverviewTest(unittest.TestCase):
    def test_lease_deadline_margin(self):
        ts_str = "2026-12-10 18:00"
        end = H.lease_end(None, None, ts_str)
        self.assertIsNotNone(end)
        self.assertEqual(H.lease_deadline(ts_str), round(end - H.LEASE_DEADLINE_MARGIN_S))
        self.assertEqual(H.lease_deadline(ts_str, margin_s=600), round(end - 600))
        self.assertIsNone(H.lease_deadline(None))
        self.assertIsNone(H.lease_deadline(""))

    def test_to_worker_emits_lease_deadline_only_for_non_scm_with_lease_until(self):
        ts_str = "2026-12-10 18:00"
        want_dl = H.lease_deadline(ts_str)
        t = float(want_dl - 3600)
        sw = {"weight": {}, "pause": {}, "focus": {}}
        with mock.patch.object(O, "user_hosts", return_value=[]):
            _, for_host = O._to_worker([], t, sw, None)
            # 1. 外租短租主机（platform_kind=other + lease_until）→ 下发 lease_deadline
            h_ext = CF.host_defaults({"id": "rent1", "platform_kind": "other", "lease_until": ts_str})
            sh_ext = for_host(h_ext)["sched.json"]
            self.assertEqual(sh_ext.get("lease_deadline"), want_dl)
            # 2. 常驻本机（platform_kind=none，无 lease_until）→ 不下发
            h_local = CF.host_defaults({"id": "mac1", "platform_kind": "none"})
            sh_local = for_host(h_local)["sched.json"]
            self.assertNotIn("lease_deadline", sh_local)
            # 3. SCM 平台主机（已有 renew.check 管 deadline）→ 不下发
            h_scm = CF.host_defaults({"id": "scm1", "platform": "scm", "platform_job": "j1", "lease_until": ts_str})
            sh_scm = for_host(h_scm)["sched.json"]
            self.assertNotIn("lease_deadline", sh_scm)

    def test_to_worker_adjusts_lease_deadline_for_clock_skew(self):
        ts_str = "2026-12-10 18:00"
        want_dl = H.lease_deadline(ts_str)
        t = float(want_dl - 3600)
        sw = {"weight": {}, "pause": {}, "focus": {}}
        h_ext = CF.host_defaults({"id": "rent_skew", "platform_kind": "other", "lease_until": ts_str})
        with mock.patch.object(O, "user_hosts", return_value=[]), mock.patch.dict(O._CLOCK, {"rent_skew": -3600}, clear=False):
            _, for_host = O._to_worker([], t, sw, None)
            self.assertEqual(for_host(h_ext)["sched.json"].get("lease_deadline"), want_dl - 3600)
        # 秒级小抖动（< 60s）不调整，避免每轮重写 sched.json
        with mock.patch.object(O, "user_hosts", return_value=[]), mock.patch.dict(O._CLOCK, {"rent_skew": -12}, clear=False):
            _, for_host = O._to_worker([], t, sw, None)
            self.assertEqual(for_host(h_ext)["sched.json"].get("lease_deadline"), want_dl)

    def test_pool_has_override_skips_lease_deadline(self):
        t = 1700000000.0
        st = {"overrides": [{"kind": "deadline", "target": "lease", "at": t + 3600, "until": None}]}
        self.assertFalse(PO._has_override(st, "deadline", t, skip_target=("borrow", "lease")))
        st_scm = {"overrides": [{"kind": "deadline", "target": None, "at": t + 3600, "until": None}]}
        self.assertTrue(PO._has_override(st_scm, "deadline", t, skip_target=("borrow", "lease")))


class WorkerLeaseDeadlineAdmissionTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.W = worker_module(Path(self.td.name))
        self.w = self.W.Worker("rent1", standalone=True)
        Path(self.w.p.dir).mkdir(parents=True, exist_ok=True)
        self.now = 1796900000.0
        self.lease_end = self.now + 3600.0                     # 60 分钟后退租
        self.lease_dl = round(self.lease_end - H.LEASE_DEADLINE_MARGIN_S)  # 45 分钟后截止

    def tearDown(self):
        self.td.cleanup()

    def _write_sched(self, payload: dict) -> None:
        Path(self.w.p.sched).write_text(json.dumps(payload), encoding="utf-8")

    def _write_overrides(self, rows: list[dict]) -> None:
        Path(self.w.p.overrides).write_text(json.dumps(rows), encoding="utf-8")

    def _req(self, name: str, est_min: float | None = None, project: str = "p1") -> dict:
        r = {
            "kind": "queue",
            "key": f"q|{name}",
            "name": name,
            "project": project,
            "est_min": est_min,
            "ngpu": 1,
            "vram": None,
            "ram": None,
            "cpus": None,
            "excl": None,
            "tag": None,
            "deps": [],
            "deps_any": [],
            "q": {"key": "q1", "gpus": None, "par": 1},
        }
        d = self.W.duration([], r, None)
        if d is not None:
            self.w.durs.setdefault("q1", {})[name] = d
        else:
            self.w.durs.setdefault("q1", {}).pop(name, None)
        return r

    def test_sched_ovr_maps_lease_deadline(self):
        self._write_sched({"lease_deadline": self.lease_dl})
        ovr = self.W.sched_ovr(self.w.p.sched, now=self.now)
        self.assertEqual(len(ovr), 1)
        self.assertEqual(ovr[0]["kind"], "deadline")
        self.assertEqual(ovr[0]["target"], "lease")
        self.assertEqual(ovr[0]["at"], float(self.lease_dl))
        self.assertNotIn("global", ovr[0])
        self.assertEqual(self.W.deadline_name(ovr[0]), "租期截止")

    def test_blocks_long_job_allows_short_and_hold_and_blocks_all_in_margin(self):
        self._write_sched({"lease_deadline": self.lease_dl})
        with mock.patch.object(self.W.time, "time", return_value=self.now):
            self.w.ovr = self.w.load_overrides()
            # 长任务（est_min=60，含清单余量 1.5 → 90 分钟 > 剩余 45 分钟）被拦
            hit_long = self.w.override_hit(self._req("train_long", est_min=60))
            self.assertIsNotNone(hit_long)
            self.assertEqual(hit_long[0], "deadline")
            self.assertIn("租期截止", hit_long[1])
            self.assertIn("跑不完", hit_long[1])
            # 短任务（est_min=15，含清单余量 1.5 → 22.5 分钟 <= 剩余 45 分钟）放行
            self.assertIsNone(self.w.override_hit(self._req("eval_short", est_min=15)))
            # 无估时任务在截止前照常放行
            self.assertIsNone(self.w.override_hit(self._req("first_run", est_min=None)))
            # 占位任务不受 deadline 阻挡
            self.assertIsNone(self.w.override_hit(self._req("hold_wait", est_min=600)))
            # 推演 cutoff 与真放行一致
            self.assertEqual(self.w.cutoff(), (float(self.lease_dl), True))

        # 进入退租前 15 分钟缓冲期（now >= lease_dl）：短任务与无估时任务一律拦截
        in_margin = self.lease_dl + 60.0
        with mock.patch.object(self.W.time, "time", return_value=in_margin):
            hit_short = self.w.override_hit(self._req("eval_short", est_min=5))
            self.assertIsNotNone(hit_short)
            self.assertEqual(hit_short[0], "deadline")
            self.assertIn("已到，不再放行", hit_short[1])
            hit_unk = self.w.override_hit(self._req("first_run", est_min=None))
            self.assertIsNotNone(hit_unk)
            self.assertEqual(hit_unk[0], "deadline")
            self.assertIn("已到，不再放行", hit_unk[1])

    def test_respects_earlier_manual_deadline_without_overwriting(self):
        self._write_sched({"lease_deadline": self.lease_dl})
        manual_earlier = self.now + 1200.0  # 20 分钟后（早于 45 分钟后的 lease_dl）
        self._write_overrides([{"kind": "deadline", "target": None, "at": manual_earlier, "until": None}])
        with mock.patch.object(self.W.time, "time", return_value=self.now):
            self.w.ovr = self.w.load_overrides()
            # 显式 overrides.json 未被覆盖
            saved = json.loads(Path(self.w.p.overrides).read_text(encoding="utf-8"))
            self.assertEqual(len(saved), 1)
            self.assertEqual(saved[0]["at"], manual_earlier)
            # 20 分钟的任务（含余量 30 分钟 > 20 分钟，但 <= 45 分钟）被更早的手动 deadline 拦截
            hit = self.w.override_hit(self._req("mid_job", est_min=20))
            self.assertIsNotNone(hit)
            self.assertEqual(hit[0], "deadline")
            self.assertIn("续租截止", hit[1])
            # 无估时任务被更早的手动 deadline 拦截
            hit_unk = self.w.override_hit(self._req("no_est", est_min=None))
            self.assertIsNotNone(hit_unk)
            self.assertEqual(hit_unk[0], "deadline")
            self.assertIn("没有估时", hit_unk[1])
            # 推演 cutoff 也取更早的手动 deadline
            self.assertEqual(self.w.cutoff(), (manual_earlier, False))

    def test_lease_deadline_still_protects_when_manual_deadline_is_later(self):
        self._write_sched({"lease_deadline": self.lease_dl})
        manual_later = self.lease_dl + 7200.0  # 比 lease_dl 晚 2 小时
        self._write_overrides([{"kind": "deadline", "target": None, "at": manual_later, "until": None}])
        with mock.patch.object(self.W.time, "time", return_value=self.now):
            self.w.ovr = self.w.load_overrides()
            # 60 分钟任务（含余量 90 分钟 > 45 分钟，但 < 165 分钟）仍被更早的 lease_deadline 拦截
            hit = self.w.override_hit(self._req("train_long", est_min=60))
            self.assertIsNotNone(hit)
            self.assertEqual(hit[0], "deadline")
            self.assertIn("租期截止", hit[1])
            # 无估时任务被更晚但严格的手动 deadline 拦截，推演 cutoff() 合并无估时限制后同样为 False
            hit_unk = self.w.override_hit(self._req("no_est", est_min=None))
            self.assertIsNotNone(hit_unk)
            self.assertEqual(hit_unk[0], "deadline")
            self.assertIn("没有估时", hit_unk[1])
            self.assertEqual(self.w.cutoff(), (float(self.lease_dl), False))

    def test_lease_deadline_emits_override_events_for_timeline(self):
        with mock.patch.object(self.W.time, "time", return_value=self.now):
            # 1. 首次下发 lease_deadline → 记 add 事件
            self._write_sched({"lease_deadline": self.lease_dl})
            self.w.load_overrides()
            # 2. 不变重读 → 不重复记事件
            self.w.load_overrides()
            # 3. 续租延后 lease_deadline → 记新 add 事件
            new_dl = self.lease_dl + 7200
            self._write_sched({"lease_deadline": new_dl})
            self.w.load_overrides()
            # 4. 清除 lease_deadline → 记 rm 事件
            self._write_sched({})
            self.w.load_overrides()
        rows = [json.loads(line) for line in Path(self.w.p.events).read_text(encoding="utf-8").splitlines() if line.strip()]
        ovr_rows = [r for r in rows if r.get("kind") == "override" and r.get("okind") == "deadline" and r.get("target") == "lease"]
        self.assertEqual([(r["act"], r["at"]) for r in ovr_rows], [
            ("add", float(self.lease_dl)),
            ("add", float(new_dl)),
            ("rm", float(new_dl)),
        ])


if __name__ == "__main__":
    unittest.main()

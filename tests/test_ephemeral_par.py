"""Issue #684：临时实例 batch --par N，同一 host_id 多路并发，全部跑完才统一收尾。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from labmon import api as API  # noqa: E402
from labmon import collect as C  # noqa: E402
from labmon import deploy as DP  # noqa: E402
from labmon import ephemeral as EP  # noqa: E402
from labmon import labmon_ephemeral as LE  # noqa: E402
from labmon import lease as LS  # noqa: E402
from labmon import projects as PJ  # noqa: E402

PY = sys.executable


def _task(jid: str, d: Path, body: str) -> dict:
    """一条任务：先写 <id>.start、跑 body、再写 <id>.end（两者内容是 time.time()），供核对是否同时在跑。"""
    code = (
        "import time,sys,pathlib;d=pathlib.Path({d!r});"
        "(d/'{j}.start').write_text(repr(time.time()));"
        "{body};"
        "(d/'{j}.end').write_text(repr(time.time()))"
    ).format(d=str(d), j=jid, body=body)
    return {"id": jid, "cmd": [PY, "-c", code]}


class TestEphemeralPar684(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old = {k: os.environ.get(k) for k in ("LABMON_STATE", "LABMON_HOSTS", "LABMON_LAN")}
        os.environ["LABMON_STATE"] = self._tmp.name
        os.environ["LABMON_HOSTS"] = str(Path(self._tmp.name) / "hosts.toml")
        os.environ["LABMON_LAN"] = "off"
        DP.RUNNING["started"] = 0
        LS.set_marker(True, "test")
        PJ.put_config("proj-a", 'id = "proj-a"\ntitle = "并行测试项目"\n', {}, None, owner="alice")
        self.d = Path(self._tmp.name) / "marks"
        self.d.mkdir()

    def tearDown(self):
        for k, v in self._old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def _srv_post(self, t0: float, sent: list, *, stop_after=None):
        """真实 EP.push 的假网络：每跳把看板时钟推 10 秒；stop_after=n 时第 n 跳之后对这台下发远程停止。"""
        t_cur = [t0]
        lock = threading.Lock()

        def post(url, token, body, timeout=15.0, ca=None):
            with lock:
                t_cur[0] += 10.0
                sent.append(json.loads(json.dumps(body)))
                resp, _ = EP.push(body, who="alice", t=t_cur[0])
                if stop_after is not None and len(sent) == stop_after:
                    EP.request_stop(body["host_id"], who="alice", t=t_cur[0])     # 下一跳带回 action=stop
                return 200, resp
        return post, t_cur

    def _tracker(self, tasks, post, *, par, **kw):
        with mock.patch.object(LE, "collect_gpus", return_value=[]):
            return LE.EphemeralTracker(
                url="http://127.0.0.1:9", token="lm_tok", project="proj-a", host_id=kw.pop("host_id", "colab-par"),
                job=str(tasks[0]["id"]), queued_jobs=tasks[1:], interval=999, par=par, poster=post, **kw,
            )

    def _span(self, jid):
        return float((self.d / f"{jid}.start").read_text()), float((self.d / f"{jid}.end").read_text())

    def test_par2_runs_two_at_once_fills_in_order_and_releases_once_at_end(self):
        """par=2：前两条同时跑，第三条在先结束的那一路之后开；心跳带两行 running 与 par；--unassign 只在三条都结束后释放一次。"""
        tasks = [
            _task("a", self.d, "print('PHASE staging',flush=True);time.sleep(0.2);print('PHASE running',flush=True);"
                               "print('PROGRESS 1/4',flush=True);time.sleep(0.6)"),
            _task("b", self.d, "print('PROGRESS 3/10',flush=True);time.sleep(0.2)"),
            _task("c", self.d, "time.sleep(0.2)"),
        ]
        sent: list = []
        post, _ = self._srv_post(1795000000.0, sent)
        released: list = []
        tr = self._tracker(tasks, post, par=2, unassign=True,
                           releaser=lambda: released.append({j["id"]: j["status"] for j in sent[-1]["jobs"]}))
        with mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            rc = LE.run_batch_wrapped(tasks, tr)
        self.assertEqual(rc, 0)
        a0, a1 = self._span("a")
        b0, b1 = self._span("b")
        c0, _ = self._span("c")
        self.assertLess(max(a0, b0), min(a1, b1), "a 与 b 应同时在跑")
        self.assertGreaterEqual(c0, b1 - 0.05, "c 要等先结束的 b 空出槽位")
        self.assertLess(c0, a1, "c 不等 a，空出一路就补")
        first = sent[0]
        self.assertEqual(first["par"], 2)
        self.assertEqual(sorted(j["id"] for j in first["jobs"] if j["status"] == "running"), ["a", "b"])
        self.assertTrue(all("phase" in j for j in first["jobs"] if j["status"] == "running"))
        self.assertEqual(released, [{"a": "done", "b": "done", "c": "done"}], "只在三条都结束后释放一次")
        self.assertTrue(sent[-1]["closing"])
        self.assertTrue(sent[-1]["released"])
        rec = EP._load_all_unlocked()[0]
        self.assertEqual(rec["par"], 2)
        self.assertEqual({j["id"]: j["status"] for j in rec["jobs"]}, {"a": "done", "b": "done", "c": "done"})

    def test_par_failure_stops_refill_but_lets_others_finish(self):
        """一路失败、没写 --continue-on-fail：不再补位，另一路跑完（不被停掉）后整批按失败收尾。"""
        tasks = [
            _task("bad", self.d, "sys.exit(3)"),
            _task("ok", self.d, "time.sleep(0.6)"),
            _task("never", self.d, "pass"),
        ]
        sent: list = []
        post, _ = self._srv_post(1795100000.0, sent)
        released: list = []
        tr = self._tracker(tasks, post, par=2, unassign=True, releaser=lambda: released.append(1), host_id="colab-par-f")
        with mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            rc = LE.run_batch_wrapped(tasks, tr)
        self.assertEqual(rc, 3)
        self.assertFalse((self.d / "never.start").exists())
        self.assertTrue((self.d / "ok.end").exists(), "健康的那一路跑完，不被失败那路连累")
        self.assertEqual(released, [1])
        self.assertTrue(sent[-1]["closing"])
        st = {j["id"]: j["status"] for j in EP._load_all_unlocked()[0]["jobs"]}
        self.assertEqual(st, {"bad": "failed", "ok": "done"}, "没开跑的那条随收尾从看板去掉")

    def test_par_continue_on_fail_keeps_refilling(self):
        """--continue-on-fail：失败后照样补位，整批退出码取第一个失败的。"""
        tasks = [_task("bad", self.d, "sys.exit(4)"), _task("x", self.d, "time.sleep(0.3)"), _task("y", self.d, "pass")]
        sent: list = []
        post, _ = self._srv_post(1795200000.0, sent)
        tr = self._tracker(tasks, post, par=2, host_id="colab-par-c")
        with mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            rc = LE.run_batch_wrapped(tasks, tr, continue_on_fail=True)
        self.assertEqual(rc, 4)
        self.assertTrue((self.d / "y.end").exists())

    def test_par_remote_stop_reaches_every_running_slot(self):
        """网页「停止实例」：两路都收到 SIGTERM，不再补位，最后释放一次。"""
        tasks = [_task("s1", self.d, "time.sleep(30)"), _task("s2", self.d, "time.sleep(30)"), _task("s3", self.d, "pass")]
        sent: list = []
        post, _ = self._srv_post(1795300000.0, sent, stop_after=1)
        released: list = []
        tr = self._tracker(tasks, post, par=2, releaser=lambda: released.append(1), host_id="colab-par-s")
        t0 = time.monotonic()
        with mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            # 第一跳之后才下发停止，要靠下一跳带回；两路都在跑、心跳间隔很长，所以 0.8 秒后手动发一跳
            th = threading.Thread(target=lambda: (time.sleep(0.8), tr.heartbeat()), daemon=True)
            th.start()
            rc = LE.run_batch_wrapped(tasks, tr, grace_s=2)
        self.assertLess(time.monotonic() - t0, 10.0, "两路都应被停下")
        self.assertNotEqual(rc, 0)
        self.assertFalse((self.d / "s3.start").exists())
        self.assertFalse((self.d / "s1.end").exists())
        self.assertFalse((self.d / "s2.end").exists())
        self.assertEqual(released, [1])

    def test_check_batch_payload_clamps_par_to_task_count(self):
        sent: list = []
        post, _ = self._srv_post(1795400000.0, sent)
        tasks = [_task("p", self.d, "pass"), _task("q", self.d, "pass")]
        tr = self._tracker(tasks, post, par=8, host_id="colab-par-k")
        LE.check_batch_payload(tasks, tr)
        self.assertEqual(tr.par, 2)
        with self.assertRaises(ValueError):
            self._tracker(tasks, post, par=LE.PAR_MAX + 1)

    def test_cli_par_flag_passes_through(self):
        jf = Path(self._tmp.name) / "jobs.txt"
        jf.write_text("# labmon: par=2\na | true\nb | true\nc | true\nd | true\n", encoding="utf-8")
        with mock.patch.object(LE, "run_batch_wrapped", return_value=0) as rb, \
                mock.patch.object(LE, "collect_gpus", return_value=[]):
            rc = LE.main(["batch", "--url", "http://127.0.0.1:9", "--token", "lm_tok", "--project", "proj-a",
                          "--host-id", "colab-cli", "--par", "3", "--jobs", str(jf)])
            self.assertEqual(rc, 0)
            self.assertEqual(rb.call_args[0][1].par, 3)
            # 省略 --par 时采纳清单中的 # labmon: par=2（复用 worker/pure.py）
            rc_list = LE.main(["batch", "--url", "http://127.0.0.1:9", "--token", "lm_tok", "--project", "proj-a",
                               "--host-id", "colab-cli", "--jobs", str(jf)])
            self.assertEqual(rc_list, 0)
            self.assertEqual(rb.call_args[0][1].par, 2)
        with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
            LE.main(["batch", "--url", "http://127.0.0.1:9", "--token", "lm_tok", "--project", "proj-a",
                     "--host-id", "colab-cli", "--par", "0", "--jobs", str(jf)])

    def test_tracker_slots_keep_their_own_phase_progress_and_instance_phase(self):
        """两路各记各的阶段与进度；实例阶段：有一路在 running 就是 running，全在准备时取最早那路的。"""
        with mock.patch.object(LE, "collect_gpus", return_value=[]):
            tr = LE.EphemeralTracker(url="http://127.0.0.1:9", token="t", project="proj-a", host_id="colab-ph", interval=999,
                                     par=2, poster=lambda *a, **k: (200, {"ok": True}))
            j1 = tr.begin_next_job("j1", push=False)
            j2 = tr.begin_next_job("j2", push=False)
        tr.feed_line("PHASE staging", job=j1)
        tr.feed_line("PHASE staging", job=j2)
        self.assertEqual(tr.phase, "staging")
        tr.feed_line("PHASE running", job=j2)
        tr.feed_line("PROGRESS 2/5", job=j2)
        tr.feed_line("PROGRESS 7/9", job=j1)
        self.assertEqual(tr.phase, "running")
        p = tr.build_payload()
        rows = {j["id"]: j for j in p["jobs"]}
        self.assertEqual((rows["j1"]["phase"], rows["j1"]["progress"]), ("staging", [7, 9]))
        self.assertEqual((rows["j2"]["phase"], rows["j2"]["progress"]), ("running", [2, 5]))
        self.assertEqual(p["phase"], "running")
        tr.finish_job(ok=True, job=j2, push=False)
        self.assertEqual(tr.job_id, "j1")
        self.assertEqual(tr.phase, "staging")
        with self.assertRaises(ValueError):
            tr.begin_next_job("j1", push=False)

    # ---------------- 看板侧 ----------------

    def _push(self, t, jobs, **kw):
        body = {"project": "proj-a", "host_id": "colab-srv", "instance_id": "inst-p", "label": "Colab L4", "client_t": t,
                "accel": "L4", "jobs": jobs, "merge_jobs": True, **kw}
        return EP.push(body, who="alice", t=t)

    def test_server_par_phase_progress_status_and_plans(self):
        now = 1795500000.0
        for bad in (0, EP.PAR_MAX + 1, True, "2"):
            with self.assertRaises(EP.EphemeralError) as cm:
                self._push(now, [{"id": "a", "status": "running"}], par=bad)
            self.assertEqual(cm.exception.code, 400)
        with self.assertRaises(EP.EphemeralError):
            self._push(now, [{"id": "a", "status": "running", "phase": "bogus"}], par=2)
        self._push(now, [
            {"id": "a", "status": "running", "start_ts": now - 60, "phase": "staging", "est_min": 10},
            {"id": "b", "status": "running", "start_ts": now - 60, "phase": "running", "est_min": 20, "progress": [5, 10]},
            {"id": "c", "status": "queued", "est_min": 30},
            {"id": "d", "status": "queued", "est_min": 10},
        ], par=2, task_total=4, phase="running")
        # 1 秒后只有 a 从准备切到训练：仍放行 5 秒节流（某一路阶段变了）
        _, wake = self._push(now + 1, [
            {"id": "a", "status": "running", "start_ts": now - 60, "phase": "running", "est_min": 10},
            {"id": "b", "status": "running", "start_ts": now - 60, "phase": "running", "est_min": 20, "progress": [5, 10]},
            {"id": "c", "status": "queued", "est_min": 30},
            {"id": "d", "status": "queued", "est_min": 10},
        ], par=2, task_total=4, phase="running")
        self.assertTrue(wake)
        rec = EP._load_all_unlocked()[0]
        self.assertEqual(rec["par"], 2)
        tp = EP.task_progress(rec["jobs"], task_total=4, par=2)
        self.assertEqual((tp["running_ids"], tp["par"], tp["current"]), (["a", "b"], 2, "a"))
        self.assertEqual(EP.job_phase({"phase": "staging"}, "running"), "staging")
        self.assertEqual(EP.job_phase({}, "staging"), "staging")
        self.assertEqual(EP.job_phase({"phase": "staging"}, "grace"), "grace")
        self.assertIsNone(EP.job_phase({"phase": "running"}, None))
        self.assertEqual(EP.job_phase({"phase": "grace"}, "running"), "running")

        # 采集：车道 par=2、各路阶段、排队按 2 个槽位排
        cfg = PJ.load_cfg("proj-a")
        with mock.patch.object(C.time, "time", return_value=now + 2):
            snap = C.collect(cfg, use_ssh=False, write_html=False)
        lane = next(ln for ln in snap["lanes"] if ln.get("ephemeral"))
        self.assertEqual((lane["par"], lane["running_n"]), (2, 2))
        jobs = {j["id"]: j for j in snap["jobs"] if j.get("lane") == lane["id"]}
        self.assertEqual(jobs["a"]["phase"], "running")
        self.assertTrue(jobs["c"].get("plan_start_ts") and jobs["d"].get("plan_start_ts"))
        self.assertEqual(jobs["c"]["plan_start_ts"], jobs["a"]["eta_ts"], "c 接在先结束的 a 那一路")
        self.assertEqual(jobs["d"]["plan_start_ts"], jobs["b"]["eta_ts"], "d 接在 b 那一路，不排在 c 后面")
        self.assertLess(jobs["d"]["plan_start_ts"], jobs["c"]["eta_ts"])
        host = next(h for h in snap["hosts"] if h["id"] == "colab-srv")
        self.assertEqual(host["task_progress"]["running_ids"], ["a", "b"])
        st = API.status("proj-a", glob={}, now=now + 2)["out"]
        self.assertIn("并行 2/2：a、b", st)
        self.assertIn("并行 2/2 在跑", st)

    # ---------------- 审查补的用例 ----------------

    def test_serial_batch_after_par_batch_reports_par_1(self):
        """先 --par 2 --keep-vm 再在同一实例接顺序批次：客户端每跳都报 par（顺序报 1），看板按这次的路数算，不沿用上一批的 2。"""
        with mock.patch.object(LE, "collect_gpus", return_value=[]):
            tr = LE.EphemeralTracker(url="http://127.0.0.1:9", token="t", project="proj-a", host_id="colab-ser", job="j1",
                                     interval=999, poster=lambda *a, **k: (200, {"ok": True}))
        self.assertEqual(tr.build_payload()["par"], 1)
        now = 1795500000.0
        self._push(now, [{"id": "a", "status": "running", "start_ts": now - 60}], par=2)
        self.assertEqual(EP._load_all_unlocked()[0]["par"], 2)
        self._push(now + 10, [{"id": "a", "status": "done", "start_ts": now - 60, "end_ts": now + 5},
                              {"id": "b", "status": "running", "start_ts": now + 6}], par=1)
        rec = EP._load_all_unlocked()[0]
        self.assertEqual(rec["par"], 1)
        self.assertEqual(EP.task_progress(rec["jobs"], par=rec["par"])["par"], 1)
        self._push(now + 20, [{"id": "b", "status": "running", "start_ts": now + 6}])      # 旧客户端不报：按顺序，不沿用
        self.assertIsNone(EP._load_all_unlocked()[0]["par"])

    def _interleave(self, registry_owner, attr, slow_op, fast_op):
        """在 slow_op 读旧元组的中途让另一线程跑 fast_op，复现并行各路交错登记/注销；返回最后的元组。"""
        started, fast_done = threading.Event(), threading.Event()

        class SlowTuple(tuple):
            def __iter__(self):
                started.set()
                fast_done.wait(0.3)            # 修好后 fast_op 会被锁挡住，等满 0.3 秒再往下走
                return super().__iter__()

        setattr(registry_owner, attr, SlowTuple(getattr(registry_owner, attr)))
        th = threading.Thread(target=slow_op)
        th.start()
        self.assertTrue(started.wait(2))

        def fast():
            fast_op()
            fast_done.set()
        th2 = threading.Thread(target=fast)
        th2.start()
        th.join(5)
        th2.join(5)
        return getattr(registry_owner, attr)

    def test_relay_attach_during_detach_is_not_lost(self):
        """一路注销终止函数的同时另一路登记：后登记的不能被前者写回的旧元组覆盖（否则 Ctrl+C 漏停这一路）。"""
        with mock.patch.object(LE, "collect_gpus", return_value=[]):
            tr = LE.EphemeralTracker(url="http://127.0.0.1:9", token="t", project="proj-a", host_id="colab-rl", job="j1",
                                     interval=999, poster=lambda *a, **k: (200, {"ok": True}))
        relay = LE._SignalRelay(tr)
        old_t, new_t = (lambda s: None), (lambda s: None)
        relay.attach(old_t)
        final = self._interleave(relay, "_targets", lambda: relay.detach(old_t), lambda: relay.attach(new_t))
        self.assertEqual(tuple(final), (new_t,))

    def test_stop_hook_add_during_remove_is_not_lost(self):
        """远程 stop 回调同理：一路注销时另一路登记，登记的那路收到网页「停止实例」。"""
        with mock.patch.object(LE, "collect_gpus", return_value=[]):
            tr = LE.EphemeralTracker(url="http://127.0.0.1:9", token="t", project="proj-a", host_id="colab-hk", job="j1",
                                     interval=999, poster=lambda *a, **k: (200, {"ok": True}))
        old_h, new_h = (lambda: None), (lambda: None)
        tr.add_stop_hook(old_h)
        final = self._interleave(tr, "_stop_hooks", lambda: tr.remove_stop_hook(old_h), lambda: tr.add_stop_hook(new_h))
        self.assertEqual(tuple(final), (new_h,))

    def _tracker1(self, host_id):
        with mock.patch.object(LE, "collect_gpus", return_value=[]):
            return LE.EphemeralTracker(url="http://127.0.0.1:9", token="t", project="proj-a", host_id=host_id, job="j1",
                                       interval=999, poster=lambda *a, **k: (200, {"ok": True}))

    def test_exec_reaps_child_when_monitoring_raises(self):
        """监控本身出错（这里让记输出抛错）时异常照常抛出，但子进程已停下并回收：调用方再补位或释放时它不再占卡。"""
        tr = self._tracker1("colab-reap")
        pid_file = self.d / "child.pid"
        code = "import os,time,pathlib;pathlib.Path({!r}).write_text(str(os.getpid()));print('hi',flush=True);time.sleep(30)".format(str(pid_file))
        with mock.patch.object(tr, "feed_line", side_effect=RuntimeError("记输出失败")):
            with self.assertRaises(RuntimeError):
                LE._exec_one_subproc([PY, "-c", code], tr, grace_s=0.5)
        pid = int(pid_file.read_text())
        try:
            os.kill(pid, 0)
            alive = True
        except OSError:
            alive = False
        if alive:
            os.kill(pid, 9)
        self.assertFalse(alive, "异常路径没有停下并回收子进程")

    def test_exec_tolerates_invalid_utf8_output(self):
        """实验输出夹着非法字节时照常透传、按子进程退出码收尾，不让监控出错。"""
        tr = self._tracker1("colab-utf8")
        code = "import sys;sys.stdout.buffer.write(b'bad \\xff\\xfe line\\nPROGRESS 1/2\\n');sys.stdout.flush()"
        with mock.patch.object(sys, "stdout", new=mock.MagicMock()):
            rc = LE._exec_one_subproc([PY, "-c", code], tr, grace_s=0.5)
        self.assertEqual(rc, 0)
        self.assertEqual(tr.active_jobs()[0].progress, [1, 2])

    def test_ephemeral_plans_slots(self):
        t = 1000.0
        jobs = [
            {"id": "r1", "status": "running", "eta_ts": t + 600},
            {"id": "q1", "status": "queued", "dur_min": 5},
            {"id": "q2", "status": "queued", "dur_min": 5},
            {"id": "q3", "status": "queued", "dur_min": 5},
        ]
        serial = C.ephemeral_plans(jobs, t)
        self.assertEqual([serial[k]["t0"] for k in ("q1", "q2", "q3")], [t + 600, t + 900, t + 1200])
        par = C.ephemeral_plans(jobs, t, 2)
        self.assertEqual([par[k]["t0"] for k in ("q1", "q2", "q3")], [t, t + 300, t + 600])


if __name__ == "__main__":
    unittest.main()

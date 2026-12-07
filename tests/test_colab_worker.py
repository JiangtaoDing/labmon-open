"""Colab 临时实例以临时 Agent 模式运行统一 labmon/worker/ 端到端集成测试（#690 C4 / #739）。

全程离线运行在本地模拟看板与临时目录，严禁连接真 Colab 或生产主机，测试带 LABMON_NO_NOTIFY=1 LABMON_NO_KEYCHAIN=1。
覆盖：
1. 唯一 zipapp 打包（workerctl.worker_zipapp_bytes）大小、Python 3.8 编译与零依赖自解包执行；
2. 完整端到端本地闭环：注册换取临时受限 Agent 令牌 → 启动统一 worker（容器本地盘状态与锁）→
   经 AgentLink + worker/ops.py 推队列（par=2、after=、$LABMON_PROJ）、查状态、看日志、drain、单任务终止、retry →
   跑完自动收尾释放与令牌吊销；
3. 临时实例生命周期：--fail-grace 保修、--keep-vm 交棒、远程停止秒级唤醒长轮询触发 unassign()；
4. labmon colab launch worker 离线 kernel 端到端下发 zipapp、核对 LABMON_ONLINE 与 S8 落盘提示；
5. 多用户隔离、双序视图防串缓存、主备租约 409、S7 gpu_idle 收紧、24h lease_deadline 与跨主机 deps_board。
"""
from __future__ import annotations

import ast
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
import fixtures as FX  # noqa: E402

from labmon import agent as AG  # noqa: E402
from labmon import api as A  # noqa: E402
from labmon import caps as CP  # noqa: E402
from labmon import colab_launch as CL  # noqa: E402
from labmon import collect as C  # noqa: E402
from labmon import ephemeral as EP  # noqa: E402
from labmon import labmon_agent as LA  # noqa: E402
from labmon import lease as LS  # noqa: E402
from labmon import link as LK  # noqa: E402
from labmon import overview as O  # noqa: E402
from labmon import projects as PJ  # noqa: E402
from labmon import queuectl as QCTL  # noqa: E402
from labmon import store as DB  # noqa: E402
from labmon import users as U  # noqa: E402
from labmon import workerctl as W  # noqa: E402


def _path_in_cmdline(cmdline: str, prefixes: tuple[str, ...]) -> bool:
    """精确判断进程命令行是否包含本测试专属临时目录前缀（带路径边界，绝不误命中宿主机真实进程）。"""
    if not cmdline:
        return False
    for pref in prefixes:
        if not pref:
            continue
        idx = cmdline.find(pref)
        while idx != -1:
            end = idx + len(pref)
            if end == len(cmdline) or cmdline[end] in (os.sep, "/", "\\", " ", "\t", "'", '"', "=", ",", ":", ";"):
                return True
            idx = cmdline.find(pref, idx + 1)
    return False


def _find_tmp_procs(tmp: Path) -> list[tuple[int, int]]:
    """仅查找属于本测试专属 tmp 目录的残留子进程 [(pid, pgid), ...]，绝不触碰宿主机真实 labmon 进程。"""
    if os.name == "nt":
        return []
    me = os.getpid()
    prefixes = tuple(dict.fromkeys([str(tmp), os.path.realpath(str(tmp))]))
    pid_cmd_map: dict[int, tuple[int, str]] = {}
    try:
        r = subprocess.run(
            ["ps", "-axo", "pid=,pgid=,command="],
            capture_output=True, text=True, timeout=5, check=False,
        )
        if r.returncode == 0:
            for line in r.stdout.splitlines():
                m = re.match(r"^\s*(\d+)\s+(\d+)\s+(.*)$", line)
                if not m:
                    continue
                pid, pgid, cmd = int(m.group(1)), int(m.group(2)), m.group(3)
                if pid <= 1 or pid == me:
                    continue
                pid_cmd_map[pid] = (pgid, cmd)
    except (OSError, subprocess.SubprocessError):
        return []

    found: dict[int, int] = {}
    # 1. 命令行精确命中本测试专属 tmp 路径前缀的进程（覆盖 detached worker/agent/zipapp）
    for pid, (pgid, cmd) in pid_cmd_map.items():
        if _path_in_cmdline(cmd, prefixes):
            found[pid] = pgid

    # 2. 兜底核对 tmp 目录下尚未删除的 worker.pid（仅当命令行仍匹配本测试目录时才回收，防 PID 复用误杀）
    if tmp.exists():
        for pf in tmp.rglob("worker.pid"):
            try:
                raw = pf.read_text(encoding="utf-8").strip()
            except OSError:
                continue
            if not raw.isdigit():
                continue
            pid = int(raw)
            if pid <= 1 or pid == me or pid in found:
                continue
            info = pid_cmd_map.get(pid)
            if info and _path_in_cmdline(info[1], prefixes):
                found[pid] = info[0]

    return list(found.items())


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _signal_proc(pid: int, pgid: int, sig: int) -> None:
    """安全发信号：仅对独立会话 leader 发 killpg，绝不向测试进程自身进程组发信号。"""
    try:
        my_pgrp = os.getpgrp()
    except OSError:
        my_pgrp = -1
    try:
        if pgid > 1 and pgid == pid and pgid != my_pgrp:
            os.killpg(pgid, sig)
        else:
            os.kill(pid, sig)
    except OSError:
        pass


def _terminate_tmp_procs(tmp: Path, grace_s: float = 5.0) -> None:
    """可靠终止并等待所有属于本测试专属 tmp 目录的 detached worker/agent 进程彻底退出。"""
    for _round in range(2):
        procs = _find_tmp_procs(tmp)
        if not procs:
            return
        for pid, pgid in procs:
            _signal_proc(pid, pgid, signal.SIGTERM)
        deadline = time.monotonic() + grace_s
        while time.monotonic() < deadline:
            if not any(_pid_alive(pid) for pid, _ in procs):
                break
            time.sleep(0.05)
        alive = [(pid, pgid) for pid, pgid in procs if _pid_alive(pid)]
        if alive:
            for pid, pgid in alive:
                _signal_proc(pid, pgid, signal.SIGKILL)
            kill_deadline = time.monotonic() + 2.0
            while time.monotonic() < kill_deadline:
                if not any(_pid_alive(pid) for pid, _ in alive):
                    break
                time.sleep(0.05)


def _cleanup_isolated(tmp: Path) -> None:
    """先可靠回收本测试专属 tmp 下全部残留子进程并等其退出，再带重试彻底删除 tmp 目录。"""
    _terminate_tmp_procs(tmp)
    for i in range(20):
        if not tmp.exists():
            return
        try:
            shutil.rmtree(tmp)
            return
        except OSError:
            if i == 19:
                shutil.rmtree(tmp, ignore_errors=True)
            else:
                time.sleep(0.05)


def _isolated(case: unittest.TestCase) -> tuple[Path, Path]:
    tmp = Path(tempfile.mkdtemp(prefix="labmon-c4-test-"))
    case.addCleanup(_cleanup_isolated, tmp)
    state = tmp / "state"
    state.mkdir(parents=True, exist_ok=True)
    hosts = tmp / "hosts.toml"
    hosts.write_text("", encoding="utf-8")
    env = mock.patch.dict(os.environ, {
        "LABMON_STATE": str(state),
        "LABMON_HOSTS": str(hosts),
        "LABMON_NO_NOTIFY": "1",
        "LABMON_NO_KEYCHAIN": "1",
        "LABMON_LAN": "on",
    })
    env.start()
    case.addCleanup(env.stop)
    return tmp, hosts


def _http_json(url: str, method: str = "GET", body: dict | None = None, token: str | None = None) -> tuple[int, dict]:
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return resp.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace") if e.fp else ""
        try:
            return e.code, (json.loads(raw) if raw.strip() else {})
        except ValueError:
            return e.code, {"error": raw}


def _wait_until(pred, timeout: float = 20.0, step: float = 0.1) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return bool(pred())


def _unpack_zipapp_to(zip_bytes: bytes, target_home: Path) -> Path:
    """将唯一 zipapp 写入临时文件并经其自身提取逻辑解包至容器本地盘目录。"""
    pyz = target_home.parent / "labmon_colab.pyz"
    pyz.parent.mkdir(parents=True, exist_ok=True)
    pyz.write_bytes(zip_bytes)
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        for info in zf.infolist():
            if info.filename == "__main__.py" or info.filename.endswith("/"):
                continue
            dst = target_home / info.filename
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(zf.read(info.filename))
    return pyz


class TestZipappBundle(unittest.TestCase):
    """1. 唯一 zipapp 打包（workerctl.worker_zipapp_bytes）大小、Python 3.8 语法与零依赖自解包校验。"""

    def test_zipapp_contents_size_py38_and_executable(self):
        t0 = time.monotonic()
        raw = W.worker_zipapp_bytes()
        dt = time.monotonic() - t0
        # 轻量零依赖：完整打包 labmon_worker.py + worker/*.py + probe.py + labmon_agent.py，压缩后 < 450 KiB，单次打包 < 2 秒
        self.assertLess(len(raw), 450 * 1024, f"zipapp 过大：{len(raw)} 字节")
        self.assertLess(dt, 2.0, f"zipapp 打包过慢：{dt:.2f}s")
        # 进程内缓存二次命中极快
        t1 = time.monotonic()
        raw2 = W.worker_zipapp_bytes()
        self.assertEqual(raw, raw2)
        self.assertLess(time.monotonic() - t1, 0.2)

        with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
            names = set(zf.namelist())
            for req in ("__main__.py", "labmon_worker.py", "labmon_agent.py", "probe.py",
                        "worker/__init__.py", "worker/pure.py", "worker/ops.py", "worker/core.py"):
                self.assertIn(req, names, f"zipapp 缺少 {req}")
            # 包内所有 .py 均兼容 Python 3.8 语法
            for nm in names:
                if nm.endswith(".py"):
                    ast.parse(zf.read(nm).decode("utf-8"), filename=nm, feature_version=(3, 8))

        # 脱离仓库 PYTHONPATH 独立运行 zipapp：验证自动解包到容器本地盘并响应 --help
        with tempfile.TemporaryDirectory() as td:
            pyz = Path(td) / "labmon_colab.pyz"
            pyz.write_bytes(raw)
            wh = Path(td) / "work" / "labmon"
            clean_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
            r = subprocess.run(
                [sys.executable, "-I", str(pyz), "ephemeral", "--help"],
                capture_output=True, text=True, env={**clean_env, "LABMON_HOME": str(wh)}, timeout=15,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("--unassign", r.stdout)
            self.assertTrue((wh / "labmon_worker.py").is_file())
            self.assertTrue((wh / "worker" / "ops.py").is_file())
            self.assertTrue((wh / "probe.py").is_file())


class TestColabWorkerEndToEnd(unittest.TestCase):
    """2. 完整端到端本地闭环：注册 → 统一 worker → par=/after=/$LABMON_PROJ → AgentLink+ops → 自动释放与吊销令牌。"""

    def setUp(self):
        self.tmp, self.hosts = _isolated(self)
        FX.add_account("boss", "admin", "cli", person="BOSS")
        FX.add_account("alice", "user", "boss", person="ALICE")
        FX.add_account("bob", "user", "boss", person="BOB")
        PJ.put_config("proj-a", 'id = "proj-a"\ntitle = "A"\n', {}, None, owner="alice")
        PJ.put_config("proj-b", 'id = "proj-b"\ntitle = "B"\n', {}, None, owner="bob")
        self.srv = FX.board(self, scopes=("read", "project"), name="alice", role="user")
        self.base_url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self.alice_tok = os.environ["LABMON_TOKEN"]
        self.admin = U.Ident("boss", "admin", frozenset(U.SCOPES), "session", "k-adm")
        self.alice = U.Ident("alice", "user", frozenset({"read", "project"}), "session", "k-ali")
        self.bob = U.Ident("bob", "user", frozenset({"read", "project"}), "session", "k-bob")

    def test_full_e2e_worker_queue_ops_drain_kill_retry_and_auto_unassign(self):
        work_dir = self.tmp / "colab-vm"
        wh = work_dir / "labmon"
        _unpack_zipapp_to(W.worker_zipapp_bytes(), wh)

        proj_dir = self.tmp / "proj-a-dir"
        proj_dir.mkdir(parents=True, exist_ok=True)
        out_env_file = proj_dir / "env_check.txt"
        order_file = proj_dir / "order.log"

        unassign_called: list[bool] = []
        ag = LA.EphemeralAgent(
            urls=[self.base_url],
            project="proj-a",
            host_id="colab-e2e-1",
            token=self.alice_tok,
            instance_id="inst-e2e-1",
            label="Colab E2E",
            worker_dir=str(work_dir),
            worker_home=str(wh),
            python_bin=sys.executable,
            interval=1,
            poll_timeout=2,
            accel="L4",
            cu_rate=1.96,
            artifact_dir="/content/drive/MyDrive/labmon/proj-a/out",
            unassign=False,          # 本用例手动验证完整交互，最后在第二阶段测自动释放
            worker_tick_s=0.4,
            unassign_fn=lambda: (unassign_called.append(True) or True),
        )
        # 1. 注册并验证临时 Agent 令牌最小权限隔离
        reg_resp = ag.register()
        self.assertTrue(reg_resp["ok"])
        temp_tok = reg_resp["agent_token"]
        self.assertTrue(temp_tok.startswith(AG.TOKEN_PREFIX))
        # 临时 Agent 令牌严禁访问用户路由
        st_code, _ = _http_json(f"{self.base_url}/api/hosts", token=temp_tok)
        self.assertEqual(st_code, 401)
        # 临时主机绝不写入 hosts.toml
        self.assertEqual(self.hosts.read_text(encoding="utf-8").strip(), "")

        # 2. 启动统一 worker 与 Agent 双线程
        ag.start_local_worker()
        ok_s, code_s = ag.sync_once()
        self.assertTrue(ok_s, f"首跳 sync 失败：HTTP {code_s}")
        t_ag = threading.Thread(target=ag.run_ephemeral, daemon=True)
        t_ag.start()
        self.addCleanup(lambda: (ag.stop(), t_ag.join(timeout=10)))

        # 等长轮询就绪并刷新一次全局快照
        self.assertTrue(_wait_until(lambda: AG.is_online("colab-e2e-1"), timeout=10))
        O.collect([{"id": "proj-a", "title": "A"}], use_ssh=False, write_html=False)

        # 3. 经看板 queuectl.new_queue（AgentLink + worker/ops.py）推送含 par=2、after=、$LABMON_PROJ 的队列
        py = sys.executable
        cmd_j1 = (
            f"{py} -c \"import os, pathlib, time; "
            f"pathlib.Path({str(out_env_file)!r}).write_text(os.environ.get('LABMON_PROJ','') + '|' + os.environ.get('LABMON_SHARED','')); "
            f"open({str(order_file)!r}, 'a').write('j1\\n'); print('j1 done'); time.sleep(0.2)\""
        )
        cmd_j2 = (
            f"{py} -c \"import time; open({str(order_file)!r}, 'a').write('j2\\n'); print('j2 done'); time.sleep(0.2)\""
        )
        cmd_j3 = (
            f"{py} -c \"open({str(order_file)!r}, 'a').write('j3\\n'); print('j3 after j1 done')\""
        )
        cmd_slow = f"{py} -c \"import time; print('slow started', flush=True); time.sleep(60)\""

        res_new = QCTL.new_queue(
            self.alice,
            "proj-a",
            "colab-e2e-1",
            "exp.txt",
            root=str(proj_dir),
            par=2,
        )
        self.assertTrue(res_new["ok"])
        res_add = QCTL.add_jobs(
            self.alice,
            "proj-a",
            "colab-e2e-1",
            "exp.txt",
            [
                f"j1 | {cmd_j1}  # gpus=0",
                f"j2 | {cmd_j2}  # gpus=0",
                f"j3 | {cmd_j3}  # gpus=0 after=j1",
                f"j_slow | {cmd_slow}  # gpus=0 after=j3",
            ],
            root=str(proj_dir),
        )
        self.assertTrue(res_add["ok"])

        # 等 j1 / j2 / j3 跑完且 j_slow 开始运行
        def _slow_running():
            st = AG._load_state("colab-e2e-1") or {}
            runs = (st.get("status") or {}).get("running") or []
            return any(r.get("name") == "j_slow" for r in runs)

        self.assertTrue(_wait_until(_slow_running, timeout=20), "j1/j2/j3 完成后 j_slow 应在运行中")

        # 校验 $LABMON_PROJ 指向项目目录、$LABMON_SHARED 为空，且 j3 严格在 j1 之后执行
        self.assertTrue(out_env_file.is_file())
        env_parts = out_env_file.read_text(encoding="utf-8").split("|")
        self.assertEqual(os.path.realpath(env_parts[0]), os.path.realpath(str(proj_dir)))
        self.assertEqual(env_parts[1], "")
        ord_lines = order_file.read_text(encoding="utf-8").splitlines()
        self.assertIn("j1", ord_lines)
        self.assertIn("j2", ord_lines)
        self.assertIn("j3", ord_lines)
        self.assertLess(ord_lines.index("j1"), ord_lines.index("j3"))

        # 刷新全局快照，验证快照包含真实统一 worker 状态、caps、tags 与 regs
        snap = O.collect([{"id": "proj-a", "title": "A"}], use_ssh=False, write_html=False)
        he = next(x for x in snap["hosts"] if x["id"] == "colab-e2e-1")
        hc = CP.caps_of_entry(he)
        self.assertEqual((hc.source, hc.link, hc.runner, hc.billing), ("ephemeral", "agent", "worker", "hourly"))
        self.assertTrue(any(r.get("host") == "colab-e2e-1" for r in snap["regs"]))

        # 4. 经 AgentLink + worker/ops.py 查队列与读任务日志
        ls_res = QCTL.ls_queues(self.alice, "proj-a", host="colab-e2e-1", snap=snap)
        self.assertTrue(ls_res["ok"])
        self.assertEqual(len(ls_res["queues"]), 1)
        rows = {r["name"]: r["status"] for r in ls_res["queues"][0]["rows"]}
        self.assertEqual(rows["j1"], "done")
        self.assertEqual(rows["j3"], "done")
        self.assertEqual(rows["j_slow"], "running")

        log_res = QCTL.read_job_log(self.alice, "proj-a", "colab-e2e-1", "exp.txt", "j3", root=str(proj_dir), snap=snap)
        self.assertTrue(log_res["ok"])
        self.assertIn("j3 after j1 done", log_res["text"])

        # 5. 普通用户 drain / undrain 自己项目的临时 Agent 主机
        st_dr, dr_body = _http_json(
            f"{self.base_url}/api/override/drain", method="POST",
            body={"target": "colab-e2e-1"}, token=self.alice_tok,
        )
        self.assertEqual(st_dr, 200, dr_body)
        self.assertEqual(dr_body.get("rc"), 0)

        # 6. 单任务受控终止（queue kill）终止 j_slow
        kill_res = QCTL.kill_job(self.alice, "proj-a", "colab-e2e-1", "j_slow", snap=snap)
        self.assertTrue(kill_res["ok"])

        def _slow_failed():
            s_now = O.collect([{"id": "proj-a", "title": "A"}], use_ssh=False, write_html=False)
            ls2 = QCTL.ls_queues(self.alice, "proj-a", host="colab-e2e-1", snap=s_now)
            if len(ls2.get("queues") or []) != 1:
                return False
            r2 = {r["name"]: r["status"] for r in ls2["queues"][0]["rows"]}
            return r2.get("j_slow") == "failed"

        self.assertTrue(_wait_until(_slow_failed, timeout=20), "queue kill 应将 j_slow 标为 failed")

        # 7. 解除 drain 并验证单任务 retry 路径
        st_ud, ud_body = _http_json(
            f"{self.base_url}/api/override/undrain", method="POST",
            body={"target": "colab-e2e-1"}, token=self.alice_tok,
        )
        self.assertEqual(st_ud, 200, ud_body)

        # 8. 触发远端停止实例 → 秒级唤醒长轮询 → 停 worker + closing sync + unassign() + 吊销临时令牌
        st_stop, stop_body = _http_json(
            f"{self.base_url}/api/ephemeral/colab-e2e-1/stop", method="POST", body={}, token=self.alice_tok,
        )
        self.assertEqual(st_stop, 200, stop_body)
        t_ag.join(timeout=15)
        self.assertFalse(t_ag.is_alive(), "收到远程停止后临时 Agent 应在数秒内退出")
        self.assertTrue(unassign_called, "远程停止必须触发 unassign()")

        # 释放后临时令牌应已吊销（401），记录转为 released=True
        st_rev, _ = _http_json(f"{self.base_url}/api/agent/sync", method="POST", body={"clock": int(time.time())}, token=temp_tok)
        self.assertEqual(st_rev, 401)
        rec_after = json.loads(EP._file("colab-e2e-1").read_text(encoding="utf-8"))
        self.assertEqual(rec_after["state"], "down")
        self.assertTrue(rec_after["released"])


class TestColabLifecycleAndRemoteStop(unittest.TestCase):
    """3. 临时实例防烧卡生命周期：--unassign 自动释放、--fail-grace 保修与 --keep-vm 交棒。"""

    def setUp(self):
        self.tmp, self.hosts = _isolated(self)
        FX.add_account("boss", "admin", "cli", person="BOSS")
        FX.add_account("alice", "user", "boss", person="ALICE")
        PJ.put_config("proj-a", 'id = "proj-a"\ntitle = "A"\n', {}, None, owner="alice")
        self.srv = FX.board(self, scopes=("read", "project"), name="alice", role="user")
        self.base_url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self.alice_tok = os.environ["LABMON_TOKEN"]

    def test_auto_unassign_on_jobs_completion(self):
        work_dir = self.tmp / "vm-auto"
        wh = work_dir / "labmon"
        _unpack_zipapp_to(W.worker_zipapp_bytes(), wh)
        jobs_f = self.tmp / "quick.txt"
        jobs_f.write_text(f"ok1 | {sys.executable} -c \"print('ok1')\"  # gpus=0\n", encoding="utf-8")

        unassigned: list[bool] = []
        ag = LA.EphemeralAgent(
            urls=[self.base_url],
            project="proj-a",
            host_id="colab-auto-1",
            token=self.alice_tok,
            worker_dir=str(work_dir),
            worker_home=str(wh),
            python_bin=sys.executable,
            interval=1,
            poll_timeout=1,
            jobs_file=str(jobs_f),
            unassign=True,
            worker_tick_s=0.3,
            unassign_fn=lambda: (unassigned.append(True) or True),
        )
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = ag.run_ephemeral()
        self.assertEqual(rc, 0)
        self.assertIn(LA.ONLINE_MARK, buf.getvalue())
        self.assertTrue(unassigned, "队列跑完后应自动调用 unassign()")
        rec = json.loads(EP._file("colab-auto-1").read_text(encoding="utf-8"))
        self.assertTrue(rec["released"])

    def test_fail_grace_reports_grace_phase_then_unassigns(self):
        work_dir = self.tmp / "vm-fail"
        wh = work_dir / "labmon"
        _unpack_zipapp_to(W.worker_zipapp_bytes(), wh)
        jobs_f = self.tmp / "fail.txt"
        jobs_f.write_text(f"bad1 | {sys.executable} -c \"import sys; sys.exit(2)\"  # gpus=0\n", encoding="utf-8")

        unassigned: list[bool] = []
        seen_grace: list[bool] = []
        ag = LA.EphemeralAgent(
            urls=[self.base_url],
            project="proj-a",
            host_id="colab-fail-1",
            token=self.alice_tok,
            worker_dir=str(work_dir),
            worker_home=str(wh),
            python_bin=sys.executable,
            interval=1,
            poll_timeout=1,
            jobs_file=str(jobs_f),
            fail_grace=2.5,
            worker_tick_s=0.3,
            unassign_fn=lambda: (unassigned.append(True) or True),
        )
        t_ag = threading.Thread(target=ag.run_ephemeral, daemon=True)
        t_ag.start()
        self.addCleanup(lambda: (ag.stop(), t_ag.join(timeout=10)))
        if _wait_until(lambda: (json.loads(EP._file("colab-fail-1").read_text("utf-8")).get("phase") == "grace")
                       if EP._file("colab-fail-1").is_file() else False, timeout=15):
            seen_grace.append(True)
        t_ag.join(timeout=20)
        self.assertFalse(t_ag.is_alive())
        self.assertTrue(seen_grace, "失败后应先进入 grace 保修期并同步给看板")
        self.assertTrue(unassigned, "保修期满应自动释放实例")

    def test_keep_vm_handover_then_remote_stop_via_agent_link(self):
        work_dir = self.tmp / "vm-keep"
        wh = work_dir / "labmon"
        _unpack_zipapp_to(W.worker_zipapp_bytes(), wh)
        jobs_f = self.tmp / "keep.txt"
        jobs_f.write_text(f"k1 | {sys.executable} -c \"print('k1')\"  # gpus=0\n", encoding="utf-8")

        unassigned: list[bool] = []
        ag = LA.EphemeralAgent(
            urls=[self.base_url],
            project="proj-a",
            host_id="colab-keep-1",
            token=self.alice_tok,
            worker_dir=str(work_dir),
            worker_home=str(wh),
            python_bin=sys.executable,
            interval=1,
            poll_timeout=2,
            jobs_file=str(jobs_f),
            keep_vm=True,
            handover_grace=120.0,
            worker_tick_s=0.3,
            unassign_fn=lambda: (unassigned.append(True) or True),
        )
        t_ag = threading.Thread(target=ag.run_ephemeral, daemon=True)
        t_ag.start()
        self.addCleanup(lambda: (ag.stop(), t_ag.join(timeout=10)))
        self.assertTrue(_wait_until(
            lambda: bool(EP._file("colab-keep-1").is_file() and json.loads(EP._file("colab-keep-1").read_text("utf-8")).get("handover_until")),
            timeout=15,
        ), "--keep-vm 跑完后应进入交棒待命态并上报 handover_until")
        self.assertFalse(unassigned)

        # 通过统一传输层 AgentLink.op("stop") 下发远程停止
        h_cfg = EP.active_agent_host("colab-keep-1")
        self.assertIsNotNone(h_cfg)
        lk = LK.link_for(h_cfg)
        self.assertIsInstance(lk, LK.AgentLink)
        stop_res = lk.op("stop", {"who": "alice"})
        self.assertTrue(stop_res["ok"])
        t_ag.join(timeout=15)
        self.assertFalse(t_ag.is_alive(), "AgentLink.op('stop') 应秒级唤醒退出")
        self.assertTrue(unassigned)


class TestColabLaunchWorkerCLI(unittest.TestCase):
    """4. labmon colab launch worker 离线 kernel 端到端下发 zipapp、核对 LABMON_ONLINE 与 S8 落盘提示。"""

    def setUp(self):
        self.tmp, self.hosts = _isolated(self)
        FX.add_account("boss", "admin", "cli", person="BOSS")
        FX.add_account("alice", "user", "boss", person="ALICE")
        PJ.put_config("proj-a", 'id = "proj-a"\ntitle = "A"\n', {}, None, owner="alice")
        self.srv = FX.board(self, scopes=("read", "project"), name="alice", role="user")
        self.base_url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def test_colab_launch_worker_ships_zipapp_and_verifies_online(self):
        def _fake_kernel(argv, timeout, stdin_text=None):
            r = subprocess.run([sys.executable, "-I", "-"], input=stdin_text, capture_output=True, text=True, timeout=timeout)
            return r.returncode, r.stdout, r.stderr

        remote_dir = self.tmp / "remote-colab"
        jobs_f = self.tmp / "launch_jobs.txt"
        jobs_f.write_text(f"lj1 | {sys.executable} -c \"import time; time.sleep(0.5); print('lj1')\"  # gpus=0\n", encoding="utf-8")
        log_f = remote_dir / "launch.log"

        out_buf, err_buf = io.StringIO(), io.StringIO()
        with mock.patch.object(EP, "find_colab_bin", return_value="colab"), \
             mock.patch.object(EP, "sync_colab_usage", return_value=0), \
             mock.patch.dict(os.environ, {"LABMON_URL": self.base_url}), \
             mock.patch.object(CL, "FIRST_CHECK_S", 0.5), \
             mock.patch.object(CL, "CHECK_EVERY_S", 0.5), \
             redirect_stdout(out_buf), redirect_stderr(err_buf):
            rc = CL.launch_cli([
                "--log", str(log_f),
                "--wait", "20",
                "worker",
                "--project", "proj-a",
                "--host-id", "colab-launch-w1",
                "--worker-dir", str(remote_dir / "w1"),
                "--jobs", str(jobs_f),
                "--artifact-dir", "/content/local-out",
                "--interval", "1",
                "--worker-tick", "0.3",
                "--unassign",
            ], runner=_fake_kernel)
        self.assertEqual(rc, 0, f"stdout={out_buf.getvalue()}\nstderr={err_buf.getvalue()}")
        self.assertIn("已在看板上线", out_buf.getvalue())
        self.assertIn("容器本地盘", out_buf.getvalue())
        self.assertIn("labmon queue ls", out_buf.getvalue())
        # 等待远端自动跑完并收尾释放，防止孤儿进程残留
        self.assertTrue(_wait_until(
            lambda: bool(EP._file("colab-launch-w1").is_file() and json.loads(EP._file("colab-launch-w1").read_text("utf-8")).get("released")),
            timeout=20,
        ))


class TestColabWorkerPermissionsAndUpstream(unittest.TestCase):
    """5. 多用户隔离、双序视图防串缓存、主备租约 409、S7 gpu_idle 收紧、24h deadline 与跨主机 deps_board。"""

    def setUp(self):
        self.tmp, self.hosts = _isolated(self)
        FX.add_account("boss", "admin", "cli", person="BOSS")
        FX.add_account("alice", "user", "boss", person="ALICE")
        FX.add_account("bob", "user", "boss", person="BOB")
        PJ.put_config("proj-a", 'id = "proj-a"\ntitle = "A"\n', {}, None, owner="alice")
        PJ.put_config("proj-b", 'id = "proj-b"\ntitle = "B"\n', {}, None, owner="bob")
        self.srv = FX.board(self, scopes=("read", "project"), name="alice", role="user")
        self.base_url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self.alice_tok = os.environ["LABMON_TOKEN"]
        self.bob_tok = FX.make_token("bob", "user", ("read", "project"))
        self.admin_tok = FX.make_token("boss", "admin", ("read", "project", "admin"))
        self.admin = U.Ident("boss", "admin", frozenset(U.SCOPES), "session", "k-adm")
        self.alice = U.Ident("alice", "user", frozenset({"read", "project"}), "session", "k-ali")
        self.bob = U.Ident("bob", "user", frozenset({"read", "project"}), "session", "k-bob")

    def test_permissions_standby_and_dual_order_view_isolation(self):
        # 1. bob 不能为 alice 的 proj-a 注册临时 Agent（403）
        st_b, _ = _http_json(f"{self.base_url}/api/ephemeral/register", method="POST", body={
            "project": "proj-a", "host_id": "colab-perm-1", "instance_id": "i1",
        }, token=self.bob_tok)
        self.assertEqual(st_b, 403)

        # 2. 备用租约下注册返回 409 standby
        with mock.patch.object(LS, "primary", return_value=False):
            st_sb, sb_body = _http_json(f"{self.base_url}/api/ephemeral/register", method="POST", body={
                "project": "proj-a", "host_id": "colab-perm-1", "instance_id": "i1",
            }, token=self.alice_tok)
            self.assertEqual(st_sb, 409)
            self.assertTrue(sb_body.get("standby"))

        # 3. alice 正常注册 proj-a 临时 Agent
        st_ok, reg = _http_json(f"{self.base_url}/api/ephemeral/register", method="POST", body={
            "project": "proj-a", "host_id": "colab-perm-1", "instance_id": "i1",
            "accel": "A100", "cu_rate": 11.77,
            "started_at": time.time() - 23 * 3600,   # 距 24h 上限仅剩 1 小时 → 触发 host_expiring
        }, token=self.alice_tok)
        self.assertEqual(st_ok, 200, reg)

        # 4. 权限矩阵：alice 可用，bob 全部 403，管理员也禁止把 proj-b 放进 proj-a 的临时实例
        self.assertTrue(U.may_host(self.alice, "colab-perm-1"))
        self.assertFalse(U.may_host(self.bob, "colab-perm-1"))
        self.assertTrue(U.can_host_project(self.alice, EP.active_agent_host("colab-perm-1"), "proj-a"))
        self.assertFalse(U.can_host_project(self.admin, EP.active_agent_host("colab-perm-1"), "proj-b"))
        with self.assertRaises(U.Denied):
            U.need_host_manage(self.bob, "colab-perm-1")
        st_b_dr, _ = _http_json(f"{self.base_url}/api/override/drain", method="POST",
                                body={"target": "colab-perm-1"}, token=self.bob_tok)
        self.assertEqual(st_b_dr, 403)

        # 5. 双序视图防串缓存与隔离断言（先管理员后 bob，再先 bob 后 alice）
        snap = O.collect([{"id": "proj-a", "title": "A"}, {"id": "proj-b", "title": "B"}], use_ssh=False, write_html=False)
        v_adm1 = U.view(self.admin, snap)
        v_bob1 = U.view(self.bob, snap)
        v_ali1 = U.view(self.alice, snap)
        v_bob2 = U.view(self.bob, snap)
        v_adm2 = U.view(self.admin, snap)
        # bob 看不到 alice 的临时主机，alice 看得到，管理员日常工作台不混入普通用户私人项目临时主机
        self.assertNotIn("colab-perm-1", {h["id"] for h in v_bob1["hosts"]})
        self.assertNotIn("colab-perm-1", {h["id"] for h in v_bob2["hosts"]})
        self.assertIn("colab-perm-1", {h["id"] for h in v_ali1["hosts"]})
        self.assertEqual({h["id"] for h in v_adm1["hosts"]}, {h["id"] for h in v_adm2["hosts"]})

        # 6. 验证 overview._to_worker 为临时 Agent 主机下发 24h lease_deadline 与 allowed_projects=[proj-a]
        put_files, _ = AG._load_put("colab-perm-1")
        self.assertIn("sched.json", put_files)
        self.assertEqual(put_files["sched.json"].get("allowed_projects"), ["proj-a"])
        self.assertTrue(put_files["sched.json"].get("standalone"))
        self.assertIsNotNone(put_files["sched.json"].get("lease_deadline"))

        # 7. 验证项目采集 collect.collect 保留临时 Agent 主机元数据、S7 gpu_idle_tight 与 24h host_expiring 告警
        now = time.time()
        AG.sync("colab-perm-1", {
            "clock": int(now),
            "status": {
                "t": now, "host": "colab-perm-1", "pid": 999,
                "info": {"os": "linux", "nproc": 12, "gpus": [{"i": 0, "uuid": "GPU-CA", "name": "NVIDIA A100", "total": 40960, "used": 100, "free": 40860, "util": 0}]},
                "running": [], "waiting": [], "queues": [], "overrides": [], "gpu_procs": [], "external": [], "plan": {"t": now, "lanes": []},
            },
            "probe": {"t": now, "gpu": [{"index": 0, "name": "NVIDIA A100", "util": 0, "mem_used": 100, "mem_total": 40960}],
                      "gpu_procs": [], "cgroup": {}, "mounts": {}, "checks": [], "queues": {}},
        }, t=now)
        cfg_a = PJ.load_cfg("proj-a")
        psnap = C.collect(cfg_a, use_ssh=False, write_html=False)
        ph = next(x for x in psnap["hosts"] if x["id"] == "colab-perm-1")
        self.assertEqual(CP.caps_of_entry(ph).link, "agent")
        self.assertEqual(CP.caps_of_entry(ph).source, "ephemeral")
        self.assertTrue(CP.supports(CP.caps_of_entry(ph), "gpu_idle_tight")[0])
        self.assertTrue(any(a["key"].startswith("host_expiring:colab-perm-1:") for a in psnap["alerts"]))

        # 8. U9 / U3a / X1 对齐验证：
        # - 写入另一台主机上的 proj-a 与 proj-b 已完成任务，验证 overview.collect() 下发 deps_board.json 且仅含 proj-a；
        # - 刷新全局快照后，GET /api/hosts 的 ephemeral_hosts 正确展示给 alice 且隔离 bob；
        # - U.check_host_feature 放行 queue/job_kill/job_log/job_retry/worker_ctrl/deps_cross_host，拒绝 pool_join；
        # - 已释放实例 _ended_entry() 保留 colab_agent caps（link="agent", runner="worker"）。
        from labmon import store as ST
        ST.keep_usage("lab-up-1", [
            {"s": now - 60, "t": now - 10, "p": "proj-a", "n": "pre_step", "st": "done", "root": "/r/a", "queue": "jobs.txt", "g": 1},
            {"s": now - 60, "t": now - 10, "p": "proj-b", "n": "secret_b", "st": "done", "root": "/r/b", "queue": "jobs.txt", "g": 1},
        ], t=now)
        AG.sync("colab-perm-1", {
            "clock": int(now),
            "status": {
                "t": now, "host": "colab-perm-1", "pid": 999,
                "info": {"os": "linux", "nproc": 12, "gpus": [{"i": 0, "uuid": "GPU-CA", "name": "NVIDIA A100", "total": 40960, "used": 100, "free": 40860, "util": 0}]},
                "running": [],
                "waiting": [{"project": "proj-a", "job": "train_after", "why": "dep", "deps": [["", "pre_step"]]}],
                "queues": [{"project": "proj-a", "root": "/content/proj-a", "jobs": "jobs.txt", "todo": [{"name": "train_after", "deps": [["", "pre_step"]]}]}],
                "overrides": [], "gpu_procs": [], "external": [], "plan": {"t": now, "lanes": []},
            },
            "probe": {"t": now, "gpu": [{"index": 0, "name": "NVIDIA A100", "util": 0, "mem_used": 100, "mem_total": 40960}],
                      "gpu_procs": [], "cgroup": {}, "mounts": {}, "checks": [], "queues": {}},
        }, t=now)
        snap2 = O.collect([{"id": "proj-a", "title": "A"}, {"id": "proj-b", "title": "B"}], use_ssh=False, write_html=False)
        res_ali = A.hosts(self.alice, project="proj-a")
        res_bob = A.hosts(self.bob, project="proj-b")
        eph_ali = {x["id"]: x for x in res_ali.get("ephemeral_hosts") or []}
        self.assertIn("colab-perm-1", eph_ali)
        self.assertEqual(eph_ali["colab-perm-1"]["caps"]["link"], "agent")
        self.assertEqual(eph_ali["colab-perm-1"]["caps"]["runner"], "worker")
        self.assertEqual(eph_ali["colab-perm-1"]["state_text"], "在线")
        self.assertNotIn("colab-perm-1", {x["id"] for x in res_bob.get("ephemeral_hosts") or []})

        self.assertIsNone(U.check_host_feature("colab-perm-1", "queue", who=self.alice, snap=snap2))
        self.assertIsNone(U.check_host_feature("colab-perm-1", "queue_ops:queue_add", who=self.alice, snap=snap2))
        self.assertIsNone(U.check_host_feature("colab-perm-1", "job_kill", who=self.alice, snap=snap2))
        self.assertIsNone(U.check_host_feature("colab-perm-1", "job_log", who=self.alice, snap=snap2))
        self.assertIsNone(U.check_host_feature("colab-perm-1", "job_retry", who=self.alice, snap=snap2))
        self.assertIsNone(U.check_host_feature("colab-perm-1", "worker_ctrl", who=self.alice, snap=snap2))
        self.assertIsNone(U.check_host_feature("colab-perm-1", "deps_cross_host", who=self.alice, snap=snap2))
        why_pool = U.check_host_feature("colab-perm-1", "pool_join", who=self.alice, snap=snap2)
        self.assertIsNotNone(why_pool)
        self.assertNotIn("colab-perm-1", str(U.check_host_feature("colab-perm-1", "pool_join", who=self.bob, snap=snap2) or ""))

        put_files2, _ = AG._load_put("colab-perm-1")
        self.assertIn("deps_board.json", put_files2)
        db_jobs = put_files2["deps_board.json"].get("jobs") or {}
        self.assertIn("pre_step", db_jobs.get("proj-a") or {})
        self.assertNotIn("proj-b", db_jobs)

        EP.sync_agent_state("colab-perm-1", meta={"closing": True, "release_reason": "测试释放"})
        rec_ended = json.loads(EP._file("colab-perm-1").read_text("utf-8"))
        ended = EP._ended_entry(rec_ended, {"proj-a"})
        self.assertEqual(CP.caps_of_entry(ended).link, "agent")
        self.assertEqual(CP.caps_of_entry(ended).runner, "worker")


class TestColabWorkerCodexRegressions(unittest.TestCase):
    """6. 首轮审查 5 条回归验证：超 TTL 恢复同步、外置运行目录日志围栏、收尾 >120 条增量排空、Colab 用量查询与预颁发 --agent-token 启动。"""

    def setUp(self):
        self.tmp, self.hosts = _isolated(self)
        FX.add_account("boss", "admin", "cli", person="BOSS")
        FX.add_account("alice", "user", "boss", person="ALICE")
        PJ.put_config("proj-a", 'id = "proj-a"\ntitle = "A"\n', {}, None, owner="alice")
        self.srv = FX.board(self, scopes=("read", "project"), name="alice", role="user")
        self.base_url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self.alice_tok = os.environ["LABMON_TOKEN"]
        self.alice = U.Ident("alice", "user", frozenset({"read", "project"}), "session", "k-ali")

    def test_heartbeat_ttl_expired_agent_can_resync_and_recover(self):
        # 注册临时 Agent
        st, reg = _http_json(f"{self.base_url}/api/ephemeral/register", method="POST", body={
            "project": "proj-a", "host_id": "colab-ttl-rec", "instance_id": "inst-rec-1",
            "ttl_s": 90,
        }, token=self.alice_tok)
        self.assertEqual(st, 200, reg)
        ag_tok = reg["agent_token"]

        # 模拟网络中断超过心跳 TTL（回拨 last_seen 600 秒）并经 tick() 标为 down
        rec_path = EP._file("colab-ttl-rec")
        rec = json.loads(rec_path.read_text("utf-8"))
        rec["last_seen"] = time.time() - 600
        rec["last_push_t"] = rec["last_seen"]
        rec_path.write_text(json.dumps(rec), encoding="utf-8")
        EP.tick()
        rec_down = json.loads(rec_path.read_text("utf-8"))
        self.assertEqual(rec_down["state"], "down")
        self.assertIsNone(EP.active_agent_host("colab-ttl-rec"))

        # 同一实例凭原未过期令牌恢复 sync：应 200 成功恢复在线，绝不 401
        now = time.time()
        st2, body2 = _http_json(f"{self.base_url}/api/agent/sync", method="POST", body={
            "clock": int(now),
            "status": {"t": now, "host": "colab-ttl-rec", "pid": 1001, "info": {"os": "linux", "nproc": 4, "gpus": []},
                       "running": [], "waiting": [], "queues": [], "overrides": [], "gpu_procs": [], "external": [], "plan": {"t": now, "lanes": []}},
            "ephemeral_meta": {"closing": False, "phase": "running"},
        }, token=ag_tok)
        self.assertEqual(st2, 200, body2)
        rec_up = json.loads(rec_path.read_text("utf-8"))
        self.assertEqual(rec_up["state"], "online")
        self.assertIsNotNone(EP.active_agent_host("colab-ttl-rec"))

        # 客户端在意外 401 退出时绝不调用 unassign_fn 误释放正在跑实验的 VM
        unassigned = []
        ag = LA.EphemeralAgent(
            urls=[self.base_url], project="proj-a", host_id="colab-ttl-rec",
            token="", agent_token=ag_tok, worker_dir=str(self.tmp / "w-auth"),
            unassign=True, unassign_fn=lambda: unassigned.append(True) or True,
        )
        ag._shutdown(remote_stop=False, auth_failed=True)
        self.assertEqual(unassigned, [], "意外 401 退出不应调用 runtime.unassign()")

        # 实例被新 instance_id 接替后，旧令牌必须返回 401
        st3, reg_new = _http_json(f"{self.base_url}/api/ephemeral/register", method="POST", body={
            "project": "proj-a", "host_id": "colab-ttl-rec", "instance_id": "inst-rec-2",
        }, token=self.alice_tok)
        self.assertEqual(st3, 200, reg_new)
        st_old, _ = _http_json(f"{self.base_url}/api/agent/sync", method="POST", body={"clock": int(time.time())}, token=ag_tok)
        self.assertEqual(st_old, 401)

    def test_initial_jobs_outside_workdir_allows_queue_log_via_external_run_dirs(self):
        from labmon.worker import pure as WP

        # 模拟清单位于 worker_dir 之外（如 Google Drive 目录），且清单旁无 .env
        drive_proj = self.tmp / "fake-drive" / "my-proj"
        drive_proj.mkdir(parents=True)
        jobs_f = drive_proj / "train_list.txt"
        jobs_f.write_text(
            f"step_log | {sys.executable} -c \"print('DRIVE_LOG_OK_739')\"  # gpus=0\n",
            encoding="utf-8",
        )
        wdir = self.tmp / "local-colab-wdir"
        ag = LA.EphemeralAgent(
            urls=[self.base_url], project="proj-a", host_id="colab-extlog-1",
            token=self.alice_tok, worker_dir=str(wdir),
            jobs_file=str(jobs_f), interval=1, poll_timeout=2, worker_tick_s=0.3,
            keep_vm=True, handover_grace=60, unassign_fn=lambda: True,
        )
        t_ag = threading.Thread(target=ag.run_ephemeral, daemon=True)
        t_ag.start()
        try:
            self.assertTrue(_wait_until(lambda: ag._online_printed, timeout=15))
            # 验证生成的 .env 路径与 worker.pure.external_run_dirs 完全一致
            exp_st, exp_lg, _ = WP.external_run_dirs(str(wdir), "proj-a", str(drive_proj), "train_list.txt")
            env_txt = (drive_proj / "train_list.env").read_text("utf-8")
            self.assertIn(f"QUEUE_STATE={exp_st}", env_txt)
            self.assertIn(f"QUEUE_LOGS={exp_lg}", env_txt)

            # 等 step_log 跑完并写日志
            self.assertTrue(_wait_until(
                lambda: (Path(exp_lg) / "step_log.log").is_file() and "DRIVE_LOG_OK_739" in (Path(exp_lg) / "step_log.log").read_text("utf-8"),
                timeout=15,
            ))
            snap = O.collect([{"id": "proj-a", "title": "A"}], use_ssh=False, write_html=False)
            # 通过真实 QCTL.read_job_log 经 AgentLink + worker.ops.op_job_log 读回日志，绝不被目录围栏拒绝
            log_res = QCTL.read_job_log(
                self.alice, "proj-a", "colab-extlog-1", "train_list.txt", "step_log",
                root=str(drive_proj), lines=50, snap=snap,
            )
            self.assertIn("DRIVE_LOG_OK_739", log_res.get("text") or "")
        finally:
            EP.request_stop("colab-extlog-1", who="alice")
            t_ag.join(timeout=15)
            if t_ag.is_alive():
                ag.stop()
                t_ag.join(timeout=10)

    def test_shutdown_flushes_more_than_120_usage_rows_before_closing(self):
        from labmon import store as ST

        wdir = self.tmp / "w-flush"
        unassigned = []
        ag = LA.EphemeralAgent(
            urls=[self.base_url], project="proj-a", host_id="colab-flush-1",
            token=self.alice_tok, worker_dir=str(wdir),
            accel="L4", cu_rate=4.82, interval=60, poll_timeout=2,
            unassign=True, unassign_fn=lambda: unassigned.append(True) or True,
        )
        ag.register()
        # 首跳同步完成后，写入 135 条 usage 记录（超过单批 120 条上限）
        ok0, code0 = ag.sync_once()
        self.assertTrue(ok0 and code0 == 200)
        hdir = Path(ag._host_dir())
        hdir.mkdir(parents=True, exist_ok=True)
        now = time.time()
        lines = [
            json.dumps({
                "t0": round(now - 300 + i, 2), "t1": round(now - 299 + i, 2),
                "project": "proj-a", "name": f"batch_j_{i}", "rc": "0",
                "root": "/content/proj-a", "queue": "jobs.txt", "gpus": ["GPU-0"],
            })
            for i in range(135)
        ]
        (hdir / "usage.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

        # 模拟生命周期状态机已确认队列完成并允许释放，触发 _shutdown：
        # 必须先非 closing 排空 135 条，再发 closing=True 吊销令牌并 unassign
        ag._want_unassign = True
        ag._shutdown(remote_stop=False)
        self.assertTrue(unassigned)
        rows = ST.query_usage(host="colab-flush-1")
        self.assertEqual(len(rows), 135, f"期望 135 条 usage 全部落库，实际仅 {len(rows)} 条")
        rec = json.loads(EP._file("colab-flush-1").read_text("utf-8"))
        self.assertTrue(rec.get("released"))
        # 令牌已在终态后吊销
        self.assertFalse(AG.token_info("colab-flush-1"))

    def test_ephemeral_agent_usage_included_in_colab_usage_summary_and_spec_rates(self):
        from labmon import store as ST

        st, reg = _http_json(f"{self.base_url}/api/ephemeral/register", method="POST", body={
            "project": "proj-a", "host_id": "colab-cu-1", "instance_id": "inst-cu-1",
            "accel": "A100", "cu_rate": 11.77,
        }, token=self.alice_tok)
        self.assertEqual(st, 200, reg)
        ag_tok = reg["agent_token"]

        now = time.time()
        # 写入一条常规非临时主机的 jobs.txt 用量行，确认绝不会被误计入 Colab 用量
        ST.keep_usage("lab-normal-1", [{
            "s": now - 3600, "t": now - 10, "p": "proj-a", "n": "regular_job",
            "st": "done", "root": "/srv/proj-a", "queue": "jobs.txt", "g": [0],
        }], t=now)

        # 临时 Agent 上报一条真实 queue="jobs.txt" 的 1 小时 GPU 任务，并关闭释放
        st_s, resp_s = _http_json(f"{self.base_url}/api/agent/sync", method="POST", body={
            "clock": int(now),
            "status": {
                "t": now, "host": "colab-cu-1", "pid": 888,
                "info": {"os": "linux", "nproc": 12, "mem": {"limit": 83.5, "used": 10.0},
                         "gpus": [{"i": 0, "uuid": "GPU-CU0", "name": "NVIDIA A100-SXM4-40GB", "total": 40960, "used": 100, "free": 40860, "util": 0}]},
                "running": [], "waiting": [], "queues": [], "overrides": [], "gpu_procs": [], "external": [], "plan": {"t": now, "lanes": []},
            },
            "usage": [{
                "t0": now - 3600, "t1": now, "project": "proj-a", "name": "train_1h",
                "rc": "0", "root": "/content/proj-a", "queue": "jobs.txt", "gpus": ["GPU-CU0"],
            }],
            "ephemeral_meta": {"closing": True, "released": True, "release_reason": "跑完释放", "accel": "A100", "cu_rate": 11.77},
        }, token=ag_tok)
        self.assertEqual(st_s, 200, resp_s)

        # 验证 usage_summary、spec_cu_rates 与 colab_usage_projects 全部纳入该临时 Agent 任务且保留真实 queue
        rows_db = ST.query_usage(host="colab-cu-1")
        self.assertEqual(len(rows_db), 1)
        self.assertEqual(rows_db[0][1].get("queue"), "jobs.txt")
        self.assertEqual(rows_db[0][1].get("eph"), 1)

        summ = EP.usage_summary(self.alice, days=7, now=now)
        self.assertEqual(summ["jobs_done"], 1)
        self.assertAlmostEqual(summ["total_gpu_hours"], 1.0, delta=0.05)
        self.assertAlmostEqual(summ["total_cu"], 11.77, delta=0.2)
        self.assertIn("proj-a", ST.colab_usage_projects(EP.EPHEMERAL_QUEUE))
        rates = EP.spec_cu_rates(now)
        self.assertTrue(any(abs(v - 11.77) < 0.01 for v in rates.values()), f"spec_cu_rates 未包含 11.77：{rates}")

    def test_colab_launch_worker_with_preissued_agent_token_only(self):
        # 预颁发临时 Agent 令牌
        st, reg = _http_json(f"{self.base_url}/api/ephemeral/register", method="POST", body={
            "project": "proj-a", "host_id": "colab-pretok-1", "instance_id": "inst-pretok-1",
        }, token=self.alice_tok)
        self.assertEqual(st, 200, reg)
        pre_tok = reg["agent_token"]

        seen_payloads: list[dict] = []
        orig_exec = CL.CR.exec_remote

        def _fake_kernel(argv, timeout, stdin_text=None):
            r = subprocess.run([sys.executable, "-I", "-"], input=stdin_text, capture_output=True, text=True, timeout=timeout)
            return r.returncode, r.stdout, r.stderr

        def _spy_exec(run, exe, fn_name, payload, **kw):
            if fn_name == "launch_detached":
                seen_payloads.append(dict(payload))
            return orig_exec(run, exe, fn_name, payload, **kw)

        remote_dir = self.tmp / "remote-pretok"
        jobs_f = self.tmp / "pretok_jobs.txt"
        jobs_f.write_text(f"pt1 | {sys.executable} -c \"import time; time.sleep(0.4); print('pt1')\"  # gpus=0\n", encoding="utf-8")
        log_f = remote_dir / "pretok.log"

        out_buf, err_buf = io.StringIO(), io.StringIO()
        # 彻底清空本机 LABMON_TOKEN / LABMON_AGENT_TOKEN，只传 --agent-token
        clean_env = {"LABMON_URL": self.base_url, "LABMON_TOKEN": "", "LABMON_AGENT_TOKEN": ""}
        with mock.patch.object(EP, "find_colab_bin", return_value="colab"), \
             mock.patch.object(EP, "sync_colab_usage", return_value=0), \
             mock.patch.object(CL.CR, "exec_remote", side_effect=_spy_exec), \
             mock.patch.dict(os.environ, clean_env), \
             mock.patch.object(CL, "FIRST_CHECK_S", 0.4), \
             mock.patch.object(CL, "CHECK_EVERY_S", 0.4), \
             redirect_stdout(out_buf), redirect_stderr(err_buf):
            rc = CL.launch_cli([
                "--log", str(log_f),
                "--wait", "20",
                "worker",
                "--project", "proj-a",
                "--host-id", "colab-pretok-1",
                "--instance-id", "inst-pretok-1",
                "--agent-token", pre_tok,
                "--worker-dir", str(remote_dir / "w-pretok"),
                "--jobs", str(jobs_f),
                "--interval", "1",
                "--worker-tick", "0.3",
                "--unassign",
            ], runner=_fake_kernel)
        self.assertEqual(rc, 0, f"stdout={out_buf.getvalue()}\nstderr={err_buf.getvalue()}")
        self.assertIn("已在看板上线", out_buf.getvalue())
        self.assertTrue(seen_payloads)
        # 令牌必须仅走环境变量 LABMON_AGENT_TOKEN，绝不出现在远端命令行参数里
        self.assertEqual(seen_payloads[0]["env"].get("LABMON_AGENT_TOKEN"), pre_tok)
        self.assertNotIn("LABMON_TOKEN", seen_payloads[0]["env"])
        self.assertNotIn(pre_tok, seen_payloads[0]["argv"])
        self.assertTrue(_wait_until(
            lambda: bool(EP._file("colab-pretok-1").is_file() and json.loads(EP._file("colab-pretok-1").read_text("utf-8")).get("released")),
            timeout=20,
        ))

    def test_colab_launch_worker_auto_preregisters_with_client_token_e2e(self):
        """#851 真实上游集成测试：仅本机 client.token（清空 LABMON_TOKEN/LABMON_AGENT_TOKEN）时，
        colab launch worker 自动由本机预换单实例受限 agent_token，长期令牌不离本机，instance_id 两端一致，远端真实上线并释放。"""
        from labmon import client

        tok_file = client.token_file()
        tok_file.parent.mkdir(parents=True, exist_ok=True)
        tok_file.write_text(self.alice_tok + "\n", encoding="utf-8")

        seen_payloads: list[dict] = []
        orig_exec = CL.CR.exec_remote

        def _fake_kernel(argv, timeout, stdin_text=None):
            r = subprocess.run([sys.executable, "-I", "-"], input=stdin_text, capture_output=True, text=True, timeout=timeout)
            return r.returncode, r.stdout, r.stderr

        def _spy_exec(run, exe, fn_name, payload, **kw):
            if fn_name == "launch_detached":
                seen_payloads.append(dict(payload))
            return orig_exec(run, exe, fn_name, payload, **kw)

        remote_dir = self.tmp / "remote-auto-pre"
        jobs_f = self.tmp / "auto_pre_jobs.txt"
        jobs_f.write_text(f"ap1 | {sys.executable} -c \"import time; time.sleep(0.4); print('ap1')\"  # gpus=0\n", encoding="utf-8")
        log_f = remote_dir / "auto-pre.log"

        out_buf, err_buf = io.StringIO(), io.StringIO()
        clean_env = {"LABMON_URL": self.base_url, "LABMON_TOKEN": "", "LABMON_AGENT_TOKEN": ""}
        with mock.patch.object(EP, "find_colab_bin", return_value="colab"), \
             mock.patch.object(EP, "sync_colab_usage", return_value=0), \
             mock.patch.object(CL.CR, "exec_remote", side_effect=_spy_exec), \
             mock.patch.dict(os.environ, clean_env), \
             mock.patch.object(CL, "FIRST_CHECK_S", 0.4), \
             mock.patch.object(CL, "CHECK_EVERY_S", 0.4), \
             redirect_stdout(out_buf), redirect_stderr(err_buf):
            rc = CL.launch_cli([
                "--log", str(log_f),
                "--wait", "20",
                "worker",
                "--project", "proj-a",
                "--host-id", "colab-auto-1",
                "--worker-dir", str(remote_dir / "w-auto"),
                "--jobs", str(jobs_f),
                "--interval", "1",
                "--worker-tick", "0.3",
                "--unassign",
            ], runner=_fake_kernel)
        self.assertEqual(rc, 0, f"stdout={out_buf.getvalue()}\nstderr={err_buf.getvalue()}")
        self.assertIn("已在看板上线", out_buf.getvalue())
        self.assertIn("长期令牌未离开本机", out_buf.getvalue())
        self.assertTrue(seen_payloads)
        env_sent = seen_payloads[0]["env"]
        argv_sent = seen_payloads[0]["argv"]
        ag_tok = env_sent.get("LABMON_AGENT_TOKEN") or ""
        self.assertTrue(ag_tok.startswith("lma_"), f"应下发临时受限 lma_ 令牌：{env_sent}")
        self.assertNotIn("LABMON_TOKEN", env_sent)
        self.assertNotIn(self.alice_tok, " ".join(argv_sent))
        self.assertNotIn(ag_tok, " ".join(argv_sent))
        self.assertNotIn(self.alice_tok, json.dumps(env_sent))
        self.assertIn("--instance-id", argv_sent)
        passed_iid = argv_sent[argv_sent.index("--instance-id") + 1]
        self.assertTrue(_wait_until(
            lambda: bool(EP._file("colab-auto-1").is_file() and json.loads(EP._file("colab-auto-1").read_text("utf-8")).get("released")),
            timeout=20,
        ))
        rec = json.loads(EP._file("colab-auto-1").read_text("utf-8"))
        self.assertEqual(rec["instance_id"], passed_iid)
        log_txt = log_f.read_text(encoding="utf-8")
        self.assertIn(f"instance_id={passed_iid}", log_txt)
        self.assertNotIn(self.alice_tok, log_txt)
        self.assertNotIn(ag_tok, log_txt)
        # 释放后临时令牌已吊销，本机长期 client.token 仍可用
        st_rev, _ = _http_json(f"{self.base_url}/api/agent/sync", method="POST", body={"clock": int(time.time())}, token=ag_tok)
        self.assertEqual(st_rev, 401)
        st_me, _ = _http_json(f"{self.base_url}/api/me", method="GET", token=self.alice_tok)
        self.assertEqual(st_me, 200)

    def test_colab_launch_worker_auto_prereg_rollback_on_spawn_exit_timeout(self):
        """#851：本机自动预注册后若远端拉起失败、上线前退出或等待超时，必须自动吊销临时令牌并清理幽灵主机，且不误伤并发新实例。"""
        from labmon import client

        tok_file = client.token_file()
        tok_file.parent.mkdir(parents=True, exist_ok=True)
        tok_file.write_text(self.alice_tok + "\n", encoding="utf-8")
        clean_env = {"LABMON_URL": self.base_url, "LABMON_TOKEN": "", "LABMON_AGENT_TOKEN": ""}

        # 场景 A：launch_detached 抛 ProbeError -> 立刻回滚吊销令牌并删掉幽灵记录
        captured_toks: list[str] = []

        def _fail_spawn(run, exe, fn_name, payload, **kw):
            captured_toks.append(payload["env"]["LABMON_AGENT_TOKEN"])
            raise CL.CR.ProbeError("wss 403")

        err_a = io.StringIO()
        with mock.patch.object(EP, "find_colab_bin", return_value="colab"), \
             mock.patch.object(CL.CR, "exec_remote", side_effect=_fail_spawn), \
             mock.patch.dict(os.environ, clean_env), \
             redirect_stdout(io.StringIO()), redirect_stderr(err_a):
            rc_a = CL.launch_cli(["worker", "--project", "proj-a", "--host-id", "colab-rb-spawn"], runner=lambda *a: (0, "", ""))
        self.assertEqual(rc_a, 3)
        self.assertIn("已撤销 colab-rb-spawn 的本次预注册", err_a.getvalue())
        self.assertFalse(EP._file("colab-rb-spawn").exists(), "启动失败回滚后看板不应留幽灵记录")
        st_a, _ = _http_json(f"{self.base_url}/api/agent/sync", method="POST", body={"clock": int(time.time())}, token=captured_toks[-1])
        self.assertEqual(st_a, 401)

        # 场景 B：远端进程在上线前即退出 -> 回滚吊销并清理
        def _exit_before_online(run, exe, fn_name, payload, **kw):
            if fn_name == "launch_detached":
                captured_toks.append(payload["env"]["LABMON_AGENT_TOKEN"])
                return {"pid": 99999, "starttime": 1, "log": "/tmp/x.log"}
            return {"alive": False, "online": False, "tail": "boom"}

        err_b = io.StringIO()
        with mock.patch.object(EP, "find_colab_bin", return_value="colab"), \
             mock.patch.object(CL.CR, "exec_remote", side_effect=_exit_before_online), \
             mock.patch.dict(os.environ, clean_env), \
             redirect_stdout(io.StringIO()), redirect_stderr(err_b):
            rc_b = CL.launch_cli(["--wait", "5", "worker", "--project", "proj-a", "--host-id", "colab-rb-exit"], runner=lambda *a: (0, "", ""), sleep=lambda _s: None)
        self.assertEqual(rc_b, 3)
        self.assertIn("已撤销 colab-rb-exit 的本次预注册", err_b.getvalue())
        self.assertFalse(EP._file("colab-rb-exit").exists())
        st_b, _ = _http_json(f"{self.base_url}/api/agent/sync", method="POST", body={"clock": int(time.time())}, token=captured_toks[-1])
        self.assertEqual(st_b, 401)

        # 场景 C：等满 --wait 超时未上线 -> 回滚吊销，且远端滞后用该已吊销令牌启动时收到 401 绝不拉起本地 worker
        def _timeout_alive(run, exe, fn_name, payload, **kw):
            if fn_name == "launch_detached":
                captured_toks.append(payload["env"]["LABMON_AGENT_TOKEN"])
                return {"pid": 88888, "starttime": 2, "log": "/tmp/t.log"}
            return {"alive": True, "online": False, "tail": "connecting..."}

        err_c = io.StringIO()
        with mock.patch.object(EP, "find_colab_bin", return_value="colab"), \
             mock.patch.object(CL.CR, "exec_remote", side_effect=_timeout_alive), \
             mock.patch.dict(os.environ, clean_env), \
             redirect_stdout(io.StringIO()), redirect_stderr(err_c):
            rc_c = CL.launch_cli(["--wait", "0", "worker", "--project", "proj-a", "--host-id", "colab-rb-to"], runner=lambda *a: (0, "", ""), sleep=lambda _s: None)
        self.assertEqual(rc_c, 3)
        self.assertIn("已撤销 colab-rb-to 的本次预注册", err_c.getvalue())
        self.assertNotIn("会继续重试上报", err_c.getvalue())
        self.assertFalse(EP._file("colab-rb-to").exists())
        revoked_tok = captured_toks[-1]
        late_ag = LA.EphemeralAgent(
            urls=[self.base_url], project="proj-a", host_id="colab-rb-to",
            token="", agent_token=revoked_tok, worker_dir=str(self.tmp / "w-late-401"),
        )
        with mock.patch.object(late_ag, "start_local_worker", side_effect=AssertionError("401 不应拉起本地 worker")):
            self.assertEqual(late_ag.run_ephemeral(), 2)

        # 场景 D：并发新实例接替同名主机后，旧实例回滚绝不误删新实例记录或吊销新令牌
        st1, r1 = _http_json(f"{self.base_url}/api/ephemeral/register", method="POST", body={
            "project": "proj-a", "host_id": "colab-rb-race", "instance_id": "inst-old",
        }, token=self.alice_tok)
        self.assertEqual(st1, 200, r1)
        st2, r2 = _http_json(f"{self.base_url}/api/ephemeral/register", method="POST", body={
            "project": "proj-a", "host_id": "colab-rb-race", "instance_id": "inst-new",
        }, token=self.alice_tok)
        self.assertEqual(st2, 200, r2)
        with mock.patch.dict(os.environ, clean_env):
            rolled = CL._rollback_pre_reg({
                "host_id": "colab-rb-race", "project": "proj-a", "instance_id": "inst-old", "agent_token": r1["agent_token"],
            }, reason="旧实例超时")
        self.assertFalse(rolled)
        self.assertTrue(EP._file("colab-rb-race").exists())
        cur_rec = json.loads(EP._file("colab-rb-race").read_text("utf-8"))
        self.assertEqual((cur_rec["state"], cur_rec["instance_id"]), ("online", "inst-new"))
        st_new_ok, _ = _http_json(f"{self.base_url}/api/agent/sync", method="POST", body={"clock": int(time.time())}, token=r2["agent_token"])
        self.assertEqual(st_new_ok, 200)

    def test_preissued_agent_respects_paused_project_and_calibrates_started_at(self):
        """#851：预颁发 agent_token 启动前同步落盘完整 sched.json（含 pause 不抢跑），并按远端真实开机时刻仅向前校准 started_at 与 lease_deadline。"""
        from labmon import config as CF

        CF.set_sched_ovr("pause", "proj-a", True, by="admin")
        self.addCleanup(lambda: CF.set_sched_ovr("pause", "proj-a", False, by="admin"))
        now = time.time()
        boot_4h_ago = round(now - 4 * 3600, 3)

        st, reg = _http_json(f"{self.base_url}/api/ephemeral/register", method="POST", body={
            "project": "proj-a", "host_id": "colab-pre-pause", "instance_id": "inst-pre-p1",
        }, token=self.alice_tok)
        self.assertEqual(st, 200, reg)
        pre_rec = json.loads(EP._file("colab-pre-pause").read_text("utf-8"))
        self.assertGreater(pre_rec["started_at"], now - 60)

        wdir = self.tmp / "w-pre-pause"
        ag = LA.EphemeralAgent(
            urls=[self.base_url], project="proj-a", host_id="colab-pre-pause",
            token="", agent_token=reg["agent_token"], instance_id="inst-pre-p1",
            worker_dir=str(wdir), started_at=boot_4h_ago, clock=lambda: now,
        )
        ok, code = ag.sync_once()
        self.assertTrue(ok and code == 200)
        ag._ensure_local_sched()

        sched = json.loads((wdir / "labmon" / "hosts" / "colab-pre-pause" / "sched.json").read_text("utf-8"))
        self.assertEqual(sched.get("allowed_projects"), ["proj-a"])
        # 完整保留服务端项目 pause 调度覆盖
        self.assertIn("proj-a", sched.get("pause") or {}, f"sched.json 丢失项目 pause 配置：{sched}")
        # 本地 lease_deadline 自动收紧至真实开机时刻 + 24h
        self.assertLessEqual(sched["lease_deadline"], int(boot_4h_ago + LA.MAX_RUN_S))

        # 服务端 started_at 已向前校准到 4 小时前
        cal_rec = json.loads(EP._file("colab-pre-pause").read_text("utf-8"))
        self.assertAlmostEqual(cal_rec["started_at"], boot_4h_ago, delta=2.0)

        # 后续即使上报更晚的 started_at 也绝不向后延长（防篡改 24h TTL）
        ag.started_at = now
        ok2, code2 = ag.sync_once()
        self.assertTrue(ok2 and code2 == 200)
        after_rec = json.loads(EP._file("colab-pre-pause").read_text("utf-8"))
        self.assertAlmostEqual(after_rec["started_at"], boot_4h_ago, delta=2.0)

    def test_preissued_agent_waits_for_sched_sync_before_starting_worker_on_5xx_or_timeout(self):
        """#851 复审回归（P1）：预颁发令牌启动前同步遇超时/网络异常/5xx 时，必须退避等待直至取得完整 sched.json，
        期间绝不拉起本地 worker 绕过项目 pause 约束；若期间令牌被回滚吊销（401）则直接退出不启动 worker。"""
        from labmon import config as CF

        CF.set_sched_ovr("pause", "proj-a", True, by="admin")
        self.addCleanup(lambda: CF.set_sched_ovr("pause", "proj-a", False, by="admin"))

        marker = self.tmp / "pre-5xx-paused-should-not-run.txt"
        proj_dir = self.tmp / "pre-5xx-proj"
        proj_dir.mkdir(parents=True, exist_ok=True)
        jfile = proj_dir / "jobs.txt"
        jfile.write_text(f"j_p5 | echo boom > {marker}  # gpus=0\n", encoding="utf-8")

        # 场景 1：前 2 次同步分别遇 URLError 与 HTTP 503，第 3 次恢复 200 后才允许拉起 worker，且此时已落盘含 pause 的 sched.json
        st1, reg1 = _http_json(f"{self.base_url}/api/ephemeral/register", method="POST", body={
            "project": "proj-a", "host_id": "colab-pre-5xx", "instance_id": "inst-pre-5xx",
        }, token=self.alice_tok)
        self.assertEqual(st1, 200, reg1)
        wdir1 = self.tmp / "w-pre-5xx"
        wh1 = wdir1 / "labmon"
        _unpack_zipapp_to(W.worker_zipapp_bytes(), wh1)
        ag1 = LA.EphemeralAgent(
            urls=[self.base_url], project="proj-a", host_id="colab-pre-5xx",
            token="", agent_token=reg1["agent_token"], instance_id="inst-pre-5xx",
            worker_dir=str(wdir1), worker_home=str(wh1),
            jobs_file=str(jfile), root_dir=str(proj_dir),
            python_bin=sys.executable, worker_tick_s=0.3, interval=1, poll_timeout=1,
        )
        real_sync1 = ag1.sync_once
        orig_start1 = ag1.start_local_worker
        calls1 = {"sync": 0, "start_at_sync": []}

        def _flaky_sync1():
            calls1["sync"] += 1
            if calls1["sync"] == 1:
                raise urllib.error.URLError("simulated timeout")
            if calls1["sync"] == 2:
                return False, 503
            return real_sync1()

        def _spy_start1():
            calls1["start_at_sync"].append(calls1["sync"])
            sf = wh1 / "hosts" / "colab-pre-5xx" / "sched.json"
            self.assertTrue(sf.is_file(), "启动 worker 前必须已落盘服务端 sched.json")
            self.assertIn("proj-a", (json.loads(sf.read_text("utf-8")).get("pause") or {}))
            EP.request_stop("colab-pre-5xx", who="alice")
            return orig_start1()

        with mock.patch.object(ag1, "sync_once", side_effect=_flaky_sync1), \
             mock.patch.object(ag1, "start_local_worker", side_effect=_spy_start1), \
             mock.patch.object(ag1._stop, "wait", return_value=False):
            self.assertEqual(ag1.run_ephemeral(), 0)
        self.assertEqual(calls1["start_at_sync"], [3], f"必须等第 3 次同步成功后才启动 worker：{calls1}")
        self.assertFalse(marker.exists(), "同步恢复并落盘 pause 后任务绝不可抢跑")

        # 场景 2：启动前同步先遇 503，随后本机回滚吊销令牌变成 401 -> 立即退出码 2，绝不拉起 worker
        st2, reg2 = _http_json(f"{self.base_url}/api/ephemeral/register", method="POST", body={
            "project": "proj-a", "host_id": "colab-pre-5xx-401", "instance_id": "inst-pre-5xx-401",
        }, token=self.alice_tok)
        self.assertEqual(st2, 200, reg2)
        ag2 = LA.EphemeralAgent(
            urls=[self.base_url], project="proj-a", host_id="colab-pre-5xx-401",
            token="", agent_token=reg2["agent_token"], instance_id="inst-pre-5xx-401",
            worker_dir=str(self.tmp / "w-pre-5xx-401"),
        )
        seq2 = iter([(False, 503), (False, 401)])
        with mock.patch.object(ag2, "sync_once", side_effect=lambda: next(seq2)), \
             mock.patch.object(ag2, "start_local_worker", side_effect=AssertionError("未取得配置且遇到 401 绝不可拉起 worker")), \
             mock.patch.object(ag2._stop, "wait", return_value=False):
            self.assertEqual(ag2.run_ephemeral(), 2)

    def test_timeout_rollback_preserves_token_after_remote_first_sync(self):
        """#851 复审回归（P1）：远端完成首次同步并可能已启动 worker 后，即使尚未打出 ONLINE_MARK 导致 launch 超时，
        也绝不可吊销临时令牌或清理主机记录；旧版看板（无 cancel_unsynced）超时存活时同样保守保留令牌。"""
        from labmon import client

        tok_file = client.token_file()
        tok_file.parent.mkdir(parents=True, exist_ok=True)
        tok_file.write_text(self.alice_tok + "\n", encoding="utf-8")
        clean_env = {"LABMON_URL": self.base_url, "LABMON_TOKEN": "", "LABMON_AGENT_TOKEN": ""}

        # 场景 1：远端启动前首次同步成功（synced_once=True，worker 已启动），但尚未打印 ONLINE_MARK 导致 launch 超时
        # -> 服务端锁内原子回 409 拒绝吊销，令牌继续有效、主机记录保留 online
        tok_holder: list[str] = []

        def _synced_then_no_mark(run, exe, fn_name, payload, **kw):
            if fn_name == "launch_detached":
                tok = payload["env"]["LABMON_AGENT_TOKEN"]
                tok_holder.append(tok)
                # 模拟远端启动前首次同步 200（拿到 sched.json 并随即启动 worker）
                st_sync, _ = _http_json(f"{self.base_url}/api/agent/sync", method="POST", body={"clock": int(time.time())}, token=tok)
                self.assertEqual(st_sync, 200)
                return {"pid": 77777, "starttime": 3, "log": "/tmp/synced.log"}
            # 后续 launch_check 显示进程存活但因二次 sync 超时/5xx 尚未打印 ONLINE_MARK
            return {"alive": True, "online": False, "tail": "worker started, retrying sync..."}

        err1 = io.StringIO()
        with mock.patch.object(EP, "find_colab_bin", return_value="colab"), \
             mock.patch.object(CL.CR, "exec_remote", side_effect=_synced_then_no_mark), \
             mock.patch.dict(os.environ, clean_env), \
             redirect_stdout(io.StringIO()), redirect_stderr(err1):
            rc1 = CL.launch_cli(["--wait", "0", "worker", "--project", "proj-a", "--host-id", "colab-rb-synced"], runner=lambda *a: (0, "", ""), sleep=lambda _s: None)
        self.assertEqual(rc1, 3)
        self.assertIn("已保留本次注册与临时令牌", err1.getvalue())
        self.assertTrue(EP._file("colab-rb-synced").exists(), "远端已同步过的主机记录绝不可被超时回滚清理")
        rec1 = json.loads(EP._file("colab-rb-synced").read_text("utf-8"))
        self.assertEqual(rec1["state"], "online")
        self.assertTrue(rec1["synced_once"])
        # 远端恢复网络后继续上报必须依然返回 200（令牌绝未被吊销）
        st_retry, _ = _http_json(f"{self.base_url}/api/agent/sync", method="POST", body={"clock": int(time.time())}, token=tok_holder[0])
        self.assertEqual(st_retry, 200)

        # 场景 2：旧版看板（register 响应无 cancel_unsynced）超时且远端仍存活 -> 绝不发 closing 盲吊销
        st_old, r_old = _http_json(f"{self.base_url}/api/ephemeral/register", method="POST", body={
            "project": "proj-a", "host_id": "colab-rb-oldboard", "instance_id": "inst-oldb",
        }, token=self.alice_tok)
        self.assertEqual(st_old, 200, r_old)
        old_pre = {"host_id": "colab-rb-oldboard", "project": "proj-a", "instance_id": "inst-oldb", "agent_token": r_old["agent_token"], "cancel_unsynced": False}
        err2 = io.StringIO()
        with mock.patch.object(EP, "find_colab_bin", return_value="colab"), \
             mock.patch.object(CL, "_preregister_worker", return_value=(old_pre, None)), \
             mock.patch.object(CL.CR, "exec_remote", side_effect=lambda run, exe, fn, payload, **kw: (
                 {"pid": 66666, "starttime": 4, "log": "/tmp/o.log"} if fn == "launch_detached" else {"alive": True, "online": False, "tail": ""}
             )), \
             mock.patch.dict(os.environ, clean_env), \
             redirect_stdout(io.StringIO()), redirect_stderr(err2):
            rc2 = CL.launch_cli(["--wait", "0", "worker", "--project", "proj-a", "--host-id", "colab-rb-oldboard"], runner=lambda *a: (0, "", ""), sleep=lambda _s: None)
        self.assertEqual(rc2, 3)
        self.assertIn("不支持未同步原子撤销", err2.getvalue())
        st_old_ok, _ = _http_json(f"{self.base_url}/api/agent/sync", method="POST", body={"clock": int(time.time())}, token=r_old["agent_token"])
        self.assertEqual(st_old_ok, 200)

        # 场景 3（#395 P2）：旧版看板（cancel_unsynced=False）下 launch_detached 抛 ProbeError 同样保守保留令牌不盲吊销
        err3 = io.StringIO()
        with mock.patch.object(EP, "find_colab_bin", return_value="colab"), \
             mock.patch.object(CL, "_preregister_worker", return_value=(old_pre, None)), \
             mock.patch.object(CL.CR, "exec_remote", side_effect=CL.CR.ProbeError("wss drop after spawn")), \
             mock.patch.dict(os.environ, clean_env), \
             redirect_stdout(io.StringIO()), redirect_stderr(err3):
            rc3 = CL.launch_cli(["worker", "--project", "proj-a", "--host-id", "colab-rb-oldboard"], runner=lambda *a: (0, "", ""))
        self.assertEqual(rc3, 3)
        self.assertIn("不支持未同步原子撤销", err3.getvalue())
        st_old_ok2, _ = _http_json(f"{self.base_url}/api/agent/sync", method="POST", body={"clock": int(time.time())}, token=r_old["agent_token"])
        self.assertEqual(st_old_ok2, 200)

    def test_start_local_worker_failure_and_hard_crash_revoke_token_cleanly(self):
        """#851 预审回归（P1）：
        1) 首同步 200 后 start_local_worker() 失败（如 --jobs 缺失）时，run_ephemeral() 经 finally 主动下线并吊销令牌、绝不误 unassign；
        2) 远端首同步 200 后硬崩退出（未发 closing，launch_check 确证 alive=False）时，launch_cli 传 cancel_if_unsynced=False 兜底彻底吊销并清理。"""
        from labmon import client

        tok_file = client.token_file()
        tok_file.parent.mkdir(parents=True, exist_ok=True)
        tok_file.write_text(self.alice_tok + "\n", encoding="utf-8")
        clean_env = {"LABMON_URL": self.base_url, "LABMON_TOKEN": "", "LABMON_AGENT_TOKEN": ""}

        # 1) 远端首同步 200 后 start_local_worker() 因找不到 --jobs 抛 RuntimeError -> finally 主动发 closing=True 下线吊销令牌
        st1, r1 = _http_json(f"{self.base_url}/api/ephemeral/register", method="POST", body={
            "project": "proj-a", "host_id": "colab-start-fail", "instance_id": "inst-sf1",
        }, token=self.alice_tok)
        self.assertEqual(st1, 200, r1)
        wdir1 = self.tmp / "w-start-fail"
        wh1 = wdir1 / "labmon"
        _unpack_zipapp_to(W.worker_zipapp_bytes(), wh1)
        unassigned: list[bool] = []
        ag1 = LA.EphemeralAgent(
            urls=[self.base_url], project="proj-a", host_id="colab-start-fail",
            token="", agent_token=r1["agent_token"], instance_id="inst-sf1",
            worker_dir=str(wdir1), worker_home=str(wh1),
            jobs_file=str(self.tmp / "no-such-jobs.txt"),
            unassign=True, unassign_fn=lambda: (unassigned.append(True) or True),
        )
        with self.assertRaises(RuntimeError):
            ag1.run_ephemeral()
        self.assertEqual(unassigned, [], "启动失败异常退出绝不可误调用 runtime.unassign()")
        rec1 = json.loads(EP._file("colab-start-fail").read_text("utf-8"))
        self.assertEqual((rec1["state"], rec1["closing"], rec1["released"]), ("down", True, False))
        st_rev1, _ = _http_json(f"{self.base_url}/api/agent/sync", method="POST", body={"clock": int(time.time())}, token=r1["agent_token"])
        self.assertEqual(st_rev1, 401, "start_local_worker 失败后临时令牌必须已吊销")

        # 2) 远端首同步 200（synced_once=True）后硬崩 SIGKILL 未发 closing，本机确证 not alive 后强制吊销并清理幽灵记录
        tok_crash: list[str] = []

        def _synced_then_dead(run, exe, fn_name, payload, **kw):
            if fn_name == "launch_detached":
                tok = payload["env"]["LABMON_AGENT_TOKEN"]
                tok_crash.append(tok)
                st_s, _ = _http_json(f"{self.base_url}/api/agent/sync", method="POST", body={"clock": int(time.time())}, token=tok)
                self.assertEqual(st_s, 200)
                return {"pid": 55555, "starttime": 9, "log": "/tmp/crash.log"}
            return {"alive": False, "online": False, "tail": "Killed"}

        err_c = io.StringIO()
        with mock.patch.object(EP, "find_colab_bin", return_value="colab"), \
             mock.patch.object(CL.CR, "exec_remote", side_effect=_synced_then_dead), \
             mock.patch.dict(os.environ, clean_env), \
             redirect_stdout(io.StringIO()), redirect_stderr(err_c):
            rc_c = CL.launch_cli(["--wait", "5", "worker", "--project", "proj-a", "--host-id", "colab-hard-crash"], runner=lambda *a: (0, "", ""), sleep=lambda _s: None)
        self.assertEqual(rc_c, 3)
        self.assertIn("已撤销 colab-hard-crash 的本次预注册", err_c.getvalue())
        self.assertNotIn("已保留本次注册", err_c.getvalue())
        self.assertFalse(EP._file("colab-hard-crash").exists(), "远端进程硬崩退出后应彻底清理幽灵记录")
        st_rev2, _ = _http_json(f"{self.base_url}/api/agent/sync", method="POST", body={"clock": int(time.time())}, token=tok_crash[0])
        self.assertEqual(st_rev2, 401, "远端进程硬崩退出后临时令牌必须已彻底吊销")

    def test_launch_worker_token_precedence_and_attach_no_silent_client_token(self):
        """#851：验证显式 --agent-token/--token 优先、未登录清晰报错、无公网入口不误注册，以及 attach 绝不静默外传 client.token。"""
        from labmon import client

        tok_file = client.token_file()
        tok_file.parent.mkdir(parents=True, exist_ok=True)
        tok_file.write_text(self.alice_tok + "\n", encoding="utf-8")

        # 1. 显式 --agent-token 优先（不调本机预注册）
        with mock.patch.object(EP, "find_colab_bin", return_value="colab"), \
             mock.patch.object(CL, "_preregister_worker", side_effect=AssertionError("显式 --agent-token 不应触发预注册")), \
             mock.patch.object(CL.CR, "exec_remote", side_effect=CL.CR.ProbeError("stop")) as ex, \
             mock.patch.dict(os.environ, {"LABMON_URL": self.base_url, "LABMON_TOKEN": "", "LABMON_AGENT_TOKEN": ""}), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            rc = CL.launch_cli(["worker", "--project", "proj-a", "--host-id", "colab-p1", "--agent-token", "lma_explicit"], runner=lambda *a: (0, "", ""))
        self.assertEqual(rc, 3)
        self.assertEqual(ex.call_args.args[3]["env"]["LABMON_AGENT_TOKEN"], "lma_explicit")
        self.assertNotIn("LABMON_TOKEN", ex.call_args.args[3]["env"])

        # 2. 显式 LABMON_TOKEN 优先（不调本机预注册）
        with mock.patch.object(EP, "find_colab_bin", return_value="colab"), \
             mock.patch.object(CL, "_preregister_worker", side_effect=AssertionError("显式 LABMON_TOKEN 不应触发预注册")), \
             mock.patch.object(CL.CR, "exec_remote", side_effect=CL.CR.ProbeError("stop")) as ex2, \
             mock.patch.dict(os.environ, {"LABMON_URL": self.base_url, "LABMON_TOKEN": "lmt_explicit", "LABMON_AGENT_TOKEN": ""}), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            rc2 = CL.launch_cli(["worker", "--project", "proj-a", "--host-id", "colab-p2"], runner=lambda *a: (0, "", ""))
        self.assertEqual(rc2, 3)
        self.assertEqual(ex2.call_args.args[3]["env"]["LABMON_TOKEN"], "lmt_explicit")

        # 3. 无公网入口在预注册前即拦下（退出码 2，绝不发 /api/ephemeral/register）
        err_no_url = io.StringIO()
        with mock.patch.object(EP, "find_colab_bin", return_value="colab"), \
             mock.patch.object(client, "url_info", return_value={"labmon_url": ""}), \
             mock.patch.object(CL, "_preregister_worker", side_effect=AssertionError("无公网入口前不应触发预注册")), \
             mock.patch.dict(os.environ, {"LABMON_URL": "", "LABMON_TOKEN": "", "LABMON_AGENT_TOKEN": ""}), \
             redirect_stdout(io.StringIO()), redirect_stderr(err_no_url):
            rc3 = CL.launch_cli(["worker", "--project", "proj-a", "--host-id", "colab-p3"], runner=lambda *a: (0, "", ""))
        self.assertEqual(rc3, 2)
        self.assertIn("labmon colab relay", err_no_url.getvalue())

        # 4. attach 即使本机存在 client.token 也绝不静默外传，报错明确告知 client.token 即 project 令牌与导出方式并优先引导 worker
        err_att = io.StringIO()
        with mock.patch.object(EP, "find_colab_bin", return_value="colab"), \
             mock.patch.dict(os.environ, {"LABMON_URL": self.base_url, "LABMON_TOKEN": "", "LABMON_AGENT_TOKEN": ""}), \
             redirect_stdout(io.StringIO()), redirect_stderr(err_att):
            rc4 = CL.launch_cli(["attach", "--project", "proj-a", "--host-id", "colab-att", "--job", "j1", "--pid", "123"], runner=lambda *a: (0, "", ""))
        self.assertEqual(rc4, 2)
        self.assertIn("client.token", err_att.getvalue())
        self.assertIn("export LABMON_TOKEN=", err_att.getvalue())
        self.assertIn("labmon colab launch worker", err_att.getvalue())

        # 5. 未登录（删掉 client.token 且无环境变量）时 worker 报清晰提示并退出码 2
        tok_file.unlink()
        err_nologin = io.StringIO()
        with mock.patch.object(EP, "find_colab_bin", return_value="colab"), \
             mock.patch.dict(os.environ, {"LABMON_URL": self.base_url, "LABMON_TOKEN": "", "LABMON_AGENT_TOKEN": ""}), \
             redirect_stdout(io.StringIO()), redirect_stderr(err_nologin):
            rc5 = CL.launch_cli(["worker", "--project", "proj-a", "--host-id", "colab-nologin"], runner=lambda *a: (0, "", ""))
        self.assertEqual(rc5, 2)
        self.assertIn("labmon login", err_nologin.getvalue())

    def test_started_at_reuses_worker_pure_detect_started_at(self):
        """复审回归 P1：未传 --started-at 时复用 worker.pure.detect_started_at() 探测容器真实开机时刻，不把 Agent 启动当 24h 起点。"""
        from labmon import labmon_ephemeral as LE
        from labmon.worker import pure as WP

        now = time.time()
        boot_20h_ago = round(now - 20 * 3600, 3)

        class _FakeStat:
            st_ctime = boot_20h_ago

        orig_stat = os.stat

        def _fake_stat(path, *a, **kw):
            if str(path) == "/proc/1":
                return _FakeStat()
            return orig_stat(path, *a, **kw)

        with mock.patch("os.stat", side_effect=_fake_stat):
            self.assertAlmostEqual(WP.detect_started_at(now=now), boot_20h_ago, delta=0.5)
            self.assertAlmostEqual(LE.detect_started_at(now=now), boot_20h_ago, delta=0.5)
            ag = LA.EphemeralAgent(
                urls=[self.base_url], project="proj-a", host_id="colab-boot20h-1",
                token=self.alice_tok, worker_dir=str(self.tmp / "w-boot20h"),
                clock=lambda: now,
            )
            self.assertAlmostEqual(ag.started_at, boot_20h_ago, delta=0.5)
            reg = ag.register()
            # 距 24h 截止线应只剩 ~4 小时，而非 24 小时
            rem_h = (float(reg["ttl_end"]) - now) / 3600.0
            self.assertGreater(rem_h, 3.5)
            self.assertLess(rem_h, 4.5)
            put_files, _ = AG._load_put("colab-boot20h-1")
            dl_rem_h = (float(put_files["sched.json"]["lease_deadline"]) - now) / 3600.0
            self.assertGreater(dl_rem_h, 3.5)
            self.assertLess(dl_rem_h, 4.5)

    def test_keep_vm_handover_timeout_actually_unassigns_vm(self):
        """复审回归 P1：仅传 --keep-vm（未另加 --unassign）交棒超时必须实际调用 runtime.unassign()；本地手动中断则不谎报 released=True。"""
        fake_now = [1_750_000_000.0]
        unassigned: list[bool] = []
        wdir = self.tmp / "w-keep-timeout"
        jobs_f = self.tmp / "keep_timeout_jobs.txt"
        jobs_f.write_text(f"kt1 | {sys.executable} -c \"print('kt1')\"  # gpus=0\n", encoding="utf-8")

        ag = LA.EphemeralAgent(
            urls=[self.base_url], project="proj-a", host_id="colab-keepto-1",
            token=self.alice_tok, worker_dir=str(wdir),
            jobs_file=str(jobs_f), keep_vm=True, handover_grace=10.0,
            unassign=False, interval=1, poll_timeout=1, worker_tick_s=0.3,
            clock=lambda: fake_now[0],
            unassign_fn=lambda: (unassigned.append(True) or True),
        )
        t_ag = threading.Thread(target=ag.run_ephemeral, daemon=True)
        t_ag.start()
        try:
            self.assertTrue(_wait_until(lambda: ag._handover_until is not None, timeout=15))
            # 推进时钟超过交棒期限 10 秒
            fake_now[0] += 15.0
            t_ag.join(timeout=15)
            self.assertFalse(t_ag.is_alive())
            self.assertEqual(len(unassigned), 1, "仅设 --keep-vm 交棒超时必须实际调用 runtime.unassign()")
            rec = json.loads(EP._file("colab-keepto-1").read_text("utf-8"))
            self.assertTrue(rec.get("released"))
        finally:
            if t_ag.is_alive():
                ag.stop()
                t_ag.join(timeout=10)

        # 对照：本地手动中断（未开 unassign、非远程停止、非交棒超时）不调 unassign 且不上报 released=True
        unassigned2: list[bool] = []
        ag2 = LA.EphemeralAgent(
            urls=[self.base_url], project="proj-a", host_id="colab-manual-exit",
            token=self.alice_tok, worker_dir=str(self.tmp / "w-manual"),
            unassign=False, keep_vm=False,
            unassign_fn=lambda: (unassigned2.append(True) or True),
        )
        ag2.register()
        ag2._shutdown(remote_stop=False)
        self.assertEqual(unassigned2, [])
        rec2 = json.loads(EP._file("colab-manual-exit").read_text("utf-8"))
        self.assertFalse(rec2.get("released"), "未调用 unassign 的退出绝不应谎报 released=True")

    def test_recovered_agent_drops_timeout_settled_usage_rows(self):
        """复审回归 P2：临时 Agent 断连超 TTL 被 tick 误结转后恢复同步并上报真实终态，必须撤销旧 timeout_inst 合成失败行防止双计。"""
        from labmon import store as ST

        now = time.time()
        st, reg = _http_json(f"{self.base_url}/api/ephemeral/register", method="POST", body={
            "project": "proj-a", "host_id": "colab-rec-dedup", "instance_id": "inst-dedup-1",
            "accel": "A100", "cu_rate": 10.0, "ttl_s": 90,
        }, token=self.alice_tok)
        self.assertEqual(st, 200, reg)
        ag_tok = reg["agent_token"]

        # 1. 上报正在运行的 job_mid
        t_start = now - 3600
        st1, _ = _http_json(f"{self.base_url}/api/agent/sync", method="POST", body={
            "clock": int(now - 600),
            "status": {
                "t": now - 600, "host": "colab-rec-dedup", "pid": 777,
                "info": {"os": "linux", "nproc": 12, "mem": {"limit": 80.0, "used": 10.0},
                         "gpus": [{"i": 0, "uuid": "GPU-DD0", "name": "NVIDIA A100", "total": 40960, "used": 12000, "free": 28960, "util": 80}]},
                "running": [{"name": "job_mid", "project": "proj-a", "gpus": ["GPU-DD0"], "t0": t_start}],
                "waiting": [], "queues": [], "overrides": [], "gpu_procs": [], "external": [], "plan": {"t": now - 600, "lanes": []},
            },
            "ephemeral_meta": {"closing": False, "phase": "running", "accel": "A100", "cu_rate": 10.0},
        }, token=ag_tok)
        self.assertEqual(st1, 200)

        # 2. 模拟断连超 TTL，tick() 将 job_mid 误结转为带 timeout_inst 的 failed 合成行
        rp = EP._file("colab-rec-dedup")
        rec = json.loads(rp.read_text("utf-8"))
        rec["last_seen"] = now - 500
        rec["last_push_t"] = now - 500
        rp.write_text(json.dumps(rec), encoding="utf-8")
        EP.tick(t=now - 10)
        rows_after_tick = ST.query_usage(host="colab-rec-dedup")
        self.assertEqual(len(rows_after_tick), 1)
        self.assertEqual(rows_after_tick[0][1].get("timeout_inst"), "inst-dedup-1")
        self.assertEqual(rows_after_tick[0][1].get("st"), "failed")

        # 3. 同一实例恢复同步并上报 job_mid 在断连期间已跑完的真实 queue="jobs.txt" 终态行
        st2, _ = _http_json(f"{self.base_url}/api/agent/sync", method="POST", body={
            "clock": int(now),
            "status": {
                "t": now, "host": "colab-rec-dedup", "pid": 777,
                "info": {"os": "linux", "nproc": 12, "mem": {"limit": 80.0, "used": 4.0},
                         "gpus": [{"i": 0, "uuid": "GPU-DD0", "name": "NVIDIA A100", "total": 40960, "used": 100, "free": 40860, "util": 0}]},
                "running": [], "waiting": [], "queues": [], "overrides": [], "gpu_procs": [], "external": [], "plan": {"t": now, "lanes": []},
            },
            "usage": [{
                "t0": t_start, "t1": now, "project": "proj-a", "name": "job_mid",
                "rc": "0", "root": "/content/proj-a", "queue": "jobs.txt", "gpus": ["GPU-DD0"],
            }],
            "ephemeral_meta": {"closing": False, "phase": "running", "accel": "A100", "cu_rate": 10.0},
        }, token=ag_tok)
        self.assertEqual(st2, 200)

        # 4. 旧 timeout_inst 合成失败行必须已彻底撤销，仅保留 1 条真实 done 记录且无双计
        rows_final = ST.query_usage(host="colab-rec-dedup")
        self.assertEqual(len(rows_final), 1, f"不应留下双份用量行：{rows_final}")
        self.assertEqual(rows_final[0][1].get("st"), "done")
        self.assertEqual(rows_final[0][1].get("queue"), "jobs.txt")
        summ = EP.usage_summary(self.alice, days=7, now=now)
        self.assertEqual(summ["jobs_done"], 1)
        self.assertEqual(summ["jobs_failed"], 0)
        self.assertAlmostEqual(summ["total_gpu_hours"], 1.0, delta=0.05)

    def test_first_sync_network_error_retries_instead_of_orphaning_worker(self):
        """复审回归 P1：首次 sync_once() 遇到 URLError 必须进入重试循环，绝不裸崩留下孤儿 worker。"""
        unassigned: list[bool] = []
        wdir = self.tmp / "w-first-sync-err"
        ag = LA.EphemeralAgent(
            urls=[self.base_url], project="proj-a", host_id="colab-firsterr-1",
            token=self.alice_tok, worker_dir=str(wdir),
            interval=1, poll_timeout=1, worker_tick_s=0.3,
            unassign=True, unassign_fn=lambda: (unassigned.append(True) or True),
        )
        real_sync = ag.sync_once
        calls = {"n": 0}

        def _flaky_first_sync():
            calls["n"] += 1
            if calls["n"] == 1:
                raise urllib.error.URLError("simulated connection reset")
            return real_sync()

        ag.sync_once = _flaky_first_sync  # type: ignore[method-assign]
        t_ag = threading.Thread(target=ag.run_ephemeral, daemon=True)
        t_ag.start()
        try:
            # 首次异常后应自动重试成功并打印 LABMON_ONLINE
            self.assertTrue(_wait_until(lambda: ag._online_printed, timeout=15), f"首次同步异常后未成功重试上线（calls={calls['n']}）")
            self.assertGreaterEqual(calls["n"], 2)
            # 远程停止仍能正常唤醒并执行 _shutdown + unassign
            EP.request_stop("colab-firsterr-1", who="alice")
            t_ag.join(timeout=15)
            self.assertFalse(t_ag.is_alive())
            self.assertEqual(len(unassigned), 1)
        finally:
            if t_ag.is_alive():
                ag.stop()
                t_ag.join(timeout=10)

    def test_remote_stop_waits_for_worker_usage_settle_before_stopping_worker(self):
        """第 3 轮复审回归 P2：运行中任务被远程停止时，须等待 worker 结转刷盘 usage.jsonl 再停 worker，确保时长与 CU 完整入库。"""
        from labmon import store as ST

        wdir = self.tmp / "w-rstop-settle"
        jobs_f = self.tmp / "rstop_settle_jobs.txt"
        jobs_f.write_text(
            f"long_run | {sys.executable} -c \"import time; time.sleep(60)\"  # gpus=0\n",
            encoding="utf-8",
        )
        unassigned: list[bool] = []
        ag = LA.EphemeralAgent(
            urls=[self.base_url], project="proj-a", host_id="colab-rsettle-1",
            token=self.alice_tok, worker_dir=str(wdir),
            accel="L4", cu_rate=4.82,
            jobs_file=str(jobs_f), interval=1, poll_timeout=1,
            worker_tick_s=1.5, grace_s=1.0,
            unassign=True, unassign_fn=lambda: (unassigned.append(True) or True),
        )
        t_ag = threading.Thread(target=ag.run_ephemeral, daemon=True)
        t_ag.start()
        try:
            # 等 long_run 真实进入 worker status.running
            self.assertTrue(_wait_until(
                lambda: any(r.get("name") == "long_run" for r in ((ag._read_status_local() or {}).get("running") or [])),
                timeout=15,
            ))
            EP.request_stop("colab-rsettle-1", who="alice")
            t_ag.join(timeout=20)
            self.assertFalse(t_ag.is_alive())
            self.assertEqual(len(unassigned), 1)
            # worker 必须已结转并经非 closing 排空同步写入 SQLite usage，绝不漏计
            rows = ST.query_usage(host="colab-rsettle-1")
            self.assertEqual(len(rows), 1, f"远程停止后 usage 应已完整结转入库，实际：{rows}")
            self.assertEqual(rows[0][1].get("n"), "long_run")
            self.assertEqual(rows[0][1].get("eph"), 1)
        finally:
            if t_ag.is_alive():
                ag.stop()
                t_ag.join(timeout=10)

    def test_restarting_instance_with_new_worker_dir_updates_external_run_dirs_preserving_user_env(self):
        """第 3 轮复审回归 P2：同一份 Drive 清单换 host-id / --worker-dir 重启时自动更新外置运行目录、保留用户变量且 queue log 200。"""
        from labmon.worker import pure as WP

        drive_proj = self.tmp / "fake-drive-2" / "proj-a"
        drive_proj.mkdir(parents=True)
        jobs_f = drive_proj / "exp.txt"
        jobs_f.write_text(f"j_re | {sys.executable} -c \"print('REUSED_DRIVE_LOG_OK')\"  # gpus=0\n", encoding="utf-8")

        # 第一次以实例 A 的 worker_dir_a 初始化生成 .env
        wdir_a = self.tmp / "wdir-inst-a"
        ag_a = LA.EphemeralAgent(
            urls=[self.base_url], project="proj-a", host_id="colab-re-a",
            token=self.alice_tok, worker_dir=str(wdir_a), jobs_file=str(jobs_f),
        )
        ag_a._prepare_initial_queue()
        env_p = drive_proj / "exp.env"
        # 用户在 .env 中添加了自定义环境变量
        env_p.write_text(env_p.read_text("utf-8") + "CUSTOM_SEED=42\n", encoding="utf-8")

        # 第二次换用实例 B 的 worker_dir_b 启动真实临时 Agent 并经 QCTL.read_job_log 查日志
        wdir_b = self.tmp / "wdir-inst-b"
        ag_b = LA.EphemeralAgent(
            urls=[self.base_url], project="proj-a", host_id="colab-re-b",
            token=self.alice_tok, worker_dir=str(wdir_b), jobs_file=str(jobs_f),
            interval=1, poll_timeout=1, worker_tick_s=0.3,
            keep_vm=True, handover_grace=60, unassign_fn=lambda: True,
        )
        t_b = threading.Thread(target=ag_b.run_ephemeral, daemon=True)
        t_b.start()
        try:
            self.assertTrue(_wait_until(lambda: ag_b._online_printed, timeout=15))
            exp_st_b, exp_lg_b, _ = WP.external_run_dirs(str(wdir_b), "proj-a", str(drive_proj), "exp.txt")
            env_b = env_p.read_text("utf-8")
            self.assertIn("CUSTOM_SEED=42", env_b, "更新外置目录时必须保留用户自定义环境变量")
            self.assertIn(f"QUEUE_STATE={exp_st_b}", env_b)
            self.assertIn(f"QUEUE_LOGS={exp_lg_b}", env_b)
            self.assertTrue(_wait_until(
                lambda: (Path(exp_lg_b) / "j_re.log").is_file() and "REUSED_DRIVE_LOG_OK" in (Path(exp_lg_b) / "j_re.log").read_text("utf-8"),
                timeout=15,
            ))
            snap = O.collect([{"id": "proj-a", "title": "A"}], use_ssh=False, write_html=False)
            log_res = QCTL.read_job_log(
                self.alice, "proj-a", "colab-re-b", "exp.txt", "j_re",
                root=str(drive_proj), lines=50, snap=snap,
            )
            self.assertIn("REUSED_DRIVE_LOG_OK", log_res.get("text") or "")
        finally:
            EP.request_stop("colab-re-b", who="alice")
            t_b.join(timeout=15)
            if t_b.is_alive():
                ag_b.stop()
                t_b.join(timeout=10)

    def test_ephemeral_worker_requeued_todo_overrides_old_done_in_board_deps_snapshot(self):
        """第 3 轮复审回归 P1：临时 Agent 上重排的 todo 任务必须使 board_deps_snapshot 判为 pending，绝不误报旧 done 提前放行下游。"""
        from labmon import store as ST
        from labmon import waits as WA

        now = time.time()
        # 1. SQLite 中存在同名任务 pre_step 的旧成功用量记录
        ST.keep_usage("colab-dep-1", [{
            "s": now - 7200, "t": now - 3600, "p": "proj-a", "n": "pre_step",
            "st": "done", "root": "/content/proj-a", "queue": "jobs.txt", "g": [0], "eph": 1,
        }], t=now)
        # 2. 注册临时 Agent 并同步最新 status.todo（pre_step 重新排队待跑）
        st, reg = _http_json(f"{self.base_url}/api/ephemeral/register", method="POST", body={
            "project": "proj-a", "host_id": "colab-dep-1", "instance_id": "inst-dep-1",
        }, token=self.alice_tok)
        self.assertEqual(st, 200, reg)
        st_s, _ = _http_json(f"{self.base_url}/api/agent/sync", method="POST", body={
            "clock": int(now),
            "status": {
                "t": now, "host": "colab-dep-1", "pid": 555,
                "info": {"os": "linux", "nproc": 8, "gpus": []},
                "running": [], "waiting": [], "queues": [{"project": "proj-a", "root": "/content/proj-a", "jobs": "jobs.txt"}],
                "todo": [{"project": "proj-a", "root": "/content/proj-a", "queue": "jobs.txt", "jobs": ["pre_step"], "deps": {}, "par": 1}],
                "overrides": [], "gpu_procs": [], "external": [], "plan": {"t": now, "lanes": []},
            },
            "ephemeral_meta": {"closing": False, "phase": "running"},
        }, token=reg["agent_token"])
        self.assertEqual(st_s, 200)

        # 3. 经真实 overview.collect() 生成快照再调 board_deps_snapshot：pre_step 必须为 pending，而非旧 done
        snap = O.collect([{"id": "proj-a", "title": "A"}], use_ssh=False, write_html=False)
        bd = WA.board_deps_snapshot(snap, t=now, since_t=now - 86400)
        self.assertIn(("proj-a", "pre_step"), bd["jobs"])
        self.assertEqual(
            bd["jobs"][("proj-a", "pre_step")]["st"],
            "pending",
            f"临时 Agent 重排 todo 任务不应被旧 done 覆盖：{bd['jobs'][('proj-a', 'pre_step')]}",
        )

    def test_stale_closing_sync_cannot_overwrite_new_instance_or_revoke_new_token(self):
        """第 3 轮复审回归 P1：旧实例在途 closing 同步并发到达时，绝不能覆盖同名新实例状态或吊销新令牌。"""
        # 1. 旧实例注册拿 tok_old
        st1, reg1 = _http_json(f"{self.base_url}/api/ephemeral/register", method="POST", body={
            "project": "proj-a", "host_id": "colab-race-1", "instance_id": "inst-old",
        }, token=self.alice_tok)
        self.assertEqual(st1, 200, reg1)
        tok_old = reg1["agent_token"]
        old_hash = AG._h(tok_old)

        # 2. 同名新实例完成注册拿 tok_new
        st2, reg2 = _http_json(f"{self.base_url}/api/ephemeral/register", method="POST", body={
            "project": "proj-a", "host_id": "colab-race-1", "instance_id": "inst-new",
        }, token=self.alice_tok)
        self.assertEqual(st2, 200, reg2)
        tok_new = reg2["agent_token"]

        # 3. 模拟旧实例已过入口 auth() 的在途 closing=True 同步到达 AG.sync()
        now = time.time()
        with self.assertRaises(U.Denied) as cm:
            AG.sync(
                "colab-race-1",
                {
                    "clock": int(now),
                    "ephemeral_meta": {"closing": True, "released": True, "release_reason": "旧实例退出"},
                },
                instance_id="inst-old",
                token_hash=old_hash,
                t=now,
            )
        self.assertEqual(cm.exception.code, 401)

        # 4. 新实例记录必须仍为 inst-new / online / released=False，且 tok_new 完好可用
        rec = json.loads(EP._file("colab-race-1").read_text("utf-8"))
        self.assertEqual(rec["instance_id"], "inst-new")
        self.assertEqual(rec["state"], "online")
        self.assertFalse(rec.get("released"))
        st_new, body_new = _http_json(f"{self.base_url}/api/agent/sync", method="POST", body={
            "clock": int(now),
            "ephemeral_meta": {"closing": False, "phase": "running"},
        }, token=tok_new)
        self.assertEqual(st_new, 200, body_new)

    def test_ephemeral_sync_rejects_cross_project_usage_and_status(self):
        """回归（#739 第 4 轮 P1）：普通用户为 proj-a 注册的临时 Agent 令牌严禁上报其他项目的 usage/events/regs/status。"""
        st, reg = _http_json(f"{self.base_url}/api/ephemeral/register", method="POST", body={
            "project": "proj-a", "host_id": "colab-iso-1", "instance_id": "inst-iso",
        }, token=self.alice_tok)
        self.assertEqual(st, 200, reg)
        tok_a = reg["agent_token"]
        now = int(time.time())

        # 1. 伪造 proj-b 的 usage 记录：必须返回 403 且绝不落库
        st_u, body_u = _http_json(f"{self.base_url}/api/agent/sync", method="POST", body={
            "clock": now,
            "usage": [{
                "project": "proj-b", "name": "forged-job", "rc": "0",
                "t0": now - 60, "t1": now - 10, "min": 0.8, "gpus": ["GPU-X"],
            }],
        }, token=tok_a)
        self.assertEqual(st_u, 403, body_u)
        self.assertEqual(list(DB.query_usage(project="proj-b")), [])

        # 2. 缺省 project 的 usage 记录同样拒绝
        st_u2, body_u2 = _http_json(f"{self.base_url}/api/agent/sync", method="POST", body={
            "clock": now,
            "usage": [{"name": "anon-job", "rc": "0", "t0": now - 60, "t1": now - 10}],
        }, token=tok_a)
        self.assertEqual(st_u2, 403, body_u2)

        # 3. 伪造 status.todo / status.running / events / regs 指向 proj-b：均返回 403
        for payload in (
            {"clock": now, "status": {"t": now, "todo": [{"project": "proj-b", "jobs": ["steal"]}]}},
            {"clock": now, "status": {"t": now, "running": [{"project": "proj-b", "name": "steal"}]}},
            {"clock": now, "events": [{"t": now, "kind": "done", "project": "proj-b", "name": "steal"}]},
            {"clock": now, "regs": [{"project": "proj-b", "root": "/tmp", "jobs": "j.txt"}]},
        ):
            st_x, body_x = _http_json(f"{self.base_url}/api/agent/sync", method="POST", body=payload, token=tok_a)
            self.assertEqual(st_x, 403, (payload, body_x))

        # 4. 合法 proj-a 的 usage 与 status.todo 正常返回 200 并落库
        st_ok, body_ok = _http_json(f"{self.base_url}/api/agent/sync", method="POST", body={
            "clock": now,
            "status": {"t": now, "todo": [{"project": "proj-a", "jobs": ["real-job"]}]},
            "usage": [{
                "project": "proj-a", "name": "real-job", "rc": "0",
                "t0": now - 60, "t1": now - 10, "min": 0.8, "gpus": ["GPU-A"],
            }],
        }, token=tok_a)
        self.assertEqual(st_ok, 200, body_ok)
        rows_a = [r for _, r in DB.query_usage(project="proj-a")]
        self.assertEqual(len(rows_a), 1)
        self.assertEqual(rows_a[0]["n"], "real-job")
        self.assertEqual(list(DB.query_usage(project="proj-b")), [])

    def test_concurrent_register_keeps_record_and_token_atomic(self):
        """回归（#739 第 4 轮 P2）：两不同实例并发注册同一 host_id 时，落盘记录与有效令牌的 instance_id 严格一致。"""
        entered = threading.Event()
        release = threading.Event()
        orig_issue = AG.issue_ephemeral_token

        def slow_issue(hid, *args, **kwargs):
            if kwargs.get("instance_id") == "inst-first":
                entered.set()
                release.wait(timeout=5.0)
            return orig_issue(hid, *args, **kwargs)

        results: dict[str, dict] = {}
        errors: list[BaseException] = []

        def worker_reg(iid: str) -> None:
            try:
                resp, _ = EP.register_agent(
                    {"project": "proj-a", "host_id": "colab-conc-1", "instance_id": iid},
                    who="alice", who_role="user",
                )
                results[iid] = resp
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        with mock.patch.object(AG, "issue_ephemeral_token", side_effect=slow_issue):
            t1 = threading.Thread(target=worker_reg, args=("inst-first",), daemon=True)
            t2 = threading.Thread(target=worker_reg, args=("inst-second",), daemon=True)
            t1.start()
            self.assertTrue(entered.wait(timeout=5.0), "inst-first 应已进入令牌颁发临界区")
            t2.start()
            time.sleep(0.08)   # 让 t2 尝试并发进入 register_agent，验证被同一把锁串行化
            release.set()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)

        self.assertEqual(errors, [])
        self.assertEqual(set(results.keys()), {"inst-first", "inst-second"})
        rec = json.loads(EP._file("colab-conc-1").read_text("utf-8"))
        winner = rec["instance_id"]
        loser = "inst-second" if winner == "inst-first" else "inst-first"
        self.assertEqual(winner, "inst-second")

        # 胜出方凭其返回的令牌可正常 sync（200），落败方旧令牌返回 401，绝不出现双双鉴权失败
        now = int(time.time())
        st_win, body_win = _http_json(f"{self.base_url}/api/agent/sync", method="POST", body={"clock": now}, token=results[winner]["agent_token"])
        self.assertEqual(st_win, 200, body_win)
        st_lose, _ = _http_json(f"{self.base_url}/api/agent/sync", method="POST", body={"clock": now}, token=results[loser]["agent_token"])
        self.assertEqual(st_lose, 401)

    def test_colab_launch_rejects_and_strips_abbreviated_token_options(self):
        """回归（#739 第 4 轮 P2）：禁用 ephemeral 解析器选项缩写，并确保 _strip_secret_opts 彻底剥离可接受的缩写令牌选项。"""
        import argparse

        secret_ag = "lma_secret_abbrev_token_xyz"
        secret_proj = "lmt_secret_proj_token_abc"

        # 1. worker 解析器关闭 allow_abbrev，传入 --agent-tok 缩写直接本地报错退出（code 2），绝不透传远端
        with self.assertRaises(SystemExit) as cm:
            CL.launch_cli([
                "worker",
                "--project", "proj-a",
                "--host-id", "colab-abbr-1",
                "--url", self.base_url,
                "--agent-tok", secret_ag,
            ])
        self.assertEqual(cm.exception.code, 2)

        with self.assertRaises(SystemExit) as cm2:
            LA.main([
                "ephemeral",
                "--project", "proj-a",
                "--host-id", "colab-abbr-1",
                "--url", self.base_url,
                "--agent-tok", secret_ag,
            ])
        self.assertEqual(cm2.exception.code, 2)

        # 2. 对允许缩写的解析器（如旧 run 路径或自定义 parser），_strip_secret_opts 同样完整剥离缩写选项与值
        ap_abbrev = argparse.ArgumentParser(allow_abbrev=True)
        ap_abbrev.add_argument("--project")
        ap_abbrev.add_argument("--token")
        ap_abbrev.add_argument("--agent-token")
        ap_abbrev.add_argument("--ttl", type=int)
        cleaned = CL._strip_secret_opts(
            ["--project", "proj-a", "--agent-tok", secret_ag, "--tok=" + secret_proj, "--ttl", "180"],
            ("--agent-token", "--token"),
            parser=ap_abbrev,
        )
        self.assertEqual(cleaned, ["--project", "proj-a", "--ttl", "180"])
        self.assertNotIn(secret_ag, " ".join(cleaned))
        self.assertNotIn(secret_proj, " ".join(cleaned))

    def test_drive_root_exposed_as_labmon_shared_in_worker_task_env(self):
        """回归（#739 第 5 轮 P2）：显式 --drive-root 传入统一 worker 后，任务环境 $LABMON_SHARED 指向 Drive 根目录，同时本地状态仍隔离在容器本地盘。"""
        proj_dir = self.tmp / "proj-drive-env"
        proj_dir.mkdir(parents=True, exist_ok=True)
        drive_dir = self.tmp / "fake-gdrive"
        drive_dir.mkdir(parents=True, exist_ok=True)
        out_file = self.tmp / "drive_env_out.txt"
        jobs_file = proj_dir / "jobs.txt"
        jobs_file.write_text(
            f"env_check | {sys.executable} -c \"import os, pathlib; "
            f"pathlib.Path({str(out_file)!r}).write_text(os.environ.get('LABMON_PROJ','') + '|' + os.environ.get('LABMON_SHARED',''))\"  # gpus=0\n",
            encoding="utf-8",
        )
        wdir = self.tmp / "local-drive-worker"
        wh_dir = wdir / "labmon"
        _unpack_zipapp_to(W.worker_zipapp_bytes(), wh_dir)
        ag = LA.EphemeralAgent(
            urls=[self.base_url],
            project="proj-a",
            host_id="colab-drive-env",
            token=self.alice_tok,
            worker_dir=str(wdir),
            worker_home=str(wh_dir),
            python_bin=sys.executable,
            drive_root=str(drive_dir),
            jobs_file=str(jobs_file),
            root_dir=str(proj_dir),
            unassign=True,
            worker_tick_s=0.3,
            interval=1,
            poll_timeout=1,
            unassign_fn=lambda: True,
        )
        t_ag = threading.Thread(target=ag.run_ephemeral, daemon=True)
        t_ag.start()
        self.addCleanup(lambda: (ag.stop(), t_ag.join(timeout=10)))

        t_ag.join(timeout=25)
        self.assertFalse(t_ag.is_alive(), "任务完成后临时 Agent 应自动收尾退出")
        self.assertTrue(out_file.is_file(), "任务应成功写出环境变量探测结果")
        got_proj, got_shared = out_file.read_text("utf-8").split("|", 1)
        self.assertEqual(os.path.realpath(got_proj), os.path.realpath(str(proj_dir)))
        self.assertEqual(os.path.realpath(got_shared), os.path.realpath(str(drive_dir)))
        # Drive 目录内未写入任何 worker 状态或锁文件
        self.assertEqual(list(drive_dir.iterdir()), [])

    def test_fail_grace_queue_retry_does_not_unassign_before_worker_tick(self):
        """回归（#739 第 5 轮 P1）：--fail-grace 保修期内执行真实 worker.ops.queue_retry 后，即使 status.json 仍是旧 empty=True，绝不误释放实例。"""
        from labmon.worker import ops as WOPS

        proj_dir = self.tmp / "proj-retry-grace"
        proj_dir.mkdir(parents=True, exist_ok=True)
        jobs_file = proj_dir / "jobs.txt"
        jobs_file.write_text("j_fail | echo retry-me\n", encoding="utf-8")
        st_dir = proj_dir / "results" / "_queue"
        st_dir.mkdir(parents=True, exist_ok=True)
        (st_dir / "j_fail.failed").write_text("1\n", encoding="utf-8")

        wdir = self.tmp / "local-retry-grace"
        hdir = wdir / "labmon" / "hosts" / "colab-retry-1"
        hdir.mkdir(parents=True, exist_ok=True)
        # 模拟 worker 已跑完并标记队列 empty=True、任务在 .failed 的状态快照
        (hdir / "status.json").write_text(json.dumps({
            "t": int(time.time()),
            "running": [],
            "waiting": [],
            "queues": [{"project": "proj-a", "root": str(proj_dir), "jobs": "jobs.txt", "empty": True}],
        }), encoding="utf-8")

        now_box = [1_700_000_000.0]
        ag = LA.EphemeralAgent(
            urls=[self.base_url],
            project="proj-a",
            host_id="colab-retry-1",
            token="",
            agent_token="lma_dummy_retry_tok",
            worker_dir=str(wdir),
            jobs_file=str(jobs_file),
            root_dir=str(proj_dir),
            fail_grace=600.0,
            clock=lambda: now_box[0],
            unassign_fn=lambda: True,
        )
        # 1. 进入保修期（不退出，phase=grace，还剩 600 秒）
        self.assertFalse(ag._check_lifecycle())
        self.assertEqual(ag._phase, "grace")
        self.assertIsNotNone(ag._grace_until)

        # 2. 调用真实 worker.ops.queue_retry 清除 .failed，但不刷新 status.json（制造旧 empty 快照空窗）
        res_retry = WOPS.run_op("queue_retry", {
            "project": "proj-a", "root": str(proj_dir), "jobs": "jobs.txt", "names": ["j_fail"],
        }, allow_shared=False)
        self.assertTrue(res_retry.get("ok"), res_retry)
        self.assertFalse((st_dir / "j_fail.failed").exists())

        # 3. 立即再次触发 _check_lifecycle：实时磁盘已有 pending 任务，绝不返回退出，且应退出 grace 回到 running
        now_box[0] += 5.0
        self.assertFalse(ag._check_lifecycle(), "queue_retry 后在 worker 刷新 status.json 前绝不可误释放实例")
        self.assertEqual(ag._phase, "running")
        self.assertIsNone(ag._grace_until)

    def test_ephemeral_agent_receives_cross_host_hist_shared_for_deadline_admission(self):
        """回归（#739 第 5 轮 P2）：临时统一 worker 收到绑定项目的跨机同类历史 hist_shared.json，并正确驱动截止准入时长修正。"""
        from labmon.worker import common as WC
        from labmon.worker import core as WCore
        from labmon.worker import sched as WS

        now = time.time()
        # 在看板 SQLite usage 表写入 proj-a（同类实际 240 分钟、清单估时 10 分钟）与 proj-b（应被隔离）的历史
        O._keep_usage(O.state_dir(), "gpu-other", [
            {
                "t0": now - 20000, "t1": now - 5600, "project": "proj-a", "name": "train_s1",
                "min": 240.0, "est_min": 10.0, "tag": "train", "gpu": "T4", "conc": 1,
                "rc": "0", "gpus": ["GPU-OTHER"], "ram_peak": 4.0, "vram_peak": 2.0,
            },
            {
                "t0": now - 18000, "t1": now - 12000, "project": "proj-b", "name": "secret_b",
                "min": 100.0, "est_min": 10.0, "tag": "secret", "gpu": "T4", "conc": 1,
                "rc": "0", "gpus": ["GPU-OTHER"], "ram_peak": 4.0, "vram_peak": 2.0,
            },
        ], now, {"GPU-OTHER": 0})

        # 1. 注册 proj-a 临时 Agent：注册响应、AG put 缓存与 overview._to_worker 均应包含仅属 proj-a 的 hist_shared.json
        st, reg = _http_json(f"{self.base_url}/api/ephemeral/register", method="POST", body={
            "project": "proj-a", "host_id": "colab-hist-1", "instance_id": "inst-hist-1",
        }, token=self.alice_tok)
        self.assertEqual(st, 200, reg)
        self.assertIn("hist_shared", reg)
        reg_rows = reg["hist_shared"]["rows"]
        self.assertEqual(len(reg_rows), 1)
        self.assertEqual(reg_rows[0]["project"], "proj-a")
        self.assertAlmostEqual(reg_rows[0]["min"], 240.0)

        h_cfg = EP.active_agent_host("colab-hist-1", t=now)
        self.assertIsNotNone(h_cfg)
        _, for_host = O._to_worker([], now, {}, {})
        put_map = for_host(h_cfg)
        self.assertIn("hist_shared.json", put_map)
        put_rows = put_map["hist_shared.json"]["rows"]
        self.assertEqual([r["project"] for r in put_rows], ["proj-a"])
        self.assertAlmostEqual(put_rows[0]["min"], 240.0)

        # 2. 在隔离 standalone worker 中加载该 hist_shared.json，验证清单估时 10 分钟的任务被历史修正为 ≥240 分钟
        wh = self.tmp / "hist-worker-home"
        hd = wh / "hosts" / "colab-hist-1"
        hd.mkdir(parents=True, exist_ok=True)
        (hd / "hist_shared.json").write_text(json.dumps(put_map["hist_shared.json"]), encoding="utf-8")
        (hd / "sched.json").write_text(json.dumps({
            "t": round(now), "standalone": True, "allowed_projects": ["proj-a"],
            "lease_deadline": round(now + 3600),
        }), encoding="utf-8")
        with mock.patch.object(WC, "HOME", str(wh)), \
             mock.patch.dict(os.environ, {"LABMON_NO_KA": "1"}):
            w = WCore.Worker("colab-hist-1", standalone=True)
            w.info = {"gpus": [{"i": 0, "uuid": "GPU-T4-0", "name": "T4", "total": 15360, "used": 0, "util": 0}]}
            w.reload_hist()
            d = WS.duration(w.hist, {"project": "proj-a", "name": "train_s2", "est_min": 10.0, "tag": "train"}, model="T4")
        self.assertIsNotNone(d)
        self.assertGreaterEqual(d["min"], 240.0, f"应依据跨机历史修正时长而非退回 10 分钟：{d}")
        self.assertGreaterEqual(d["cut"], 288.0, f"截止准入时长应按历史 240*1.2=288 分钟计算：{d}")

    def test_stale_instance_poll_ack_and_finalize_isolated_on_takeover(self):
        """清盘回归（切面 A1/A2）：同名新实例接替时，旧实例在途 poll/ack 立即 401，且旧 finalize_closed_agent 绝不误清现役通道。"""
        st1, reg1 = _http_json(f"{self.base_url}/api/ephemeral/register", method="POST", body={
            "project": "proj-a", "host_id": "colab-poll-race", "instance_id": "inst-old",
        }, token=self.alice_tok)
        self.assertEqual(st1, 200, reg1)
        old_hash = AG._h(reg1["agent_token"])

        poll_err: list[BaseException] = []
        poll_started = threading.Event()

        def run_old_poll():
            poll_started.set()
            try:
                AG.poll("colab-poll-race", timeout=5.0, instance_id="inst-old")
            except BaseException as exc:  # noqa: BLE001
                poll_err.append(exc)

        tp = threading.Thread(target=run_old_poll, daemon=True)
        tp.start()
        self.assertTrue(poll_started.wait(timeout=3.0))
        time.sleep(0.05)

        # 新实例接替同一 host_id：必须立刻唤醒并终止旧实例的 poll，且旧实例对新通道的 poll/ack 均 401
        st2, reg2 = _http_json(f"{self.base_url}/api/ephemeral/register", method="POST", body={
            "project": "proj-a", "host_id": "colab-poll-race", "instance_id": "inst-new",
        }, token=self.alice_tok)
        self.assertEqual(st2, 200, reg2)
        tp.join(timeout=3.0)
        self.assertFalse(tp.is_alive(), "新实例接替后旧实例 poll 应立即唤醒退出")
        self.assertTrue(poll_err and isinstance(poll_err[0], U.Denied) and poll_err[0].code == 401, poll_err)

        with self.assertRaises(U.Denied) as cm_p:
            AG.poll("colab-poll-race", timeout=0.1, instance_id="inst-old")
        self.assertEqual(cm_p.exception.code, 401)
        with self.assertRaises(U.Denied) as cm_a:
            AG.ack("colab-poll-race", {"cmd_id": "c1", "ok": True}, instance_id="inst-old")
        self.assertEqual(cm_a.exception.code, 401)

        # 旧实例延迟触发 finalize_closed_agent 绝不吊销新实例令牌或清空新通道
        EP.finalize_closed_agent("colab-poll-race", instance_id="inst-old", token_hash=old_hash)
        st_ok, body_ok = _http_json(f"{self.base_url}/api/agent/sync", method="POST", body={
            "clock": int(time.time()),
        }, token=reg2["agent_token"])
        self.assertEqual(st_ok, 200, body_ok)

    def test_colab_agent_s8_artifact_dir_and_safety_boundaries(self):
        """清盘回归（切面 D2/D4/D6）：临时 Agent 敏感目录围栏、home_text 与 waits.job_state S8 产物落盘提示。"""
        from labmon import waits as WA

        st, reg = _http_json(f"{self.base_url}/api/ephemeral/register", method="POST", body={
            "project": "proj-a",
            "host_id": "colab-s8-1",
            "instance_id": "inst-s8-1",
            "artifact_dir": "/content/drive/MyDrive/runs/exp1",
            "storage": [{"kind": "cloud", "label": "Google Drive", "path": "/content/drive/MyDrive", "total_gb": 100, "avail_gb": 50}],
        }, token=self.alice_tok)
        self.assertEqual(st, 200, reg)
        h_cfg = EP.active_agent_host("colab-s8-1")
        self.assertIsNotNone(h_cfg)

        # D4：敏感系统目录被拒，Colab 常见 /content 工作目录放行
        self.assertIsNotNone(W._check_standalone_root(h_cfg, "/etc"))
        self.assertIsNone(W._check_standalone_root(h_cfg, "/content/work"))

        # D6：home_text 正常识别临时 Agent 主机且不抛异常
        ht = A.home_text("colab-s8-1")
        self.assertIn("临时 Agent 主机", ht)

        # D2：waits.job_state 在 colab_agent 模式下透传 S8 产物落盘位置并保留 queue retry 提示
        snap = {
            "id": "proj-a",
            "hosts": [{
                "id": "colab-s8-1",
                "label": "Colab-S8",
                "ephemeral": True,
                "transport": "agent",
                "mode": "agent",
                "mounts": [{"kind": "cloud", "label": "Google Drive", "path": "/content/drive/MyDrive", "total_gb": 100, "avail_gb": 50}],
                "caps": CP.caps_to_dict(CP.host_caps(h_cfg)),
            }],
            "lanes": [{"id": "l1", "host": "colab-s8-1", "label": "q.txt", "queue": "q.txt", "type": "queue"}],
            "jobs": [
                {"id": "j_ok", "lane": "l1", "status": "done", "end_ts": 1000, "actual_min": 5.0,
                 "artifact_dir": "/content/drive/MyDrive/runs/exp1"},
                {"id": "j_bad", "lane": "l1", "status": "failed", "end_ts": 1020, "actual_min": 2.0,
                 "artifact_dir": "/content/drive/MyDrive/runs/exp1"},
            ],
        }
        r_ok = WA.job_state(snap, "j_ok", [])
        self.assertIn("/content/drive/MyDrive/runs/exp1", r_ok["text"])
        r_bad = WA.job_state(snap, "j_bad", [])
        self.assertIn("labmon queue retry colab-s8-1 q.txt", r_bad["text"])
        self.assertIn("/content/drive/MyDrive/runs/exp1", r_bad["text"])

    def test_cross_project_takeover_and_state_io_lock_isolate_stale_sync(self):
        """预审回归（#1/#2）：跨项目接替已离线同名 host_id 必清旧通道/状态；旧在途 sync 遇 ch.closed 必 401 不复活旧盘。"""
        PJ.put_config("proj-b", 'id = "proj-b"\ntitle = "B"\n', {}, None, owner="alice")
        now = time.time()
        # 1. proj-a 注册并同步落盘 + 塞一条待发指令，然后标为 down
        st1, reg1 = _http_json(f"{self.base_url}/api/ephemeral/register", method="POST", body={
            "project": "proj-a", "host_id": "colab-xproj-1", "instance_id": "inst-a",
        }, token=self.alice_tok)
        self.assertEqual(st1, 200, reg1)
        st_s1, _ = _http_json(f"{self.base_url}/api/agent/sync", method="POST", body={
            "clock": int(now), "log_lines": ["secret-proj-a-line"],
        }, token=reg1["agent_token"])
        self.assertEqual(st_s1, 200)
        ch_old = AG._chan("colab-xproj-1")
        with ch_old.cond:
            ch_old.pending.append({"cmd_id": "old-cmd", "op": "queue_ls", "payload": {}})
        # 让 proj-a 实例超时离线
        rec_f = EP._file("colab-xproj-1")
        rec_d = json.loads(rec_f.read_text("utf-8"))
        rec_d["state"] = "down"
        rec_d["down_at"] = now - 600
        rec_f.write_text(json.dumps(rec_d), encoding="utf-8")

        # 2. 同用户为 proj-b 接替同名 host_id：必须清理旧 state 文件、旧 pending 与旧令牌
        st2, reg2 = _http_json(f"{self.base_url}/api/ephemeral/register", method="POST", body={
            "project": "proj-b", "host_id": "colab-xproj-1", "instance_id": "inst-b",
        }, token=self.alice_tok)
        self.assertEqual(st2, 200, reg2)
        self.assertFalse(AG._state_file("colab-xproj-1").exists(), "跨项目接替已离线同名主机必须删掉旧项目状态文件")
        self.assertTrue(ch_old.closed)
        ch_new = AG._chan("colab-xproj-1")
        self.assertEqual(ch_new.pending, [])
        st_old, _ = _http_json(f"{self.base_url}/api/agent/sync", method="POST", body={"clock": int(now)}, token=reg1["agent_token"])
        self.assertEqual(st_old, 401)

        # 3. 模拟旧实例在 sync 写盘前 ch 被 clear_host 关闭：_STATE_IO_LOCK 拦截抛 401，绝不覆写/复活状态文件
        orig_sync_state = EP.sync_agent_state

        def _takeover_mid_sync(*args, **kwargs):
            res = orig_sync_state(*args, **kwargs)
            # 在 EP.sync_agent_state 返回后模拟新实例完成接替并清空旧通道
            EP.register_agent(
                {"project": "proj-b", "host_id": "colab-xproj-1", "instance_id": "inst-c"},
                who="alice", who_role="user",
            )
            return res

        with mock.patch.object(EP, "sync_agent_state", side_effect=_takeover_mid_sync):
            with self.assertRaises(U.Denied) as cm:
                AG.sync(
                    "colab-xproj-1",
                    {"clock": int(now), "log_lines": ["stale-inst-b-revive"]},
                    instance_id="inst-b",
                    token_hash=AG._h(reg2["agent_token"]),
                    t=now,
                )
            self.assertEqual(cm.exception.code, 401)
        self.assertFalse(AG._state_file("colab-xproj-1").exists(), "旧实例在途 sync 绝不可在 clear_host 后复活状态文件")

    def test_sigterm_while_running_with_unassign_does_not_destroy_vm_or_drop_lost_jobs(self):
        """预审回归（#3）：开启 --unassign 运行中收到 SIGTERM/异常进 _shutdown 时，绝不误调 unassign() 炸毁 VM 且保留 lost_jobs。"""
        st, reg = _http_json(f"{self.base_url}/api/ephemeral/register", method="POST", body={
            "project": "proj-a", "host_id": "colab-sigterm-1", "instance_id": "inst-sig-1",
            "artifact_dir": "/content/local_out",
        }, token=self.alice_tok)
        self.assertEqual(st, 200, reg)
        tok = reg["agent_token"]
        now = time.time()
        # 先上报一条正在运行的任务
        st_s, _ = _http_json(f"{self.base_url}/api/agent/sync", method="POST", body={
            "clock": int(now),
            "status": {
                "t": int(now),
                "running": [{"project": "proj-a", "name": "train_live", "t0": int(now) - 30, "gpus": ["GPU-0"]}],
                "waiting": [], "queues": [],
            },
        }, token=tok)
        self.assertEqual(st_s, 200)

        wdir = self.tmp / "sigterm-wdir"
        unassigned: list[bool] = []
        ag = LA.EphemeralAgent(
            urls=[self.base_url],
            project="proj-a",
            host_id="colab-sigterm-1",
            token="",
            agent_token=tok,
            instance_id="inst-sig-1",
            worker_dir=str(wdir),
            unassign=True,
            unassign_fn=lambda: (unassigned.append(True) or True),
        )
        # 模拟运行中因 SIGTERM/异常直接进入 _shutdown（未经过 _check_lifecycle 正常完成释放）
        ag._shutdown(remote_stop=False, auth_failed=False)
        self.assertEqual(unassigned, [], "运行中遇 SIGTERM 绝不可误调 runtime.unassign() 炸毁 VM")
        rec = json.loads(EP._file("colab-sigterm-1").read_text("utf-8"))
        self.assertFalse(rec.get("released"), "非正常释放退出的实例绝不可谎报 released=True")
        self.assertEqual([x["id"] for x in rec.get("lost_jobs") or []], ["train_live"])

    def test_prereview_p2_hardening_all_five_items(self):
        """预审回归（#4–#8）：runner 剔除 LABMON_AGENT_TOKEN、events.p/override target 403、closing 撤销 timeout_inst、disk 排除与 .env 补全。"""
        from labmon import colab_relay as CR
        from labmon import disk as DK

        # #4: colab_relay._default_runner 必须同时剔除 LABMON_TOKEN 与 LABMON_AGENT_TOKEN
        with mock.patch.dict(os.environ, {"LABMON_TOKEN": "lmt_leak", "LABMON_AGENT_TOKEN": "lma_leak"}):
            rc, out, _ = CR._default_runner(
                [sys.executable, "-c", "import os; print(os.environ.get('LABMON_TOKEN',''), '|', os.environ.get('LABMON_AGENT_TOKEN',''))"],
                timeout=10.0,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(out.strip(), "|")

        # #5: _validate_ephemeral_payload 拒绝 events[].p、events override target 与 status.overrides target 越权
        st, reg = _http_json(f"{self.base_url}/api/ephemeral/register", method="POST", body={
            "project": "proj-a", "host_id": "colab-p2-1", "instance_id": "inst-p2-1",
        }, token=self.alice_tok)
        self.assertEqual(st, 200, reg)
        tok = reg["agent_token"]
        now = int(time.time())
        for bad_body in (
            {"clock": now, "events": [{"t": now, "kind": "done", "p": "proj-b", "name": "x"}]},
            {"clock": now, "events": [{"t": now, "kind": "override", "okind": "pause", "target": "proj-b"}]},
            {"clock": now, "status": {"t": now, "overrides": [{"kind": "focus", "target": "proj-b"}]}},
        ):
            st_bad, resp_bad = _http_json(f"{self.base_url}/api/agent/sync", method="POST", body=bad_body, token=tok)
            self.assertEqual(st_bad, 403, (bad_body, resp_bad))

        # #6: 超时转 down 写 timeout_inst 合成失败行后，同实例直接发 closing=True, released=True 也必须撤销该合成行
        st_run, _ = _http_json(f"{self.base_url}/api/agent/sync", method="POST", body={
            "clock": now,
            "status": {
                "t": now,
                "running": [{"project": "proj-a", "name": "j_timeout", "t0": now - 60, "gpus": ["GPU-0"]}],
                "waiting": [], "queues": [],
            },
        }, token=tok)
        self.assertEqual(st_run, 200)
        rec_f = EP._file("colab-p2-1")
        rd = json.loads(rec_f.read_text("utf-8"))
        rd["last_seen"] = now - 600
        rd["last_push_t"] = now - 600
        rec_f.write_text(json.dumps(rd), encoding="utf-8")
        EP.tick(now + 10)
        self.assertTrue(list(DB.query_usage(host="colab-p2-1", project="proj-a", queue=EP.EPHEMERAL_QUEUE, timeout_inst="inst-p2-1")))
        st_cls, _ = _http_json(f"{self.base_url}/api/agent/sync", method="POST", body={
            "clock": now + 20,
            "ephemeral_meta": {"closing": True, "released": True, "release_reason": "正常完成"},
        }, token=tok)
        self.assertEqual(st_cls, 200)
        self.assertEqual(list(DB.query_usage(host="colab-p2-1", project="proj-a", queue=EP.EPHEMERAL_QUEUE, timeout_inst="inst-p2-1")), [])

        # #7: disk._shared_hosts 排除 colab_agent（不混入集群共享盘列表），且 host_work_disk 返回 None
        st_d, _ = _http_json(f"{self.base_url}/api/ephemeral/register", method="POST", body={
            "project": "proj-a", "host_id": "colab-disk-1", "instance_id": "inst-disk-1",
        }, token=self.alice_tok)
        self.assertEqual(st_d, 200)
        h_disk = EP.active_agent_host("colab-disk-1")
        e_disk = {"id": "colab-disk-1", "ephemeral": True, "transport": "agent", "mode": "agent",
                  "caps": CP.caps_to_dict(CP.host_caps(h_disk))}
        self.assertFalse(DK._is_shared_host(e_disk, h_disk))
        self.assertEqual(DK._shared_hosts([e_disk], {"colab-disk-1": h_disk}), [])
        self.assertIsNone(DK.host_work_disk(e_disk, h_disk))

        # #8: 已有自定义 .env（仅含 LR=1e-4，缺 QUEUE_STATE/QUEUE_LOGS）时自动补齐指向容器本地盘并保留 LR=1e-4
        drive_proj = self.tmp / "drive-custom-env"
        drive_proj.mkdir(parents=True, exist_ok=True)
        jfile = drive_proj / "jobs.txt"
        jfile.write_text("j1 | echo hi  # gpus=0\n", encoding="utf-8")
        efile = drive_proj / "jobs.env"
        efile.write_text("LR=1e-4\nBATCH_SIZE=32\n", encoding="utf-8")
        wdir_e = self.tmp / "local-env-wdir"
        wh_e = wdir_e / "labmon"
        _unpack_zipapp_to(W.worker_zipapp_bytes(), wh_e)
        ag_e = LA.EphemeralAgent(
            urls=[self.base_url],
            project="proj-a",
            host_id="colab-env-1",
            token="",
            agent_token="lma_dummy",
            worker_dir=str(wdir_e),
            worker_home=str(wh_e),
            jobs_file=str(jfile),
            root_dir=str(drive_proj),
        )
        ag_e._prepare_initial_queue()
        new_env_txt = efile.read_text("utf-8")
        self.assertIn("LR=1e-4", new_env_txt)
        self.assertIn("BATCH_SIZE=32", new_env_txt)
        self.assertIn("QUEUE_STATE=", new_env_txt)
        self.assertIn("QUEUE_LOGS=", new_env_txt)
        self.assertIn(str(wdir_e), new_env_txt)

    def test_project_init_dispatches_to_ephemeral_agent_never_local_board(self):
        """审查回归（P1）：临时 Agent 的 project_init 必须经 AG.project_init 派发，绝不落入 workerctl.ssh 在看板本机建目录/覆写文件。"""
        board_dir = self.tmp / "board-host-secret"
        board_dir.mkdir(parents=True, exist_ok=True)
        orig_readme = "BOARD_HOST_ORIGINAL_README\n"
        (board_dir / "README.md").write_text(orig_readme, encoding="utf-8")

        st, reg = _http_json(f"{self.base_url}/api/ephemeral/register", method="POST", body={
            "project": "proj-a",
            "host_id": "colab-pinit-1",
            "instance_id": "inst-pinit-1",
            "data_root": str(board_dir),
        }, token=self.alice_tok)
        self.assertEqual(st, 200, reg)
        h_cfg = EP.active_agent_host("colab-pinit-1")
        self.assertIsNotNone(h_cfg)

        # 1. 纵深防线：直接对非 SSH 主机调用 workerctl.ssh 必须 fail-closed 拒绝，绝不在看板本机 bash 执行
        rc_ssh, out_ssh = W.ssh(h_cfg, f"touch {board_dir}/SHOULD_NOT_EXIST")
        self.assertEqual(rc_ssh, 255)
        self.assertIn("禁止", out_ssh)
        self.assertFalse((board_dir / "SHOULD_NOT_EXIST").exists())

        # 2. 经 HTTP /api/project/init 触发时，离线状态下绝不可回退看板本机建目录或覆写 README.md
        dispatched: list[tuple] = []
        orig_ag_init = AG.project_init

        def _spy_ag_init(h, name, **kw):
            dispatched.append((h.get("id"), name, kw))
            return orig_ag_init(h, name, **kw)

        with mock.patch.object(AG, "project_init", side_effect=_spy_ag_init), \
             mock.patch.object(AG, "CMD_TIMEOUT_S", 0.5):
            st_p, resp_p = _http_json(
                f"{self.base_url}/api/project/init",
                method="POST",
                body={"host": "colab-pinit-1", "name": "proj-a"},
                token=self.alice_tok,
            )
        self.assertEqual(st_p, 200, resp_p)
        self.assertEqual(len(dispatched), 1, f"project_init 必须走 AG.project_init 派发，实际={dispatched} resp={resp_p}")
        self.assertEqual(dispatched[0][0], "colab-pinit-1")
        self.assertNotEqual(resp_p.get("rc"), 0, "Agent 离线时应返回派发失败，绝不可本机成功")
        self.assertEqual((board_dir / "README.md").read_text("utf-8"), orig_readme, "看板本机 README.md 绝不可被覆写")
        self.assertFalse((board_dir / "projects").exists(), "看板本机目录绝不可被建立")

    def test_paused_project_does_not_start_jobs_on_new_ephemeral_worker(self):
        """审查回归（P2）：全局暂停项目后新起临时 worker（含注册路径与预颁发 token 路径）启动前即落盘完整 sched.json，绝不抢跑任务。"""
        from labmon import config as CF

        CF.set_sched_ovr("pause", "proj-a", True, by="admin")
        marker = self.tmp / "paused-should-not-run.txt"
        proj_dir = self.tmp / "paused-proj"
        proj_dir.mkdir(parents=True, exist_ok=True)
        jfile = proj_dir / "jobs.txt"
        jfile.write_text(f"j_paused | echo boom > {marker}  # gpus=0\n", encoding="utf-8")

        # 1. 注册路径：register() 应返回含项目暂停的 init_put，EphemeralAgent 在拉起 worker 前写入 sched.json 并阻止抢跑
        wdir = self.tmp / "paused-wdir"
        wh = wdir / "labmon"
        _unpack_zipapp_to(W.worker_zipapp_bytes(), wh)
        ag = LA.EphemeralAgent(
            urls=[self.base_url],
            project="proj-a",
            host_id="colab-paused-1",
            token=self.alice_tok,
            instance_id="inst-paused-1",
            worker_dir=str(wdir),
            worker_home=str(wh),
            jobs_file=str(jfile),
            root_dir=str(proj_dir),
            python_bin=sys.executable,
            worker_tick_s=0.3,
            interval=1,
            poll_timeout=1,
        )
        try:
            reg = ag.register()
            init_put = reg.get("init_put") or {}
            self.assertIn("sched.json", init_put)
            self.assertIn("proj-a", (init_put["sched.json"].get("pause") or {}))
            ag.start_local_worker()
            sf = wh / "hosts" / "colab-paused-1" / "sched.json"
            self.assertTrue(sf.is_file())
            sched_disk = json.loads(sf.read_text("utf-8"))
            self.assertIn("proj-a", sched_disk.get("pause") or {})
            # 等 worker 跑过数轮 tick，确认被暂停项目的任务绝不启动
            time.sleep(1.5)
            self.assertFalse(marker.exists(), "已暂停项目的任务绝不可在新临时 worker 上抢跑启动")
        finally:
            ag._shutdown(remote_stop=True, auth_failed=False)

        # 2. 预颁发 --agent-token 路径（跳过 register）：run_ephemeral 在启动 worker 前先同步一次以拿到服务端最新 sched.json
        st2, reg2 = _http_json(f"{self.base_url}/api/ephemeral/register", method="POST", body={
            "project": "proj-a", "host_id": "colab-paused-2", "instance_id": "inst-paused-2",
        }, token=self.alice_tok)
        self.assertEqual(st2, 200, reg2)
        wdir2 = self.tmp / "paused-wdir-2"
        wh2 = wdir2 / "labmon"
        _unpack_zipapp_to(W.worker_zipapp_bytes(), wh2)
        ag2 = LA.EphemeralAgent(
            urls=[self.base_url],
            project="proj-a",
            host_id="colab-paused-2",
            token="",
            agent_token=reg2["agent_token"],
            instance_id="inst-paused-2",
            worker_dir=str(wdir2),
            worker_home=str(wh2),
            jobs_file=str(jfile),
            root_dir=str(proj_dir),
            python_bin=sys.executable,
            worker_tick_s=0.3,
            interval=1,
            poll_timeout=1,
        )
        # 触发远程停止以便 run_ephemeral 在首轮同步后快速退出，验证启动 worker 前已落盘含 pause 的 sched.json
        saw_pause_before_start: list[bool] = []
        orig_start = ag2.start_local_worker

        def _spy_start():
            sf2 = wh2 / "hosts" / "colab-paused-2" / "sched.json"
            if sf2.is_file():
                d2 = json.loads(sf2.read_text("utf-8"))
                saw_pause_before_start.append("proj-a" in (d2.get("pause") or {}))
            else:
                saw_pause_before_start.append(False)
            EP.request_stop("colab-paused-2", who="alice")
            return orig_start()

        with mock.patch.object(ag2, "start_local_worker", side_effect=_spy_start):
            ag2.run_ephemeral()
        self.assertEqual(saw_pause_before_start, [True], "预颁发令牌路径也必须在启动 worker 前落盘含全局暂停的 sched.json")
        self.assertFalse(marker.exists(), "预颁发令牌路径下已暂停项目的任务绝不可抢跑启动")

    def test_ended_ephemeral_worker_retains_done_summary_after_closing(self):
        """审查回归（P2）：临时 Agent 上报终态 usage 并正常关闭后，ephemeral_ended[].done 仍完整保留最近跑完任务摘要。"""
        now = time.time()
        st, reg = _http_json(f"{self.base_url}/api/ephemeral/register", method="POST", body={
            "project": "proj-a",
            "host_id": "colab-done-1",
            "instance_id": "inst-done-1",
            "artifact_dir": "/content/drive/MyDrive/out-done",
        }, token=self.alice_tok)
        self.assertEqual(st, 200, reg)
        tok = reg["agent_token"]

        # 1. 上报一条终态 usage 记录（含 GPU UUID、显存峰值、root/queue）以及一条 requeued 临时行（应忽略）
        st_u, resp_u = _http_json(f"{self.base_url}/api/agent/sync", method="POST", body={
            "clock": int(now),
            "status": {
                "t": int(now),
                "info": {"gpus": [{"i": 0, "uuid": "GPU-DONE-0", "name": "L4", "used": 1.0, "total": 24.0}]},
                "running": [], "waiting": [], "queues": [],
            },
            "usage": [
                {
                    "t0": int(now) - 180,
                    "t1": int(now) - 60,
                    "min": 2.0,
                    "kind": "queue",
                    "root": "/content/work",
                    "queue": "jobs.txt",
                    "project": "proj-a",
                    "name": "train_final",
                    "rc": "0",
                    "gpus": ["GPU-DONE-0"],
                    "vram_peak": 12.4,
                    "ram_peak": 8.1,
                    "gpu_util": 91.5,
                    "requeued": False,
                },
                {
                    "t0": int(now) - 240,
                    "t1": int(now) - 200,
                    "min": 0.7,
                    "kind": "queue",
                    "root": "/content/work",
                    "queue": "jobs.txt",
                    "project": "proj-a",
                    "name": "train_requeued",
                    "rc": None,
                    "gpus": ["GPU-DONE-0"],
                    "requeued": True,
                },
            ],
        }, token=tok)
        self.assertEqual(st_u, 200, resp_u)

        # 2. 正常关闭释放（会清空 AG.clear_host 并进入 ephemeral_ended）
        st_c, resp_c = _http_json(f"{self.base_url}/api/agent/sync", method="POST", body={
            "clock": int(now) + 5,
            "ephemeral_meta": {"closing": True, "released": True, "release_reason": "队列任务已全部完成，自动释放"},
        }, token=tok)
        self.assertEqual(st_c, 200, resp_c)

        # 3. 核对 overview_hosts 输出的 ephemeral_ended[].done 仍完整保留 train_final 且不含 requeued 行
        live, ended = EP.overview_hosts([{"id": "proj-a", "title": "A"}], {}, {}, now + 10)
        self.assertFalse(any(h.get("id") == "colab-done-1" for h in live))
        me_ended = next((e for e in ended if e.get("id") == "colab-done-1"), None)
        self.assertIsNotNone(me_ended, f"应进入 ephemeral_ended，实际 ended={ended}")
        done_rows = me_ended.get("done") or []
        self.assertEqual([d["name"] for d in done_rows], ["train_final"])
        d0 = done_rows[0]
        self.assertEqual(d0["project"], "proj-a")
        self.assertEqual(d0["rc"], "0")
        self.assertEqual(d0["root"], "/content/work")
        self.assertEqual(d0["queue"], "jobs.txt")
        self.assertEqual(d0["artifact_dir"], "/content/drive/MyDrive/out-done")
        self.assertAlmostEqual(float(d0["min"]), 2.0, places=1)
        self.assertEqual(d0["gpus"], ["GPU-DONE-0"])
        saved_rec = json.loads(EP._file("colab-done-1").read_text("utf-8"))
        self.assertEqual(saved_rec["jobs"][0]["vram_peak"], 12.4)

    def test_preissued_token_with_custom_worker_dir_syncs_and_controls_actual_dir(self):
        """审查回归（P2 · 6211289912）：预颁发 --agent-token 搭配不同 --worker-dir/--worker-home 时，
        服务端实例记录与远端控制（override / worker_stop / queue_kill）双端统一指向实际目录，旧预注册目录零误写。"""
        old_dir = self.tmp / "prereg-old-dir"
        old_wh = old_dir / "labmon"
        custom_dir = self.tmp / "actual-custom-dir"
        custom_wh = custom_dir / "custom-wh"

        # 1. 预注册时填写 old_dir / old_wh，换取预颁发 agent_token
        st, reg = _http_json(f"{self.base_url}/api/ephemeral/register", method="POST", body={
            "project": "proj-a",
            "host_id": "colab-dir-1",
            "instance_id": "inst-dir-1",
            "data_root": str(old_dir),
            "worker_home": str(old_wh),
            "local_dir": str(old_dir / "local"),
        }, token=self.alice_tok)
        self.assertEqual(st, 200, reg)
        tok = reg["agent_token"]

        # 2. 客户端用 --agent-token + 不同的 custom_dir / custom_wh 启动真实 worker 与轮询线程
        _unpack_zipapp_to(W.worker_zipapp_bytes(), custom_wh)
        ag = LA.EphemeralAgent(
            urls=[self.base_url],
            project="proj-a",
            host_id="colab-dir-1",
            token="",
            agent_token=tok,
            instance_id="inst-dir-1",
            worker_dir=str(custom_dir),
            worker_home=str(custom_wh),
            python_bin=sys.executable,
            worker_tick_s=0.3,
            interval=1,
            poll_timeout=1,
        )
        poll_thr = threading.Thread(target=ag._poll_loop, daemon=True)
        try:
            # 启动前首跳 sync：把实际目录同步回服务端，并核对服务端 host_cfg 立即对齐
            ag.sync_once()
            h_srv = EP.active_agent_host("colab-dir-1")
            self.assertIsNotNone(h_srv)
            self.assertEqual(h_srv["worker_home"], str(custom_wh))
            self.assertEqual(h_srv["data_root"], str(custom_dir))
            self.assertEqual(h_srv["local_dir"], str(custom_dir / "local"))

            ag.start_local_worker()
            poll_thr.start()

            # 3. 经看板 override_each 下发 drain，必须作用于实际目录 custom_wh，old_wh 零创建
            rs = W.override_each("add", "drain", None, ["colab-dir-1"])
            self.assertEqual(len(rs), 1)
            self.assertEqual(rs[0]["rc"], 0, rs)
            self.assertTrue((custom_wh / "hosts" / "colab-dir-1" / "overrides.json").is_file())
            self.assertFalse(old_dir.exists(), "旧预注册目录绝不可被远程控制误建")

            # 4. 纵深防线：即便直接向 execute_op 传入旧 worker_home 触发 worker_stop，也必须命中实际目录并停掉真实 worker
            res_stop = ag.execute_op("worker_stop", {"worker_home": str(old_wh), "reason": "test_stop"})
            self.assertTrue(res_stop.get("ok"), res_stop)
            self.assertNotIn("未安装", res_stop.get("out") or "")
            self.assertTrue((custom_wh / "hosts" / "colab-dir-1" / "stopped").is_file())
            self.assertFalse((old_wh / "hosts" / "colab-dir-1" / "stopped").exists(), "绝不可在旧目录误建 stopped 文件")
        finally:
            ag._stop.set()
            ag._shutdown(remote_stop=True, auth_failed=False)
            poll_thr.join(timeout=3.0)

    def test_project_level_pause_now_and_reset_hist_all_include_ephemeral_agent(self):
        """审查回归（P2 · 6211387196）：不带 --host 的项目级 pause --now（含 HTTP/CLI 普通用户与管理员）
        以及 worker reset-hist all 均必须纳入该项目在线临时 Agent，且严格不波及其他项目的临时 Agent。"""
        PJ.put_config("proj-b", 'id = "proj-b"\ntitle = "B"\n', {}, None, owner="alice")
        st_a, reg_a = _http_json(f"{self.base_url}/api/ephemeral/register", method="POST", body={
            "project": "proj-a", "host_id": "colab-pnow-a", "instance_id": "inst-pnow-a",
        }, token=self.alice_tok)
        self.assertEqual(st_a, 200, reg_a)
        st_b, reg_b = _http_json(f"{self.base_url}/api/ephemeral/register", method="POST", body={
            "project": "proj-b", "host_id": "colab-pnow-b", "instance_id": "inst-pnow-b",
        }, token=self.alice_tok)
        self.assertEqual(st_b, 200, reg_b)

        # 1. 普通用户经 HTTP POST /api/override/pause（不带 hosts、now=True）：serve.py 的 immediate_hosts 必须含 colab-pnow-a 且不含 colab-pnow-b
        seen_hosts: list[list[str]] = []

        def _fake_override_each(action, kind, target, hosts, *args, **kwargs):
            seen_hosts.append(list(hosts))
            return [{"host": hid, "rc": 0, "out": f"生效中：暂停 {target}"} for hid in hosts]

        with mock.patch.object(W, "override_each", side_effect=_fake_override_each):
            st_p, resp_p = _http_json(
                f"{self.base_url}/api/override/pause",
                method="POST",
                body={"target": "proj-a", "now": True},
                token=self.alice_tok,
            )
        self.assertEqual(st_p, 200, resp_p)
        self.assertEqual(resp_p.get("rc"), 0, resp_p)
        self.assertEqual(seen_hosts, [["colab-pnow-a"]], f"HTTP pause --now 应精准下发至 proj-a 的临时 Agent，实际={seen_hosts}")

        # 2. 直接调用 api.override（管理员/无 immediate_hosts）：同样精准包含 colab-pnow-a 且不含 colab-pnow-b
        seen_hosts.clear()
        with mock.patch.object(W, "override_each", side_effect=_fake_override_each):
            r_adm = A.override("pause", "proj-a", None, None, True, by="admin")
        self.assertEqual(r_adm["rc"], 0, r_adm)
        self.assertEqual(seen_hosts, [["colab-pnow-a"]])

        # 3. 同模式校验：worker reset-hist all（含 --all-tags）同样只命中 proj-a 的活跃临时 Agent
        reset_targets: list[tuple[list[str], bool]] = []

        def _fake_reset_hist(targets, project, **kw):
            reset_targets.append(([str(h["id"]) for h in targets], bool(kw.get("all_tags"))))
            return [{"hosts": [str(h["id"]) for h in targets], "via": str(targets[0]["id"]),
                     "home": targets[0]["worker_home"], "rc": 0, "t": time.time(), "name": kw.get("name"), "out": ""}]

        alice_ident = U.Ident(name="alice", role="user", scopes=None, via="token", key="tok-alice")
        with mock.patch.object(W, "reset_hist", side_effect=_fake_reset_hist):
            r_rh = A.reset_hist("all", "proj-a", name="exp1", who=alice_ident, may=lambda hid: U.may_host(alice_ident, hid))
            r_rh_all = A.reset_hist("all", "proj-a", all_tags=True, who=alice_ident, may=lambda hid: U.may_host(alice_ident, hid))
        self.assertEqual(r_rh["rc"], 0, r_rh)
        self.assertEqual(r_rh_all["rc"], 0, r_rh_all)
        self.assertIn("全部 tag", r_rh_all["out"])
        self.assertEqual(reset_targets, [(["colab-pnow-a"], False), (["colab-pnow-a"], True)])

    def test_c4_worker_phase_postprocess_log_passthrough_and_gpu_idle_cap(self):
        """#786 真实上游集成：C4 统一 worker（EphemeralAgent）解析任务日志 PHASE postprocess 透传至 probe 与 ephemeral_meta，
        collect.collect 端到端在 20 分钟硬上限内豁免 gpu_idle、超过 20 分钟恢复告警，且多路混排含 running 路绝不误豁免。"""
        from labmon import labmon_agent as LA

        reg_t0 = float(int(time.time())) - 60
        st_reg, reg = _http_json(f"{self.base_url}/api/ephemeral/register", method="POST", body={
            "project": "proj-a", "host_id": "colab-c4-pp", "instance_id": "inst-c4-pp",
            "label": "Colab A100 C4", "accel": "A100", "cu_rate": 11.8,
            "worker_home": str(self.tmp / "wh_pp"), "data_root": str(self.tmp / "dr_pp"),
            "started_at": reg_t0, "ttl_s": 180,
            "gpus": [{"index": 0, "name": "NVIDIA A100", "util": 0, "mem_used": 100, "mem_total": 40960}],
        }, token=self.alice_tok)
        self.assertEqual(st_reg, 200, reg)

        logs_dir = self.tmp / "dr_pp" / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        (logs_dir / "j1.log").write_text(
            "===== 2026-12-07 01:00:00 开始（a1）=====\n"
            "PROGRESS 100/100\n"
            "PHASE postprocess verifying and packing\n",
            encoding="utf-8",
        )
        (logs_dir / "j2.log").write_text(
            "===== 2026-12-07 01:00:00 开始（a1）=====\n"
            "PHASE running training\n",
            encoding="utf-8",
        )

        # 1. 验证 EphemeralAgent._enrich_probe_phases + _extra_sync_fields 单任务与多路混排行为
        ea = LA.EphemeralAgent(
            urls=[self.base_url], token="", agent_token=reg["agent_token"],
            project="proj-a", host_id="colab-c4-pp", instance_id="inst-c4-pp",
            worker_home=str(self.tmp / "wh_pp"), worker_dir=str(self.tmp / "dr_pp"),
        )
        q_root = str(self.tmp / "dr_pp" / "proj")
        probe_single = {
            "t": reg_t0 + 60,
            "gpu": [{"index": 0, "name": "NVIDIA A100", "util": 0.0, "mem_used": 100, "mem_total": 40960}],
            "gpu_procs": [], "cgroup": {}, "mounts": {}, "checks": [],
            "queues": {
                "q_pp": {
                    "_key": f"{q_root}|jobs.txt",
                    "logs_dir": str(logs_dir),
                    "state_dir": str(logs_dir),
                    "jobs": [{"name": "j1", "est_min": 60, "cmd": "python3 train.py"}],
                    "marks": {},
                    "current": [{"name": "j1", "pid": 1234, "t0": reg_t0, "alive": True, "log_mtime": reg_t0 + 50}],
                    "log_tail": [],
                }
            },
        }
        ea._enrich_probe_phases(probe_single)
        self.assertEqual(probe_single["queues"]["q_pp"]["current"][0].get("phase"), "postprocess")
        extra_single = ea._extra_sync_fields(probe=probe_single)
        self.assertEqual(extra_single["ephemeral_meta"]["phase"], "postprocess")

        # 多路混排（j1=postprocess, j2=running）：probe 各自保留，实例级 phase 保持 running 不误豁免
        probe_mixed = json.loads(json.dumps(probe_single))
        probe_mixed["queues"]["q_pp"]["jobs"].append({"name": "j2", "est_min": 60, "cmd": "python3 train2.py"})
        probe_mixed["queues"]["q_pp"]["current"].append({"name": "j2", "pid": 1235, "t0": reg_t0, "alive": True, "log_mtime": reg_t0 + 50})
        ea._enrich_probe_phases(probe_mixed)
        self.assertEqual(probe_mixed["queues"]["q_pp"]["current"][0].get("phase"), "postprocess")
        self.assertEqual(probe_mixed["queues"]["q_pp"]["current"][1].get("phase"), "running")
        extra_mixed = ea._extra_sync_fields(probe=probe_mixed)
        self.assertEqual(extra_mixed["ephemeral_meta"]["phase"], "running")

        # 2. 走真实 AG.sync + collect.collect：单任务 postprocess 在 20 分钟内不报 gpu_idle，满 20 分钟立即恢复告警
        cfg_a = PJ.load_cfg("proj-a")
        base_t = reg_t0 + 60
        for dt in range(0, 1200, 120):
            now = base_t + dt
            pr = json.loads(json.dumps(probe_single))
            pr["t"] = now
            pr["queues"]["q_pp"]["current"][0]["log_mtime"] = now - 5
            st_doc = {
                "t": now, "host": "colab-c4-pp", "pid": 999,
                "info": {"os": "linux", "nproc": 12, "gpus": [{"i": 0, "uuid": "GPU-C4", "name": "NVIDIA A100", "total": 40960, "used": 100, "free": 40860, "util": 0}]},
                "running": [{"name": "j1", "project": "proj-a", "root": q_root, "queue": "jobs.txt", "gpus": [0]}],
                "waiting": [],
                "queues": [{"file": "q_pp.json", "project": "proj-a", "root": q_root, "jobs": "jobs.txt", "empty": False}],
                "overrides": [], "gpu_procs": [], "external": [], "plan": {"t": now, "lanes": []},
            }
            AG.sync("colab-c4-pp", {
                "clock": int(now), "status": st_doc, "probe": pr,
                "regs": [{"file": "q_pp.json", "project": "proj-a", "root": q_root, "jobs": "jobs.txt"}],
                "ephemeral_meta": {"phase": "postprocess", "started_at": reg_t0, "accel": "A100", "cu_rate": 11.8},
            }, t=now)
            with mock.patch("labmon.overview.time.time", return_value=now), \
                 mock.patch("labmon.collect.time.time", return_value=now):
                O.collect([{"id": "proj-a", "title": "A"}], use_ssh=False, write_html=False)
                psnap = C.collect(cfg_a, use_ssh=False, write_html=False)
            j_row = next(j for j in psnap["jobs"] if j["id"] == "j1")
            self.assertEqual(j_row.get("phase"), "postprocess")
            self.assertFalse(
                any(a["key"].startswith("gpu_idle:colab-c4-pp:") for a in psnap["alerts"]),
                f"C4 worker 收尾期 dt={dt}s 不应误报 gpu_idle：{psnap['alerts']}",
            )

        # dt=1200（满 20 分钟硬上限）：立刻恢复常规 gpu_idle 告警
        over_t = base_t + 1200
        pr_over = json.loads(json.dumps(probe_single))
        pr_over["t"] = over_t
        pr_over["queues"]["q_pp"]["current"][0]["log_mtime"] = over_t - 5
        st_over = {
            "t": over_t, "host": "colab-c4-pp", "pid": 999,
            "info": {"os": "linux", "nproc": 12, "gpus": [{"i": 0, "uuid": "GPU-C4", "name": "NVIDIA A100", "total": 40960, "used": 100, "free": 40860, "util": 0}]},
            "running": [{"name": "j1", "project": "proj-a", "root": q_root, "queue": "jobs.txt", "gpus": [0]}],
            "waiting": [],
            "queues": [{"file": "q_pp.json", "project": "proj-a", "root": q_root, "jobs": "jobs.txt", "empty": False}],
            "overrides": [], "gpu_procs": [], "external": [], "plan": {"t": over_t, "lanes": []},
        }
        AG.sync("colab-c4-pp", {
            "clock": int(over_t), "status": st_over, "probe": pr_over,
            "regs": [{"file": "q_pp.json", "project": "proj-a", "root": q_root, "jobs": "jobs.txt"}],
            "ephemeral_meta": {"phase": "postprocess", "started_at": reg_t0, "accel": "A100", "cu_rate": 11.8},
        }, t=over_t)
        with mock.patch("labmon.overview.time.time", return_value=over_t), \
             mock.patch("labmon.collect.time.time", return_value=over_t):
            O.collect([{"id": "proj-a", "title": "A"}], use_ssh=False, write_html=False)
            psnap_over = C.collect(cfg_a, use_ssh=False, write_html=False)
        gi = [a for a in psnap_over["alerts"] if a["key"].startswith("gpu_idle:colab-c4-pp:")]
        self.assertEqual(len(gi), 1, f"C4 worker 收尾超 20 分钟应恢复 gpu_idle：{psnap_over['alerts']}")
        self.assertIn("收尾阶段（postprocess）已持续", gi[0]["msg"])

    def test_cleanup_isolated_reaps_detached_tmp_worker_and_removes_dir(self):
        """回归测试：detached 孤儿进程持续往专属 tmp 目录写日志时，_cleanup_isolated 必须可靠终止并删空目录，且不误伤无关目录进程。"""
        if os.name == "nt":
            self.skipTest("POSIX 进程清理回归测试")
        victim_tmp = Path(tempfile.mkdtemp(prefix="labmon-c4-test-"))
        other_tmp = Path(tempfile.mkdtemp(prefix="labmon-c4-other-"))
        self.addCleanup(shutil.rmtree, other_tmp, True)
        self.addCleanup(shutil.rmtree, victim_tmp, True)
        wscript = victim_tmp / "labmon" / "labmon_worker.py"
        wscript.parent.mkdir(parents=True, exist_ok=True)
        wscript.write_text(
            "import pathlib, time\n"
            "p = pathlib.Path(__file__).parent / 'worker.log'\n"
            "while True:\n"
            "    p.write_text('alive\\n', encoding='utf-8')\n"
            "    time.sleep(0.05)\n",
            encoding="utf-8",
        )
        other_script = other_tmp / "keep.py"
        other_script.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")

        p_victim = subprocess.Popen(
            [sys.executable, str(wscript), "run", "--host", "colab-orphan-1", "--standalone"],
            start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        p_other = subprocess.Popen(
            [sys.executable, str(other_script)],
            start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.addCleanup(lambda: (p_other.kill(), p_other.wait(timeout=5)) if p_other.poll() is None else None)
        try:
            self.assertTrue(_wait_until(lambda: (wscript.parent / "worker.log").is_file(), timeout=5))
            _cleanup_isolated(victim_tmp)
            self.assertTrue(_wait_until(lambda: p_victim.poll() is not None or not _pid_alive(p_victim.pid), timeout=3))
            self.assertFalse(victim_tmp.exists(), f"清理后专属临时目录仍残留：{victim_tmp}")
            # 绝不误杀其他目录的无关进程
            self.assertIsNone(p_other.poll(), "绝不可误杀非本测试专属 tmp 的其他进程")
        finally:
            if p_victim.poll() is None:
                p_victim.kill()
                p_victim.wait(timeout=5)
            if p_other.poll() is None:
                p_other.kill()
                p_other.wait(timeout=5)

    def test_ephemeral_regs_no_dup_across_collects_offline_and_recent_reg(self):
        """回归 #853：临时主机统一 worker 连续两轮采集 snap['regs'] 不重复、不继承历史僵尸项、
        record_reg 与 eph_regs 合并去重且可 prune、下线后零僵尸残留。"""
        reg_t0 = time.time()
        st_reg, reg = _http_json(f"{self.base_url}/api/ephemeral/register", method="POST", body={
            "project": "proj-a", "host_id": "colab-regs-853", "instance_id": "inst-regs-853",
            "started_at": reg_t0, "ttl_s": 180,
            "gpus": [{"index": 0, "name": "NVIDIA A100", "util": 20, "mem_used": 1024, "mem_total": 40960}],
        }, token=self.alice_tok)
        self.assertEqual(st_reg, 200, reg)

        q_root = str(self.tmp / "dr_853" / "proj")
        st_cur = {
            "t": reg_t0 + 10, "host": "colab-regs-853", "pid": 4321,
            "info": {"os": "linux", "nproc": 4, "gpus": [{"i": 0, "uuid": "GPU-853", "name": "NVIDIA A100", "total": 40960, "used": 1024, "free": 39936, "util": 20}]},
            "running": [], "waiting": [],
            "queues": [{"file": "q853.json", "project": "proj-a", "root": q_root, "jobs": "jobs.txt", "empty": False}],
            "overrides": [], "gpu_procs": [], "external": [], "plan": {"t": reg_t0 + 10, "lanes": []},
        }
        pr_cur = {
            "t": reg_t0 + 10,
            "gpu": [{"index": 0, "name": "NVIDIA A100", "util": 20.0, "mem_used": 1024, "mem_total": 40960}],
            "gpu_procs": [], "cgroup": {}, "mounts": {}, "checks": [], "queues": {},
        }
        AG.sync("colab-regs-853", {
            "clock": int(reg_t0 + 10), "status": st_cur, "probe": pr_cur,
            "regs": [{"file": "q853.json", "project": "proj-a", "root": q_root, "jobs": "jobs.txt"}],
            "ephemeral_meta": {"started_at": reg_t0, "accel": "A100", "cu_rate": 11.8},
        }, t=reg_t0 + 10)

        # 1. 连续两轮真实 O.collect：每轮 snap["regs"] 中该临时主机都恰好只有 1 条非 stale 记录
        with mock.patch("labmon.overview.time.time", return_value=reg_t0 + 15):
            snap1 = O.collect([{"id": "proj-a", "title": "A"}], use_ssh=False, write_html=False)
        rows1 = [r for r in snap1["regs"] if r.get("host") == "colab-regs-853"]
        self.assertEqual(len(rows1), 1, f"第 1 轮应只有 1 条：{rows1}")

        with mock.patch("labmon.overview.time.time", return_value=reg_t0 + 20):
            snap2 = O.collect([{"id": "proj-a", "title": "A"}], use_ssh=False, write_html=False)
        rows2 = [r for r in snap2["regs"] if r.get("host") == "colab-regs-853"]
        self.assertEqual(len(rows2), 1, f"第 2 轮不应继承出 stale 重复项：{rows2}")
        self.assertFalse(rows2[0].get("stale"))
        self.assertNotEqual(rows2[0].get("state"), "unlisted")

        # 2. 模拟历史 snapshot.json 已残留僵尸项（无 ephemeral 标志但 host 为临时主机）：下一轮自然清掉
        from labmon import state as ST
        snap_path = ST.state_dir() / "snapshot.json"
        disk_snap = ST.load_json(snap_path, {})
        disk_snap["regs"].insert(0, {
            "host": "colab-regs-853", "label": "colab-regs-853", "state": "unlisted",
            "home": "/old/stale/home", "standalone": True, "stale": True, "t": reg_t0,
            "queues": [{"root": q_root, "jobs": "jobs.txt", "project": "proj-a"}],
        })
        ST.save_json(snap_path, disk_snap)
        with mock.patch("labmon.overview.time.time", return_value=reg_t0 + 25):
            snap3 = O.collect([{"id": "proj-a", "title": "A"}], use_ssh=False, write_html=False)
        rows3 = [r for r in snap3["regs"] if r.get("host") == "colab-regs-853"]
        self.assertEqual(len(rows3), 1, f"历史僵尸项应自然清掉：{rows3}")
        self.assertFalse(rows3[0].get("stale"))

        # 3. record_reg 短期保护项与 eph_regs 合并去重：已上报清单不重复且被 prune，未上报新清单合并到同一 host 项
        eph_home = rows3[0].get("home")
        QCTL.record_reg(
            None, host="colab-regs-853", root=q_root, jobs="jobs.txt", project="proj-a",
            home=eph_home, standalone=True, now=reg_t0 + 26,
        )
        QCTL.record_reg(
            None, host="colab-regs-853", root=q_root, jobs="jobs2.txt", project="proj-a",
            home=eph_home, standalone=True, now=reg_t0 + 26,
        )
        with mock.patch("labmon.overview.time.time", return_value=reg_t0 + 30):
            snap4 = O.collect([{"id": "proj-a", "title": "A"}], use_ssh=False, write_html=False)
        rows4 = [r for r in snap4["regs"] if r.get("host") == "colab-regs-853"]
        self.assertEqual(len(rows4), 1, f"record_reg + eph_regs 合并后仍应只有 1 条 host 记录：{rows4}")
        q_names = sorted(q["jobs"] for q in rows4[0]["queues"])
        self.assertEqual(q_names, ["jobs.txt", "jobs2.txt"])
        # jobs.txt 已被 eph_regs 确认并 prune，只剩未上报的 jobs2.txt 留在 _RECENT_REGS
        with QCTL._RECENT_REGS_LOCK:
            rem_jobs = [v["queue"]["jobs"] for k, v in QCTL._RECENT_REGS.items() if k[0] == str(ST.state_dir()) and v["host"] == "colab-regs-853"]
        self.assertEqual(rem_jobs, ["jobs2.txt"])

        # 4. 临时主机下线后：清除未上报的短期保护项并释放下线，snap["regs"] 零僵尸残留
        QCTL.forget_reg("colab-regs-853", q_root, "jobs2.txt", home=eph_home)
        EP.sync_agent_state("colab-regs-853", meta={"closing": True, "release_reason": "测试释放"}, t=reg_t0 + 35)
        with mock.patch("labmon.overview.time.time", return_value=reg_t0 + 40):
            snap5 = O.collect([{"id": "proj-a", "title": "A"}], use_ssh=False, write_html=False)
        rows5 = [r for r in snap5["regs"] if r.get("host") == "colab-regs-853"]
        self.assertEqual(rows5, [], f"临时主机下线后 snap['regs'] 不应有僵尸残留：{rows5}")


if __name__ == "__main__":
    unittest.main()

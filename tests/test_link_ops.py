"""统一传输适配层 labmon/link.py 与唯一远端队列操作 labmon/worker/ops.py 验收测试（#690 U6 / #725）。

覆盖：
1. SSH 与 Agent 两条通道经唯一实现 worker/ops.py 执行全部 12 个操作的行为严格等价；
2. SSH 双加载路径（已部署 worker_home/worker/ops.py 摘要命中直调 vs 未部署/旧版内存同源包加载且零临时文件）；
3. CAP_PROFILES 全 10 类正交主机档案与真实上游 _host_entry / ephemeral.overview_hosts 构造器的 link_for / needs_lan / ensure_lan / UnsupportedOpError 契约；
4. 无平行实现静态防回退断言（已彻底删除 _REMOTE_* / _LIST_LOCK_SRC / _op_queue_* / _op_job_log，worker/ops.py 仅依赖标准库与同包 pure/osutil）。
"""
from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from labmon import agent as AG
from labmon import caps as CP
from labmon import ephemeral as EP
from labmon import labmon_agent as LA
from labmon import lan as L
from labmon import link as LK
from labmon import overview as O
from labmon import projects as PJ
from labmon import queuectl as QCTL
from labmon.worker import ops as WOPS

_WORKER_DIR = Path(__file__).resolve().parent.parent / "labmon" / "worker"


def _local_ssh_exec(_host: dict, remote_cmd: str, *, stdin: str = "", timeout: int = 30) -> tuple[int, str]:
    """用本地子进程真实执行 build_ssh_ops_invocation 生成的远端命令（测试 SSHLink.op 端到端闭环）。"""
    p = subprocess.run(
        remote_cmd,
        shell=True,
        input=stdin,
        text=True,
        capture_output=True,
        timeout=timeout,
    )
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def _deploy_worker_files(worker_home: Path) -> None:
    """将仓库里的 worker/{pure,osutil,ops}.py 复制到临时 worker_home，模拟已部署主机。"""
    dst = worker_home / "worker"
    dst.mkdir(parents=True, exist_ok=True)
    for name in ("pure.py", "osutil.py", "ops.py"):
        shutil.copy2(_WORKER_DIR / name, dst / name)


def _setup_queue_workspace(base: Path) -> tuple[Path, Path, Path, Path]:
    """构建一份包含清单、.env、状态目录（含 done/failed/verify/current）与日志目录的测试工作区。"""
    wh = base / "worker_home"
    dr = base / "data_root"
    root = dr / "projects" / "pa"
    state = root / "state"
    logs = root / "logs"
    for d in (wh, state, logs):
        d.mkdir(parents=True, exist_ok=True)
    qfile = root / "q.txt"
    qfile.write_text(
        "# labmon: par=1\n"
        "j_done|echo done\n"
        "j_fail|echo fail\n"
        "j_ver|echo ver\n"
        "j_run|echo run\n"
        "j_wait1|echo w1\n"
        "j_wait2|echo w2 # after=j_wait1\n",
        encoding="utf-8",
    )
    (root / "q.env").write_text(
        f"export QUEUE_STATE=\"{state}\"\n"
        f"QUEUE_LOGS=\"{logs}\"\n"
        "EXTRA=ok\n",
        encoding="utf-8",
    )
    (state / "j_done.done").write_text("0\n", encoding="utf-8")
    (state / "j_fail.failed").write_text("1\n", encoding="utf-8")
    (state / "j_ver.verify").write_text("lost\n", encoding="utf-8")
    (state / "current").write_text("j_run 43210 2026-12-06 10:00:00 h1 a2\n", encoding="utf-8")
    (logs / "j_done.log").write_text("line1\nPROGRESS 1/2\nline3\n", encoding="utf-8")
    return wh, dr, root, state


def _make_agent(host_id: str, wh: Path, dr: Path) -> LA.LabmonAgent:
    return LA.LabmonAgent(
        urls=["https://127.0.0.1:8443"],
        host_id=host_id,
        token="lma_test_token_only",
        worker_home=str(wh),
        data_root=str(dr),
    )


class SshAgentOpsParityTest(unittest.TestCase):
    """验证 SSH（SSHLink.op）与 Agent（LabmonAgent.execute_op）在全部 12 个操作上严格等价。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="labmon-link-ops-"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))

    def _pair(self, *, deploy_ssh: bool = False):
        s_wh, s_dr, s_root, s_st = _setup_queue_workspace(self.tmp / "ssh")
        a_wh, a_dr, a_root, a_st = _setup_queue_workspace(self.tmp / "agent")
        if deploy_ssh:
            _deploy_worker_files(s_wh)
        _deploy_worker_files(a_wh)
        ssh_host = {
            "id": "h1",
            "ssh": "u@192.0.2.10",
            "worker_home": str(s_wh),
            "data_root": str(s_dr),
            "python": sys.executable,
        }
        ssh_lk = LK.link_for(ssh_host)
        self.assertIsInstance(ssh_lk, LK.SSHLink)
        ag = _make_agent("h1", a_wh, a_dr)
        return (ssh_lk, s_wh, s_dr, s_root, s_st), (ag, a_wh, a_dr, a_root, a_st)

    def _run_both(self, ssh_lk: LK.SSHLink, ag: LA.LabmonAgent, op: str, ssh_spec: dict, ag_spec: dict) -> tuple[dict, dict]:
        s_res = ssh_lk.op(op, ssh_spec, ssh_fn=_local_ssh_exec)
        a_wrap = ag.execute_op(op, ag_spec)
        self.assertTrue(a_wrap.get("ok"), f"Agent {op} 失败：{a_wrap}")
        a_res = a_wrap.get("data")
        self.assertIsInstance(a_res, dict)
        return s_res, a_res

    def test_all_12_ops_parity_between_ssh_and_agent(self):
        (ssh_lk, s_wh, s_dr, s_root, s_st), (ag, a_wh, a_dr, a_root, a_st) = self._pair(deploy_ssh=False)

        # 1. queue_ls
        s_ls, a_ls = self._run_both(
            ssh_lk, ag, "queue_ls",
            {"items": [{"root": str(s_root), "jobs": "q.txt"}]},
            {"items": [{"root": str(a_root), "jobs": "q.txt"}]},
        )
        self.assertEqual(s_ls["items"][0]["par"], a_ls["items"][0]["par"])
        self.assertEqual(s_ls["items"][0]["rows"], a_ls["items"][0]["rows"])
        by_name = {j["name"]: j for j in s_ls["items"][0]["rows"]}
        self.assertEqual(by_name["j_done"]["status"], "done")
        self.assertEqual(by_name["j_fail"]["status"], "failed")
        self.assertEqual(by_name["j_ver"]["status"], "verify")
        self.assertEqual(by_name["j_run"]["status"], "running")
        self.assertEqual(by_name["j_run"]["host"], "h1")
        self.assertEqual(by_name["j_wait1"]["status"], "pending")

        # 2. queue_add（含 before + same_ok 幂等）
        add_items = [{"name": "j_new", "line": "j_new|echo new"}]
        s_add, a_add = self._run_both(
            ssh_lk, ag, "queue_add",
            {"root": str(s_root), "jobs": "q.txt", "project": "pa", "items": add_items, "before": "j_wait2"},
            {"root": str(a_root), "jobs": "q.txt", "project": "pa", "items": add_items, "before": "j_wait2"},
        )
        self.assertEqual(s_add, a_add)
        self.assertEqual(s_add["added"], ["j_new"])
        self.assertEqual((s_root / "q.txt").read_text("utf-8"), (a_root / "q.txt").read_text("utf-8"))
        # 幂等重放 same_ok=True
        s_add2, a_add2 = self._run_both(
            ssh_lk, ag, "queue_add",
            {"root": str(s_root), "jobs": "q.txt", "project": "pa", "items": add_items, "same_ok": True},
            {"root": str(a_root), "jobs": "q.txt", "project": "pa", "items": add_items, "same_ok": True},
        )
        self.assertEqual(s_add2, a_add2)
        self.assertEqual(s_add2["added"], [])

        # 3. queue_extract（只读提取）
        s_ext, a_ext = self._run_both(
            ssh_lk, ag, "queue_extract",
            {"root": str(s_root), "jobs": "q.txt", "names": ["j_new"]},
            {"root": str(a_root), "jobs": "q.txt", "names": ["j_new"]},
        )
        self.assertEqual(s_ext, a_ext)
        self.assertEqual(s_ext["lines"], ["j_new|echo new"])

        # 4. queue_reorder
        s_reo, a_reo = self._run_both(
            ssh_lk, ag, "queue_reorder",
            {"root": str(s_root), "jobs": "q.txt", "project": "pa", "names": ["j_new"], "before": "j_wait1"},
            {"root": str(a_root), "jobs": "q.txt", "project": "pa", "names": ["j_new"], "before": "j_wait1"},
        )
        self.assertEqual(s_reo, a_reo)
        self.assertTrue(s_reo["changed"])
        self.assertEqual((s_root / "q.txt").read_text("utf-8"), (a_root / "q.txt").read_text("utf-8"))

        # 5. queue_rm（带 expect 幂等校验）
        s_rm, a_rm = self._run_both(
            ssh_lk, ag, "queue_rm",
            {"root": str(s_root), "jobs": "q.txt", "names": ["j_new"], "expect": {"j_new": "j_new|echo new"}},
            {"root": str(a_root), "jobs": "q.txt", "names": ["j_new"], "expect": {"j_new": "j_new|echo new"}},
        )
        self.assertEqual(s_rm, a_rm)
        self.assertEqual(s_rm["removed"], ["j_new"])
        self.assertEqual((s_root / "q.txt").read_text("utf-8"), (a_root / "q.txt").read_text("utf-8"))

        # 6. queue_par
        s_par, a_par = self._run_both(
            ssh_lk, ag, "queue_par",
            {"root": str(s_root), "jobs": "q.txt", "project": "pa", "par": 3},
            {"root": str(a_root), "jobs": "q.txt", "project": "pa", "par": 3},
        )
        self.assertEqual(s_par, a_par)
        self.assertEqual((s_par["old_par"], s_par["par"]), (1, 3))
        self.assertEqual((s_root / "q.txt").read_text("utf-8"), (a_root / "q.txt").read_text("utf-8"))

        # 7. queue_retry（单任务清 .verify + all_failed 清 .failed）
        s_rt1, a_rt1 = self._run_both(
            ssh_lk, ag, "queue_retry",
            {"root": str(s_root), "jobs": "q.txt", "project": "pa", "names": ["j_ver"]},
            {"root": str(a_root), "jobs": "q.txt", "project": "pa", "names": ["j_ver"]},
        )
        self.assertEqual(s_rt1, a_rt1)
        self.assertEqual(s_rt1["retried"], ["j_ver"])
        self.assertFalse((s_st / "j_ver.verify").exists())
        self.assertFalse((a_st / "j_ver.verify").exists())

        s_rt2, a_rt2 = self._run_both(
            ssh_lk, ag, "queue_retry",
            {"root": str(s_root), "jobs": "q.txt", "project": "pa", "all_failed": True},
            {"root": str(a_root), "jobs": "q.txt", "project": "pa", "all_failed": True},
        )
        self.assertEqual(s_rt2, a_rt2)
        self.assertEqual(s_rt2["retried"], ["j_fail"])

        # 8. queue_read_env
        s_env, a_env = self._run_both(
            ssh_lk, ag, "queue_read_env",
            {"root": str(s_root), "jobs": "q.txt"},
            {"root": str(a_root), "jobs": "q.txt"},
        )
        self.assertTrue(s_env["exists"] and a_env["exists"])
        self.assertIn("EXTRA=ok", s_env["text"])
        self.assertIn("EXTRA=ok", a_env["text"])

        # 9. queue_new（外部源码仓原地建清单 + 外置运行目录展开）
        s_repo = self.tmp / "ssh" / "ext_repo"
        a_repo = self.tmp / "agent" / "ext_repo"
        s_repo.mkdir(parents=True, exist_ok=True)
        a_repo.mkdir(parents=True, exist_ok=True)
        s_new, a_new = self._run_both(
            ssh_lk, ag, "queue_new",
            {
                "root": str(s_repo), "jobs": "sub/n.txt", "project": "pa",
                "jobs_text": "# labmon: par=2\nt1|echo 1\n",
                "env_text": "FOO=1\n",
                "external_runs": {"data_root": str(s_dr), "project": "pa", "slug": "n_111111"},
            },
            {
                "root": str(a_repo), "jobs": "sub/n.txt", "project": "pa",
                "jobs_text": "# labmon: par=2\nt1|echo 1\n",
                "env_text": "FOO=1\n",
                "external_runs": {"data_root": str(a_dr), "project": "pa", "slug": "n_111111"},
            },
        )
        self.assertTrue(s_new["queue_state"].endswith("/runs/pa/n_111111/state"))
        self.assertTrue(a_new["queue_state"].endswith("/runs/pa/n_111111/state"))
        self.assertEqual((s_repo / "sub" / "n.txt").read_text("utf-8"), (a_repo / "sub" / "n.txt").read_text("utf-8"))

        # 10. queue_rollback_new
        s_rb, a_rb = self._run_both(
            ssh_lk, ag, "queue_rollback_new",
            {"root": str(s_repo), "jobs": "sub/n.txt"},
            {"root": str(a_repo), "jobs": "sub/n.txt"},
        )
        self.assertEqual(s_rb, a_rb)
        self.assertFalse((s_repo / "sub" / "n.txt").exists())
        self.assertFalse((a_repo / "sub" / "n.txt").exists())
        self.assertFalse((s_repo / "sub" / "n.env").exists())
        self.assertFalse((a_repo / "sub" / "n.env").exists())

        # 11. queue_kill（含去重）
        s_k1, a_k1 = self._run_both(
            ssh_lk, ag, "queue_kill",
            {"worker_home": str(s_wh), "host": "h1", "job": "j_run", "pid": 43210, "requeue": True, "by": "amy"},
            {"worker_home": str(a_wh), "host": "h1", "job": "j_run", "pid": 43210, "requeue": True, "by": "amy"},
        )
        self.assertFalse(s_k1["dedup"])
        self.assertEqual(s_k1["dedup"], a_k1["dedup"])
        s_k2, a_k2 = self._run_both(
            ssh_lk, ag, "queue_kill",
            {"worker_home": str(s_wh), "host": "h1", "job": "j_run", "pid": 43210, "requeue": True, "by": "amy"},
            {"worker_home": str(a_wh), "host": "h1", "job": "j_run", "pid": 43210, "requeue": True, "by": "amy"},
        )
        self.assertTrue(s_k2["dedup"])
        self.assertEqual(s_k2["dedup"], a_k2["dedup"])

        # 12. job_log（正常读取）
        s_lg, a_lg = self._run_both(
            ssh_lk, ag, "job_log",
            {"root": str(s_root), "jobs": "q.txt", "job": "j_done"},
            {"root": str(a_root), "jobs": "q.txt", "job": "j_done"},
        )
        self.assertEqual(s_lg["lines"], a_lg["lines"])
        self.assertEqual(s_lg["size"], a_lg["size"])
        self.assertEqual(s_lg["truncated"], a_lg["truncated"])
        self.assertIn("PROGRESS 1/2", s_lg["lines"])

        # Agent 端禁止共享清单专属参数 cut / restore
        r_cut = ag.execute_op("queue_extract", {"root": str(a_root), "jobs": "q.txt", "names": ["j_wait1"], "cut": True})
        self.assertFalse(r_cut["ok"])
        self.assertEqual(r_cut["data"]["code"], 400)
        r_res = ag.execute_op(
            "queue_add",
            {"root": str(a_root), "jobs": "q.txt", "project": "pa",
             "items": [{"name": "j_x", "line": "j_x|echo x"}], "restore": True},
        )
        self.assertFalse(r_res["ok"])
        self.assertEqual(r_res["data"]["code"], 400)

    def test_ssh_uses_deployed_worker_ops_when_sha_matches(self):
        """远端 worker_home/worker/{pure,osutil,ops}.py 摘要一致时，无需解压 bundle 即可直接执行。"""
        s_wh, s_dr, s_root, _ = _setup_queue_workspace(self.tmp / "deployed")
        _deploy_worker_files(s_wh)
        host = {"id": "h1", "ssh": "u@192.0.2.10", "worker_home": str(s_wh), "python": sys.executable}
        cmd, payload = LK.build_ssh_ops_invocation(
            host, "queue_ls", {"items": [{"root": str(s_root), "jobs": "q.txt"}]},
        )
        # 故意清掉 payload 里的 bundle 字段：如果走回退分支必报 KeyError/TypeError，以此证明命中了已部署磁盘模块
        obj = json.loads(payload)
        obj["bundle"] = ""
        rc, out = _local_ssh_exec(host, cmd, stdin=json.dumps(obj, ensure_ascii=False))
        self.assertEqual(rc, 0, out)
        res = json.loads(out.strip().splitlines()[-1])
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["items"]), 1)

    def test_ssh_falls_back_to_in_memory_bundle_when_missing_or_stale(self):
        """远端 worker_home 未部署或版本过旧时，内存加载同源包且不在远端留下任何临时文件。"""
        s_wh, s_dr, s_root, _ = _setup_queue_workspace(self.tmp / "stale")
        stale_dir = s_wh / "worker"
        stale_dir.mkdir(parents=True, exist_ok=True)
        for name in ("pure.py", "osutil.py", "ops.py"):
            (stale_dir / name).write_text("# stale\n", encoding="utf-8")
        before_files = sorted(str(p.relative_to(self.tmp / "stale")) for p in (self.tmp / "stale").rglob("*"))

        host = {"id": "h1", "ssh": "u@192.0.2.10", "worker_home": str(s_wh), "python": sys.executable}
        lk = LK.link_for(host)
        res = lk.op("queue_ls", {"items": [{"root": str(s_root), "jobs": "q.txt"}]}, ssh_fn=_local_ssh_exec)
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["items"]), 1)
        after_files = sorted(str(p.relative_to(self.tmp / "stale")) for p in (self.tmp / "stale").rglob("*"))
        self.assertEqual(before_files, after_files)


class LinkProfilesMatrixTest(unittest.TestCase):
    """覆盖 CAP_PROFILES 全 10 类主机档案及真实上游构造器的 link_for / needs_lan / UnsupportedOpError 契约。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="labmon-link-prof-"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))

    def test_all_10_cap_profiles_and_upstream_entries_equivalence(self):
        expected_cls = {
            "ssh": LK.SSHLink,
            "agent": LK.AgentLink,
            "push": LK.PushLink,
        }
        now = 1_760_000_000.0
        for prof in CP.CAP_PROFILES.values():
            with self.subTest(profile=prof.name):
                want_caps = CP.host_caps(prof.cfg, pool_map=prof.pool_map)
                lk_cfg = LK.link_for(prof.cfg, caps=want_caps)
                self.assertIsInstance(lk_cfg, expected_cls[want_caps.link])
                self.assertEqual(lk_cfg.caps, want_caps)
                self.assertEqual(lk_cfg.ops(), want_caps.ops)

                # needs_lan 精确规则：仅远程 SSH 主机需要内网
                want_lan = (want_caps.link == "ssh") and bool(prof.cfg.get("ssh"))
                self.assertEqual(lk_cfg.needs_lan, want_lan)
                self.assertEqual(LK.needs_lan(prof.cfg, caps=want_caps), want_lan)

                # 真实上游构造器集成等价性（_host_entry）
                if want_caps.link != "push":
                    entry = O._host_entry(prof.cfg, None, None, False, None, self.tmp, now, pool_map=prof.pool_map)
                    lk_entry = LK.link_for(entry)
                    self.assertIs(type(lk_entry), type(lk_cfg))
                    self.assertEqual(lk_entry.caps, lk_cfg.caps)
                    self.assertEqual(lk_entry.ops(), lk_cfg.ops())
                    self.assertEqual(lk_entry.needs_lan, lk_cfg.needs_lan)

    def test_ephemeral_overview_host_entry_maps_to_push_link(self):
        """真实上游 ephemeral.overview_hosts 构造的在线临时主机条目经 link_for 返回 PushLink 且拦截不支持操作。"""
        hosts_file = self.tmp / "hosts.toml"
        hosts_file.write_text("", encoding="utf-8")
        with mock.patch.dict(os.environ, {"LABMON_STATE": str(self.tmp), "LABMON_HOSTS": str(hosts_file)}):
            PJ.put_config(
                "pa",
                'id = "pa"\ntitle = "PA"\n',
                owner="alice",
            )
            EP.push(
                {
                    "host_id": "colab-t4-1",
                    "project": "pa",
                    "instance_id": "inst-1",
                    "accel": "T4",
                    "jobs": [{"id": "j1", "status": "running"}],
                },
                t=1_760_000_000.0,
            )
            online, _ended = EP.overview_hosts([{"id": "pa", "title": "PA"}], {}, {}, t=1_760_000_010.0)
            self.assertEqual(len(online), 1)
            lk = LK.link_for(online[0])
            self.assertIsInstance(lk, LK.PushLink)
            self.assertFalse(lk.needs_lan)
            self.assertEqual(lk.ops(), CP.PUSH_OPS)

            # 不支持的操作统一走 caps.supports(caps, f"queue_ops:{op}") 中文原因
            for bad_op in ("queue_add", "queue_ls", "job_log", "fetch", "put", "worker_start"):
                with self.assertRaises(LK.UnsupportedOpError) as cm:
                    if bad_op == "fetch":
                        lk.fetch()
                    elif bad_op == "put":
                        lk.put({"sched.json": {}})
                    else:
                        lk.op(bad_op, {})
                ok, expected_why = CP.supports(lk.caps, f"queue_ops:{bad_op}")
                self.assertFalse(ok)
                self.assertEqual(cm.exception.code, 400)
                self.assertEqual(cm.exception.msg, expected_why)

            # 支持的 stop 操作委托 ephemeral.request_stop
            res = lk.op("stop", {"who": "alice", "t": 1_760_000_020.0})
            self.assertEqual(res.get("host_id"), "colab-t4-1")
            self.assertTrue(res.get("want_stop"))

    def test_agent_link_unsupported_op_uses_caps_supports_reason(self):
        agent_prof = next(
            p for p in CP.CAP_PROFILES.values()
            if CP.host_caps(p.cfg, pool_map=p.pool_map).link == "agent"
        )
        lk = LK.link_for(agent_prof.cfg)
        self.assertIsInstance(lk, LK.AgentLink)
        self.assertFalse(lk.needs_lan)
        with self.assertRaises(LK.UnsupportedOpError) as cm:
            lk.op("ssh_direct", {})
        ok, expected_why = CP.supports(lk.caps, "queue_ops:ssh_direct")
        self.assertFalse(ok)
        self.assertEqual(cm.exception.msg, expected_why)

    def test_ensure_lan_only_checks_remote_ssh_hosts(self):
        ssh_h = {"id": "h1", "ssh": "u@192.0.2.10"}
        local_stub = {"id": "h_local", "worker_home": str(self.tmp)}
        ag_h = {"id": "ag1", "transport": "agent"}
        eph_h = {"id": "ep1", "ephemeral": True}

        with mock.patch.object(L, "check", return_value={"ok": False, "since": 100.0}) as m_chk:
            self.assertEqual(LK.ensure_lan(ag_h), {"ok": True, "since": None})
            self.assertEqual(LK.ensure_lan(eph_h), {"ok": True, "since": None})
            self.assertEqual(LK.ensure_lan(local_stub), {"ok": True, "since": None})
            m_chk.assert_not_called()

            res = LK.ensure_lan(ssh_h, t=123.0)
            self.assertFalse(res["ok"])
            m_chk.assert_called_once_with(t=123.0, force=False)


class SingleImplementationGuardTest(unittest.TestCase):
    """静态防回退：确认旧平行实现已彻底删除且 worker/ops.py 不耦合上层包。"""

    def test_no_parallel_remote_queue_implementations(self):
        qctl_remote = [k for k in vars(QCTL) if k.startswith("_REMOTE_") or k == "_LIST_LOCK_SRC"]
        self.assertEqual(qctl_remote, [], f"queuectl 残留旧内联脚本：{qctl_remote}")

        ag_dup = [
            k for k in vars(LA.LabmonAgent)
            if k.startswith("_op_queue_") or k == "_op_job_log"
        ]
        self.assertEqual(ag_dup, [], f"LabmonAgent 残留手抄队列操作：{ag_dup}")
        self.assertFalse(hasattr(AG, "queue_op"), "agent.queue_op 旧兼容入口应随迁移彻底删除")

    def test_symlink_queue_shares_exact_lock_inode_with_worker_list_lock(self):
        """当清单文件是指向 ROOT 内另一文件的符号链接时，worker.ops 与 worker.queue.list_lock 必须锁住同一把锁并保持符号链接。"""
        tmp = Path(tempfile.mkdtemp(prefix="labmon-symlink-lock-"))
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        root = tmp / "root"
        outside = tmp / "outside"
        root.mkdir()
        outside.mkdir()
        actual = root / "actual.txt"
        actual.write_text("# labmon: par=1\nj1|echo 1\nj2|echo 2\n", encoding="utf-8")
        link_q = root / "q.txt"
        link_q.symlink_to(actual)
        outside_q = outside / "secret.txt"
        outside_q.write_text("x|echo x\n", encoding="utf-8")
        evil_q = root / "evil.txt"
        evil_q.symlink_to(outside_q)

        # 指向 ROOT 外部的符号链接必须被围栏拦截
        self.assertIsNone(WOPS._safe_list_paths(str(root), "evil.txt"))
        r_evil = WOPS.run_op("queue_rm", {"root": str(root), "jobs": "evil.txt", "names": ["x"]})
        self.assertFalse(r_evil["ok"])
        self.assertEqual(r_evil["code"], 404)

        # 指向 ROOT 内部的符号链接：锁路径与 worker.queue.list_lock 指向同一文件，持锁期间跨进程互斥
        jp, lock_path, _logical = WOPS._safe_list_paths(str(root), "q.txt")
        self.assertEqual(os.path.realpath(jp), os.path.realpath(str(actual)))
        self.assertEqual(
            os.path.realpath(os.path.dirname(lock_path)),
            os.path.realpath(str(root)),
        )
        self.assertEqual(os.path.basename(lock_path), "q.txt.lock")

        # 启动独立子进程经 worker.queue.list_lock 持锁，在持锁期间以非阻塞校验锁冲突，且释放后 queue_rm 正常落盘并保留符号链接
        worker_dir = str(_WORKER_DIR.parent)
        with subprocess.Popen(
            [
                sys.executable, "-c",
                (
                    f"import sys, time; sys.path.insert(0, {worker_dir!r}); "
                    "from worker import queue as WQ; "
                    f"q = {{'jobs_path': {str(link_q)!r}}}; "
                    "ctx = WQ.list_lock(q, required=True); ctx.__enter__(); "
                    "print('LOCKED', flush=True); sys.stdin.readline(); ctx.__exit__(None, None, None)"
                ),
            ],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as holder:
            try:
                self.assertEqual(holder.stdout.readline().strip(), "LOCKED")
                # 确认 worker.queue.list_lock 建出的正是 q.txt.lock（而非 actual.txt.lock），且当前不可再拿非阻塞排他锁
                self.assertTrue(os.path.exists(lock_path))
                self.assertTrue(os.path.samefile(lock_path, str(link_q) + ".lock"))
                self.assertFalse(os.path.exists(str(actual) + ".lock"))
                if os.name != "nt":
                    import fcntl
                    with open(lock_path, "a+") as fh:
                        with self.assertRaises(BlockingIOError):
                            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                # 释放 worker 锁后，queue_rm 正常删除 j2，且 q.txt 仍为符号链接指向更新后的 actual.txt
                holder.stdin.write("go\n")
                holder.stdin.flush()
                holder.wait(timeout=10)
            finally:
                if holder.poll() is None:
                    holder.kill()
                    holder.wait(timeout=5)

        r_ok = WOPS.run_op("queue_rm", {"root": str(root), "jobs": "q.txt", "names": ["j2"]})
        self.assertTrue(r_ok["ok"], r_ok)
        self.assertTrue(link_q.is_symlink(), "原子写回不得破坏符号链接本身")
        self.assertNotIn("j2", actual.read_text("utf-8"))
        self.assertIn("j1", actual.read_text("utf-8"))
        self.assertTrue(os.path.samefile(lock_path, str(link_q) + ".lock"))
        self.assertFalse(os.path.exists(str(actual) + ".lock"))

    def test_queuectl_delegates_cycle_and_par_to_worker_ops(self):
        text = "a|echo a # after=b\nb|echo b # after=a\n"
        self.assertEqual(QCTL.check_local_cycle(text, "pa"), WOPS.check_cycle(text, "pa"))
        self.assertIsNotNone(WOPS.check_cycle(text, "pa"))

        txt = "# comment\na|echo a\n"
        self.assertEqual(QCTL.rewrite_par_header(txt, 3), WOPS.rewrite_par_header(txt, 3))

    def test_queue_rm_cascade_dry_run_and_marks_cleanup(self):
        """回归 #871：queue_rm 级联移除 after= 传递下游（排除 afterany= 与 .done）、--dry-run 预览、
        清理 .failed/.verify/.rc/.aN.rc（绝不动 .done）、级联命中 running 原子拒绝、未传 --cascade-after 漏删拦截、
        以及带 expect 的 move_jobs 内部删源不被误拦。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "rm_cascade"
            st_dir = root / "results" / "_queue"
            st_dir.mkdir(parents=True)
            q_file = root / "q.txt"
            orig_txt = (
                "# labmon: par=4\n"
                "j_done | echo done\n"
                "j_fail | echo fail\n"
                "j_v | echo v # after=j_fail\n"
                "j_w2 | echo w2 # after=j_v\n"
                "j_any | echo any # afterany=j_fail\n"
                "j_any_child | echo anyc # after=j_any\n"
                "j_done_child | echo dc # after=j_fail\n"
                "j_indep | echo indep\n"
                "j_other_proj | echo op # after=other/j_fail\n"
            )
            q_file.write_text(orig_txt, encoding="utf-8")
            (st_dir / "j_done.done").write_text("0\n", encoding="utf-8")
            (st_dir / "j_done_child.done").write_text("0\n", encoding="utf-8")
            (st_dir / "j_fail.failed").write_text("1\n", encoding="utf-8")
            (st_dir / "j_fail.rc").write_text("1\n", encoding="utf-8")
            (st_dir / "j_fail.a1.rc").write_text("1\n", encoding="utf-8")
            (st_dir / "j_v.verify").write_text("1\n", encoding="utf-8")
            (st_dir / "j_v.a2.rc").write_text("1\n", encoding="utf-8")
            (st_dir / "j_indep.failed").write_text("1\n", encoding="utf-8")

            # 1. 未传 cascade_after 时拦截漏删下游（仅报未完成 after= 传递下游，不含 afterany=/.done/跨项目）
            r_blk = WOPS.run_op("queue_rm", {"root": str(root), "jobs": "q.txt", "project": "pa", "names": ["j_fail"]})
            self.assertFalse(r_blk["ok"])
            self.assertEqual(r_blk["code"], 409)
            self.assertIn("j_v", r_blk["error"])
            self.assertIn("j_w2", r_blk["error"])
            self.assertIn("--cascade-after", r_blk["error"])
            self.assertNotIn("j_any", r_blk["error"])
            self.assertNotIn("j_done_child", r_blk["error"])
            self.assertNotIn("j_other_proj", r_blk["error"])
            self.assertEqual(q_file.read_text(encoding="utf-8"), orig_txt)

            # 2. --cascade-after --dry-run（共享队列）：完整预览移除列表与待清理标记，不写盘不删状态
            r_dry = WOPS.run_op("queue_rm", {
                "root": str(root), "jobs": "q.txt", "project": "pa",
                "names": ["j_fail"], "cascade_after": True, "dry_run": True, "shared": True,
            })
            self.assertTrue(r_dry["ok"], r_dry)
            self.assertTrue(r_dry["dry_run"])
            self.assertEqual(r_dry["removed"], ["j_fail", "j_v", "j_w2"])
            self.assertEqual(r_dry["cascaded"], ["j_v", "j_w2"])
            self.assertEqual(
                sorted(r_dry["cleaned_marks"]),
                sorted(["j_fail.failed", "j_fail.rc", "j_fail.a1.rc", "j_v.verify", "j_v.a2.rc"]),
            )
            self.assertEqual(r_dry["remaining"], 6)
            self.assertEqual(q_file.read_text(encoding="utf-8"), orig_txt)
            self.assertTrue((st_dir / "j_fail.failed").exists())
            self.assertTrue((st_dir / "j_v.verify").exists())

            # 3. 级联展开命中 running 任务时原子拒绝 409，清单与状态目录一字未动
            cur_f = st_dir / "current"
            cur_f.write_text("j_w2 123 1700000000 0 h2 a1\n", encoding="utf-8")
            r_run = WOPS.run_op("queue_rm", {
                "root": str(root), "jobs": "q.txt", "project": "pa",
                "names": ["j_fail"], "cascade_after": True, "shared": True,
            })
            self.assertFalse(r_run["ok"])
            self.assertEqual(r_run["code"], 409)
            self.assertIn("j_w2", r_run["error"])
            self.assertIn("级联展开命中", r_run["error"])
            self.assertEqual(q_file.read_text(encoding="utf-8"), orig_txt)
            self.assertTrue((st_dir / "j_fail.failed").exists())
            cur_f.unlink()

            # 4. 真实执行 --cascade-after（共享队列）：移除 j_fail/j_v/j_w2，清理对应残留标记，绝不动 .done 与未删行标记
            r_go = WOPS.run_op("queue_rm", {
                "root": str(root), "jobs": "q.txt", "project": "pa",
                "names": ["j_fail"], "cascade_after": True, "shared": True,
            })
            self.assertTrue(r_go["ok"], r_go)
            self.assertFalse(r_go["dry_run"])
            self.assertEqual(r_go["removed"], ["j_fail", "j_v", "j_w2"])
            self.assertEqual(r_go["cascaded"], ["j_v", "j_w2"])
            self.assertEqual(r_go["remaining"], 6)
            after_txt = q_file.read_text(encoding="utf-8")
            for gone_nm in ("j_fail", "j_v", "j_w2"):
                self.assertNotIn(f"{gone_nm} |", after_txt)
            for keep_nm in ("j_done", "j_any", "j_any_child", "j_done_child", "j_indep", "j_other_proj"):
                self.assertIn(f"{keep_nm} |", after_txt)
            for dead_mark in ("j_fail.failed", "j_fail.rc", "j_fail.a1.rc", "j_v.verify", "j_v.a2.rc"):
                self.assertFalse((st_dir / dead_mark).exists(), dead_mark)
            self.assertTrue((st_dir / "j_done.done").exists())
            self.assertTrue((st_dir / "j_done_child.done").exists())
            self.assertTrue((st_dir / "j_indep.failed").exists())

            # 5. 带 expect（move_jobs 跨清单挪行删源）不被同清单 after= 误拦
            r_mv = WOPS.run_op("queue_rm", {
                "root": str(root), "jobs": "q.txt", "project": "pa",
                "names": ["j_any"], "expect": {"j_any": "j_any | echo any # afterany=j_fail"},
            })
            self.assertTrue(r_mv["ok"], r_mv)
            self.assertEqual(r_mv["removed"], ["j_any"])
            self.assertIn("j_any_child |", q_file.read_text(encoding="utf-8"))

    def test_queue_rm_and_retry_do_not_delete_sibling_dot_a1_rc(self):
        """回归 #871 Codex P2：普通与共享清单同时含 train 与 train.a1 时，删/重跑 train 绝不误删 train.a1.rc。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "dot_name"
            st_dir = root / "results" / "_queue"
            st_dir.mkdir(parents=True)
            q_file = root / "q.txt"
            q_file.write_text("train | echo t\ntrain.a1 | echo ta1\n", encoding="utf-8")
            (st_dir / "train.failed").write_text("1\n", encoding="utf-8")
            (st_dir / "train.rc").write_text("1\n", encoding="utf-8")
            (st_dir / "train.a1.rc").write_text("0\n", encoding="utf-8")
            (st_dir / "current").write_text("train.a1 555 2026-12-08 00:00:00 h1\n", encoding="utf-8")

            # 普通清单：queue_retry train 不得误删 train.a1.rc
            r_rt = WOPS.run_op("queue_retry", {"root": str(root), "jobs": "q.txt", "project": "pa", "names": ["train"]})
            self.assertTrue(r_rt["ok"], r_rt)
            self.assertTrue((st_dir / "train.a1.rc").exists())
            self.assertFalse((st_dir / "train.failed").exists())

            # 重新写回 train.failed 与 train.a2.rc，测试普通清单 queue_rm train 绝不删 train.a1.rc 与非共享 train.a2.rc
            (st_dir / "train.failed").write_text("1\n", encoding="utf-8")
            (st_dir / "train.rc").write_text("1\n", encoding="utf-8")
            (st_dir / "train.a2.rc").write_text("1\n", encoding="utf-8")
            r_rm_plain = WOPS.run_op("queue_rm", {
                "root": str(root), "jobs": "q.txt", "project": "pa",
                "names": ["train"], "dry_run": True,
            })
            self.assertTrue(r_rm_plain["ok"], r_rm_plain)
            self.assertEqual(sorted(r_rm_plain["cleaned_marks"]), ["train.failed", "train.rc"])

            # 共享清单：清理 train.a2.rc，但因 train.a1 在保留清单与 current 中，仍绝不碰 train.a1.rc
            r_rm_sh = WOPS.run_op("queue_rm", {
                "root": str(root), "jobs": "q.txt", "project": "pa",
                "names": ["train"], "shared": True,
            })
            self.assertTrue(r_rm_sh["ok"], r_rm_sh)
            self.assertEqual(sorted(r_rm_sh["cleaned_marks"]), ["train.a2.rc", "train.failed", "train.rc"])
            self.assertTrue((st_dir / "train.a1.rc").exists())
            self.assertFalse((st_dir / "train.a2.rc").exists())

    def test_agent_link_refuses_stale_bundle_for_dry_run_and_cascade(self):
        """回归 #871 Codex P1：旧版 Agent 未同步当前 worker_bundle 时，派发前即拒绝 dry_run / cascade_after，绝不触发远端真实删行。"""
        from labmon import agent as AG
        lk = LK.link_for({"id": "ag-old", "transport": "agent", "worker_home": "/tmp/wh"})
        with mock.patch.object(AG, "_bundle_sha", return_value="sha_new"), \
             mock.patch.object(AG, "_load_state", return_value={"meta": {"worker_sha": "sha_old"}}), \
             mock.patch.object(AG, "dispatch") as m_disp:
            for extra in ({"dry_run": True}, {"cascade_after": True}):
                with self.subTest(extra=extra):
                    with self.assertRaises(LK.LinkError) as cm:
                        lk.op("queue_rm", dict({"root": "/r", "jobs": "q.txt", "names": ["a"]}, **extra))
                    self.assertEqual(cm.exception.code, 409)
                    self.assertIn("尚未同步", cm.exception.msg)
            m_disp.assert_not_called()

        # 同步到最新 worker_sha 后正常派发
        with mock.patch.object(AG, "_bundle_sha", return_value="sha_new"), \
             mock.patch.object(AG, "_load_state", return_value={"meta": {"worker_sha": "sha_new"}}), \
             mock.patch.object(AG, "dispatch", return_value={"ok": True, "data": {"ok": True, "dry_run": True, "removed": ["a"]}}) as m_disp:
            res = lk.op("queue_rm", {"root": "/r", "jobs": "q.txt", "names": ["a"], "dry_run": True})
            self.assertTrue(res["dry_run"])
            m_disp.assert_called_once()

    def test_worker_start_rechecks_removed_job_under_list_lock(self):
        """回归 #871 Codex P1：普通队列 worker 持有旧清单快照时，queue_rm 删行并清 .failed 后，Worker.start() 在清单锁内复核发现行已不在，拒绝启动。"""
        from labmon.worker import core as WC
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "proj"
            st_dir = root / "results" / "_queue"
            lg_dir = root / "logs"
            st_dir.mkdir(parents=True)
            lg_dir.mkdir(parents=True)
            q_file = root / "q.txt"
            q_file.write_text("j_fail | echo should_not_run\nj_keep | echo keep\n", encoding="utf-8")
            (st_dir / "j_fail.failed").write_text("1\n", encoding="utf-8")

            # queue_rm 在清单锁内删掉 j_fail 并清掉 j_fail.failed
            r = WOPS.run_op("queue_rm", {"root": str(root), "jobs": "q.txt", "project": "pa", "names": ["j_fail"]})
            self.assertTrue(r["ok"], r)
            self.assertFalse((st_dir / "j_fail.failed").exists())

            # 模拟 worker 仍持旧 snapshots 调 Worker.start() 试图启动 j_fail
            w = object.__new__(WC.Worker)
            w.host = "h1"
            w.running = {}
            w.active = set()
            w.info = {"gpus": []}
            w.lane = lambda key: []
            q = {
                "key": f"{root}|q.txt", "project": "pa", "root": str(root), "jobs": "q.txt",
                "jobs_path": str(q_file), "state": str(st_dir), "logs": str(lg_dir),
                "env": "", "stop": "boundary", "shared": None,
            }
            job = {"name": "j_fail", "cmd": "echo should_not_run", "ngpu": 0, "key": f"{root}|q.txt|j_fail"}
            with mock.patch("labmon.worker.queue.reg_lock", return_value=mock.MagicMock()):
                res = w.start(q, job, ())
            self.assertIsInstance(res, tuple)
            self.assertIn("已不在清单里", res[0])
            self.assertFalse((st_dir / "current").exists())

    def test_worker_ops_only_imports_stdlib_and_sibling_worker_modules(self):
        ops_path = _WORKER_DIR / "ops.py"
        tree = ast.parse(ops_path.read_text("utf-8"), filename=str(ops_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertFalse(
                        alias.name.startswith("labmon"),
                        f"worker/ops.py 不得导入上层 labmon 模块：{alias.name}",
                    )
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if node.level > 0:
                    self.assertEqual(node.level, 1, f"worker/ops.py 不得向上级相对导入：{mod}")
                    self.assertIn(mod, ("pure", "osutil", ""), f"worker/ops.py 仅允许依赖同包 pure/osutil，发现：{mod}")
                else:
                    self.assertFalse(
                        mod.startswith("labmon"),
                        f"worker/ops.py 不得导入上层 labmon 模块：{mod}",
                    )


if __name__ == "__main__":
    unittest.main()

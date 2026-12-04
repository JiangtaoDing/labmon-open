"""/overview.json 的 lite 视图只带推演与 todo 的汇总（#603）：合成规模（40 台、每台 3 条自有清单 × 25 行，4 台池机各带 20 条共享清单 × 120 行，
30 个项目）下，管理员与普通用户两条投影路径的字节预算、汇总与全量逐条一致、lite=False 不变。字节数是确定值，不受机器快慢影响；真实规模的改前改后在 PR 正文里。"""
from __future__ import annotations

import copy
import gzip
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import fixtures  # noqa: F401  （测试环境：不发通知、不碰钥匙串）
from labmon import config as CF
from labmon import projects as PJ
from labmon import users as U

NOW = 1.79e9
NH, NPOOL, NOWN, ROWS_OWN, NSHARED, ROWS_SHARED, NPROJ = 40, 4, 3, 25, 20, 120, 30
BOSS = U.Ident("boss", "admin", frozenset(U.SCOPES), "session", "k-boss")
AMY = U.Ident("amy", "user", frozenset({"read", "project"}), "session", "k-amy")


def _lane(pid: str, root: str, queue: str, rows: int, gpus: int, shared: str | None = None) -> tuple[dict, dict]:
    """一条清单的推演车道与 todo 项：第 1 行在跑，其余按 2 小时一行排下去（worker 的 plan_lanes / list_state 写法）。"""
    jobs, names = [], []
    for k in range(rows):
        name = f"{queue.split('.')[0]}_step{k:03d}"
        t0 = NOW - 1800 if k == 0 else NOW + (k - 1) * 7200
        j = {"name": name, "t0": round(t0), "t1": round(t0 + 7200), "gpus": [k % gpus]}
        if k == 0:
            j["run"] = True
        elif k % 10 == 0:
            j["after"] = [[pid, f"{queue.split('.')[0]}_step{k - 1:03d}"]]
            j["deps"] = [[pid, f"{queue.split('.')[0]}_step{k - 1:03d}"]]
        jobs.append(j)
        names.append(name)
    ln = {"root": root, "queue": queue, "project": pid, "kind": "queue", "jobs": jobs, "stuck": None, "stuck_dep": None,
          **({"shared": shared} if shared else {})}
    td = {"project": pid, "root": root, "queue": queue, "jobs": names, "deps": {names[k]: [[pid, names[k - 1]]] for k in range(10, rows, 10)},
          "gang": {}, "held": None}
    return ln, td


def big_snap() -> dict:
    hosts = []
    for i in range(NH):
        lanes, todo = [], []
        for k in range(NOWN):
            pid = f"proj-{(i * NOWN + k) % NPROJ:02d}"
            ln, td = _lane(pid, f"/data/{pid}/exp{k}", f"jobs{k}.txt", ROWS_OWN, 8)
            lanes.append(ln)
            todo.append(td)
        if i >= NH - NPOOL:
            for s in range(NSHARED):
                pid = f"proj-{s % NPROJ:02d}"
                ln, td = _lane(pid, f"/data/{pid}/shared{s}", f"shared{s}.txt", ROWS_SHARED, 8, shared="gpu")
                lanes.append(ln)
                todo.append(td)
        hosts.append({"id": f"h{i:02d}", "label": f"主机 {i}", "worker_up": True,
                      "status": {"t": NOW, "running": [{"project": ln["project"], "name": ln["jobs"][0]["name"], "root": ln["root"], "queue": ln["queue"],
                                                        "gpus": [0]} for ln in lanes[:NOWN]],
                                 "plan": {"t": NOW, "lanes": lanes}, "todo": todo}})
    return {"generated": NOW, "hosts": hosts, "projects": [{"id": f"proj-{p:02d}", "title": f"项目 {p}"} for p in range(NPROJ)]}


def nbytes(x) -> int:
    return len(json.dumps(x, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


class LitePlanTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.td = tempfile.TemporaryDirectory()
        cls.env = mock.patch.dict(os.environ, {"LABMON_STATE": str(Path(cls.td.name) / "state"), "LABMON_HOSTS": str(Path(cls.td.name) / "hosts.toml")})
        cls.env.start()
        CF.hosts_file().write_text("".join(f'[[hosts]]\nid = "h{i:02d}"\nssh = "u@192.0.2.{i + 1}"\n\n' for i in range(NH)))
        for p in range(NPROJ):                          # 无主项目：管理员的日常工作台看得到（admin_projects）
            PJ.put_config(f"proj-{p:02d}", f'id = "proj-{p:02d}"\ntitle = "项目 {p}"\n')
        cls.snap = big_snap()

    @classmethod
    def tearDownClass(cls):
        cls.env.stop()
        cls.td.cleanup()

    def views(self):
        acc = U.Access({"proj-00", "proj-01"}, {f"h{i:02d}" for i in range(NH)}, {f"h{i:02d}" for i in range(NH)})
        return {"admin": (U.view(BOSS, self.snap, lite=True), U.view(BOSS, self.snap)),
                "user": (U.view(AMY, self.snap, acc, lite=True), U.view(AMY, self.snap, acc))}

    def test_byte_budget(self):
        """管理员 lite 视图里 plan + todo 的字节：逐行时约 1.3 MB，汇总后约 64 KiB，上限 100 KB；全包紧凑 JSON 约 83 KiB，上限 120 KB。"""
        lite, full = self.views()["admin"]
        sub = lambda v: sum(nbytes(h["status"].get("plan")) + nbytes(h["status"].get("todo")) for h in v["hosts"])   # noqa: E731
        self.assertGreater(sub(full), 1_000_000)                  # 合成规模确实是大的：lite=False 原样逐行
        self.assertLessEqual(sub(lite), 100_000, sub(lite))
        self.assertLessEqual(nbytes(lite), 120_000, nbytes(lite))
        self.assertLess(len(gzip.compress(json.dumps(lite, ensure_ascii=False).encode())), 10_000)

    def test_summary_matches_full_rows(self):
        """两条投影路径：每条车道的 end 等于全量各行最晚的 t1，jobs 只剩在跑的行且与全量的在跑行一致；todo 的 n 等于全量的行数，没有逐行任务名。"""
        for who, (lite, full) in self.views().items():
            fh = {h["id"]: h for h in full["hosts"]}
            nl = nt = 0
            for h in lite["hosts"]:
                st, fst = h["status"], fh[h["id"]]["status"]
                self.assertEqual(len(st["plan"]["lanes"]), len(fst["plan"]["lanes"]), who)
                for ln, fln in zip(st["plan"]["lanes"], fst["plan"]["lanes"]):
                    self.assertEqual(ln["end"], max(j.get("t1") or 0 for j in fln["jobs"]), who)
                    self.assertEqual(ln["jobs"], [j for j in fln["jobs"] if j.get("run")], who)
                    self.assertEqual({k: v for k, v in ln.items() if k not in ("end", "jobs")}, {k: v for k, v in fln.items() if k != "jobs"}, who)
                    nl += 1
                self.assertEqual(len(st["todo"]), len(fst["todo"]), who)
                for td, ftd in zip(st["todo"], fst["todo"]):
                    self.assertEqual(td["n"], len(ftd["jobs"]), who)
                    self.assertFalse({"jobs", "deps", "gang"} & set(td), who)
                    self.assertEqual({k: v for k, v in td.items() if k != "n"}, {k: v for k, v in ftd.items() if k not in ("jobs", "deps", "gang")}, who)
                    nt += 1
            self.assertGreater(nl, 0, who)
            self.assertGreater(nt, 0, who)
        # 普通用户路径只留本人项目（脱敏在汇总之前，汇总不放出别人的车道）
        lite, _ = self.views()["user"]
        self.assertEqual({ln["project"] for h in lite["hosts"] for ln in h["status"]["plan"]["lanes"]}, {"proj-00", "proj-01"})

    def test_full_view_and_snapshot_untouched(self):
        """lite=False（离线导出、CLI）照旧逐行；投影不改共享的 snap。"""
        orig = copy.deepcopy(self.snap)
        _, full = self.views()["admin"]
        self.assertEqual(self.snap, orig)
        self.assertEqual(full["hosts"][0]["status"]["plan"], orig["hosts"][0]["status"]["plan"])
        self.assertEqual(full["hosts"][0]["status"]["todo"], orig["hosts"][0]["status"]["todo"])


if __name__ == "__main__":
    unittest.main()

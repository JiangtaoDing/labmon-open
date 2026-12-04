"""工作台采集读用量记录的开销（#609，#511 起用量存内置 SQLite usage 表）：第二轮起只读时间窗口、去重靠唯一键不读存量、
独立机历史转送走 store.usage_index 增量索引（只读新插入的行），结果与逐行全扫一致。

合成规模缩小到单测能跑的量（12 台、其中 3 台独立机，每台 1500 行、30 天），断言的是解析行数（计数不计时），不受机器快慢影响。
按真实规模的耗时在 PR 正文里。"""
from __future__ import annotations

import json
import os
import random
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import fixtures  # noqa: F401  （测试环境）
from labmon import ephemeral as EP
from labmon import overview as O
from labmon import config as CF
from labmon import state as ST
from labmon import store as DB
from labmon.worker import pure as P

NOW = 1.79e9
PIDS = [f"proj-{c}" for c in "abcdef"]


def wrow(hid: str, k: int, t1: float, rnd: random.Random) -> dict:
    """worker usage.jsonl 的一行（fetch 带回、_keep_usage 吃的格式）。"""
    p = PIDS[k % len(PIDS)]
    dur = rnd.randint(300, 7200)
    return {"t0": round(t1 - dur), "t1": round(t1), "name": f"exp{k % 13}_s{k}", "project": p, "root": f"/data/{p}", "queue": "q.txt",
            "gpus": [f"GPU-{hid}-{k % 4}"], "rc": "0" if k % 9 else "1", "wait": round(rnd.random() * 30, 2), "gpu_util": 70.0,
            "min": round(dur / 60, 2), "est_min": round(dur / 55, 2), "tag": f"t{k % 3}", "gpu": "A100", "ram_peak": 12.5,
            "vram_peak": 20480.0, "cores_peak": 3.2, "kind": "queue", "cpus": 4}


class Count:
    """数解析了多少行 JSON（state、worker.pure、store 里的 json.loads 与 parse_rows 都算）。"""

    def __init__(self):
        self.n = 0
        real = json

        class J:
            def __getattr__(_, k):
                return getattr(real, k)

            @staticmethod
            def loads(*a, **k):
                self.n += 1
                return real.loads(*a, **k)

        pr = ST.parse_rows

        def parse_rows(text):
            out = pr(text)
            self.n += len(out)
            return out

        self._p = [mock.patch.object(ST, "json", J()), mock.patch.object(P, "json", J()), mock.patch.object(DB, "json", J()),
                   mock.patch.object(ST, "parse_rows", parse_rows)]

    def __enter__(self):
        for p in self._p:
            p.start()
        return self

    def __exit__(self, *a):
        for p in self._p:
            p.stop()


def all_rows() -> list[tuple[str, dict]]:
    """直接读整张 usage 表（不经被测代码），按插入次序。"""
    conn = sqlite3.connect(str(DB.db_path()))
    try:
        return [(h, json.loads(p)) for h, p in conn.execute("SELECT host, payload FROM usage ORDER BY id")]
    finally:
        conn.close()


def full_query(**kw) -> list[tuple[str, dict]]:
    """改前的读法：整张逐行读再在 Python 里筛（occupancy、sched_view 用到的几个条件）。"""
    hosts, since_t, since_s, skip = kw.get("hosts"), kw.get("since_t"), kw.get("since_s"), kw.get("exclude_project")
    if kw.get("host") is not None:
        hosts = [kw["host"]]
    out = []
    for h, r in all_rows():
        if hosts is not None and h not in hosts:
            continue
        if since_t is not None and r["t"] < since_t:
            continue
        if since_s is not None and r["s"] < since_s:
            continue
        if skip is not None and r.get("p") == skip:
            continue
        if kw.get("require_wait") and r.get("wait") is None:
            continue
        out.append((h, r))
    return out


def ref_pick(hid: str, target: set, t: float) -> list[tuple[str, dict]]:
    """改前 _hist_payload 的挑法：别的主机整份逐行读，按结束时刻从新到旧、每类最近 RATIO_N 条、合计封顶。"""
    cands = [(s, r) for s, r in all_rows() if s != hid
             if r.get("p") in target and (r.get("t") or 0) >= t - O.USAGE_KEEP_S and any(r.get(k) is not None for k in O.HIST_ROW_KEYS)]
    cands.sort(key=lambda x: (-(x[1].get("t") or 0), x[0]))
    counts, out = {}, []
    for s, r in cands:
        key = O._hist_key(r)
        if counts.get(key, 0) >= O.RATIO_N:
            continue
        counts[key] = counts.get(key, 0) + 1
        out.append((s, r))
        if len(out) >= O.HIST_SHARED_MAX:
            break
    return out


class UsageReadsTest(unittest.TestCase):
    NC, NS, NR = 9, 3, 1500

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        d = Path(self.td.name)
        self.hids = [f"c{i:02d}" for i in range(self.NC)] + [f"s{i:02d}" for i in range(self.NS)]
        (d / "hosts.toml").write_text("\n".join(
            f'[[hosts]]\nid = "{h}"\nssh = "u@192.0.2.{i + 1}"\n' + ('standalone = true\nplatform_kind = "other"\n' if h[0] == "s" else "")
            for i, h in enumerate(self.hids)))
        env = mock.patch.dict(os.environ, {"LABMON_STATE": str(d / "state"), "LABMON_HOSTS": str(d / "hosts.toml")})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self.td.cleanup)
        DB.close_all()
        self.addCleanup(DB.close_all)
        self.rnd = random.Random(7)
        self.w = {}
        for h in self.hids:                     # 经真实 _keep_usage 落盘 30 天
            self.w[h] = [wrow(h, k, NOW - 30 * 86400 + (k + 1) * (30 * 86400 - 3600) / self.NR, self.rnd) for k in range(self.NR)]
            O._keep_usage(ST.state_dir(), h, self.w[h], NOW, self.idx(h))
        DB.close_all()                          # 当作看板刚启动
        self.cfg = {h["id"]: h for h in CF.all_hosts()}
        self.hosts = [{"id": h, "standalone": h[0] == "s", "status": {
            "t": NOW, "info": {"gpus": [{"uuid": f"GPU-{h}-{g}", "i": g} for g in range(4)]}, "running": [], "waiting": [], "plan": {"lanes": []},
            "share": {"use": {p: 1.0 for p in PIDS}, "weight": {}, "run": [], "wait_cap_min": 60, "half_life_h": 24}}} for h in self.hids]
        self.projects = [{"id": p, "lanes": []} for p in PIDS]

    def idx(self, h):
        return {f"GPU-{h}-{g}": g for g in range(4)}

    def one_round(self, t: float, new: dict | None = None) -> tuple:
        """一轮采集里读用量的几处：各台带回最后 60 行（new 里的主机多一行新的）、时间线占用、调度卡、独立机历史转送。"""
        for h in self.hids:
            if h in (new or {}):
                self.w[h].append(new[h])
            O._keep_usage(ST.state_dir(), h, self.w[h][-60:], t, self.idx(h))
        occ = O.occupancy(self.hosts, self.projects, t - O.KEEP_S)
        sv = O.sched_view(self.hosts, self.projects, t, {"weight": {}}, {p: None for p in PIDS}, pool_map={}, fcfg={})
        hp = {h: O._hist_payload(self.cfg[h], self.projects, t, {}) for h in self.hids if h[0] == "s"}
        return occ, sv, hp

    def check_same(self, t: float, got: tuple) -> None:
        occ, sv, hp = got
        with mock.patch.object(DB, "query_usage", full_query):
            self.assertEqual(occ, O.occupancy(self.hosts, self.projects, t - O.KEEP_S))
            self.assertEqual(sv, O.sched_view(self.hosts, self.projects, t, {"weight": {}}, {p: None for p in PIDS}, pool_map={}, fcfg={}))
        for h, pay in hp.items():
            ref = ref_pick(h, set(PIDS), t)
            self.assertEqual([(r["host"], r["t1"], r["name"]) for r in pay["rows"]],
                             sorted(((s, r["t"], r["n"]) for s, r in ref), key=lambda x: (x[1], x[0], x[2])))
            self.assertEqual(len(pay["rows"]), O.HIST_SHARED_MAX)

    def test_second_round_reads_window_only(self):
        t1 = NOW + 60
        self.check_same(t1, self.one_round(t1))
        t2 = t1 + 60
        new = {"c03": wrow("c03", self.NR + 1, t2 - 10, self.rnd)}
        with Count() as c:
            got = self.one_round(t2, new)
        n = len(self.hids)
        # 改前（JSONL）一轮：_keep_usage、占用、调度卡各读全部 + 每台独立机读别的全部 = 3 × 18000 + 3 × 16500 ≈ 10.4 万行
        # 改后：去重靠唯一键不读；占用读 7 天窗口、调度卡读 1 天窗口；转送只读新插入的 1 行与选中的 3 × 300 行，约 7 千行
        bound = n * (self.NR * 8 // 30) + n * (self.NR * 2 // 30) + self.NS * O.HIST_SHARED_MAX + 10
        self.assertLessEqual(c.n, bound, c.n)
        self.check_same(t2, got)
        with Count() as c:                      # 输入没变的一轮：去重不读存量，转送只取回选中的行
            O._keep_usage(ST.state_dir(), "c03", self.w["c03"][-60:], t2, self.idx("c03"))
            for h in self.hids:
                if h[0] == "s":
                    O._hist_payload(self.cfg[h], self.projects, t2, {})
        self.assertLessEqual(c.n, self.NS * O.HIST_SHARED_MAX, c.n)

    def test_hist_index_follows_append_trim_and_delete(self):
        """转送索引：插入只读新行、保留期修剪不重建、按键删行（重连修正）从头建、取回前行被删就重建再挑；挑出来的始终与逐行全扫一致，只给本机 target 的项目。"""
        def same(hid, target, t, count=None):
            with (count or mock.MagicMock()):
                got = O._hist_pick(hid, target, t)
            self.assertEqual([(s, r["t"], r["n"]) for s, r in got], [(s, r["t"], r["n"]) for s, r in ref_pick(hid, target, t)])
            self.assertTrue(all(r["p"] in target for _, r in got))
        same("s00", {"proj-a"}, NOW)
        same("s01", {"proj-b", "proj-c"}, NOW)
        # 插入：新行进得来，别的不重读
        rows = [wrow("c01", self.NR + k, NOW + k, self.rnd) for k in range(1, 30)]
        O._keep_usage(ST.state_dir(), "c01", rows, NOW + 40, self.idx("c01"))
        c = Count()
        same("s00", {"proj-a"}, NOW + 40, c)
        self.assertLessEqual(c.n, 29 + O.HIST_SHARED_MAX, c.n)    # 只读插入的 29 行与选中的行
        # 保留期修剪（3 天后，最早的行被删）：索引照用，不整表重读
        late = NOW + 3 * 86400
        O._keep_usage(ST.state_dir(), "c02", [wrow("c02", self.NR + 99, late, self.rnd)], late, self.idx("c02"))
        c = Count()
        same("s00", {"proj-a", "proj-d"}, late, c)
        self.assertLessEqual(c.n, 1 + O.HIST_SHARED_MAX, c.n)
        # 按键删了中间的行（临时主机重连修正）：从头建
        x = self.w["c03"][-1]
        EP._drop_usage_rows("c03", {(round(x["t0"]), x["name"], x["root"], x["queue"])})
        same("s00", {"proj-a", "proj-b", "proj-c", "proj-d"}, late)
        # 选完、取回之前选中的行被删了：重建再挑一次
        real = DB.usage_rows_by_id
        swapped: list = []

        def drop_then_read(ids):
            ids = list(ids)
            if not swapped:
                swapped.append(1)
                conn = sqlite3.connect(str(DB.db_path()))
                conn.execute(f"DELETE FROM usage WHERE id = {min(ids)}")
                conn.commit()
                conn.close()
            return real(ids)
        with mock.patch.object(DB, "usage_rows_by_id", drop_then_read):
            got = O._hist_pick("s02", set(PIDS), late)
        self.assertTrue(swapped)
        self.assertEqual([(s, r["t"], r["n"]) for s, r in got], [(s, r["t"], r["n"]) for s, r in ref_pick("s02", set(PIDS), late)])

    def test_hist_index_drops_expired_kinds(self):
        """长驻看板只追加、按保留期修剪时，转送索引里过期的类按保留期淘汰，不随历史上出现过的类数无界增长（#625 Codex 意见）。"""
        h, t = "c08", NOW
        for k in range(4):                      # 隔一个保留期来一类新 tag：表里只剩最近的，索引也只该留最近的
            t += O.USAGE_KEEP_S + 86400
            r = dict(wrow(h, self.NR + 500 + k, t - 60, self.rnd), tag=f"w{k}", project="proj-a")
            O._keep_usage(ST.state_dir(), h, [r], t, self.idx(h))
            got = O._hist_pick("s00", {"proj-a"}, t)
            self.assertEqual([(s, x["t"], x["n"]) for s, x in got], [(s, x["t"], x["n"]) for s, x in ref_pick("s00", {"proj-a"}, t)])
            groups, flat = DB._UIDX["hist"][2][:2]
            cut = t - O.USAGE_KEEP_S
            self.assertEqual(list(groups), [(h, O._hist_key({"p": "proj-a", "tag": f"w{k}", "n": r["name"], "gpu": r["gpu"]}))])
            self.assertTrue(all(-nt >= cut for lst in flat.values() for nt, _, _ in lst))
            self.assertEqual(sorted(flat), [(h, "proj-a")])

    def test_window_complete_when_late_row_is_older(self):
        """临时主机补报的行可以比前面写进来的早（插入不按 t 有序）：窗口照样读全，去重照样认得出。"""
        h = "c06"
        late = wrow(h, self.NR + 7, NOW - 10 * 86400, self.rnd)
        O._keep_usage(ST.state_dir(), h, [late], NOW, self.idx(h))
        for since in (NOW - 7 * 86400, NOW - 11 * 86400, NOW - 86400):
            self.assertEqual(DB.query_usage(hosts=[h], since_t=since), full_query(hosts=[h], since_t=since))
        n = len(DB.query_usage(host=h))
        DB.close_all()
        O._keep_usage(ST.state_dir(), h, self.w[h][-60:] + [late], NOW + 60, self.idx(h))
        self.assertEqual(len(DB.query_usage(host=h)), n)

    def test_keep_usage_no_dup_over_many_batches(self):
        """连着收几百批（每批与上一批大半重叠）后一行不重复。"""
        h = "c07"
        t = NOW
        for k in range(300):
            t += 600
            self.w[h].append(wrow(h, self.NR + 100 + k, t - 5, self.rnd))
            O._keep_usage(ST.state_dir(), h, self.w[h][-60:], t, self.idx(h))
        rows = [r for _, r in DB.query_usage(host=h)]
        self.assertEqual(len(rows), len({(r["s"], r["n"]) for r in rows}))

    def test_keep_usage_dedup_after_drop(self):
        """临时主机误结转后删行：删掉的那行再来能补上，没删的不重复。"""
        h = "c05"
        r = self.w[h][-1]
        O._keep_usage(ST.state_dir(), h, self.w[h][-60:], NOW, self.idx(h))
        key = (r["t0"], r["name"], r["root"], r["queue"])
        EP._drop_usage_rows(h, {key})
        self.assertEqual(len(DB.query_usage(host=h)), self.NR - 1)
        O._keep_usage(ST.state_dir(), h, self.w[h][-60:], NOW, self.idx(h))
        rows = [x for _, x in DB.query_usage(host=h)]
        self.assertEqual(len(rows), self.NR)
        self.assertEqual(sum(1 for x in rows if (x["s"], x["n"]) == (r["t0"], r["name"])), 1)


if __name__ == "__main__":
    unittest.main()

"""工作台采集读用量记录的开销（#609）：第二轮起只读时间窗口、去重集合与独立机历史转送按文件签名复用，结果与逐行全扫一致。

合成规模缩小到单测能跑的量（12 台、其中 3 台独立机，每台 1500 行、30 天），断言的是解析行数（计数不计时），不受机器快慢影响。
按真实规模（50 台 × 3000 行）的耗时在 PR #609 正文里。"""
from __future__ import annotations

import json
import os
import random
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import fixtures  # noqa: F401  （测试环境）
from labmon import ephemeral as EP
from labmon import overview as O
from labmon import config as CF
from labmon import state as ST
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
    """数 state 里解析了多少行 JSONL（json.loads 与 parse_rows 都算）。"""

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

        self._p = [mock.patch.object(ST, "json", J()), mock.patch.object(P, "json", J()), mock.patch.object(ST, "parse_rows", parse_rows)]

    def __enter__(self):
        for p in self._p:
            p.start()
        return self

    def __exit__(self, *a):
        for p in self._p:
            p.stop()


def full_since(hid: str, since: float) -> list[dict]:
    """改前的读法：整份逐行读再按 t 筛。"""
    return [r for r in ST.iter_rows(ST.usage_file(hid)) if r.get("t", 0) >= since]


def ref_pick(hid: str, target: set, t: float) -> list[tuple[str, dict]]:
    """改前 _hist_payload 的挑法：别的主机整份逐行读，按结束时刻从新到旧、每类最近 RATIO_N 条、合计封顶。"""
    cands = [(s, r) for s in ST.usage_hosts() if s != hid for r in ST.iter_rows(ST.usage_file(s))
             if r.get("p") in target and (r.get("t") or 0) >= t - O.USAGE_KEEP_S and any(r.get(k) is not None for k in O.HIST_ROW_KEYS)]
    cands.sort(key=lambda x: -(x[1].get("t") or 0))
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
        for c in (ST._JIDX, O._USAGE_SEEN):
            c.clear()
            self.addCleanup(c.clear)
        self.rnd = random.Random(7)
        self.w = {}
        for h in self.hids:                     # 经真实 _keep_usage 落盘 30 天
            self.w[h] = [wrow(h, k, NOW - 30 * 86400 + (k + 1) * (30 * 86400 - 3600) / self.NR, self.rnd) for k in range(self.NR)]
            O._keep_usage(ST.state_dir(), h, self.w[h], NOW, self.idx(h))
        O._USAGE_SEEN.clear()                   # 当作看板刚启动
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
        with mock.patch.object(O, "usage_since", full_since):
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
        n, blk = len(self.hids), 160            # 一个 64 KiB 读块约 150 行
        # 改前一轮：_keep_usage、占用、调度卡各读全部 + 每台独立机读别的全部 = 3 × 18000 + 3 × 16500 ≈ 10.4 万行
        # 改后：占用 7 天窗口加 1 天乱序余量与一个读块、调度卡 1 天窗口加余量与一个读块、转送只读新追加的 1 行与选中的 3 × 300 行，约 1 万行
        bound = n * (self.NR * 8 // 30 + blk) + n * (self.NR * 2 // 30 + blk) + self.NS * O.HIST_SHARED_MAX + 10
        self.assertLessEqual(c.n, bound, c.n)
        self.check_same(t2, got)
        with Count() as c:                      # 输入没变的一轮：去重与转送都不读整份
            O._keep_usage(ST.state_dir(), "c03", self.w["c03"][-60:], t2, self.idx("c03"))
            for h in self.hids:
                if h[0] == "s":
                    O._hist_payload(self.cfg[h], self.projects, t2, {})
        self.assertLessEqual(c.n, self.NS * O.HIST_SHARED_MAX, c.n)

    def test_hist_index_follows_append_trim_and_rewrite(self):
        """转送索引：追加只读新行、整理重写（inode 变了）从头读、读回时文件刚被换掉就重建；挑出来的始终与逐行全扫一致，只给本机 target 的项目。"""
        def same(hid, target, t, count=None):
            with ST.JSONL_INDEX_LOCK, (count or mock.MagicMock()):
                got = O._hist_pick(hid, target, t)
            self.assertEqual([(s, r["t"], r["n"]) for s, r in got], [(s, r["t"], r["n"]) for s, r in ref_pick(hid, target, t)])
            self.assertTrue(all(r["p"] in target for _, r in got))
        same("s00", {"proj-a"}, NOW)
        same("s01", {"proj-b", "proj-c"}, NOW)
        # 追加：新行进得来，别的不重读
        rows = [wrow("c01", self.NR + k, NOW + k, self.rnd) for k in range(1, 30)]
        O._keep_usage(ST.state_dir(), "c01", rows, NOW + 40, self.idx("c01"))
        c = Count()
        same("s00", {"proj-a"}, NOW + 40, c)
        self.assertLessEqual(c.n, 29 + O.HIST_SHARED_MAX, c.n)    # 只读追加的 29 行与选中的行
        # 整理：首行早于保留期一天以上时 append_row 覆盖重写（新 inode）
        late = NOW + 3 * 86400
        O._keep_usage(ST.state_dir(), "c02", [wrow("c02", self.NR + 99, late, self.rnd)], late, self.idx("c02"))
        same("s00", {"proj-a", "proj-d"}, late)
        # 选完、读回之前文件被换掉（偏移失效）：重建再挑一次
        f = ST.usage_file("c04")
        real = O.jsonl_at

        def swap_then_read(path, offs, expect_ino=None):
            if path == f and not swapped:
                swapped.append(1)
                kept = list(ST.iter_rows(f))[100:]
                ST.write_atomic(f, "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in kept))
            return real(path, offs, expect_ino)
        swapped: list = []
        with mock.patch.object(O, "jsonl_at", swap_then_read):
            same("s02", set(PIDS), late)
        self.assertTrue(swapped)

    def test_window_complete_when_late_row_is_older(self):
        """临时主机补报的行可以比文件里前面的早（不按 t 有序）：窗口照样读全，去重照样认得出。"""
        h = "c06"
        late = wrow(h, self.NR + 7, NOW - 10 * 86400, self.rnd)
        O._keep_usage(ST.state_dir(), h, [late], NOW, self.idx(h))
        for since in (NOW - 7 * 86400, NOW - 11 * 86400, NOW - 86400):
            self.assertEqual(O.usage_since(h, since), full_since(h, since))
        n = len(list(ST.iter_rows(ST.usage_file(h))))
        O._USAGE_SEEN.clear()
        O._keep_usage(ST.state_dir(), h, self.w[h][-60:] + [late], NOW + 60, self.idx(h))
        self.assertEqual(len(list(ST.iter_rows(ST.usage_file(h)))), n)

    def test_keep_usage_seen_cache_bounded_by_batch(self):
        """去重缓存只记上一批，不随文件累积：连着收几百批后条目数仍不超过一批。"""
        h = "c07"
        t = NOW
        for k in range(300):
            t += 600
            self.w[h].append(wrow(h, self.NR + 100 + k, t - 5, self.rnd))
            O._keep_usage(ST.state_dir(), h, self.w[h][-60:], t, self.idx(h))
        self.assertLessEqual(len(O._USAGE_SEEN[str(ST.usage_file(h))][1]), 60)
        rows = list(ST.iter_rows(ST.usage_file(h)))
        self.assertEqual(len(rows), len({(r["s"], r["n"]) for r in rows}))

    def test_keep_usage_dedup_cache_follows_rewrite(self):
        """去重集合按签名复用：别处改写了文件（临时主机误结转后删行）就重建，删掉的那行再来能补上，没删的不重复。"""
        h = "c05"
        r = self.w[h][-1]
        O._keep_usage(ST.state_dir(), h, self.w[h][-60:], NOW, self.idx(h))
        key = (r["t0"], r["name"], r["root"], r["queue"])
        EP._drop_usage_rows(h, {key})
        O._keep_usage(ST.state_dir(), h, self.w[h][-60:], NOW, self.idx(h))
        rows = list(ST.iter_rows(ST.usage_file(h)))
        self.assertEqual(len(rows), self.NR)
        self.assertEqual(sum(1 for x in rows if (x["s"], x["n"]) == (r["t0"], r["name"])), 1)


if __name__ == "__main__":
    unittest.main()

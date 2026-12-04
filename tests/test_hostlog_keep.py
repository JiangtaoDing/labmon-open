"""hostlog 只追加、一天整理一次（#610）：2 万行的 hostlog 连续 10 轮各来 1 条新事件，只追加，整理（覆盖重写）只在跨过保留期那一轮做一次；
去重与 30 天修剪的结果与逐行全读的做法一致。断言的是写入次数与解析行数（计数不计时）；真实规模的耗时在 PR 正文里。"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import fixtures  # noqa: F401  （测试环境）
from labmon import overview as O
from labmon import state as ST
from labmon.worker import pure as P

NOW = 1.79e9
NR = 20000


def canon(r: dict) -> str:
    return json.dumps(r, ensure_ascii=False, sort_keys=True)


class Count:
    """数 JSONL 解析了多少行（state 与 worker.pure 里的 json.loads、parse_rows 都算）与整份覆盖写了几次。"""

    def __init__(self):
        self.n, self.writes = 0, 0
        real, me = json, self

        class J:
            def __getattr__(_, k):
                return getattr(real, k)

            @staticmethod
            def loads(*a, **k):
                me.n += 1
                return real.loads(*a, **k)

        pr, wa = ST.parse_rows, ST.write_atomic

        def parse_rows(text):
            out = pr(text)
            me.n += len(out)
            return out

        def write_atomic(*a, **k):
            me.writes += 1
            return wa(*a, **k)

        self._p = [mock.patch.object(ST, "json", J()), mock.patch.object(P, "json", J()), mock.patch.object(ST, "parse_rows", parse_rows),
                   mock.patch.object(ST, "write_atomic", write_atomic), mock.patch.object(O, "write_atomic", write_atomic)]

    def __enter__(self):
        for p in self._p:
            p.start()
        return self

    def __exit__(self, *a):
        for p in self._p:
            p.stop()


class HostlogKeepTest(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        env = mock.patch.dict(os.environ, {"LABMON_STATE": str(Path(td.name) / "state")})
        env.start()
        self.addCleanup(env.stop)
        for c in (ST._JIDX, O._LOG_SEEN):
            c.clear()
            self.addCleanup(c.clear)
        self.sd = ST.state_dir()
        self.f = self.sd / "hostlog" / "h1.jsonl"
        self.f.parent.mkdir(parents=True)
        # 首行在“保留期 + 1 天”整理线前 5 轮多一点：第 5 轮跨过整理线
        t0 = NOW - O.LOG_KEEP_S - 86400 + 5 * 60 - 30
        self.ev = [{"t": round(t0 + k * (NOW - t0) / NR, 3), "kind": "wait", "msg": f"等显存 j{k % 50}"} for k in range(NR)]
        self.f.write_text("".join(canon(e) + "\n" for e in self.ev))

    def test_append_only_and_trim_once(self):
        O._keep_log(self.sd, "h1", self.ev[-100:], NOW)          # 看板刚启动的第一轮：建索引
        self.assertEqual(len(self.f.read_text().splitlines()), NR)
        per_round = []
        for r in range(1, 11):
            t = NOW + 60 * r
            self.ev.append({"t": t - 5, "kind": "wait", "msg": f"新事件 {r}"})
            self.ev.append({"t": t - 4, "kind": "start", "msg": "起止不存"})
            size = self.f.stat().st_size
            with Count() as c:
                O._keep_log(self.sd, "h1", self.ev[-100:], t)
            per_round.append((c.writes, c.n))
            if c.writes == 0:                                     # 只追加：文件只多了这一行
                self.assertEqual(self.f.stat().st_size - size, len(json.dumps(self.ev[-2], ensure_ascii=False).encode()) + 1)
        self.assertEqual([w for w, _ in per_round], [0, 0, 0, 0, 1, 0, 0, 0, 0, 0], per_round)
        # 只解析刚追加的几行（改前每轮整份 2 万行）；整理那轮整份读一次，下一轮文件换了 inode、索引从头建一次（一天一次）
        self.assertTrue(all(n <= 5 for i, (w, n) in enumerate(per_round) if i not in (4, 5)), per_round)
        # 结果：没有重复、起止事件不存、整理那一轮 30 天前的去掉了，其余一条不少
        rows = ST.load_rows(self.f)
        self.assertEqual(len(rows), len({canon(r) for r in rows}))
        t_trim = NOW + 60 * 5
        want = [canon(e) for e in self.ev if e["kind"] not in O.LOG_SKIP and e["t"] >= t_trim - O.LOG_KEEP_S]
        self.assertEqual(sorted(canon(r) for r in rows), sorted(want))

    def test_replayed_old_events_not_duplicated(self):
        """Agent 重放、worker 重启后带回的旧事件（文件中段的、与文件顺序不一致的）照样认得出；文件里没有的旧事件补上。"""
        O._keep_log(self.sd, "h1", self.ev[-100:], NOW)
        mid = self.ev[NR // 2: NR // 2 + 50]
        gap = {"t": self.ev[NR // 3]["t"] + 0.5, "kind": "wait", "msg": "中间漏掉的一条"}
        O._keep_log(self.sd, "h1", self.ev[-100:] + mid + [gap] + self.ev[:3], NOW + 60)
        rows = ST.load_rows(self.f)
        self.assertEqual(len(rows), NR + 1)
        self.assertEqual(len(rows), len({canon(r) for r in rows}))
        O._LOG_SEEN.clear()                                       # 看板重启：缓存没了也一样
        O._keep_log(self.sd, "h1", self.ev[-100:] + mid + [gap], NOW + 120)
        self.assertEqual(len(ST.load_rows(self.f)), NR + 1)


if __name__ == "__main__":
    unittest.main()

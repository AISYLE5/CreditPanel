"""缓存的世代计数语义。

世代计数那几条是最容易被"顺手简化"掉的：没有它，一次在领取之前发出的读请求
会把领取之前的状态写进缓存，页面在 TTL 内一直显示"待领取"，而按钮点下去
必然失败。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from creditpanel.core.cache import GenerationCache
from creditpanel.core.daycache import DiskDayCache


class TestGenerationCache(unittest.TestCase):
    def _loader(self, calls):
        def load(name):
            calls.append(name)
            return {"name": name}
        return load

    def test_loader_runs_once_within_ttl(self):
        calls = []
        cache = GenerationCache(ttl=10, keys=["minimax", "trae"])
        first = cache.snapshot(self._loader(calls))
        second = cache.snapshot(self._loader(calls))
        self.assertEqual(sorted(calls), ["minimax", "trae"], "第二次应当全部命中缓存")
        self.assertEqual(first, second)

    def test_one_key_failure_does_not_drop_the_other(self):
        """一个 provider 失败时，健康那个的缓存不能被牵连重算。"""
        calls = []

        def load(name):
            calls.append(name)
            if name == "trae":
                return {"name": name, "state": "error"}
            return {"name": name, "state": "ready"}

        cache = GenerationCache(ttl=10, keys=["minimax", "trae"])
        cache.snapshot(load)
        calls.clear()
        result = cache.snapshot(load)
        self.assertEqual(calls, [], "两个都在 TTL 内，不应重算")
        self.assertEqual(result["minimax"]["state"], "ready")

    def test_force_bypasses_cache(self):
        calls = []
        cache = GenerationCache(ttl=10, keys=["minimax"])
        cache.snapshot(self._loader(calls))
        calls.clear()
        cache.snapshot(self._loader(calls), force=True)
        self.assertEqual(calls, ["minimax"])

    def test_invalidate_discards_inflight_result(self):
        """取数期间发生领取：这份结果不能写回缓存。"""
        cache = GenerationCache(ttl=10, keys=["minimax"])

        def load(name):
            cache.invalidate()      # 模拟取数期间别人领了签到
            return {"name": name, "state": "ready"}

        cache.snapshot(load)
        # 世代已经变了，所以这次结果没被写入；下一次必须重新取数。
        calls = []
        cache.snapshot(self._loader(calls))
        self.assertEqual(calls, ["minimax"])


class TestDiskDayCacheBatching(unittest.TestCase):
    """批量写入与附带事实。

    逐天 `put()` 会把同一个文件完整重写一次；一次取数动辄 30 天，那是 30 次
    10MB 级别的序列化，实测 9.2 秒。这两条测试守的就是「一次取数只落一次盘」
    与「最早数据日能跨进程复用」。
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_put_many_saves_once(self):
        cache = DiskDayCache("acct", directory=self.dir)
        saves = []
        original = cache._save

        def counting_save():
            saves.append(1)
            original()

        cache._save = counting_save
        cache.put_many({f"2026-01-{d:02d}": ([{"credit": d}], d) for d in range(1, 31)})
        self.assertEqual(len(saves), 1, "整段区间只该落一次盘")
        self.assertEqual(len(cache.get("2026-01-30")[0]), 1)

    def test_put_many_is_a_noop_when_empty(self):
        cache = DiskDayCache("acct", directory=self.dir)
        saves = []
        cache._save = lambda: saves.append(1)
        cache.put_many({})
        self.assertEqual(saves, [], "没有新数据就不该写盘")

    def test_put_many_survives_a_reload(self):
        cache = DiskDayCache("acct", directory=self.dir)
        cache.put_many({"2026-01-01": ([{"credit": 1}], 1), "2026-01-02": ([], 0)})
        reopened = DiskDayCache("acct", directory=self.dir)
        self.assertEqual(reopened.get("2026-01-01")[0], [{"credit": 1}])
        self.assertEqual(reopened.get("2026-01-02"), ([], 0))

    def test_meta_survives_a_reload(self):
        cache = DiskDayCache("acct", directory=self.dir)
        cache.put_many({"2026-01-01": ([], 0)})
        cache.meta_put("earliest", {"day": "2025-08-23", "at": 1.0})
        reopened = DiskDayCache("acct", directory=self.dir)
        self.assertEqual(reopened.meta_get("earliest")["day"], "2025-08-23")

    def test_meta_get_on_a_missing_file_is_none(self):
        self.assertIsNone(DiskDayCache("nothing", directory=self.dir).meta_get("earliest"))


if __name__ == "__main__":
    unittest.main(verbosity=2)

"""WorkBuddy 的纯函数：聚合分桶、包名修复。"""

from __future__ import annotations

import unittest
from datetime import date

from creditpanel.domain.providers.workbuddy import aggregate


def _record(ts, credit, model="m1"):
    return {"requestTime": ts, "credit": credit, "model": model}


class TestDecodeName(unittest.TestCase):
    def test_repairs_latin1_mojibake(self):
        broken = "积分包".encode("utf-8").decode("latin-1")
        self.assertEqual(aggregate._decode_name(broken), "积分包")

    def test_plain_ascii_is_untouched(self):
        self.assertEqual(aggregate._decode_name("Basic Plan"), "Basic Plan")

    def test_non_string_returns_none(self):
        self.assertIsNone(aggregate._decode_name(None))
        self.assertIsNone(aggregate._decode_name(123))


class TestSentinelExpiry(unittest.TestCase):
    def test_far_future_year_is_a_sentinel(self):
        year = date.today().year + 8
        self.assertTrue(aggregate._is_sentinel_expiry(f"{year}-01-01 00:00:00"))

    def test_near_date_is_not(self):
        self.assertFalse(aggregate._is_sentinel_expiry("2026-12-31 00:00:00"))

    def test_garbage_is_not(self):
        self.assertFalse(aggregate._is_sentinel_expiry("nope"))


class TestNum(unittest.TestCase):
    def test_coerces_strings_and_falls_back_to_zero(self):
        self.assertEqual(aggregate._num("1.5"), 1.5)
        self.assertEqual(aggregate._num(None), 0.0)
        self.assertEqual(aggregate._num("x"), 0.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)

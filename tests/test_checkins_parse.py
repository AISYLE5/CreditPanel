"""免费额度类账号的解析逻辑：时间单位、批次汇总、鉴权码判定。"""

from __future__ import annotations

import unittest

from creditpanel.domain.providers import base
from creditpanel.domain.providers.trae import TraeCheckin


class TestTimeHelpers(unittest.TestCase):
    def test_local_ts_keeps_minute_resolution(self):
        # 2026-01-01 00:00 UTC 在本地时区的某一分钟
        text = base._local_ts(1_767_225_600_000)
        self.assertIsNotNone(text)
        self.assertEqual(len(text), 16, "YYYY-MM-DD HH:MM")
        self.assertNotIn("T", text)

    def test_local_ts_rejects_unusable_input(self):
        for value in (None, 0, -1, "x"):
            self.assertIsNone(base._local_ts(value))

    def test_iso_returns_none_for_missing(self):
        self.assertIsNone(base._iso(None))
        self.assertIsNone(base._iso(0))

    def test_days_left_rounds_up(self):
        # 一天多一点之后到期 -> 2 天
        soon = base._now_ms() + 86_400_000 + 3_600_000
        self.assertEqual(base._days_left(soon), 2)

    def test_days_left_is_negative_for_past(self):
        self.assertLess(base._days_left(base._now_ms() - 86_400_000), 0)


class TestExpirySummary(unittest.TestCase):
    def test_only_grants_with_balance_count(self):
        lots = [
            {"remain": 10.0, "days": 3, "expireAt": "2026-12-01 00:00"},
            {"remain": 0.0, "days": 1, "expireAt": "2026-11-30 00:00"},   # 已用完
            {"remain": 5.0, "days": 40, "expireAt": "2027-01-10 00:00"},
        ]
        summary = base._expiry_summary(lots)
        self.assertEqual(summary["nextExpiry"], "2026-12-01 00:00")
        self.assertEqual(summary["within7"], 10.0, "已用完的批次不算在风险里")
        self.assertEqual(summary["within30"], 10.0)

    def test_no_grants(self):
        summary = base._expiry_summary([])
        self.assertIsNone(summary["nextExpiry"])
        self.assertEqual(summary["within7"], 0.0)

    def test_expired_grants_are_excluded(self):
        lots = [{"remain": 9.0, "days": -3, "expireAt": "2026-01-01 00:00"}]
        summary = base._expiry_summary(lots)
        self.assertIsNone(summary["nextExpiry"])


class TestSquashTotal(unittest.TestCase):
    def test_sums_the_three_figures(self):
        lots = [
            {"remain": 1.5, "total": 10.0, "used": 8.5},
            {"remain": 2.5, "total": 5.0, "used": 2.5},
        ]
        totals = base._squash_total(lots)
        self.assertEqual(totals["remain"], 4.0)
        self.assertEqual(totals["granted"], 15.0)
        self.assertEqual(totals["used"], 11.0)


class TestTraeAuthRejected(unittest.TestCase):
    def test_code_1001_is_a_rejection(self):
        self.assertTrue(base._trae_auth_rejected({"code": 1001}))

    def test_english_message_is_a_rejection(self):
        self.assertTrue(
            base._trae_auth_rejected({"code": 1002, "message": "not able to authenticate you"})
        )

    def test_zero_code_is_not_a_rejection(self):
        self.assertFalse(base._trae_auth_rejected({"code": 0}))

    def test_other_codes_are_genuine_answers(self):
        self.assertFalse(base._trae_auth_rejected({"code": 9095}))

    def test_missing_code_is_not_a_rejection(self):
        self.assertFalse(base._trae_auth_rejected({}))


class TestTraeEpoch(unittest.TestCase):
    def test_seconds_are_detected_by_magnitude(self):
        self.assertEqual(TraeCheckin._epoch_ms(1_700_000_000), 1_700_000_000_000)

    def test_milliseconds_are_kept(self):
        self.assertEqual(TraeCheckin._epoch_ms(1_700_000_000_000), 1_700_000_000_000)

    def test_unusable_values(self):
        for value in (None, 0, -5, "x"):
            self.assertIsNone(TraeCheckin._epoch_ms(value))


if __name__ == "__main__":
    unittest.main(verbosity=2)

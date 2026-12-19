"""窗口取数：分块、超限二分、跨日去重。

上游两条硬限制（单次 ≤32 天、单响应 ≤3000 条且 total 一起被截断）决定了
不能一次问完整个区间。这些用例守住的是：宽窗口要能自动劈开、劈到单日仍超限
时如实报告、以及跨窗口重复的行只算一次。
"""

from __future__ import annotations

import time
import unittest
from datetime import date, timedelta
from unittest.mock import Mock, patch

from creditpanel.core import config, http
from creditpanel.domain.providers.workbuddy.client import BillingClient
from creditpanel.domain.providers.workbuddy.credential import Credential


def _cred() -> Credential:
    return Credential(
        access_token="tok",
        uid="test-uid",
        domain="www.workbuddy.cn",
        nickname=None,
        expires_at=None,
    )


def _row(day: date, hour: int = 12, request_id: str | None = None) -> dict:
    return {
        "requestId": request_id or f"{day.isoformat()}-{hour}",
        "requestTime": f"{day.isoformat()} {hour:02d}:00:00",
        "credit": 1.0,
        "model": "m",
    }


class TestWindowFetch(unittest.TestCase):
    def setUp(self):
        http.reset_pacers()
        self.client = BillingClient(credential_provider=_cred)
        self.client._cred = _cred()
        self.client._cred_read_at = time.time()
        self.requests: list[tuple[date, date]] = []

    def _serve(self, density):
        """`density(start, end)` 决定这次请求返回多少行。"""

        def fake(start: date, end: date):
            self.requests.append((start, end))
            n = density(start, end)
            span = (end - start).days + 1
            # Spread the rows across the window's days so the bucketing has
            # something to distribute; each row gets its own requestId.
            rows = [
                _row(start + timedelta(days=i % span), 1 + i // span, f"{start}-{i}")
                for i in range(min(n, config.USAGE_PAGE_CAP))
            ]
            return rows, n

        return patch.object(self.client, "_fetch_window", side_effect=fake)

    def test_narrow_range_is_one_request_per_chunk(self):
        start = date(2026, 1, 1)
        days = [start + timedelta(days=i) for i in range(3)]
        with self._serve(lambda a, b: 6):
            chunks, truncated = self.client._fetch_windows(days)
        self.assertEqual(len(self.requests), 1, "3 天应当只发一次请求")
        self.assertEqual(truncated, set())
        self.assertEqual(sum(len(rows) for rows, _ in chunks.values()), 6)

    def test_long_range_is_cut_into_chunks(self):
        start = date(2026, 1, 1)
        days = [start + timedelta(days=i) for i in range(20)]
        with self._serve(lambda a, b: 0):
            self.client._fetch_windows(days)
        self.assertEqual(len(self.requests), 3, "20 天按 8 天切应当是 3 个窗口")
        self.assertEqual(self.requests[0], (start, start + timedelta(days=7)))

    def test_window_hitting_the_cap_is_split_until_it_fits(self):
        start = date(2026, 1, 1)
        days = [start + timedelta(days=i) for i in range(8)]

        def density(a, b):
            # 只有整段那个窗口超限，切小之后就正常了。
            return config.USAGE_PAGE_CAP if (b - a).days >= 4 else 10

        with self._serve(density):
            chunks, truncated = self.client._fetch_windows(days)
        self.assertGreater(len(self.requests), 1, "超限窗口必须被劈开")
        self.assertEqual(truncated, set())
        self.assertEqual(len(chunks), 8)

    def test_single_day_over_the_cap_is_reported(self):
        day = date(2026, 1, 1)
        with self._serve(lambda a, b: config.USAGE_PAGE_CAP):
            _, truncated = self.client._fetch_windows([day])
        self.assertEqual(truncated, {day}, "单日仍超限时要说出来，不能装作完整")

    def test_rows_from_another_day_are_not_bucketed(self):
        start = date(2026, 1, 1)
        stray = _row(start - timedelta(days=1), 23)

        def fake(a, b):
            return [_row(a), stray], 2

        with patch.object(self.client, "_fetch_window", side_effect=fake):
            chunks, _ = self.client._fetch_windows([start])
        self.assertEqual(len(chunks[start][0]), 1, "范围外的行不能混进这一天的桶")

    def test_duplicate_request_ids_count_once(self):
        start = date(2026, 1, 1)
        end = start + timedelta(days=1)
        shared = _row(start, 23, request_id="shared")

        def fake(a, b):
            # One window covers both days, and both windows report the same
            # record for the previous day at 23:59 - exactly what the upstream
            # does, and what the dedupe has to absorb.
            rows = [_row(a, 12, "a"), _row(b, 12, "b"), shared]
            return rows, len(rows)

        self.client._day_cache.clear()
        # 磁盘缓存里可能有真实历史日：这里只关心去重，把落盘那一层关掉。
        with patch.object(self.client, "_disk_day_cache", return_value=False), \
             patch.object(self.client, "_fetch_window", side_effect=fake):
            result = self.client.usage(start, end)
        ids = [r["requestId"] for r in result["records"]]
        self.assertEqual(len(ids), len(set(ids)), "同一 requestId 不能算两次")
        self.assertEqual(set(ids), {"a", "b", "shared"})

    def test_disk_backfill_is_bounded_without_losing_later_memory_hits(self):
        days = [date(2024, 1, n) for n in range(1, 6)]
        disk = Mock()
        stored = {d.isoformat(): ([_row(d)], 1) for d in days[:3]}
        disk.get.side_effect = stored.get
        with patch.object(config, "DAY_CACHE_ENTRIES", 2), \
             patch.object(self.client, "_disk_day_cache", return_value=disk), \
             patch.object(self.client, "_fetch_windows") as fetch:
            self.client._day_cache_put_many({d: ([_row(d)], 1) for d in days[3:]})
            result = self.client.usage(days[0], days[-1])
        fetch.assert_not_called()
        self.assertEqual(disk.get.call_count, 3)
        self.assertEqual(len(self.client._day_cache), 2)
        self.assertEqual(result["records"], [_row(d) for d in reversed(days)])

    def test_narrower_range_filters_truncation_warnings_too(self):
        first, middle, last = [date(2024, 1, n) for n in (1, 2, 3)]
        chunks = {day: ([_row(day)], 1) for day in (first, middle, last)}
        with patch.object(self.client, "_disk_day_cache", return_value=False), \
             patch.object(self.client, "_fetch_windows", return_value=(chunks, {first, last})) as fetch:
            self.client.usage(first, last)
            subset = self.client.usage(middle, last)
        fetch.assert_called_once()
        self.assertEqual(subset["records"], [_row(last), _row(middle)])
        self.assertEqual(subset["truncatedDays"], [last.isoformat()])

    def test_refresh_during_usage_does_not_restore_stale_range(self):
        today = date.today()

        def fetch(days):
            self.client.invalidate()
            return {today: ([], 0)}, set()

        with patch.object(self.client, "_fetch_windows", side_effect=fetch) as windows, \
             patch.object(self.client, "_disk_day_cache") as disk:
            self.client.usage(today, today)
            self.client.usage(today, today)
        self.assertEqual(windows.call_count, 2)
        disk.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)

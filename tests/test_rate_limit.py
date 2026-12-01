"""WorkBuddy 计费客户端的 429 回归测试。

从旧 `backend/test_rate_limit.py` 迁移而来，语义一条没变：

* 429 必须指数退避后重试，且退避要递增；
* 重试用尽后给出可操作的中文提示，而不是把原始 429 甩给用户；
* 401 只重读一次凭证；
* 业务 400 原样返回、绝不重试；
* 429 退避重试保留；
* 429 的账号级共享冷却已移除；并发上限（MAX_IN_FLIGHT）仍在，退避重试也仍在。

全部 mock：不读凭证文件、不触网。
"""

from __future__ import annotations

import time
import unittest
from unittest.mock import patch

from creditpanel.core import config, http
from creditpanel.core.errors import WorkBuddyError
from creditpanel.domain.providers.workbuddy.client import BillingClient
from creditpanel.domain.providers.workbuddy.credential import Credential
from creditpanel.domain.providers.workbuddy.protocol import CHECKIN_CLAIM_ROUTE, CONCURRENCY, USAGE_ROUTE
from tests.helpers import FakeResponse, http_error


def _cred() -> Credential:
    return Credential(
        access_token="tok",
        uid="test-uid",
        domain="www.workbuddy.cn",
        nickname=None,
        expires_at=None,
    )


class TestRateLimit(unittest.TestCase):
    def setUp(self):
        http.reset_pacers()
        self.client = BillingClient(credential_provider=_cred)
        self.client._cred = _cred()
        self.client._cred_read_at = time.time()

    @staticmethod
    def _record_sleeps():
        """记录每一次 sleep，但仍然真的睡。

        退避循环依赖单调时间真的前进，所以不能把 sleep 换成空操作——那会让
        退避不生效、循环空转。测试靠把退避常量压到毫秒级来提速。
        """
        real_sleep = time.sleep
        delays = []

        def recorder(seconds):
            delays.append(seconds)
            real_sleep(seconds)

        return delays, recorder

    @staticmethod
    def _tiny_backoff():
        return patch.multiple(
            config,
            RETRY_BASE_SECONDS=0.02,
            RETRY_JITTER_SECONDS=0.0,
        )

    def test_backoff_is_exponential(self):
        with patch.object(http.random, "uniform", return_value=0):
            d1 = http.backoff_seconds(1, None)
            d2 = http.backoff_seconds(2, None)
            d3 = http.backoff_seconds(3, None)
        self.assertGreaterEqual(d1, 1.0)
        self.assertGreaterEqual(d2, 2.0)
        self.assertGreaterEqual(d3, 4.0)
        self.assertLess(d3, config.RETRY_MAX_SLEEP_SECONDS)

    def test_429_then_success_retries_with_backoff(self):
        responses = [
            http_error(429),
            http_error(429),
            FakeResponse(b'{"code":0,"data":{"total":0,"data":[]}}'),
        ]
        delays, recorder = self._record_sleeps()
        with self._tiny_backoff(), \
             patch.object(http.urllib.request, "urlopen", side_effect=responses), \
             patch.object(http.time, "sleep", side_effect=recorder):
            data = self.client._post(USAGE_ROUTE, {"pageNum": 1})
        self.assertEqual(data["code"], 0)
        self.assertEqual(len(delays), 2, "两次 429 就该有两次退避等待")
        self.assertGreater(delays[1], delays[0], "退避必须递增")

    def test_429_exhausted_raises_actionable_chinese_error(self):
        delays, recorder = self._record_sleeps()
        with self._tiny_backoff(), \
             patch.object(http.urllib.request, "urlopen",
                          side_effect=lambda *a, **k: (_ for _ in ()).throw(http_error(429))), \
             patch.object(http.time, "sleep", side_effect=recorder):
            with self.assertRaises(WorkBuddyError) as ctx:
                self.client._post(USAGE_ROUTE, {"pageNum": 1})
        message = str(ctx.exception)
        self.assertIn("429", message)
        self.assertIn("限流", message)
        self.assertIn("刷新", message)
        self.assertIn(f"连续 {config.MAX_429_ATTEMPTS}", message)
        self.assertEqual(len(delays), config.MAX_429_ATTEMPTS - 1, "4 次退避")

    def test_retry_after_header_is_honoured(self):
        err = http_error(429, headers={"Retry-After": "7"})
        delays, recorder = self._record_sleeps()
        with self._tiny_backoff(), \
             patch.object(http.urllib.request, "urlopen",
                          side_effect=[err, FakeResponse(b'{"code":0}')]), \
             patch.object(http.time, "sleep", side_effect=recorder):
            self.client._post(USAGE_ROUTE, {})
        self.assertGreaterEqual(delays[0], 7.0)

    def test_401_still_retries_once_with_forced_credential(self):
        calls = []
        original = self.client.credential

        def counting(force=False):
            calls.append(force)
            return original(force=force)

        with patch.object(self.client, "credential", side_effect=counting), \
             patch.object(http.urllib.request, "urlopen",
                          side_effect=[http_error(401), FakeResponse(b'{"code":0}')]):
            self.client._post(USAGE_ROUTE, {})
        self.assertEqual(calls, [False, True], "401 只重读一次凭证")

    def test_business_400_is_returned_raw_not_retried(self):
        err = http_error(400, b'{"code":10001,"msg":"already claimed"}')
        calls = [0]

        def once(*a, **k):
            calls[0] += 1
            raise err

        with patch.object(http.urllib.request, "urlopen", side_effect=once):
            status, body = self.client._post_raw(CHECKIN_CLAIM_ROUTE, {})
        self.assertEqual(status, 400)
        self.assertEqual(body["code"], 10001)
        self.assertEqual(calls[0], 1, "业务 400 绝不能重试")

    def test_429_on_claim_is_retried_but_400_is_not(self):
        responses = [
            http_error(429),
            http_error(400, b'{"code":10001,"msg":"already claimed"}'),
        ]
        delays, recorder = self._record_sleeps()
        with self._tiny_backoff(), \
             patch.object(http.urllib.request, "urlopen", side_effect=responses), \
             patch.object(http.time, "sleep", side_effect=recorder):
            status, body = self.client._post_raw(CHECKIN_CLAIM_ROUTE, {})
        self.assertEqual(status, 400)
        self.assertEqual(body["code"], 10001)
        self.assertEqual(len(delays), 1, "只有 429 会退避")

    def test_parallel_usage_stays_within_in_flight_cap(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor

        live = 0
        peak = 0
        lock = threading.Lock()

        def slow_ok(*a, **k):
            nonlocal live, peak
            with lock:
                live += 1
                peak = max(peak, live)
            time.sleep(0.02)
            with lock:
                live -= 1
            return FakeResponse(b'{"code":0,"data":{"total":0,"data":[]}}')

        with patch.object(http.urllib.request, "urlopen", side_effect=slow_ok):
            with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
                list(pool.map(lambda i: self.client._post(USAGE_ROUTE, {"p": i}), range(24)))

        self.assertLessEqual(peak, config.MAX_IN_FLIGHT)
        self.assertGreater(peak, 1, "仍然要并发")


if __name__ == "__main__":
    unittest.main(verbosity=2)

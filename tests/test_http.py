"""统一 HTTP 层的重试语义。

这一层的价值全在"什么时候重试"上，所以测试也全部围绕这一点：
429 必须退避重试、业务 400 绝不能重试、never 策略一次都不重试、
传输失败要变成 UpstreamError 而不是原样抛 urllib 的异常。
"""

from __future__ import annotations

import time
import unittest
import urllib.error
from unittest.mock import patch

from creditpanel.core import config, http
from creditpanel.core.errors import UpstreamError
from creditpanel.domain.providers.workbuddy.protocol import CONCURRENCY
from tests.helpers import FakeResponse, http_error


class TestRetryPolicy(unittest.TestCase):
    def setUp(self):
        http.reset_pacers()

    @staticmethod
    def _tiny():
        """把退避常量压到毫秒级，让测试跑得快。"""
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
        responses = [http_error(429), http_error(429), FakeResponse(b'{"code":0}')]
        delays = []
        real_sleep = time.sleep

        def recorder(seconds):
            delays.append(seconds)
            real_sleep(seconds)

        with self._tiny(), \
             patch.object(http.urllib.request, "urlopen", side_effect=responses), \
             patch.object(http.time, "sleep", side_effect=recorder):
            resp = http.request("https://example.invalid/x", method="POST", json_body={})

        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.body["code"], 0)
        self.assertEqual(len(delays), 2, "两次 429 就该有两次退避等待")
        self.assertGreater(delays[1], delays[0], "退避必须递增")

    def test_429_exhausted_returns_last_response_not_exception(self):
        """重试用尽后返回响应而不是抛异常：调用方要按状态码给出可操作提示。"""
        delays = []
        real_sleep = time.sleep

        def recorder(seconds):
            delays.append(seconds)
            real_sleep(seconds)

        with self._tiny(), \
             patch.object(http.urllib.request, "urlopen",
                          side_effect=lambda *a, **k: (_ for _ in ()).throw(http_error(429))), \
             patch.object(http.time, "sleep", side_effect=recorder):
            resp = http.request("https://example.invalid/x", method="POST", json_body={})

        self.assertEqual(resp.status, 429)
        self.assertEqual(len(delays), config.MAX_429_ATTEMPTS - 1, "4 次退避")

    def test_retry_after_header_is_honoured(self):
        err = http_error(429, headers={"Retry-After": "7"})
        delays = []
        real_sleep = time.sleep

        def recorder(seconds):
            delays.append(seconds)
            real_sleep(seconds)

        with self._tiny(), \
             patch.object(http.urllib.request, "urlopen",
                          side_effect=[err, FakeResponse(b'{"code":0}')]), \
             patch.object(http.time, "sleep", side_effect=recorder):
            http.request("https://example.invalid/x", method="POST", json_body={})

        self.assertGreaterEqual(delays[0], 7.0)

    def test_retry_never_does_not_retry_business_400(self):
        """领取签到用 never：一次 400 就是一次，绝不重发。"""
        calls = []

        def once(*a, **k):
            calls.append(1)
            raise http_error(400, b'{"code":10001,"msg":"already claimed"}')

        with patch.object(http.urllib.request, "urlopen", side_effect=once):
            resp = http.request("https://example.invalid/x", method="POST",
                                json_body={}, retry="never")

        self.assertEqual(resp.status, 400)
        self.assertEqual(resp.body["code"], 10001)
        self.assertEqual(len(calls), 1, "业务 400 绝不能重试")

    def test_retry_never_does_not_retry_429_either(self):
        """never 策略下 429 也不重试——写请求宁可报错也不重复提交。"""
        calls = []

        def once(*a, **k):
            calls.append(1)
            raise http_error(429)

        with patch.object(http.urllib.request, "urlopen", side_effect=once):
            resp = http.request("https://example.invalid/x", method="POST",
                                json_body={}, retry="never")

        self.assertEqual(resp.status, 429)
        self.assertEqual(len(calls), 1)

    def test_transport_failure_becomes_upstream_error(self):
        with patch.object(http.urllib.request, "urlopen",
                          side_effect=urllib.error.URLError("boom")):
            with self.assertRaises(UpstreamError) as ctx:
                http.request("https://example.invalid/x", provider="workbuddy")
        self.assertEqual(ctx.exception.provider, "workbuddy")
        self.assertIn("网络请求失败", str(ctx.exception))

    def test_non_json_body_is_wrapped_not_raised(self):
        with patch.object(http.urllib.request, "urlopen",
                          side_effect=[FakeResponse(b"<html>oops</html>")]):
            resp = http.request("https://example.invalid/x")
        self.assertEqual(resp.status, 200)
        self.assertIn("_raw", resp.body)

    def test_unknown_retry_policy_is_a_programming_error(self):
        with self.assertRaises(ValueError):
            http.request("https://example.invalid/x", retry="sometimes")


class TestPacer(unittest.TestCase):
    def setUp(self):
        http.reset_pacers()

    def test_in_flight_cap_is_respected(self):
        from concurrent.futures import ThreadPoolExecutor

        pacer = http.RequestPacer()
        live = 0
        peak = 0
        lock = threading_lock()

        def slow():
            nonlocal live, peak
            with lock:
                live += 1
                peak = max(peak, live)
            time.sleep(0.02)
            with lock:
                live -= 1
            return "ok"

        with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
            list(pool.map(lambda _: pacer.request(slow), range(24)))

        self.assertLessEqual(peak, config.MAX_IN_FLIGHT)
        self.assertGreater(peak, 1, "仍然要并发")

    def test_pacer_for_returns_same_instance_per_key(self):
        a = http.pacer_for(("u1", "www.workbuddy.cn"))
        b = http.pacer_for(("u1", "www.workbuddy.cn"))
        c = http.pacer_for(("u2", "www.workbuddy.cn"))
        self.assertIs(a, b)
        self.assertIsNot(a, c)


def threading_lock():
    import threading

    return threading.Lock()


if __name__ == "__main__":
    unittest.main(verbosity=2)

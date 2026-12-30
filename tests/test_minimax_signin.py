"""MiniMax 签到的官方客户端签名请求构造（不触网）。

2026-12-18：裸 Bearer + timezone_id 的 ``signin/claim`` 会回 ``claim_result = 1``
但积分从未入账。2026-12-30 起官方 CLI（mcode）形态也开始假成功，签到端点改用
网页形状参数 + 桌面 Chrome UA + ``yy`` / ``x-signature`` + realUserID，并在领取后
复核 ``signin/status``。这些用例锁定构造结果与防假成功逻辑。
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
import unittest
import urllib.parse
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from creditpanel.api import deps
from creditpanel.core.errors import CheckinError
from creditpanel.domain.providers import minimax as mm
from creditpanel.domain.providers.minimax import signin as protocol
from creditpanel.domain.providers.minimax import MiniMaxCheckin


SALT = "I*7Cf%WZ#S&%1RlZJ&C2"


def _md5(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def _enc(text: str) -> str:
    return urllib.parse.quote(text, safe="-_.!~*'()")


class TestSignedSigninRequest(unittest.TestCase):
    NOW = 1_797_603_000_000

    def _build(self, method: str, path: str = mm.MINIMAX_SIGNIN_CLAIM):
        return protocol.signed_signin_request(
            "https://code.minimax.cn",
            path,
            method,
            "mmoat_token",
            user_id="515015771051610121",
            now_ms=self.NOW,
            timezone_offset=28800,
            region="cn",
            timezone_id="Asia/Shanghai",
        )

    def test_post_carries_official_web_params(self):
        url, headers, body = self._build("POST")
        parts = urllib.parse.urlsplit(url)
        self.assertEqual(parts.scheme + "://" + parts.netloc, "https://code.minimax.cn")
        self.assertEqual(parts.path, mm.MINIMAX_SIGNIN_CLAIM)
        query = urllib.parse.parse_qs(parts.query)
        self.assertEqual(query["desktop_version"], [protocol.MINIMAX_CHECKIN_DESKTOP_VERSION])
        self.assertEqual(query["user_id"], ["515015771051610121"])
        self.assertEqual(query["client"], ["web"])
        self.assertEqual(query["browser_name"], ["Chrome"])
        self.assertEqual(query["os_name"], ["macOS"])
        self.assertEqual(query["browser_platform"], ["MacIntel"])
        self.assertEqual(query["timezone_id"], ["Asia/Shanghai"])
        self.assertRegex(query["uuid"][0], r"^[a-f0-9]{8}-[a-f0-9]{4}-8[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$")
        self.assertRegex(query["device_id"][0], r"^[1-9]\d{7}$")
        self.assertEqual(query["unix"], [str(self.NOW)])
        self.assertEqual(query["timezone_offset"], ["28800"])
        self.assertEqual(query["version_code"], ["22201"])
        self.assertEqual(body, {})
        self.assertEqual(headers["authorization"], "Bearer mmoat_token")
        self.assertEqual(headers["user-agent"], protocol.MINIMAX_WEB_USER_AGENT)

    def test_checkin_device_is_stable_for_status_and_claim_and_isolated_per_account(self):
        url_get, _, _ = self._build("GET", mm.MINIMAX_SIGNIN_STATUS)
        url_post, _, _ = self._build("POST", mm.MINIMAX_SIGNIN_CLAIM)
        q_get = urllib.parse.parse_qs(urllib.parse.urlsplit(url_get).query)
        q_post = urllib.parse.parse_qs(urllib.parse.urlsplit(url_post).query)
        self.assertEqual(q_get["uuid"], q_post["uuid"])
        self.assertEqual(q_get["device_id"], q_post["device_id"])

        other = protocol.signed_signin_request(
            "https://code.minimax.cn", mm.MINIMAX_SIGNIN_CLAIM, "POST", "mmoat_token",
            user_id="999", now_ms=self.NOW, timezone_offset=28800, region="cn",
        )
        q_other = urllib.parse.parse_qs(urllib.parse.urlsplit(other[0]).query)
        self.assertNotEqual(q_get["uuid"], q_other["uuid"])
        self.assertNotEqual(q_get["device_id"], q_other["device_id"])

    def test_post_signature_matches_official_formula(self):
        url, headers, _ = self._build("POST")
        parts = urllib.parse.urlsplit(url)
        path_with_search = parts.path + "?" + parts.query
        second = self.NOW // 1000
        self.assertEqual(headers["yy"], _md5(_enc(path_with_search) + "_{}" + _md5(str(self.NOW)) + "ooui"))
        self.assertEqual(headers["x-timestamp"], str(second))
        self.assertEqual(headers["x-signature"], _md5(f"{second}{SALT}" + "{}"))

    def test_get_uses_empty_body_for_x_signature_but_braces_for_yy(self):
        url, headers, body = self._build("GET", mm.MINIMAX_SIGNIN_STATUS)
        parts = urllib.parse.urlsplit(url)
        path_with_search = parts.path + "?" + parts.query
        second = self.NOW // 1000
        self.assertIsNone(body)
        self.assertEqual(headers["yy"], _md5(_enc(path_with_search) + "_{}" + _md5(str(self.NOW)) + "ooui"))
        self.assertEqual(headers["x-signature"], _md5(f"{second}{SALT}"))

    def test_identity_request_is_the_official_matrix_shape(self):
        url, headers = protocol.identity_request(
            "https://code.minimax.cn", "mmoat_token", now_ms=self.NOW, timezone_offset=28800
        )
        parts = urllib.parse.urlsplit(url)
        self.assertEqual(parts.path, "/v1/api/user/info")
        query = urllib.parse.parse_qs(parts.query)
        self.assertEqual(query["client"], ["desktop"])
        self.assertEqual(query["user_id"], ["0"])
        self.assertEqual(query["region"], ["cn"])
        self.assertIn("x-signature", headers)
        self.assertIn("yy", headers)
        self.assertEqual(headers["user-agent"], "MiniMaxCode")
        self.assertNotIn("uuid", query)

    def test_international_uses_english_and_io_host(self):
        self.assertEqual(mm.MINIMAX_SIGNIN_HOSTS["io"], "https://code.minimax.io")
        url, _, _ = protocol.signed_signin_request(
            "https://code.minimax.io", mm.MINIMAX_SIGNIN_CLAIM, "POST", "t",
            user_id="u", now_ms=self.NOW, timezone_offset=0, region="io",
        )
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        self.assertEqual(query["lang"], ["en"])
        self.assertEqual(query["sys_language"], ["en"])


class TestParseRealUserId(unittest.TestCase):
    def test_reads_real_user_id(self):
        payload = {"data": {"userInfo": {"realUserID": " 515015771051610121 "}}}
        self.assertEqual(protocol.parse_real_user_id(payload), "515015771051610121")

    def test_accepts_snake_case_fallback(self):
        self.assertEqual(protocol.parse_real_user_id({"data": {"user_info": {"real_user_id": "u"}}}), "u")

    def test_missing_or_rejected_is_none(self):
        self.assertIsNone(protocol.parse_real_user_id(None))
        self.assertIsNone(protocol.parse_real_user_id({"data": {"userInfo": {"userID": "login-name"}}}))
        self.assertIsNone(protocol.parse_real_user_id({"data": {"userInfo": {}}}))
        self.assertIsNone(
            protocol.parse_real_user_id(
                {"statusInfo": {"code": 1001}, "data": {"userInfo": {"realUserID": "x"}}}
            )
        )


class FakeResponse:
    def __init__(self, payload: dict, status: int = 200):
        self.payload = payload
        self.status = status


class TestMinimaxClaimUsesSignedRequests(unittest.TestCase):
    """领奖必须走 _signin（官方形态），而不是裸 Bearer 的「假成功」。"""

    def setUp(self):
        self.client = MiniMaxCheckin()
        self.doc = {"accessToken": "mmoat_token", "expiresAtMs": 9_999_999_999_000}
        self.calls = []

    def _fake_http(self, status=200, payload=None):
        def fake(url, *, method="GET", headers=None, json_body=None, **kwargs):
            self.calls.append({"url": url, "method": method, "headers": headers, "json_body": json_body})
            if "/v1/api/user/info" in url:
                return 200, {"data": {"userInfo": {"realUserID": "515015771051610121"}}}
            if payload is not None:
                return status, payload
            return 200, {"base_resp": {"status_code": 0}, "data": {"scene": 2, "days": []}}
        return fake

    def test_status_and_claim_send_signed_requests_to_code_host(self):
        responses = iter([
            # status
            {"base_resp": {"status_code": 0}, "data": {"scene": 1, "days": [
                {"points": 400, "status": 2, "is_today": True, "day_no": 1},
            ]}},
            # claim
            {"base_resp": {"status_code": 0}, "data": {
                "claim_result": 1, "points": 400, "day_no": 1,
                "panel": {"scene": 2, "days": [
                    {"points": 400, "status": 3, "is_today": True, "day_no": 1},
                ]},
            }},
            # claim 后复核 status
            {"base_resp": {"status_code": 0}, "data": {"scene": 2, "days": [
                {"points": 400, "status": 3, "is_today": True, "day_no": 1},
            ]}},
        ])

        def fake(url, *, method="GET", headers=None, json_body=None, **kwargs):
            self.calls.append({"url": url, "method": method, "headers": headers, "json_body": json_body})
            if "/v1/api/user/info" in url:
                return 200, {"data": {"userInfo": {"realUserID": "515015771051610121"}}}
            return 200, next(responses)

        with patch.object(self.client, "_token", return_value=self.doc), \
             patch.object(mm, "_http", side_effect=fake):
            result = self.client.run(claim=True)

        self.assertEqual(result.state, "claimed")
        self.assertFalse(result.claimable)
        self.assertEqual(result.today_points, 400)

        identity = [c for c in self.calls if "/v1/api/user/info" in c["url"]]
        status = [c for c in self.calls if c["url"].split("?")[0].endswith(mm.MINIMAX_SIGNIN_STATUS)]
        claim = [c for c in self.calls if c["url"].split("?")[0].endswith(mm.MINIMAX_SIGNIN_CLAIM)]
        self.assertEqual(len(identity), 1, "realUserID 只取一次，status 与 claim 复用")
        self.assertEqual(len(status), 2, "领取后必须再查一次 status 复核到账")
        self.assertEqual(len(claim), 1)

        for call in status + claim:
            self.assertTrue(call["url"].startswith("https://code.minimax.cn/"), call["url"])
            headers = call["headers"]
            self.assertIn("yy", headers)
            self.assertIn("x-signature", headers)
            self.assertIn("x-timestamp", headers)
            self.assertEqual(headers["user-agent"], protocol.MINIMAX_WEB_USER_AGENT)
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(call["url"]).query)
            self.assertEqual(query["user_id"], ["515015771051610121"])
            self.assertEqual(query["client"], ["web"])
            self.assertEqual(query["browser_name"], ["Chrome"])
        self.assertEqual(claim[0]["method"], "POST")
        self.assertEqual(claim[0]["json_body"], {})
        self.assertIsNone(status[0]["json_body"])
        device_of = lambda c: [
            urllib.parse.parse_qs(urllib.parse.urlsplit(c["url"]).query)[k]
            for k in ("uuid", "device_id")
        ]
        self.assertEqual(device_of(status[0]), device_of(status[1]))
        self.assertEqual(device_of(status[0]), device_of(claim[0]))

    def test_false_success_is_rejected_and_not_remembered(self):
        """claim_result=1 但 status 仍可领，必须判失败，不能污染插件状态文件。"""
        with TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            state_path.write_text(json.dumps({"autoCheckin": False}), encoding="utf-8")
            self.client.state_path = state_path

            def fake(url, *, method="GET", **kwargs):
                if "/v1/api/user/info" in url:
                    return 200, {"data": {"userInfo": {"realUserID": "515015771051610121"}}}
                if url.split("?")[0].endswith(mm.MINIMAX_SIGNIN_CLAIM):
                    return 200, {"base_resp": {"status_code": 0}, "data": {
                        "claim_result": 1, "points": 400,
                        "panel": {"scene": 2, "days": [
                            {"points": 400, "status": 3, "is_today": True},
                        ]},
                    }}
                return 200, {"base_resp": {"status_code": 0}, "data": {
                    "scene": 4, "days": [{"points": 400, "status": 2, "is_today": True}],
                }}

            with patch.object(self.client, "_token", return_value=self.doc), \
                 patch.object(mm, "_http", side_effect=fake):
                result = self.client.run(claim=True)

            self.assertEqual(result.state, "error")
            self.assertFalse(result.ok)
            self.assertTrue(result.claimable)
            self.assertIn("未到账", result.message)
            self.assertEqual(
                json.loads(state_path.read_text(encoding="utf-8")),
                {"autoCheckin": False},
            )

    def test_rejected_identity_refuses_to_claim(self):
        """拿不到 realUserID 就不发领取——绝不退回裸 Bearer 的假成功。"""
        def fake(url, *, method="GET", **kwargs):
            self.calls.append(url)
            if "/v1/api/user/info" in url:
                return 200, {"data": {"userInfo": {}}}
            raise AssertionError("不该发签到请求")

        with patch.object(self.client, "_token", return_value=self.doc), \
             patch.object(mm, "_http", side_effect=fake):
            with self.assertRaises(CheckinError):
                self.client._signin("cn", mm.MINIMAX_SIGNIN_STATUS, "GET", "mmoat_token")

    def test_business_rejection_raises(self):
        def fake(url, *, method="GET", **kwargs):
            if "/v1/api/user/info" in url:
                return 200, {"data": {"userInfo": {"realUserID": "u1"}}}
            return 200, {"base_resp": {"status_code": 1406010471, "status_msg": "今日不可领"}}

        with patch.object(mm, "_http", side_effect=fake):
            with self.assertRaises(CheckinError) as ctx:
                self.client._signin("cn", mm.MINIMAX_SIGNIN_CLAIM, "POST", "mmoat_token")
        self.assertIn("今日不可领", str(ctx.exception))


class TestClaimSnapshotOrder(unittest.TestCase):
    """领取后的快照必须在领取落定后再读余额，不能与领取并发。"""

    def test_balance_is_read_after_the_claim(self):
        from creditpanel.domain import providers

        order = []

        def fake_run_one(name, *, claim=False):
            order.append(("claim" if claim else "status"))
            return providers.CheckinResult(name, name, "claimed" if claim else "ready", True, "ok")

        def fake_balance(name):
            order.append("balance")
            return {"remain": 1.0}, None

        with patch.object(providers, "run_one", side_effect=fake_run_one), \
             patch.object(providers, "_safe_balance", side_effect=fake_balance):
            payload = providers.snapshot("minimax", claim=True)
        self.assertEqual(order, ["claim", "balance"])
        self.assertEqual(payload["state"], "claimed")
        self.assertEqual(payload["balance"], {"remain": 1.0})

    def test_read_snapshot_still_runs_checkin_and_balance_concurrently(self):
        from creditpanel.domain import providers

        def fake_run_one(name, *, claim=False):
            self.assertFalse(claim)
            return providers.CheckinResult(name, name, "ready", True, "ok")

        with patch.object(providers, "run_one", side_effect=fake_run_one), \
             patch.object(providers, "_safe_balance", return_value=({"remain": 2.0}, None)):
            payload = providers.snapshot("minimax", claim=False)
        self.assertEqual(payload["state"], "ready")
        self.assertEqual(payload["balance"], {"remain": 2.0})


class TestStartupGateForProviderSnapshots(unittest.TestCase):
    """启动器在后台领签到时，首屏的 /api/minimax、/api/trae 不能先答领取之前的状态。"""

    def setUp(self):
        deps.finish_startup_claim()
        self.enterContext(patch.object(deps, "_account_disk_cache", {}))
        deps.invalidate_accounts()
        self.addCleanup(deps.accounts_cache.invalidate)

    def tearDown(self):
        deps.finish_startup_claim()

    def test_snapshot_waits_for_launch_claim_unless_forced(self):
        seen = {}

        def loader(name):
            seen[name] = deps.wait_for_startup_claim(0)
            return {"provider": name, "state": "already", "claimable": False, "balance": None}

        deps.startup_claiming()
        threading.Timer(0.3, deps.finish_startup_claim).start()
        with patch.object(deps, "account_snapshot_loader", side_effect=loader):
            payload = deps.provider_snapshot("minimax")
        self.assertFalse(payload["claimable"])
        self.assertTrue(seen["minimax"], "快照没有等启动领取落定")

    def test_force_refresh_skips_the_wait(self):
        deps.startup_claiming()
        try:
            with patch.object(deps, "account_snapshot_loader",
                              return_value={"provider": "minimax", "state": "already", "claimable": False, "balance": None}):
                started = time.monotonic()
                payload = deps.provider_snapshot("minimax", force=True)
                elapsed = time.monotonic() - started
        finally:
            deps.finish_startup_claim()
        self.assertFalse(payload["claimable"])
        self.assertLess(elapsed, 1.0, "refresh=true 是「现在就去问」，不该被启动领取挡住")


if __name__ == "__main__":
    unittest.main(verbosity=2)

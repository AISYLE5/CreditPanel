"""路由层：参数校验、错误翻译、降级语义。

上游全部 mock，不触网、不读真实凭证。
"""

from __future__ import annotations

import threading
import unittest
from datetime import date
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from creditpanel.api import deps
from creditpanel.core import config
from creditpanel.core.errors import CheckinError, WorkBuddyError
from creditpanel.main import app


class FakeClient:
    """BillingClient 的替身：只实现路由用到的几个方法。"""

    def __init__(self, **overrides):
        self.calls = []
        self.session_result = {"loggedIn": True, "detail": None}
        self.credits_result = {"remain": 100.0, "items": []}
        self.checkin_result = {"active": True, "claimable": True}
        self.claim_result = {"ok": True, "status": "claimed", "message": "ok"}
        self.daily_result = {
            "start": "2026-01-01", "end": "2026-01-02", "grain": "day",
            "days": [], "modelOrder": [], "totalCredit": 0.0,
            "totalRequests": 0, "truncatedDays": [],
        }
        self.earliest = date(2025, 1, 1)
        self.__dict__.update(overrides)

    def session(self):
        return self.session_result

    def credits(self):
        return self.credits_result

    def checkin(self):
        return self.checkin_result

    def claim_checkin(self):
        return self.claim_result

    def daily(self, start, end, grain="day"):
        return dict(self.daily_result)

    def earliest_day(self):
        return self.earliest

    def invalidate(self):
        self.calls.append("invalidate")


def _client(**overrides):
    return FakeClient(**overrides)


class TestWorkBuddyRoutes(unittest.TestCase):
    def setUp(self):
        self.api = TestClient(app, raise_server_exceptions=False)

    def test_health(self):
        with patch.object(deps, "client_for", return_value=_client()):
            resp = self.api.get("/api/health")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["loggedIn"])

    def test_unknown_account_is_404(self):
        with patch.object(deps.wb_pool, "get", return_value=None):
            resp = self.api.get("/api/health?account=nope")
        self.assertEqual(resp.status_code, 404)
        self.assertIn("未知账号", resp.json()["detail"])

    def test_upstream_error_becomes_502(self):
        broken = _client()
        broken.credits = MagicMock(side_effect=WorkBuddyError("上游炸了"))
        with patch.object(deps, "client_for", return_value=broken):
            resp = self.api.get("/api/credits")
        self.assertEqual(resp.status_code, 502)
        self.assertIn("上游炸了", resp.json()["detail"])

    def test_bad_date_format_is_400(self):
        with patch.object(deps, "client_for", return_value=_client()):
            resp = self.api.get("/api/usage?start=2026/01/01&end=2026-01-02")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("YYYY-MM-DD", resp.json()["detail"])

    def test_reversed_range_is_400(self):
        with patch.object(deps, "client_for", return_value=_client()):
            resp = self.api.get("/api/usage?start=2026-02-01&end=2026-01-01")
        self.assertEqual(resp.status_code, 400)

    def test_range_longer_than_limit_is_400(self):
        with patch.object(deps, "client_for", return_value=_client()):
            resp = self.api.get("/api/usage?start=2020-01-01&end=2026-01-01")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("730", resp.json()["detail"])

    def test_overview_carries_credits_and_checkin(self):
        with patch.object(deps, "client_for", return_value=_client()):
            resp = self.api.get("/api/overview?days=7")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertIn("credits", body)
        self.assertIn("checkin", body)

    def test_overview_survives_a_broken_side_call(self):
        """余额或签到失败只是字段为 null，首屏不能因此挂掉。"""
        broken = _client()
        broken.credits = MagicMock(side_effect=WorkBuddyError("余额炸了"))
        broken.checkin = MagicMock(side_effect=WorkBuddyError("签到炸了"))
        with patch.object(deps, "client_for", return_value=broken):
            resp = self.api.get("/api/overview?days=7")
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(resp.json()["credits"])
        self.assertIsNone(resp.json()["checkin"])

    def test_coverage_degrades_on_failure(self):
        broken = _client()
        broken.earliest_day = MagicMock(side_effect=WorkBuddyError("炸了"))
        with patch.object(deps, "client_for", return_value=broken):
            resp = self.api.get("/api/coverage")
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(resp.json()["earliest"])

    def test_refresh_invalidates_cache(self):
        client = _client()
        with patch.object(deps, "client_for", return_value=client):
            self.api.get("/api/checkin?refresh=true")
        self.assertIn("invalidate", client.calls)

    def test_select_rejects_missing_account(self):
        resp = self.api.post("/api/workbuddy/select", json={})
        self.assertEqual(resp.status_code, 400)

    def test_select_remembers_the_account(self):
        with patch.object(deps.wb_pool, "select") as select:
            resp = self.api.post("/api/workbuddy/select", json={"account": "u1"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["current"], "u1")
        select.assert_called_once_with("u1")

    def test_select_rejects_unknown_account(self):
        with patch.object(deps.wb_pool, "select", side_effect=WorkBuddyError("未知账号：x")):
            resp = self.api.post("/api/workbuddy/select", json={"account": "x"})
        self.assertEqual(resp.status_code, 404)

    def test_accounts_skip_balances_when_asked(self):
        """首屏的账号切换器只要身份，不该替每个账号付两次上游往返。"""
        account = MagicMock()
        account.id = "u1"
        account.as_dict.return_value = {"id": "u1", "nickname": "甲"}
        client = _client()
        client.credits = MagicMock(side_effect=AssertionError("不该取余额"))
        client.checkin = MagicMock(side_effect=AssertionError("不该取签到态"))
        with patch.object(deps.wb_pool, "accounts", return_value=[account]), \
             patch.object(deps.wb_pool, "default_id", return_value="u1"), \
             patch.object(deps.wb_pool, "client", return_value=client), \
             patch.object(deps.wb_pool, "problems", return_value=[]):
            resp = self.api.get("/api/workbuddy/accounts?balances=0")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["accounts"], [{"id": "u1", "nickname": "甲"}])


class TestRemovedCompatRoute(unittest.TestCase):
    def test_checkins_route_is_gone(self):
        """破坏性变更：旧的 /api/checkins 兼容路由已删除。"""
        api = TestClient(app, raise_server_exceptions=False)
        self.assertEqual(api.get("/api/checkins").status_code, 404)


class TestAccountRoutes(unittest.TestCase):
    """每个上游一个模块，各自有自己的路由。"""

    def setUp(self):
        self.api = TestClient(app, raise_server_exceptions=False)
        deps.invalidate_accounts()

    def test_each_provider_has_its_own_route(self):
        payload = {"provider": "x", "state": "ready", "balance": None, "balanceError": None}
        with patch.object(deps, "account_snapshot_loader", side_effect=lambda n: {**payload, "provider": n}):
            for name in ("minimax", "trae"):
                resp = self.api.get(f"/api/{name}")
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.json()["provider"], name)

    def test_one_provider_failing_still_returns_200(self):
        def loader(name):
            if name == "trae":
                raise CheckinError("Trae 挂了")
            return {"provider": name, "state": "ready", "balance": None, "balanceError": None}

        with patch.object(deps, "account_snapshot_loader", side_effect=loader):
            resp = self.api.get("/api/trae")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["state"], "error")
        # 其他上游不受影响
        with patch.object(deps, "account_snapshot_loader", side_effect=loader):
            other = self.api.get("/api/minimax")
        self.assertEqual(other.status_code, 200)
        self.assertEqual(other.json()["state"], "ready")

    def test_claim_returns_fresh_snapshot(self):
        fresh = {"provider": "minimax", "state": "claimed", "balance": None, "balanceError": None}
        with patch("creditpanel.domain.providers.snapshot_one", return_value=fresh):
            resp = self.api.post("/api/minimax/checkin")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["state"], "claimed")


class TestStartupClaimGate(unittest.TestCase):
    """启动器正在领签到时，签到态不能先答「今日可领」。

    页面与启动器是同一时刻开始的：页面首屏那次 /api/checkin 跑在领取前面，就会
    画出领取之前的绿色按钮，而按下去只会被告知今天已签到。闸让那次请求等一下，
    等启动器那轮领取落定再回答。
    """

    def setUp(self):
        self.api = TestClient(app, raise_server_exceptions=False)
        deps.finish_startup_claim()

    def tearDown(self):
        deps.finish_startup_claim()

    def test_checkin_waits_for_the_launch_claim(self):
        seen = {}

        def slow_checkin():
            seen["claim_finished"] = deps.wait_for_startup_claim(0)
            return {"active": True, "claimable": False}

        client = _client()
        client.checkin = slow_checkin
        deps.startup_claiming()
        threading.Timer(0.3, deps.finish_startup_claim).start()
        with patch.object(deps, "client_for", return_value=client):
            resp = self.api.get("/api/checkin")
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.json()["claimable"])
        self.assertTrue(seen["claim_finished"], "签到态没有等启动领取落定")

    def test_refresh_skips_the_wait(self):
        """refresh=true 是「现在就去问」，不该被启动领取挡住。"""
        client = _client()
        deps.startup_claiming()
        try:
            with patch.object(deps, "client_for", return_value=client):
                resp = self.api.get("/api/checkin?refresh=true")
        finally:
            deps.finish_startup_claim()
        self.assertEqual(resp.status_code, 200)
        self.assertIn("invalidate", client.calls)

    def test_overview_drops_checkin_instead_of_waiting_forever(self):
        """首屏的签到态只是顺带信息：等不到就发 null，让前端自己那次请求说了算。"""
        client = _client()
        deps.startup_claiming()
        try:
            with patch.object(deps, "client_for", return_value=client), \
                 patch.object(config, "STARTUP_CLAIM_SIDE_WAIT_SECONDS", 0.05):
                resp = self.api.get("/api/overview?days=7")
        finally:
            deps.finish_startup_claim()
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(resp.json()["checkin"])


if __name__ == "__main__":
    unittest.main(verbosity=2)

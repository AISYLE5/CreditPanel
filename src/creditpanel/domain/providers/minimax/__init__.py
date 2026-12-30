"""MiniMax Code：七日活动签到 + 积分余额 + 台账 + 按天 token 用量。

协议要点（2026-10 实测）：

* 状态与领取都是 HTTP 200，真正的结论在 `base_resp.status_code` 里。
* `timezone_id` 必须是 IANA 名，`+08:00` 会被拒；它决定"今天"是哪天。
  （2026-12-18 起签到改走官方 CLI 形态的签名请求，不再只带 `timezone_id`；
  见 `.signin` 模块的说明。）
* OAuth 令牌对会轮换，续期后必须写回插件自己的文件，否则插件拿着作废的
  refresh token。
* 余额只认 `op_credit_summary.total_remaining_amount`：同响应里的
  `total_remains_credit` / `opcredit_balance` 是迁移前旧账，在已迁移账号上恒为 0。
* 台账分页参数是 `page_number`，`page` 会被接受然后忽略；`page_size` 上限 100。
  没有 `expire_at_ms` 的批次直接丢弃——到不了期时间的批次挂不到任何一天。
* 按天 token 用量**不在签到网关上**：`usage_summary` 在开放平台域名
  `www.minimaxi.com`，签到与余额在 `agent.minimax.cn`，授权在 `account.minimax.cn`——
  三套域名各管一段，跨域取不到另两段的数据。
* **凭领取回执判成功会骗人**：裸 Bearer 的 `POST signin/claim` 会回
  `claim_result = 1`、`points = 400`，面板把 400 分记了上去，但上游积分包与
  余额都没有变化（`signin/status` 仍是今天可领）。改成官方 CLI（mcode）形态的
  请求（`code.minimax.cn` + 桌面参数 + `yy`/`x-signature` 签名 + realUserID）
  当天实测：余额 +400、台账多一笔，`claim_result = 2` 幂等。详见 `.signin`。
"""

from __future__ import annotations

import base64
import hashlib
import os
import time
from pathlib import Path
from typing import Any

from creditpanel.core.errors import CheckinError
from creditpanel.core.jsonio import read_json
from creditpanel.core.paths import dsh_home

from ..base import (
    CheckinResult,
    _amount,
    _days_left,
    _expiry_summary,
    _http,
    _iso,
    _local_ts,
    _now_ms,
    _squash_total,
    _write_json_private,
    credential_lock,
    local_day,
)
from . import signin as signin_protocol

# ---------------------------------------------------------------------------
# MiniMax Code
# ---------------------------------------------------------------------------

MINIMAX_SIGNIN_STATUS = signin_protocol.MINIMAX_SIGNIN_STATUS_PATH
MINIMAX_SIGNIN_CLAIM = signin_protocol.MINIMAX_SIGNIN_CLAIM_PATH
MINIMAX_MEMBERSHIP_PATH = "/matrix/api/v1/commerce/get_membership_info"
MINIMAX_CREDIT_DETAILS_PATH = "/minimax-cloud/api/v1/credit/details"
MINIMAX_TOKEN_PATH = "/oauth2/token"
# 每日签到必须走官方 CLI（mcode）的网关域名，而不是余额的 agent.* 域名；
# 国际区跟随官方 CLI 的 code.minimax.io。
MINIMAX_SIGNIN_HOSTS = {
    "cn": "https://code.minimax.cn",
    "io": "https://code.minimax.io",
    "com": "https://code.minimax.io",
}

# The ledger is paginated and the parameter is `page_number`: `page` is accepted
# and then IGNORED, which would collect the same page forever. Page size is
# capped at 100 upstream.
MINIMAX_LEDGER_PAGE_SIZE = 100
MINIMAX_LEDGER_MAX_PAGES = 20

# `credit_type` labels the grant's origin. Only two values have been observed;
# anything else is kept visible rather than dropped.
MINIMAX_CREDIT_GROUPS = {
    1: ("purchase", "购买积分"),
    2: ("gift", "赠送积分"),
}

MINIMAX_AUTH_HOSTS = {
    "cn": "https://account.minimax.cn",
    "io": "https://account.minimax.io",
    "com": "https://account.minimaxi.com",
}
MINIMAX_ACCOUNT_HOSTS = {
    "cn": "https://agent.minimax.cn",
    "io": "https://agent.minimax.io",
    "com": "https://agent.minimaxi.com",
}
# The open-platform host. The usage summary lives here, not on the account
# gateway, and it takes the same OAuth bearer the membership call takes.
MINIMAX_OPEN_HOSTS = {
    "cn": "https://www.minimaxi.com",
    "io": "https://www.minimaxi.com",
    "com": "https://www.minimaxi.com",
}
# Per-day, per-model token consumption for the last 365 days. This is the only
# place either account's upstream says what was SPENT on a given day: the
# credit ledger only carries each grant's cumulative figures, and Trae has no
# equivalent route at all.
MINIMAX_USAGE_SUMMARY_PATH = "/backend/account/token_plan/usage_summary"
MINIMAX_USAGE_QUERY = "token_type=5&heatmap_days=365&business=Agent&device_platform=desktop"
# The token counts are per model; the chart stacks them, so a day's bar is the
# sum of its models. Values are TOKENS, not credits - MiniMax bills credits per
# token by model, and inventing a conversion would be a fabricated number.
MINIMAX_USAGE_MAX_DAYS = 400

DAY_UPCOMING, DAY_CLAIMABLE, DAY_CLAIMED, DAY_DISABLED = 1, 2, 3, 4
CLAIM_CREDITED, CLAIM_ALREADY = 1, 2


def _model_tokens(entry: dict[str, Any]) -> float:
    """One model's tokens for one day, summed from the four components.

    The upstream reports two totals that DISAGREE: the per-model `total_token`
    includes cache reads, while the per-day `total_token` does not - on this
    account they differ by ~1.9x, and the difference is exactly the cache-read
    part. Reading either aggregate therefore makes a bar that does not match
    the segments under it, so the four components are summed instead and the
    aggregates are never touched.
    """
    return sum(
        _amount(entry.get(key))
        for key in ("input_token", "cache_create_token", "cache_read_token", "output_token")
    )


class MiniMaxCheckin:
    """The seven-day grant MiniMax Code's 「每日签到」 card hands out."""

    def __init__(self, path: Path | None = None, state_path: Path | None = None) -> None:
        self.path = path or (dsh_home() / ".minimaxcode-auth.json")
        self.state_path = state_path or (dsh_home() / ".minimaxcode-state.json")
        # 一次 status/claim 里 realUserID 会被用到两次（读状态、领奖励）：
        # 按 token 记住，别为同一份身份多打一次上游。实例每次快照都是新的，
        # 不会跨令牌轮换留存。
        self._user_ids: dict[str, str] = {}

    # -- credential ---------------------------------------------------------

    def credential(self) -> dict[str, Any] | None:
        document = read_json(self.path)
        if not document:
            return None
        token = document.get("accessToken")
        if not isinstance(token, str) or not token:
            return None
        return document

    @staticmethod
    def _expiring(document: dict[str, Any], margin_ms: int = 120_000) -> bool:
        expires = document.get("expiresAtMs")
        return isinstance(expires, (int, float)) and expires - _now_ms() <= margin_ms

    def _refresh(self, document: dict[str, Any]) -> dict[str, Any]:
        """Exchange the refresh token, and write the rotated pair back.

        The authorization server rotates both halves. Keeping the new pair in a
        local variable would leave this file holding a refresh token that the
        server has already burned — and the DSH plugin reads this very file, so
        that would break the plugin's next request too.
        """
        refresh_token = document.get("refreshToken")
        if not isinstance(refresh_token, str) or not refresh_token:
            raise CheckinError("凭证已过期，且没有 refresh token —— 请在 MiniMax Code 里重新登录")

        region = self._region_of(document)
        fields = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": str(document.get("clientId") or "mcode-public"),
            "scope": " ".join(document.get("scopes") or ["agent.default"]),
            "audience": str(document.get("audience") or "agent-backend"),
        }
        status, payload = _http(
            f"{MINIMAX_AUTH_HOSTS[region]}{MINIMAX_TOKEN_PATH}",
            method="POST",
            headers={"accept": "application/json"},
            form_body=fields,
        )
        token = payload.get("access_token") if isinstance(payload, dict) else None
        if status != 200 or not isinstance(token, str) or not token:
            raise CheckinError(f"续期失败（HTTP {status}），请在 MiniMax Code 里重新登录")

        expires_in = payload.get("expires_in")
        document["accessToken"] = token
        document["refreshToken"] = payload.get("refresh_token") or refresh_token
        if isinstance(expires_in, (int, float)):
            document["expiresAtMs"] = _now_ms() + int(expires_in * 1000)
        document["obtainedAtMs"] = _now_ms()
        _write_json_private(self.path, document)
        return document

    def _token(self) -> dict[str, Any]:
        """The credential to call the account API with, refreshed if needed.

        Re-reads under the file's lock, so a refresh another thread has already
        performed is reused rather than repeated: the useless case is two
        requests arriving with an expired token, both deciding to refresh, and
        the second one presenting a refresh token the first has just rotated.
        """
        with credential_lock(self.path):
            document = self.credential()
            if document is None:
                raise CheckinError(
                    "未找到 MiniMax Code 登录凭证（~/.dsh/.minimaxcode-auth.json）"
                )
            if self._expiring(document):
                document = self._refresh(document)
            return document

    @staticmethod
    def _region_of(document: dict[str, Any]) -> str:
        """Region of the stored pair. `cn` unless the file says otherwise.

        The plugin's own setting is the authority, but it lives in the DSH
        profile rather than next to the credential, so an explicit
        `MINIMAX_REGION` (or a `region` field) wins and `cn` is the default.
        """
        preferred = (os.environ.get("MINIMAX_REGION") or document.get("region") or "").strip()
        return preferred if preferred in MINIMAX_ACCOUNT_HOSTS else "cn"

    # -- re-authorization ---------------------------------------------------

    def login(self, region: str = "cn") -> dict[str, Any]:
        """Re-authorize through the app's own device-code grant (RFC 8628).

        This is the only recovery when the refresh token is spent: the
        authorization server answers `invalid_grant` for it forever, so no
        amount of retrying produces a new pair. The person signs in to their own
        account in their own browser — this process never sees a password.

        The resulting pair is the same `mmoat_` kind the desktop app holds, so
        it serves the gateway, the credits and the daily grant alike.
        """
        verifier = base64.urlsafe_b64encode(os.urandom(32)).rstrip(b"=").decode()
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode()).digest()
        ).rstrip(b"=").decode()

        status, device = _http(
            f"{MINIMAX_AUTH_HOSTS[region]}/oauth2/device/code",
            method="POST",
            headers={"accept": "application/json"},
            form_body={
                "client_id": "mcode-public",
                "scope": "agent.default",
                "audience": "agent-backend",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
        )
        if status != 200 or not isinstance(device, dict):
            raise CheckinError(f"无法发起登录（HTTP {status}）")

        user_code = device.get("user_code")
        # `verification_uri_complete` carries the code in the URL. The bare
        # `verification_uri` does NOT, and opening it alone answers "缺少有效的
        # user_code" — so the complete one is what gets printed.
        uri = device.get("verification_uri_complete") or device.get("verification_uri")
        expires_in = device.get("expires_in") if isinstance(device.get("expires_in"), (int, float)) else 300
        interval = device.get("interval") if isinstance(device.get("interval"), (int, float)) else 5
        print("请在浏览器中打开下面的链接完成授权（已包含验证码）：")
        print(f"  {uri}")
        print(f"  验证码（若页面要求手填）：{user_code}")
        print(f"（{int(expires_in)} 秒内有效）")

        deadline = time.time() + float(expires_in)
        while time.time() < deadline:
            time.sleep(float(interval))
            status, payload = _http(
                f"{MINIMAX_AUTH_HOSTS[region]}/oauth2/token",
                method="POST",
                headers={"accept": "application/json"},
                form_body={
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                    "device_code": device.get("device_code", ""),
                    "client_id": "mcode-public",
                    "audience": "agent-backend",
                    "code_verifier": verifier,
                },
            )
            if status == 200 and isinstance(payload, dict):
                token = payload.get("access_token")
                if isinstance(token, str) and token:
                    document = {
                        "schemaVersion": 1,
                        "clientId": "mcode-public",
                        "scopes": ["agent.default"],
                        "audience": "agent-backend",
                        "accessToken": token,
                        "refreshToken": payload.get("refresh_token") or "",
                        "obtainedAtMs": _now_ms(),
                    }
                    if isinstance(payload.get("expires_in"), (int, float)):
                        document["expiresAtMs"] = _now_ms() + int(payload["expires_in"] * 1000)
                    _write_json_private(self.path, document)
                    print("✅  登录完成，凭证已写入 ~/.dsh/.minimaxcode-auth.json")
                    return document
            # `authorization_pending` / `slow_down` are normal while waiting.
            error = payload.get("error") if isinstance(payload, dict) else None
            if error not in (None, "authorization_pending", "slow_down"):
                raise CheckinError(f"授权失败：{error}")
        raise CheckinError("设备码已过期，请重新执行登录")

    # -- endpoints ----------------------------------------------------------

    def _real_user_id(self, region: str, token: str) -> str:
        """账号的 ``realUserID`` —— 官方签到请求签名里的 ``user_id``。

        取不到就拒绝构造签到请求（fail-closed），绝不回退到不带客户端形态的裸
        Bearer 请求：那种请求上游会回一个"成功"却从不到账（见 signin.py 的说明）。
        """
        cached = self._user_ids.get(token)
        if cached:
            return cached
        now_ms = _now_ms()
        origin = MINIMAX_SIGNIN_HOSTS[region]
        url, headers = signin_protocol.identity_request(
            origin,
            token,
            now_ms=now_ms,
            timezone_offset=signin_protocol.timezone_offset_seconds(now_ms),
            region="cn" if region == "cn" else "en",
        )
        status, payload = _http(url, headers=headers)
        if status != 200 or not isinstance(payload, dict):
            raise CheckinError(f"账号身份接口返回 HTTP {status}")
        real_user_id = signin_protocol.parse_real_user_id(payload)
        if not real_user_id:
            raise CheckinError("读取不到账号身份（realUserID），无法按官方形态签到")
        self._user_ids[token] = real_user_id
        return real_user_id

    def _signin(self, region: str, path: str, method: str, token: str) -> Any:
        """一次官方 CLI 形态的签到网关请求（带客户端参数与归属签名）。

        2026-12-18 实测：裸 Bearer + timezone_id 的领取会回 ``claim_result = 1``
        却从不到账；换成官方形态后同一账号立刻到账、重复领取回 ``claim_result = 2``。
        细节与逐字算法见 ``signin.py``。
        """
        user_id = self._real_user_id(region, token)
        now_ms = _now_ms()
        origin = MINIMAX_SIGNIN_HOSTS[region]
        url, headers, body = signin_protocol.signed_signin_request(
            origin,
            path,
            method,
            token,
            user_id=user_id,
            now_ms=now_ms,
            timezone_offset=signin_protocol.timezone_offset_seconds(now_ms),
            region="cn" if region == "cn" else "en",
            product_id=region,
            timezone_id="Asia/Shanghai" if region == "cn" else "UTC",
        )
        status, payload = _http(
            url,
            method=method,
            headers=headers,
            json_body=body,
        )
        if status != 200 or not isinstance(payload, dict):
            raise CheckinError(f"签到接口返回 HTTP {status}")
        base = payload.get("base_resp")
        if isinstance(base, dict):
            code = base.get("status_code")
            if isinstance(code, (int, float)) and code != 0:
                message = base.get("status_msg") or f"状态码 {code}"
                raise CheckinError(f"签到接口拒绝：{message}")
        return payload.get("data")

    @staticmethod
    def _panel_of(data: Any) -> dict[str, Any] | None:
        if not isinstance(data, dict):
            return None
        days = data.get("days")
        if not isinstance(days, list) or not days:
            return None
        parsed: list[dict[str, Any]] = []
        for entry in days:
            if not isinstance(entry, dict):
                continue
            points = entry.get("points")
            status = entry.get("status")
            if not all(isinstance(value, (int, float)) for value in (points, status)):
                continue
            parsed.append(
                {
                    "points": int(points),
                    "status": int(status),
                    "isToday": entry.get("is_today") is True,
                }
            )
        if not parsed:
            return None
        return {"days": parsed, "scene": data.get("scene")}

    # -- operations ---------------------------------------------------------

    def status(self) -> CheckinResult:
        try:
            document = self._token()
        except CheckinError as exc:
            return CheckinResult("minimax", "MiniMax Code", "unavailable", False, str(exc))

        region = self._region_of(document)
        try:
            panel = self._panel_of(self._signin(region, MINIMAX_SIGNIN_STATUS, "GET", document["accessToken"]))
        except CheckinError as exc:
            return CheckinResult(
                "minimax", "MiniMax Code", "error", False, f"无法读取签到状态：{exc}", expiry=_iso(document.get("expiresAtMs"))
            )
        if panel is None:
            return CheckinResult("minimax", "MiniMax Code", "error", False, "签到状态返回了无法识别的响应")

        today = next((day for day in panel["days"] if day["isToday"]), None)
        claimable = bool(today and today["status"] == DAY_CLAIMABLE)
        if today is None:
            state, message = "unavailable", "签到活动当前没有可领取的日期"
        elif today["status"] == DAY_CLAIMED:
            state, message = "already", f"今天已签到，本次奖励 {today['points']} 积分"
        elif claimable:
            state, message = "ready", f"今天可领 {today['points']} 积分"
        elif today["status"] == DAY_DISABLED:
            state, message = "unavailable", "今天没有可领取的积分"
        else:
            state, message = "unavailable", "今天尚未开放签到"

        result = CheckinResult(
            "minimax",
            "MiniMax Code",
            state,
            True,
            message,
            claimable=claimable,
            today_points=today["points"] if today else 0,
            cycle_points=sum(day["points"] for day in panel["days"]),
            claimed_days=sum(1 for day in panel["days"] if day["status"] == DAY_CLAIMED),
            expiry=_iso(document.get("expiresAtMs")),
        )
        result.extra["region"] = region
        return result

    def run(self, *, claim: bool = True) -> CheckinResult:
        """Read the cycle and claim today's grant when there is one to claim.

        Claiming is guarded twice: the status route has to say the day is
        claimable, and the upstream is idempotent per day anyway. Nothing here
        retries a claim — a business refusal means the day is spent.
        """
        result = self.status()
        if not claim or not result.ok or not result.claimable:
            return result

        try:
            document = self._token()
            region = result.extra.get("region") or self._region_of(document)
            data = self._signin(
                region,
                MINIMAX_SIGNIN_CLAIM,
                "POST",
                document["accessToken"],
            )
        except CheckinError as exc:
            result.state = "error"
            result.ok = False
            result.message = f"签到失败：{exc}"
            return result

        claim_result = data.get("claim_result") if isinstance(data, dict) else None
        points = data.get("points") if isinstance(data, dict) else None

        submitted = (
            claim_result == CLAIM_CREDITED
            or (claim_result is None and isinstance(points, (int, float)))
        )
        if submitted:
            # 领取回执会撒谎：网关曾对 mcode 形状返回 claim_result=1 / points=400，
            # 但 signin/status 依旧「今天可领」、余额不动。只有复核状态真的变成
            # 已签到，才算领到；否则报失败，别把假成功写进插件状态或面板按钮。
            verified = self._claimed_today(region, document["accessToken"])
            if verified is False:
                result.state = "error"
                result.ok = False
                result.message = "签到接口返回成功但积分未到账，请稍后重试"
                return result
            if verified is None:
                result.state = "error"
                result.ok = False
                result.message = "签到已提交，但无法复核到账状态，请刷新后再试"
                return result
            result.state = "claimed"
            result.message = f"签到成功，领取 {int(points or result.today_points)} 积分"
        elif claim_result == CLAIM_ALREADY:
            result.state = "already"
            result.message = "今天已签到，无需再领"
        else:
            result.state = "error"
            result.ok = False
            result.message = "签到接口没有返回可识别的结果"
            return result

        result.claimable = False
        result.today_points = int(points or result.today_points)
        if result.state == "claimed":
            self._remember_claim(int(points or 0))
        return result

    def _claimed_today(self, region: str, token: str) -> bool | None:
        """复核今天的签到状态：已签到 True、仍可领 False、无法确认 None。"""
        try:
            panel = self._panel_of(self._signin(region, MINIMAX_SIGNIN_STATUS, "GET", token))
        except CheckinError:
            return None
        if panel is None:
            return None
        today = next((day for day in panel["days"] if day["isToday"]), None)
        if today is None:
            return None
        return today["status"] == DAY_CLAIMED

    def _remember_claim(self, points: int) -> None:
        """Record the claim in the plugin's own state file, additively.

        The plugin uses this file to decide whether today was already claimed,
        so writing it keeps its card honest. Every other field — `autoCheckin`,
        a pending device login — is preserved: this file is not ours alone.
        """
        document = read_json(self.state_path) or {"schemaVersion": 1, "autoCheckin": False}
        document["lastClaimDay"] = local_day()
        document["lastClaimAtMs"] = _now_ms()
        document["lastClaimPoints"] = points
        try:
            _write_json_private(self.state_path, document)
        except OSError:
            pass

    # -- balance ------------------------------------------------------------

    def _ledger(self, region: str, token: str) -> list[dict[str, Any]]:
        """Every credit grant still on the books, oldest grant first.

        Two figures come from two places on purpose:
          * the BALANCE is `op_credit_summary.total_remaining_amount` from the
            membership endpoint - the same number the app's settings page shows;
          * the BREAKDOWN is this ledger, one row per grant.
        They agree whenever nothing is in flight, so the ledger is allowed to be
        the source of the rows and the membership call to be the source of the
        total. Grants with no `expire_at_ms` are dropped: a grant with no expiry
        cannot be placed on the panel's expiry timeline.
        """
        lots: list[dict[str, Any]] = []
        for page in range(1, MINIMAX_LEDGER_MAX_PAGES + 1):
            status, payload = _http(
                f"{MINIMAX_ACCOUNT_HOSTS[region]}{MINIMAX_CREDIT_DETAILS_PATH}"
                f"?page_number={page}&page_size={MINIMAX_LEDGER_PAGE_SIZE}",
                headers={"authorization": f"Bearer {token}", "accept": "application/json"},
            )
            if status != 200 or not isinstance(payload, dict):
                raise CheckinError(f"积分台账返回 HTTP {status}")
            base = payload.get("base_resp")
            if isinstance(base, dict):
                code = base.get("status_code")
                if isinstance(code, (int, float)) and code != 0:
                    raise CheckinError(f"积分台账拒绝：{base.get('status_msg') or code}")

            batch = payload.get("details")
            if not isinstance(batch, list):
                break
            collected = 0
            for entry in batch:
                if not isinstance(entry, dict):
                    continue
                granted = entry.get("granted_at_ms")
                expires = entry.get("expire_at_ms")
                if not isinstance(expires, (int, float)):
                    continue
                collected += 1
                total = _amount(entry.get("granted_amount"))
                remain = _amount(entry.get("remaining_amount"))
                used = entry.get("consumed_amount")
                lots.append(
                    {
                        "name": MINIMAX_CREDIT_GROUPS.get(
                            entry.get("credit_type"), ("other", "其他积分")
                        )[1],
                        "group": MINIMAX_CREDIT_GROUPS.get(
                            entry.get("credit_type"), ("other", "其他积分")
                        )[0],
                        "total": round(total, 4),
                        "remain": round(remain, 4),
                        # Trust the server's own consumed figure when present;
                        # only derive it when the field is missing.
                        "used": round(
                            _amount(used) if used is not None else max(0.0, total - remain), 4
                        ),
                        "grantedAt": _local_ts(granted),
                        "expireAt": _local_ts(expires),
                        "days": _days_left(expires),
                        "grantedMs": int(granted) if isinstance(granted, (int, float)) else 0,
                        "expireMs": int(expires),
                    }
                )
            if collected < MINIMAX_LEDGER_PAGE_SIZE:
                break
        lots.sort(key=lambda lot: (lot["grantedAt"] or "", lot["expireAt"] or ""))
        return lots

    def _daily_usage(
        self, region: str, token: str
    ) -> tuple[list[dict[str, Any]] | None, str | None]:
        """Per-day, per-model token consumption, oldest day first.

        Returns `(days, error)` and never raises: the chart is a second view of
        the account, and a usage route that has moved must not take the balance
        and the credit ledger down with it.

        Shape: `[{date, total, models: [{model, tokens}]}]`. A day with no usage
        is dropped rather than reported as zero - the frontend walks the range
        and needs to tell "nothing happened" from "no data", and a 365-entry
        array of zeros would make every bar look measured.

        Measured on 2026-11-29: `date_model_usage` carries one row per day with
        `total_token` and a `models` array; `daily_token_usage` is the same
        series flattened, and it counts CACHE READS differently from
        `total_token` (they differ by ~1.9x on this account), so the per-day
        rows are the source and the flat array is not read at all.
        """
        url = f"{MINIMAX_OPEN_HOSTS[region]}{MINIMAX_USAGE_SUMMARY_PATH}?{MINIMAX_USAGE_QUERY}"
        try:
            status, payload = _http(
                url,
                headers={"authorization": f"Bearer {token}", "accept": "application/json"},
            )
        except Exception as exc:  # noqa: BLE001 - a chart must not raise
            return None, f"用量接口不可用：{exc}"
        if status != 200 or not isinstance(payload, dict):
            return None, f"用量接口返回 HTTP {status}"
        base = payload.get("base_resp")
        if isinstance(base, dict):
            code = base.get("status_code")
            if isinstance(code, (int, float)) and code != 0:
                return None, f"用量接口拒绝：{base.get('status_msg') or code}"

        rows = payload.get("date_model_usage")
        if not isinstance(rows, list):
            return None, "用量接口响应里没有 date_model_usage"

        days: list[dict[str, Any]] = []
        for row in rows[-MINIMAX_USAGE_MAX_DAYS:]:
            if not isinstance(row, dict):
                continue
            date = row.get("date")
            if not isinstance(date, str) or len(date) < 10:
                continue
            models: list[dict[str, Any]] = []
            for entry in row.get("models") or []:
                if not isinstance(entry, dict):
                    continue
                tokens = _model_tokens(entry)
                if tokens <= 0:
                    continue
                models.append({"model": str(entry.get("model") or "其他"), "tokens": round(tokens, 4)})
            models.sort(key=lambda item: item["tokens"], reverse=True)
            total = sum(item["tokens"] for item in models)
            if total <= 0:
                continue
            days.append({"date": date[:10], "total": round(total, 4), "models": models})
        days.sort(key=lambda day: day["date"])
        return days, None

    def balance(self) -> dict[str, Any]:
        """Remaining / granted / used credits, the grants behind them, and expiry.

        Read-only apart from the credential refresh `_token()` may perform.
        Raises CheckinError on failure; the snapshot layer turns that into a
        `balanceError` field so a broken balance never hides the check-in card.
        """
        document = self._token()
        region = self._region_of(document)
        token = document["accessToken"]

        status, payload = _http(
            f"{MINIMAX_ACCOUNT_HOSTS[region]}{MINIMAX_MEMBERSHIP_PATH}",
            method="POST",
            headers={"authorization": f"Bearer {token}", "accept": "application/json"},
            json_body={},
        )
        if status != 200 or not isinstance(payload, dict):
            raise CheckinError(f"积分余额返回 HTTP {status}")
        summary = payload.get("op_credit_summary")
        if not isinstance(summary, dict):
            raise CheckinError("积分余额响应里没有 op_credit_summary")

        # `total_remains_credit` and `opcredit_balance` are the pre-migration
        # books: on a migrated account they are both 0, so reading them would
        # report an empty wallet to a full one.
        remain = _amount(summary.get("total_remaining_amount"))
        purchased = _amount(summary.get("purchased_remaining_amount"))
        free = _amount(summary.get("free_remaining_amount"))

        lots = self._ledger(region, token)
        totals = _squash_total(lots)
        # The chart is consumption, so it comes from the usage summary rather
        # than from the grants. It is allowed to fail on its own: a broken
        # usage route must not cost the balance and the ledger.
        usage, usage_error = self._daily_usage(region, token)

        return {
            "remain": round(remain, 4),
            "purchased": round(purchased, 4),
            "free": round(free, 4),
            "granted": totals["granted"],
            "used": totals["used"],
            "usage": usage,
            "usageError": usage_error,
            "items": lots,
            # The ledger's own remain total, kept for the case where the two
            # numbers drift apart mid-write: the rows always add up to this.
            "ledgerRemain": totals["remain"],
            **_expiry_summary(lots),
        }

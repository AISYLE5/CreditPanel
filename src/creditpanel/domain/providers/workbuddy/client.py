"""WorkBuddy 计费客户端。

一次请求可能要跨越三个不同的上游限制，它们都不是"重试一下就好"的那种：

* **单次窗口 32 天**：跨度超过 32 天服务端返回空结果（不是报错）。
* **单响应 3000 条**：连 `total` 一起截断，所以 `len(rows) < total` 发现不了
  丢数据。因此区间从不整体查询，而是按 8 天一个窗口并发取，撞上限就二分重试。
* **按账号限流**：APISIX 网关突发过多回 429。请求根本没被处理，所以读接口
  重试是安全的；但立即重试只会再撞一次，所以要退避 + 限同账号的在途并发。

写接口（签到领取）走 `_post_raw`，业务 400 原样返回、绝不重试——重复 POST
会掩盖真实结果。只有 429 会退避，因为那时请求还没到业务服务，不存在重复发放。

协议常量见 `protocol.py`；上面每条限制的实测依据都写在本文件对应位置。
"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from typing import Any, Callable

from creditpanel.core import config
from creditpanel.core.cache import CachedValue
from creditpanel.core.daycache import DiskDayCache
from creditpanel.core.errors import WorkBuddyError
from creditpanel.core.http import backoff_seconds, pacer_for, retry_after_seconds

from .credential import Credential, _rejected_message, _string
from .aggregate import (
    _decode_name,
    _fmt_ms,
    _is_sentinel_expiry,
    _num,
)
from .protocol import (
    CHECKIN_CLAIM_ROUTE,
    CHECKIN_STATUS_ROUTE,
    CONCURRENCY,
    DEFAULT_PRODUCT_CODE,
    FIRST_PAGE_SIZE,
    MAX_QUERY_DAYS,
    MAX_WINDOW_DAYS,
    REFRESH_ROUTE,
    RESOURCE_ROUTE,
    USAGE_ROUTE,
)

# 缓存里"还没查过"与"查过、结果为 None"必须能区分。
_UNSET = object()

# 磁盘缓存里附带事实的键名：最早有数据的那天。
META_EARLIEST = "earliest"

# 那条事实最多信多久。回探要 3–14 秒，而复用的代价是可能漏掉后来才补进来的
# 更早数据，所以给它一天的有效期：一天之内几乎不会变，一天之后再问一次也不亏。
META_EARLIEST_TTL_SECONDS = 24 * 3600.0


def _earliest_from_meta(stored: Any) -> date | None:
    """把磁盘里那条附带事实解成一个日期，过期或形状不对都返回 None。"""
    if not isinstance(stored, dict):
        return None
    day = stored.get("day")
    at = stored.get("at")
    if not isinstance(day, str) or not isinstance(at, (int, float)):
        return None
    if time.time() - float(at) >= META_EARLIEST_TTL_SECONDS:
        return None
    try:
        return date.fromisoformat(day)
    except ValueError:
        return None


_DayChunk = tuple[list[dict[str, Any]], int]


class BillingClient:
    """WorkBuddy 计费接口的线程安全客户端。

    凭证来源是**必填**的外部依赖，而不是"读机器上最新的那个文件"：计费接口
    是按账号结算的，一个自己去猜凭证的客户端会在多账号机器上悄悄把别人的
    余额显示出来。账号池给每个账号绑一个客户端，注入该账号的凭证提供者。
    """

    def __init__(
        self,
        credential_provider: Callable[[], Credential],
        *,
        product_code: str = DEFAULT_PRODUCT_CODE,
        on_credential: Callable[[Credential], None] | None = None,
    ):
        self.product_code = product_code
        self._credential_provider = credential_provider
        self._on_credential = on_credential
        self._lock = threading.Lock()
        self._cred: Credential | None = None
        self._cred_read_at = 0.0
        # Response cache keyed by (start, end). Upstream data only moves when a
        # request is made, so re-running a query within a few seconds is waste;
        # a stored wider window also serves narrower queries (see _cache_get).
        self._usage_cache: OrderedDict[tuple[str, str], tuple[float, dict[str, Any]]] = OrderedDict()
        self._usage_generation = 0
        self._day_cache: OrderedDict[date, _DayChunk] = OrderedDict()
        self._credits_cache = CachedValue[dict[str, Any]]()
        self._checkin_cache = CachedValue[dict[str, Any]]()
        # Oldest day with usage; only ever moves earlier, so no TTL is needed.
        self._earliest_day: Any = _UNSET
        self._cache_lock = threading.Lock()
        # 已完成日历日的磁盘缓存：进程重启后仍然可用，否则每次启动都要把
        # 整个区间重新拉一遍（30 天 ≈ 30 次往返）。按账号 uid 隔离，惰性创建。
        self._disk_days: Any = None
        self._disk_days_lock = threading.Lock()

    # ---------------- credential handling ----------------

    def credential(self, *, force: bool = False) -> Credential:
        """Return a usable credential, re-reading the file and refreshing if due.

        The desktop file is read-only for us, so the only way to survive an
        expired access token without the app running is the refresh endpoint.
        Refresh is attempted only inside the margin (or once the token has
        actually expired), and a failed refresh still yields the stored token
        while it is valid, so an unreachable refresh endpoint cannot take down
        a session that works.
        """
        with self._lock:
            fresh = (
                self._cred is not None
                and not force
                and (time.time() - self._cred_read_at) < config.CRED_TTL_SECONDS
                and not self._needs_refresh(self._cred)
            )
            if fresh:
                return self._cred
            cred = self._credential_provider()
            self._cred = cred
            self._cred_read_at = time.time()
            self._publish(cred)
            if self._needs_refresh(cred):
                self._cred = self._refresh(cred)
                self._publish(self._cred)
            return self._cred

    def _publish(self, cred: Credential) -> None:
        """Hand a freshly obtained credential to whoever owns it.

        The pool binds one client per account, so a refreshed token has to go
        back to that account: without this, the forced re-read on the 401
        retry path would resurrect the very token the refresh just replaced,
        and the request would be rejected a second time for the same reason.
        """
        if self._on_credential is not None:
            self._on_credential(cred)

    @staticmethod
    def _needs_refresh(cred: Credential) -> bool:
        """Whether the access token is inside the refresh margin."""
        if not cred.expires_at:
            return bool(cred.refresh_token)
        return time.time() + config.REFRESH_MARGIN_SECONDS >= cred.expires_at / 1000

    def _refresh(self, cred: Credential) -> Credential:
        """Trade the refresh token for a new access token; never raises.

        Upstream answers `{code, data:{accessToken, refreshToken?, expiresIn?,
        domain?}}` with `expiresIn` in SECONDS, so the new expiry is computed
        from now rather than patched into the old value.
        """
        if not cred.refresh_token:
            return cred

        headers = {
            "Accept": "application/json, text/plain, */*",
            "X-Requested-With": "XMLHttpRequest",
            "Origin": cred.billing_base,
            "Referer": f"{cred.billing_base}/",
            "User-Agent": "CLI/2.63.2 CodeBuddy/2.63.2",
            # The refresh token travels in this header, not in the body.
            "X-Refresh-Token": cred.refresh_token,
            "X-Auth-Refresh-Source": "workbuddy",
        }
        request = urllib.request.Request(
            f"{cred.billing_base}{REFRESH_ROUTE}",
            data=b"",
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            return cred

        if not isinstance(body, dict) or body.get("code") not in (0, None):
            return cred
        data = body.get("data")
        if not isinstance(data, dict):
            return cred
        token = data.get("accessToken") or data.get("access_token")
        if not isinstance(token, str) or not token:
            return cred

        expires_in = data.get("expiresIn")
        expires_at = cred.expires_at
        if isinstance(expires_in, (int, float)) and expires_in > 0:
            expires_at = int((time.time() + float(expires_in)) * 1000)
        domain = data.get("domain")
        return Credential(
            access_token=token,
            uid=cred.uid,
            domain=domain if isinstance(domain, str) and domain else cred.domain,
            nickname=cred.nickname,
            expires_at=expires_at,
            refresh_token=_string(data.get("refreshToken")) or cred.refresh_token,
            refresh_expires_at=cred.refresh_expires_at,
        )

    def _headers(self, cred: Credential) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {cred.access_token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
            "X-User-Id": cred.uid,
            "X-Domain": cred.domain,
            "X-Requested-With": "XMLHttpRequest",
            "Origin": cred.billing_base,
            "Referer": f"{cred.billing_base}/profile/plans-usage",
            "User-Agent": "CLI/2.63.2 CodeBuddy/2.63.2",
        }

    @staticmethod
    def _throttled_message(
        route: str, attempts: int, exc: urllib.error.HTTPError, raw: str = ""
    ) -> str:
        """Explain a 429 that survived every retry, with something to do about it."""
        if not raw:
            try:
                raw = exc.read(200).decode("utf-8", "replace")
            except Exception:
                pass
        detail = raw.strip()[:200]
        return (
            f"{route} 被上游限流（HTTP 429 {detail or 'Too Many Requests'}），"
            f"连续 {attempts} 次请求均被拒绝（已按指数退避自动重试）。"
            "请稍等片刻再点「刷新」；若正在查看「全部」区间，"
            "先切到较短的时间范围可以显著减少请求数。"
        )

    def _post(self, route: str, body: dict[str, Any]) -> dict[str, Any]:
        """POST a billing route.

        Three distinct retry cases, deliberately kept apart:

        * 401/403 - the token may have rotated on disk. Re-read the credential
          ONCE and retry. More attempts cannot help.
        * 429 - the APISIX gateway rate-limited this account. The request was
          never processed, so retrying is safe (unlike a business 400). Back
          off exponentially, jittered, and share a cooldown with every other
          request for the same account so the sibling day requests do not
          immediately re-trip the limiter.
        * anything else - a real error, reported verbatim.

        All of this is idempotent for the read routes (usage, credits,
        check-in status), which is every caller of this method.
        """
        payload = json.dumps(body).encode()
        force_credential = False
        auth_retried = False
        throttle_tries = 0

        while True:
            cred = self.credential(force=force_credential)
            force_credential = False
            pacer = pacer_for((cred.uid, cred.billing_base))
            req = urllib.request.Request(
                f"{cred.billing_base}{route}",
                data=payload,
                headers=self._headers(cred),
                method="POST",
            )

            def send() -> dict[str, Any]:
                with urllib.request.urlopen(req, timeout=45) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            try:
                data = pacer.request(send)
            except urllib.error.HTTPError as exc:
                if exc.code in (401, 403):
                    if not auth_retried:
                        auth_retried = True
                        force_credential = True
                        continue  # token may have rotated; re-read and retry
                    raise WorkBuddyError(_rejected_message(cred)) from exc
                if exc.code == 429:
                    throttle_tries += 1
                    if throttle_tries >= config.MAX_429_ATTEMPTS:
                        raise WorkBuddyError(
                            self._throttled_message(route, throttle_tries, exc)
                        ) from exc
                    delay = backoff_seconds(throttle_tries, retry_after_seconds(exc.headers))
                    time.sleep(delay)
                    continue
                detail = ""
                try:
                    detail = exc.read(200).decode("utf-8", "replace")
                except Exception:
                    pass
                raise WorkBuddyError(f"{route} 返回 HTTP {exc.code} {detail}") from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                raise WorkBuddyError(f"网络请求失败：{exc}") from exc
            except ValueError as exc:
                raise WorkBuddyError(f"{route} 返回非 JSON 响应") from exc

            code = data.get("code")
            if code not in (0, None):
                raise WorkBuddyError(f"{route} 返回错误：{code} {data.get('msg')}")
            return data

    def _post_raw(self, route: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """POST and return (http_status, parsed body) without judging the code.

        The check-in claim route reports ordinary outcomes - "already claimed
        today" - as HTTP 400 with a JSON business code, so treating every
        non-2xx as a transport failure would turn a normal result into an error.
        Only network-level failures raise here.

        A 429 is NOT a business outcome: the gateway refused the request before
        it reached the claim service, so no credit can have been granted and a
        retry cannot double-claim. It therefore gets the same backoff as the
        read routes. HTTP 400/other codes are still returned verbatim.
        """
        payload = json.dumps(body).encode()
        force_credential = False
        auth_retried = False
        throttle_tries = 0

        while True:
            cred = self.credential(force=force_credential)
            force_credential = False
            pacer = pacer_for((cred.uid, cred.billing_base))
            req = urllib.request.Request(
                f"{cred.billing_base}{route}",
                data=payload,
                headers=self._headers(cred),
                method="POST",
            )

            def send() -> tuple[int, dict[str, Any]]:
                with urllib.request.urlopen(req, timeout=45) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))

            try:
                return pacer.request(send)
            except urllib.error.HTTPError as exc:
                raw = ""
                try:
                    raw = exc.read().decode("utf-8", "replace")
                except Exception:
                    pass

                if exc.code == 429:
                    throttle_tries += 1
                    if throttle_tries >= config.MAX_429_ATTEMPTS:
                        raise WorkBuddyError(
                            self._throttled_message(route, throttle_tries, exc, raw)
                        ) from exc
                    delay = backoff_seconds(throttle_tries, retry_after_seconds(exc.headers))
                    time.sleep(delay)
                    continue
                if exc.code in (401, 403):
                    if not auth_retried:
                        auth_retried = True
                        force_credential = True
                        continue
                    raise WorkBuddyError(_rejected_message(cred)) from exc

                try:
                    parsed = json.loads(raw)
                except ValueError:
                    raise WorkBuddyError(
                        f"{route} 返回 HTTP {exc.code} {raw[:200]}"
                    ) from exc
                return exc.code, parsed
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                raise WorkBuddyError(f"网络请求失败：{exc}") from exc
            except ValueError as exc:
                raise WorkBuddyError(f"{route} 返回非 JSON 响应") from exc

    # ---------------- public API ----------------

    def session(self) -> dict[str, Any]:
        """Report credential status for the health endpoint."""
        try:
            cred = self.credential()
        except WorkBuddyError as exc:
            return {"loggedIn": False, "detail": str(exc)}
        if cred.expired:
            # Reaching this point means a refresh was attempted and failed, so
            # say that rather than repeating the raw expiry.
            return {
                "loggedIn": False,
                "uid": cred.uid,
                "nickname": cred.nickname,
                "domain": cred.domain,
                "expiresAt": cred.expires_local,
                "detail": "凭证已过期且自动刷新失败，请打开一次 WorkBuddy 桌面端",
            }
        return {
            "loggedIn": True,
            "uid": cred.uid,
            "nickname": cred.nickname,
            "domain": cred.domain,
            "expiresAt": cred.expires_local,
            "detail": None,
        }

    def checkin(self) -> dict[str, Any]:
        """Daily check-in (签到) state: whether today's credits are claimable.

        `active` is false when no check-in campaign is running, in which case
        every other field is a zero value and the UI should hide the button
        rather than offer a claim that cannot succeed.

        NAMING TRAP - `streak_days` is NOT a consecutive-day streak. Verified
        against the live server: the field equals the number of entries in
        `checkin_dates` and also equals `total_credits / daily_credit`. The
        dates themselves contain gaps (2026-09-07, 09, 10, 11, 12, 14, 15), so
        "7" counts days claimed this season, not an unbroken run. The bundle's
        own fallback proves the same reading:
            totalCredits: status?.total_credits ?? streakDays * todayCredit
        and the official zh-CN strings render it as
            "本期已领 " + "{days} 天"  ->  "本期已领 7 天"
        So it is surfaced as `claimedDays` - and nothing else. A consecutive-day
        counter was derived from the same dates for a while, but it read as a
        live streak while it was really the longest historical run (and 0
        whenever the upstream sent no dates), so it is gone from the panel.
        """
        return self._checkin_cache.get(self._fetch_checkin, ttl=config.CHECKIN_TTL_SECONDS)

    def _fetch_checkin(self) -> dict[str, Any]:
        data = self._post(CHECKIN_STATUS_ROUTE, {})
        d = data.get("data") or {}

        dates = [str(x) for x in (d.get("checkin_dates") or []) if x]
        progress = [bool(x) for x in (d.get("week_progress") or [])]
        today = date.today().isoformat()

        claimed_days = int(_num(d.get("streak_days")))

        # Only the fields the panel actually renders are surfaced; the upstream
        # payload carries a dozen more (theme, season, streak bonuses, button
        # copy) that nothing consumes.
        return {
            "active": bool(d.get("active")),
            "todayCheckedIn": bool(d.get("today_checked_in")),
            # Trust the server's flag, but fall back to the date list so a stale
            # flag can never make the UI offer a claim that will be rejected.
            "claimable": bool(d.get("active"))
            and not (bool(d.get("today_checked_in")) or today in dates),
            # Days claimed during the campaign - see the NAMING TRAP note.
            "claimedDays": claimed_days,
            "dailyCredit": _num(d.get("daily_credit")),
            "todayCredit": _num(d.get("today_credit")),
            "weekCheckinDays": int(_num(d.get("week_checkin_days"))),
            "weekProgress": progress,
            "totalCredits": _num(d.get("total_credits")),
            "endTime": d.get("end_time") or None,
            "activityName": d.get("activity_name") or None,
        }

    def claim_checkin(self) -> dict[str, Any]:
        """Claim today's check-in credits.

        Deliberately uncached and never retried automatically: the upstream
        grants at most one reward per calendar day, so a duplicate call is
        harmless, but silently retrying a POST that may have already succeeded
        would hide the real outcome from the user.

        The numeric code alone CANNOT classify a failure: `code 10001` with
        HTTP 400 covers more than one outcome — the day's credits already
        claimed, or no campaign running at all.

        So on any business failure we re-read the status endpoint and let its
        `active` / `today_checked_in` flags decide, falling back to the server's
        own message.
        """
        status, body = self._post_raw(CHECKIN_CLAIM_ROUTE, {})
        code = body.get("code")
        msg = body.get("msg")

        if code in (0, None) and status == 200:
            d = body.get("data") or {}
            credit = _num(d.get("credit"))
            # Balances moved, so the cached copies are stale by definition.
            self.invalidate()
            return {
                "ok": True,
                "status": "claimed",
                "message": f"签到成功，领取 {credit:g} 积分" if credit else "签到成功",
            }

        # A failure moved nothing, but our cached status may still be the stale
        # "claimable" that let the user click, so drop it before re-reading.
        self.invalidate()
        try:
            st = self.checkin()
        except WorkBuddyError:
            st = {}

        active = st.get("active")
        checked_in = st.get("todayCheckedIn")

        if active is False:
            # No campaign is running - the status endpoint's own verdict.
            return {
                "ok": False,
                "status": "event_ended",
                "message": msg or "签到活动未开启或已过期",
            }
        if checked_in:
            return {
                "ok": False,
                "status": "already_claimed",
                "message": msg or "今天已签到，请明天再来",
            }

        # Campaign is live and today is not yet claimed, so this is a genuine
        # rejection (eligibility, risk control, ...). Keep the server's wording.
        numeric = int(_num(code))
        return {
            "ok": False,
            "status": "not_eligible" if numeric in config.CHECKIN_NOT_ELIGIBLE else "error",
            "message": msg or f"签到失败（HTTP {status}，code {code}）",
        }

    def credits(self) -> dict[str, Any]:
        """Remaining credits per package, with expiry."""
        return self._credits_cache.get(self._fetch_credits, ttl=config.CREDITS_TTL_SECONDS)

    def _fetch_credits(self) -> dict[str, Any]:
        data = self._post(
            RESOURCE_ROUTE,
            {
                "PageNumber": 1,
                "PageSize": 100,
                "ProductCode": self.product_code,
                "Status": [0, 3],
            },
        )
        accounts = (
            (((data.get("data") or {}).get("Response") or {}).get("Data") or {}).get("Accounts")
            or []
        )

        items: list[dict[str, Any]] = []
        for a in accounts:
            size = _num(a.get("CycleCapacitySize"))
            remain = _num(a.get("CycleCapacityRemain"))
            used = _num(a.get("CycleCapacityUsed"))
            # Packages with no cycle quota report only CapacityRemain.
            if size <= 0:
                if remain <= 0 and used <= 0:
                    remain = _num(a.get("CapacityRemain"))
                size = remain + used
            if size <= 0 and remain <= 0 and used <= 0:
                continue
            if used <= 0 and size > 0:
                used = max(0.0, size - remain)

            # Expiry: CycleEndTime is the real per-cycle end. DeductionEndTime is
            # normally identical, but some packages (e.g. 个人体验版) carry a
            # far-future sentinel there (~2034) meaning "no fixed expiry", which
            # would otherwise render as a nonsensical "2992 days left".
            cycle_end = (a.get("CycleEndTime") or "").strip() or None
            deduct_end = _fmt_ms(a.get("DeductionEndTime"))
            expire_at = cycle_end or deduct_end
            if deduct_end and _is_sentinel_expiry(deduct_end):
                expire_at = cycle_end

            # 入账时间：三个面板的批次表是同一张表，所以这一列也要有。
            # CreateTime 是毫秒时间戳；CycleStartTime 是本周期开始（通常更贴近
            # 「这笔积分什么时候到账」），两者都缺就留空，前端显示「—」。
            granted_at = (a.get("CycleStartTime") or "").strip() or _fmt_ms(a.get("CreateTime"))

            items.append(
                {
                    "name": _decode_name(a.get("PackageName"))
                    or a.get("SubProductName")
                    or a.get("PackageCode"),
                    "total": round(size, 4),
                    "remain": round(remain, 4),
                    "used": round(used, 4),
                    "grantedAt": granted_at,
                    "expireAt": expire_at,
                }
            )

        items.sort(key=lambda x: (x["remain"] <= 0, x["expireAt"] or "9999-12-31"))
        return {
            "remain": round(sum(i["remain"] for i in items), 4),
            "items": items,
        }

    def usage(self, start: date, end: date) -> dict[str, Any]:
        """All usage records in [start, end].

        Two separate upstream limits shape this, and neither one caps the range
        the panel can show:

        1. A single request may span at most MAX_WINDOW_DAYS (32) days - beyond
           that the server returns an empty result with no error.
        2. A single response is capped at 3000 records AND the reported `total`
           is clamped to 3000 too, so a wide window silently loses data
           (verified: a 30-day window returned exactly 3000 rows while the
           per-day sum was 3674, hiding ~6.7% of credits and dropping the newest
           hours entirely). Because `total` is clamped, `len(records) < total`
           cannot detect it.

        So the range is never sent as one big query. It is cut into
        USAGE_CHUNK_DAYS-day windows (8 by default, far inside both limits),
        fetched concurrently, and any window whose `total` hits the 3000 cap is
        split in half and retried - recursively, down to a single day, which
        is the smallest unit that can still be clamped. Windows also let a
        range exceed one upstream window at all: 07-01..08-01 plus
        08-01..09-01 is 60 days and never becomes a 60-day request.

        Per-day requests were the old shape and cost a round trip per day: a
        30-day view was 30 calls, ~9s. Eight-day windows cut that to 4 calls
        and ~2s for the same month, with identical records.
        """
        if end < start:
            raise WorkBuddyError("结束日期不能早于开始日期")
        span = (end - start).days + 1
        if span > MAX_QUERY_DAYS:
            raise WorkBuddyError(f"查询区间最长 {MAX_QUERY_DAYS} 天，当前 {span} 天")

        key = (start.isoformat(), end.isoformat())
        with self._cache_lock:
            generation = self._usage_generation
        cached = self._cache_get(key)
        if cached is not None:
            return cached

        days = [start + timedelta(days=i) for i in range(span)]

        # Yesterday and older never change, so cache those days and only hit
        # the network for days we have not seen. Today is always refetched
        # because it is still accumulating.
        #
        # Every day is resolved BEFORE anything is written back: the day cache
        # is bounded, so writing as we go could evict a day this same range
        # still needs. Reading first makes a range longer than the cache bound
        # correct by construction instead of silently short.
        today = date.today()
        resolved = self._cached_days([d for d in days if d < today])
        todo = [d for d in days if d not in resolved]
        truncated: set[date] = set()
        if todo:
            fetched, truncated = self._fetch_windows(todo)
            resolved.update(fetched)

        # Persist the completed days of this range in ONE write, and only the
        # ones just fetched: the disk file is rewritten as a whole, so writing
        # day by day re-serialized a multi-megabyte file once per day (30 times
        # for a 30-day view, measured 9.2s of a 10s first paint), and rewriting
        # days that were already on disk re-serialized the same bytes again.
        self._day_cache_put_many(
            {
                d: resolved[d]
                for d in todo
                if d < today and resolved.get(d) is not None and d not in truncated
            }
        )

        records: list[dict[str, Any]] = []
        # Upstream answers a day query with one row from the previous day at
        # 23:59, so the same record can arrive from two neighbouring windows.
        # Dedupe by requestId: counting it twice would inflate the request
        # total and draw the same credit on two bars.
        seen: set[str] = set()
        for day in days:
            chunk = resolved.get(day)
            if chunk is None:
                # _fetch_window only returns None on a transport failure, which
                # _post already raised on; treat a hole as empty rather than
                # dropping the whole range.
                continue
            for row in chunk[0]:
                request_id = row.get("requestId")
                if request_id:
                    if request_id in seen:
                        continue
                    seen.add(request_id)
                records.append(row)

        records.sort(key=lambda r: r.get("requestTime") or "", reverse=True)
        result = {
            "records": records,
            # Only a day that hit the 3000 cap on its own is worth warning
            # about: every wider window was split until it fit.
            "truncatedDays": [d.isoformat() for d in sorted(truncated)],
        }
        self._cache_put(key, result, generation)
        return result

    def _disk_day_cache(self) -> Any:
        """这个账号的磁盘日缓存，首次使用时按 uid 创建。

        uid 取自凭证：它决定缓存归属哪个账本。取不到就退回内存缓存，
        宁可不缓存也不把两个账号的数据混在一起。
        """
        if self._disk_days is not None:
            return self._disk_days
        with self._disk_days_lock:
            if self._disk_days is None:
                try:
                    uid = self.credential().uid
                except Exception:  # noqa: BLE001 - 拿不到身份就不落盘
                    uid = ""
                self._disk_days = DiskDayCache(uid) if uid else False
            return self._disk_days

    def warm_disk_cache(self) -> None:
        """把磁盘缓存读进内存，供启动路径预热。

        缓存文件是 10MB 量级的 JSON，`_load()` 实测 ~80ms。留着等首屏请求来
        付这笔钱，第一个请求就白白慢了一截；启动时提前读完，代价藏在浏览器
        打开之前。任何失败都无所谓——缓存是优化，不是依赖。
        """
        try:
            disk = self._disk_day_cache()
            if disk:
                disk.warm()
        except Exception:  # noqa: BLE001 - 预热失败绝不能挡住启动
            pass

    def _cached_days(self, days: list[date]) -> dict[date, _DayChunk]:
        """先保留整个区间的内存命中，再补读磁盘，避免回填时挤掉后面要用的天。"""
        with self._cache_lock:
            hits = {d: self._day_cache[d] for d in days if d in self._day_cache}
        if len(hits) == len(days):
            return hits
        disk = self._disk_day_cache()
        if disk:
            restored = {}
            for day in days:
                if day not in hits:
                    chunk = disk.get(day.isoformat())
                    if chunk is not None:
                        restored[day] = chunk
            self._remember_days(restored)
            hits.update(restored)
        return hits

    def _remember_days(self, chunks: dict[date, _DayChunk]) -> None:
        """磁盘回填与上游取数共用容量限制，按写入顺序淘汰。"""
        with self._cache_lock:
            for day, chunk in chunks.items():
                self._day_cache[day] = chunk
                self._day_cache.move_to_end(day)
            while len(self._day_cache) > config.DAY_CACHE_ENTRIES:
                self._day_cache.popitem(last=False)

    def _day_cache_put_many(self, chunks: dict[date, _DayChunk]) -> None:
        """把整段区间的已完成日一次性放进内存与磁盘。

        调用方已经滤掉了今天（它还在增长，落盘会让明天的读数变旧），所以这里
        只负责写。磁盘写入是一次性的：见 `DiskDayCache.put_many`。
        """
        if not chunks:
            return
        self._remember_days(chunks)
        disk = self._disk_day_cache()
        if disk:
            disk.put_many({day.isoformat(): chunk for day, chunk in chunks.items()})

    def _fetch_window(self, start: date, end: date) -> tuple[list[dict[str, Any]], int]:
        """One upstream request for [start, end], returning (rows, total).

        `total` is the upstream's own count, clamped to USAGE_PAGE_CAP - that
        clamp is the only signal that the window was too wide, because the
        reported total is clamped along with the rows.
        """
        data = self._post(
            USAGE_ROUTE,
            {
                "startTime": f"{start.isoformat()} 00:00:00",
                "endTime": f"{end.isoformat()} 23:59:59",
                "pageNum": 1,
                "pageSize": FIRST_PAGE_SIZE,
                "version": 2,
            },
        )
        payload = data.get("data") or {}
        return payload.get("data") or [], payload.get("total") or 0

    @staticmethod
    def _runs(days: list[date]) -> list[tuple[date, date]]:
        """Group sorted days into contiguous (start, end) runs."""
        runs: list[tuple[date, date]] = []
        for day in sorted(days):
            if runs and day == runs[-1][1] + timedelta(days=1):
                runs[-1] = (runs[-1][0], day)
            else:
                runs.append((day, day))
        return runs

    def _fetch_windows(
        self, days: list[date]
    ) -> tuple[dict[date, _DayChunk], set[date]]:
        """Fetch exactly these days from upstream, a window at a time.

        Windows of USAGE_CHUNK_DAYS days are issued concurrently; one whose
        `total` hits the 3000 cap is split in half and refetched, recursively,
        down to a single day (the smallest unit that can still be clamped).
        The result is bucketed back into per-day chunks so the rest of the
        client - day cache, aggregation, truncation warning - keeps working on
        the same shape it always had.

        Returns `(chunks, truncated_days)`; a truncated day is one that still
        hit the cap on its own, which no amount of splitting can fix.
        """
        windows: list[tuple[date, date]] = []
        for run_start, run_end in self._runs(days):
            cursor = run_start
            while cursor <= run_end:
                stop = min(cursor + timedelta(days=config.USAGE_CHUNK_DAYS - 1), run_end)
                windows.append((cursor, stop))
                cursor = stop + timedelta(days=1)

        buckets: dict[date, list[dict[str, Any]]] = {d: [] for d in days}
        by_iso = {d.isoformat(): d for d in days}
        truncated: set[date] = set()
        if windows:
            with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
                while windows:
                    futures = [(a, b, pool.submit(self._fetch_window, a, b)) for a, b in windows]
                    pending: list[tuple[date, date]] = []
                    for start, end, future in futures:
                        rows, total = future.result()
                        if total >= config.USAGE_PAGE_CAP:
                            if start < end:
                                mid = start + timedelta(days=(end - start).days // 2)
                                pending.append((start, mid))
                                pending.append((mid + timedelta(days=1), end))
                                continue
                            truncated.add(start)
                        for row in rows:
                            # A row outside the requested days means the
                            # upstream answered a wider window than asked;
                            # dropping it is safer than charting a day the
                            # caller never requested.
                            day = by_iso.get((row.get("requestTime") or "")[:10])
                            if day is not None:
                                buckets[day].append(row)
                    windows = pending

        return ({d: (rows, len(rows)) for d, rows in buckets.items()}, truncated)

    def _day_probe(self, start: date, end: date) -> bool:
        """Does [start, end] hold any usage? One request, one row.

        `total` is clamped to 3000 but is still 0 when there is genuinely
        nothing, so a single-row page answers "is there data here" without
        paying for the records. Measured at ~0.4-1.0s per call.
        """
        data = self._post(
            USAGE_ROUTE,
            {
                "startTime": f"{start.isoformat()} 00:00:00",
                "endTime": f"{end.isoformat()} 23:59:59",
                "pageNum": 1,
                "pageSize": 1,
                "version": 2,
            },
        )
        return bool(((data.get("data") or {}).get("total")))

    def earliest_day(self) -> date | None:
        """The oldest day with usage, or None if the account has none.

        Feeds the 全部 preset, which needs a real start rather than a guessed
        one. Walks backwards in MAX_WINDOW_DAYS-sized hops until two
        consecutive windows come back empty (one empty window is not proof:
        accounts can have idle months in the middle), then scans the last
        non-empty window day by day to find the exact boundary.

        Measured on a live account: ~3.3s total (3 hops plus a 32-day parallel
        scan). Cached for the life of the process because the answer can only
        ever move earlier.
        """
        with self._cache_lock:
            if self._earliest_day is not _UNSET:
                return self._earliest_day

        # 上一次进程算过的答案先垫上：回探要 3–14 秒，而答案只会往前移，所以
        # 一天之内的答案可以放心复用；超过一天就重问一次，免得漏掉后来才补进
        # 来的更早的数据。磁盘上没有记录就照旧向上游问，问到了再写回去。
        disk = self._disk_day_cache()
        if disk:
            stored = disk.meta_get(META_EARLIEST)
            cached_day = _earliest_from_meta(stored)
            if cached_day is not None:
                with self._cache_lock:
                    self._earliest_day = cached_day
                return cached_day

        found: date | None = None
        cursor = date.today()
        empty_streak = 0
        for _ in range(config.MAX_EARLIEST_HOPS):
            start = cursor - timedelta(days=MAX_WINDOW_DAYS - 1)
            if self._day_probe(start, cursor):
                found = start
                empty_streak = 0
            else:
                empty_streak += 1
                if empty_streak >= 2:
                    break
            cursor = start - timedelta(days=1)

        if found is not None:
            # `found` is the start of the oldest window that held data; the real
            # boundary is somewhere inside it. Scan that window day by day.
            last = min(found + timedelta(days=MAX_WINDOW_DAYS - 1), date.today())
            days = [
                found + timedelta(days=i)
                for i in range((last - found).days + 1)
            ]
            with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
                hits = [
                    d
                    for d, ok in zip(days, pool.map(self._day_has_data, days))
                    if ok
                ]
            found = min(hits) if hits else None

        with self._cache_lock:
            self._earliest_day = found
        if found is not None and disk:
            disk.meta_put(META_EARLIEST, {"day": found.isoformat(), "at": time.time()})
        return found

    def _day_has_data(self, day: date) -> bool:
        """Single-day probe, reusing the day cache and tolerating failures."""
        cached = self._cached_days([day]).get(day)
        if cached is not None:
            return bool(cached[0])
        try:
            return self._day_probe(day, day)
        except WorkBuddyError:
            # A probe failure must not abort the whole discovery; treat it as
            # "unknown" and let the other days decide the boundary.
            return False

    # ---------------- range cache ----------------

    def _cache_get(self, key: tuple[str, str]) -> dict[str, Any] | None:
        """Serve a request from cache, reusing a wider stored window if one fits."""
        now = time.monotonic()
        start_s, end_s = key
        with self._cache_lock:
            exact = self._usage_cache.get(key)
            if exact and (now - exact[0]) < config.USAGE_TTL_SECONDS:
                return exact[1]

            # 优先选最近写入的覆盖区间。缓存按写入顺序排列，过期后不必继续找。
            for (cs, ce), (ts, payload) in reversed(self._usage_cache.items()):
                if (now - ts) >= config.USAGE_TTL_SECONDS:
                    return None
                if cs <= start_s and ce >= end_s:
                    break
            else:
                return None

        # 已发布的区间不会原地修改。锁外筛选，避免长区间阻塞其他请求。
        return {
            "records": [
                r for r in payload["records"]
                if start_s <= (r.get("requestTime") or "")[:10] <= end_s
            ],
            "truncatedDays": [
                d for d in payload.get("truncatedDays", []) if start_s <= d <= end_s
            ],
        }

    def _cache_put(self, key: tuple[str, str], payload: dict[str, Any], generation: int) -> None:
        with self._cache_lock:
            if generation != self._usage_generation:
                return
            self._usage_cache[key] = (time.monotonic(), payload)
            self._usage_cache.move_to_end(key)
            while len(self._usage_cache) > config.CACHE_ENTRIES:
                self._usage_cache.popitem(last=False)

    def invalidate(self) -> None:
        """Drop cached responses so the next call refetches.

        The per-day cache is intentionally kept: completed calendar days are
        immutable, and `usage()` already refetches today unconditionally. So a
        forced refresh costs one request for today plus the balances, not a full
        re-download of the whole range.
        """
        with self._cache_lock:
            self._usage_generation += 1
            self._usage_cache.clear()
        self._credits_cache.invalidate()
        self._checkin_cache.invalidate()

    def daily(self, start: date, end: date, grain: str = "day") -> dict[str, Any]:
        """Aggregate usage into a chart series plus the model ranking."""
        raw = self.usage(start, end)
        records = raw["records"]
        hourly = grain == "hour"

        buckets: dict[str, dict[str, Any]] = {}
        by_model: dict[str, float] = {}

        for r in records:
            ts = (r.get("requestTime") or "").strip()
            if len(ts) < 13:
                continue
            # "2026-09-14 19:48:00" -> "2026-09-14" (day) or "2026-09-14 19:00" (hour)
            key = ts[:13] + ":00" if hourly else ts[:10]
            credit = _num(r.get("credit"))
            model = r.get("model") or "unknown"

            b = buckets.setdefault(key, {"ts": key, "credit": 0.0, "requests": 0, "models": {}})
            b["credit"] += credit
            b["requests"] += 1
            b["models"][model] = b["models"].get(model, 0.0) + credit

            by_model[model] = by_model.get(model, 0.0) + credit

        # Rank models by total credit so the biggest contributor sits at the
        # bottom of every bar and keeps a stable colour.
        order = sorted(by_model, key=lambda m: by_model[m], reverse=True)

        # Walk the range so empty buckets are present as real zeros - the chart
        # needs a continuous axis.
        cursor = datetime.combine(start, datetime.min.time())
        if hourly:
            stop = datetime.combine(end, datetime.min.time()) + timedelta(hours=23)
            step, fmt = timedelta(hours=1), "%Y-%m-%d %H:00"
        else:
            stop, step, fmt = datetime.combine(end, datetime.min.time()), timedelta(days=1), "%Y-%m-%d"

        series = []
        while cursor <= stop:
            key = cursor.strftime(fmt)
            entry = buckets.get(key, {"ts": key, "credit": 0.0, "requests": 0, "models": {}})
            raw_models = entry.pop("models", {})
            entry["breakdown"] = [
                {"model": name, "credit": round(raw_models.get(name, 0.0), 4)} for name in order
            ]
            entry["credit"] = round(entry["credit"], 4)
            series.append(entry)
            cursor += step

        return {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "grain": grain,
            "days": series,
            "modelOrder": order,
            "totalCredit": round(sum(d["credit"] for d in series), 4),
            "totalRequests": len(records),
            "truncatedDays": raw.get("truncatedDays", []),
        }


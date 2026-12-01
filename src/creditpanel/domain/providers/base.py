"""免费额度类账号共用的底座：结果类型、数值/时间工具、凭证文件锁。

这一层只放"这类账号都要用"的东西。MiniMax 与 Trae 的协议差异极大——一个用
OAuth 轮换 + 七日活动，一个用设备密钥签名 + 双登录态回退——所以它们各自
一个模块，互相不 import。
"""

from __future__ import annotations

import base64
import json
import os
import sys
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from creditpanel.core import config
from creditpanel.core.errors import CheckinError
from creditpanel.core.http import request as _core_request
from creditpanel.core.paths import dsh_home

__all__ = [
    "CheckinError",
    "CheckinResult",
    "_amount",
    "_amount_or_none",
    "_days_left",
    "_expiry_summary",
    "_http",
    "_iso",
    "_local_ts",
    "_now_ms",
    "_squash_total",
    "_write_json_private",
    "credential_lock",
    "dsh_home",
    "local_day",
    "timezone_id",
]


def _now_ms() -> int:
    return int(datetime.now(tz=timezone.utc).timestamp() * 1000)


def _iso(ms: int | None) -> str | None:
    if not ms:
        return None
    try:
        return datetime.fromtimestamp(ms / 1000).astimezone().isoformat(timespec="seconds")
    except (OSError, OverflowError, ValueError):
        return None


def _local_ts(ms: Any) -> str | None:
    """`YYYY-MM-DD HH:MM` in the machine's zone, or None when unusable.

    Minute resolution, no offset: this is what the panel slices for its chart
    buckets (`[:10]` for a day, `[:13]` for an hour), and what `new Date(...)`
    parses after the frontend swaps the space for a `T`.
    """
    if not isinstance(ms, (int, float)) or ms <= 0:
        return None
    try:
        return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M")
    except (OSError, OverflowError, ValueError):
        return None


def _days_left(ms: Any) -> int | None:
    """Whole days until an expiry timestamp, rounding up; None when unusable.

    Computed here rather than in the browser so the two panels and their tables
    agree with the server's clock instead of the client's time zone.
    """
    if not isinstance(ms, (int, float)) or ms <= 0:
        return None
    return int(-((_now_ms() - ms) // 86_400_000))


def _amount(value: Any) -> float:
    """Coerce an upstream numeric field, tolerating the strings it sends."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _amount_or_none(value: Any) -> float | None:
    """Same, but keeps "absent" distinct from "zero"."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _squash_total(lots: list[dict[str, Any]]) -> dict[str, float]:
    """Sum a grant list into the four figures every panel shows."""
    return {
        "remain": round(sum(lot["remain"] for lot in lots), 4),
        "granted": round(sum(lot["total"] for lot in lots), 4),
        "used": round(sum(lot["used"] for lot in lots), 4),
    }


def _expiry_summary(lots: list[dict[str, Any]]) -> dict[str, Any]:
    """Which credits are about to be lost, and when the next loss happens.

    Only grants that still hold credits count: a grant spent down to zero
    expires with nothing to lose, and counting it would make every account look
    like it is about to drop a pile of credits.
    """
    alive = [
        lot for lot in lots
        if lot["remain"] > 0 and (lot["days"] is None or lot["days"] >= 0)
    ]
    # Earliest expiry first, and grants without an expiry last: `nextExpiry` has
    # to name the date a person can act on, not an arbitary row of the list.
    soonest = sorted(
        alive,
        key=lambda lot: (lot["expireAt"] is None, lot["expireAt"] or ""),
    )
    within = lambda days: round(  # noqa: E731 - a one-line filter reads better inline
        sum(lot["remain"] for lot in alive if lot["days"] is not None and lot["days"] <= days), 4
    )
    return {
        "nextExpiry": soonest[0]["expireAt"] if soonest else None,
        "within7": within(7),
        "within30": within(30),
    }


# Windows zone id -> IANA name. MiniMax refuses anything that is not an IANA
# name, and Python's `datetime` only exposes the localized Windows spelling, so
# the id has to be translated. Only the zones this project has been run in are
# listed; anything else falls back to a fixed-offset `Etc/GMT±N`, which is
# accepted by the API and gives the same day boundary everywhere except within
# an hour of midnight in a DST zone.
_WINDOWS_ZONES = {
    "China Standard Time": "Asia/Shanghai",
    "Taipei Standard Time": "Asia/Taipei",
    "Tokyo Standard Time": "Asia/Tokyo",
    "Korea Standard Time": "Asia/Seoul",
    "Singapore Standard Time": "Asia/Singapore",
    "W. Europe Standard Time": "Europe/Berlin",
    "Central Europe Standard Time": "Europe/Budapest",
    "GMT Standard Time": "Europe/London",
    "Eastern Standard Time": "America/New_York",
    "Central Standard Time": "America/Chicago",
    "Pacific Standard Time": "America/Los_Angeles",
    "India Standard Time": "Asia/Kolkata",
    "AUS Eastern Standard Time": "Australia/Sydney",
}


def _windows_zone_name() -> str | None:
    """The configured Windows time-zone id, or None when it cannot be read."""
    if not sys.platform.startswith("win"):
        return None
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Control\TimeZoneInformation",
        ) as key:
            value, _ = winreg.QueryValueEx(key, "TimeZoneKeyName")
            return str(value) if value else None
    except (OSError, ImportError, ValueError):
        return None


def timezone_id() -> str:
    """The IANA zone the account's "today" should be measured in.

    `TZ` wins when it is set (a shell that was deliberately configured), then
    the Windows registry spelling, then the current UTC offset.
    """
    override = os.environ.get("TZ", "").strip()
    if override and "/" in override:
        return override

    name = _windows_zone_name()
    if name in _WINDOWS_ZONES:
        return _WINDOWS_ZONES[name]

    offset = datetime.now().astimezone().utcoffset()
    hours = int((offset or datetime.now().astimezone().utcoffset()).total_seconds() // 3600)
    if hours == 0:
        return "UTC"
    # POSIX sign convention is inverted: UTC+8 is Etc/GMT-8.
    return f"Etc/GMT{'-' if hours > 0 else '+'}{abs(hours)}"


# Trae 的"无法验证你的身份"业务码。它以 HTTP 200 + `enable: false` 到达，
# 所以必须先看 code 再看 enable——否则鉴权失败会被误报成"该账号未开通签到活动"。
# 定义在 base 里是因为 `_trae_auth_rejected` 在 base，而 trae.py 要复用它。
TRAE_AUTH_FAILED = 1001


def _trae_auth_rejected(payload: dict[str, Any]) -> bool:
    """Did Trae reject the login rather than answer about the account?

    A rejection is `code: 1001` with an English "not able to authenticate you"
    message — and it arrives as HTTP 200, so only the body can tell. Every other
    non-zero code is a genuine answer about the campaign or the day.
    """
    code = payload.get("code")
    code = int(code) if isinstance(code, (int, float)) else None
    if code in (0, None):
        return False
    upstream = payload.get("message")
    upstream = upstream if isinstance(upstream, str) else ""
    return code == TRAE_AUTH_FAILED or "not able to authenticate" in upstream


def _jwt_expired(token: str, margin_ms: int = 60_000) -> bool:
    """Has the JWT's own `exp` passed? Read-only, and never verified.

    The claim is read without checking the signature: the point is only to skip
    a token that is already dead, and the server is the one that has to accept
    it. A malformed token counts as unknown rather than expired.
    """
    parts = token.split(".")
    if len(parts) != 3:
        return False
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(padded))
    except (ValueError, TypeError):
        return False
    exp = claims.get("exp")
    if not isinstance(exp, (int, float)):
        return False
    return _now_ms() >= exp * 1000 - margin_ms


def local_day(ms: int | None = None) -> str:
    """`YYYY-MM-DD` in the machine's own zone — the day a claim belongs to."""
    return datetime.fromtimestamp((ms or _now_ms()) / 1000).astimezone().strftime("%Y-%m-%d")


def _write_json_private(path: Path, document: dict[str, Any]) -> None:
    """Replace a JSON file atomically, readable by its owner only.

    Atomic matters for both credential files: the desktop apps and the DSH
    plugins read them without locking, and a torn write would look like a
    revoked login to every one of them.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.tmp")
    text = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
    temporary.write_text(text, encoding="utf-8")
    try:
        os.chmod(temporary, 0o600)
    except OSError:
        pass
    os.replace(temporary, path)


# One lock per credential file, keyed by resolved path.
#
# A token refresh ROTATES the pair upstream and then writes it back. Two
# refreshes racing on the same file therefore do not merely overwrite each
# other: the loser's request has already burned the refresh token it read, so
# the pair left on disk can be a dead one. That race is real here rather than
# theoretical — the launcher claims on the way up while the dashboard's own
# /api/minimax route may be reporting at the same moment — so every
# read-decide-refresh-write sequence runs under this lock.
_CREDENTIAL_LOCKS: dict[str, threading.Lock] = {}
_CREDENTIAL_LOCKS_GUARD = threading.Lock()


def credential_lock(path: Path) -> threading.Lock:
    key = str(path.resolve()) if path.is_absolute() else str(path)
    with _CREDENTIAL_LOCKS_GUARD:
        lock = _CREDENTIAL_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _CREDENTIAL_LOCKS[key] = lock
        return lock



def _http(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    json_body: Any = None,
    form_body: dict[str, str] | None = None,
    timeout: float | None = None,
) -> tuple[int, Any]:
    """一次请求，返回 `(status, body)`，HTTP 层失败不抛异常。

    各上游的业务结论都在 body 里（甚至是 HTTP 200 + 非零 code），所以 4xx/5xx
    也必须把 body 交回去。只有真正的传输失败才抛 CheckinError。

    不重试：这些接口要么是幂等的读，要么是"重复调用没有意义"的领取，
    而重试一个可能已经成功的写请求会掩盖真实结果。
    """
    response = _core_request(
        url,
        method=method,
        headers=headers,
        json_body=json_body,
        form_body=form_body,
        timeout=timeout or config.HTTP_TIMEOUT,
        retry="never",
        provider="grant",
    )
    return response.status, response.body


@dataclass
class CheckinResult:
    """一个账号的结果，形状同时喂给控制台与 /api/<provider>。"""

    provider: str
    label: str
    state: str                     # claimed | already | ready | unavailable | error
    ok: bool
    message: str = ""
    claimable: bool = False
    today_points: int = 0
    cycle_points: int = 0
    claimed_days: int = 0
    expiry: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "label": self.label,
            "state": self.state,
            "ok": self.ok,
            "message": self.message,
            "claimable": self.claimable,
            "todayPoints": self.today_points,
            "cyclePoints": self.cycle_points,
            "claimedDays": self.claimed_days,
            "expiry": self.expiry,
            **self.extra,
        }


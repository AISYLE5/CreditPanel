"""WorkBuddy 的凭证：数据结构与到期归一化。

面板**只读** DSH 插件写下的凭据库副本，而那份副本是明文的——插件已经用
本机密钥把桌面端的令牌解开，再以明文写进库里（桌面端 5.6 起把 token 存成
静态加密的信封，明文是插件的职责，不是面板的）。

所以这里没有任何解封逻辑。万一库里真的出现密文信封，令牌就不是字符串，
取数层会因此报错而不是把整个信封当 Bearer 发出去——后者会让上游一律回
401，报成「登录凭证已失效」，那才是真正误导人的答案。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any


@dataclass
class Credential:
    access_token: str
    uid: str
    domain: str
    nickname: str | None
    expires_at: int | None
    refresh_token: str = ""
    refresh_expires_at: int | None = None

    @property
    def billing_base(self) -> str:
        d = (self.domain or "www.workbuddy.cn").strip()
        if not d.startswith("http"):
            d = f"https://{d}"
        return d.rstrip("/")

    @property
    def expires_local(self) -> str | None:
        if not self.expires_at:
            return None
        try:
            return datetime.fromtimestamp(self.expires_at / 1000).strftime("%Y-%m-%d %H:%M")
        except (OSError, ValueError, OverflowError):
            return None

    @property
    def expired(self) -> bool:
        return bool(self.expires_at and self.expires_at / 1000 < time.time())


def _string(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _rejected_message(cred: Credential) -> str:
    """Explain an HTTP 401/403 without blaming the login for the wrong reason.

    A token that is well-formed but rejected, with no refresh token left to
    trade, really is an expired sign-in. Anything else - an opaque blob where
    a JWT should be, a token that expired while its refresh token is also old -
    is reported as what it is, because "打开桌面端刷新登录态" is useless advice
    when the file's contents are the problem.
    """
    looks_like_jwt = cred.access_token.count(".") == 2
    if not looks_like_jwt:
        return (
            "凭证内容不是有效的访问令牌，上游已拒绝；"
            "请打开一次 WorkBuddy 桌面端重新登录后重试。"
        )
    if cred.refresh_token and (
        cred.refresh_expires_at is None
        or cred.refresh_expires_at / 1000 > time.time()
    ):
        # The refresh token is still good, so this was a rejected token, not an
        # expired session - a desktop sign-in is the only way to reissue both.
        return (
            "访问令牌被上游拒绝，且刷新未能取得新令牌；"
            "请打开一次 WorkBuddy 桌面端重新登录后重试。"
        )
    return "登录凭证已失效，请打开一次 WorkBuddy 桌面端以刷新登录态。"


def expiry_to_ms(value: Any) -> int | None:
    """Normalize an expiry that may arrive in seconds or milliseconds.

    The vault has only ever carried milliseconds, but the refresh endpoint
    answers `expiresIn` in SECONDS and older tooling writes seconds, so both
    are accepted rather than trusted by position: the threshold sits above any
    plausible seconds value (year 12000) and below any plausible millisecond one
    (1971). Treating a seconds value as milliseconds would put the expiry in
    1970 and expire a perfectly good token immediately.
    """
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    return int(number if number > 253402300800 else number * 1000)

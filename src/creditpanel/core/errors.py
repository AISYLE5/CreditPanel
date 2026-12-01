"""统一的错误层次。

各上游失败方式完全不同——WorkBuddy 的计费网关用 HTTP 状态码 + 业务 code，
MiniMax/Trae 用 HTTP 200 + body 里的 code——但面板对它们的处理是一样的：
说出原因、不 500、不把一个账号的故障传染给另一个账号。

所以错误只有一个基类，子类只用来标记"是哪个上游"。
"""

from __future__ import annotations

from typing import Any


class UpstreamError(RuntimeError):
    """上游不可用的统一基类。

    provider / status / code 只在确实拿到上游响应时才有值，缺失就是 None；
    调用方不该靠它们判断错误种类，只用它们补充说明。
    """

    def __init__(
        self,
        message: str,
        *,
        provider: str | None = None,
        status: int | None = None,
        code: Any = None,
    ) -> None:
        super().__init__(message)
        self.provider = provider
        self.status = status
        self.code = code


class WorkBuddyError(UpstreamError):
    """WorkBuddy 计费接口或凭证不可用。"""


class CheckinError(UpstreamError):
    """MiniMax Code / Trae CN 的签到或余额接口不可用。"""

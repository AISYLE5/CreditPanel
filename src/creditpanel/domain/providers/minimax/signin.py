"""MiniMax 每日签到（及账号身份）的官方客户端请求构造。

## 为什么需要这一层

2026-12-18 真机取证：只带 ``Authorization: Bearer`` 与 ``timezone_id`` 的裸
``POST /minimax-cloud/api/v1/signin/claim`` 会返回 HTTP 200、``base_resp.status_code = 0``、
``claim_result = 1``（已领取）、``points = 400``，响应里的 ``panel`` 甚至把今天标成
``status = 3``（已签到）。但**积分从未入账**：``signin/status`` 仍说今天可领
（``status = 2``）、``credit/details`` 不出现新积分包、余额不增长。

换成官方 CLI ``@minimax-ai/code@0.8.9`` 的请求形态之后，同一个账号再领立刻真实到账：
余额 15881.328 → 16281.328，台账 28 → 29 笔（新增一笔 400 分，30 天后零点到期），
``signin/status`` 变为已领（``scene = 2``、今天 ``status = 3``），再次领取返回
``claim_result = 2``（幂等）。所以签到两个端点必须发官方形态的请求，不能只看
``claim_result``。

"官方形态"逐字对应官方 bundle 0.8.9 的 ``rYe()``（公共网关）与 ``aOt.matrix()``
（账号身份）：

* 签到走 ``https://code.minimax.cn``（国际 ``https://code.minimax.io``），不是余额的
  ``agent.*``；
* query 带桌面客户端参数（``desktop_version``、``unix``、``timezone_offset``、
  ``browser_name=mcode``、``client=mcode`` …），其中 ``user_id`` 是账号的
  **realUserID**（来自 ``/v1/api/user/info`` 的 ``data.userInfo.realUserID``），
  不是登录名也不是 ``userID``；
* 头里带 ``yy`` / ``x-timestamp`` / ``x-signature`` 三个客户端归属签名。

签名算法（MD5）：

* ``yy = md5(encodeURIComponent(pathname + search) + "_" + (rawBody or "{}") +
  md5(str(nowMs)) + "ooui")``
* ``x-timestamp = str(nowMs // 1000)``
* ``x-signature = md5(str(nowMs // 1000) + "I*7Cf%WZ#S&%1RlZJ&C2" + rawBody)``

其中 ``nowMs`` 同时用于 ``unix``、``x-timestamp`` // ``yy`` 的 MD5 与 ``x-signature``，必须
来自同一次取值；GET 的 ``rawBody`` 是空串，POST 是 ``"{}"``，而 ``yy`` 里 GET 用 ``"{}"``。

这里只放纯函数（URL、请求头、解析），网络请求留给 ``MiniMaxCheckin``，这样单测不触网。
"""

from __future__ import annotations

import hashlib
import sys
import urllib.parse
from datetime import datetime
from typing import Any

# 官方 CLI 的固定客户端参数（2026-12-17 发布的 0.8.9）。
MINIMAX_SIGNIN_VERSION_CODE = "22201"
MINIMAX_SIGNIN_DESKTOP_VERSION = "0.8.9"
MINIMAX_SIGNIN_CLIENT = "mcode"
MINIMAX_SIGNIN_USER_AGENT = "MiniMaxCode"
# 官方 x-signature 计算式里的固定盐（与官方 ``@minimax-ai/code`` 0.8.9 一致）。
MINIMAX_SIGNIN_SIGNATURE_SALT = "I*7Cf%WZ#S&%1RlZJ&C2"
MINIMAX_SIGNIN_YY_SUFFIX = "ooui"

# 账号身份接口（官方 ``aOt.matrix`` 的 realUserID 来源）。
MINIMAX_USER_INFO_PATH = "/v1/api/user/info"


def _md5(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def _encode_uri_component(text: str) -> str:
    """与 JS ``encodeURIComponent`` 同一组不转义字符。"""
    return urllib.parse.quote(text, safe="-_.!~*'()")


def _os_name() -> str:
    """官方发的是 Node 的 ``process.platform``（win32 / darwin / linux）。"""
    if sys.platform.startswith("win"):
        return "win32"
    if sys.platform == "darwin":
        return "darwin"
    return "linux"


def _language(region: str) -> str:
    return "zh" if region == "cn" else "en"


def timezone_offset_seconds(now_ms: int | None = None) -> int:
    """本机时区相对 UTC 的秒数（东八区 = 28800），对应 JS 的 ``-getTimezoneOffset()*60``。"""
    if now_ms is None:
        offset = datetime.now().astimezone().utcoffset()
    else:
        offset = datetime.fromtimestamp(now_ms / 1000).astimezone().utcoffset()
    return int(offset.total_seconds()) if offset is not None else 0


def _signed_headers(path_with_search: str, token: str, raw_body: str, now_ms: int) -> dict[str, str]:
    """官方请求头：Bearer + 归属签名。``raw_body`` 是实际发送的请求体原文。"""
    second = now_ms // 1000
    yy_body = raw_body or "{}"
    return {
        "accept": "application/json",
        "content-type": "application/json",
        "user-agent": MINIMAX_SIGNIN_USER_AGENT,
        "authorization": f"Bearer {token}",
        "yy": _md5(
            f"{_encode_uri_component(path_with_search)}_{yy_body}{_md5(str(now_ms))}{MINIMAX_SIGNIN_YY_SUFFIX}"
        ),
        "x-timestamp": str(second),
        "x-signature": _md5(f"{second}{MINIMAX_SIGNIN_SIGNATURE_SALT}{raw_body}"),
    }


def signed_signin_request(
    origin: str,
    path: str,
    method: str,
    token: str,
    *,
    user_id: str,
    now_ms: int,
    timezone_offset: int,
    region: str = "cn",
) -> tuple[str, dict[str, str], dict[str, Any] | None]:
    """构造一次官方形态的签到请求。

    返回 ``(url, headers, json_body)``：POST 的 ``json_body`` 是 ``{}``（序列化恰为
    ``"{}"``），GET 是 ``None``。``now_ms`` 必须同时用于 URL 与两个签名头。
    """
    lang = _language(region)
    query = urllib.parse.urlencode(
        [
            ("device_platform", "web"),
            ("biz_id", "3"),
            ("app_id", "3001"),
            ("version_code", MINIMAX_SIGNIN_VERSION_CODE),
            ("is_desktop", "1"),
            ("desktop_version", MINIMAX_SIGNIN_DESKTOP_VERSION),
            ("unix", str(now_ms)),
            ("timezone_offset", str(int(timezone_offset))),
            ("sys_language", lang),
            ("lang", lang),
            ("device_id", "0"),
            ("os_name", _os_name()),
            ("browser_name", MINIMAX_SIGNIN_CLIENT),
            ("user_id", user_id),
            ("client", MINIMAX_SIGNIN_CLIENT),
        ]
    )
    posting = method.upper() == "POST"
    raw_body = "{}" if posting else ""
    headers = _signed_headers(f"{path}?{query}", token, raw_body, now_ms)
    return f"{origin}{path}?{query}", headers, ({} if posting else None)


def identity_request(
    origin: str,
    token: str,
    *,
    now_ms: int,
    timezone_offset: int,
    region: str = "cn",
) -> tuple[str, dict[str, str]]:
    """构造官方 ``/v1/api/user/info`` 请求，用来拿 ``realUserID``。

    官方 matrix 传输（``aOt.matrix``）用的是 ``client=desktop``、``user_id=0``、
    ``region=cn|en`` 这一组参数，与签到网关的 ``client=mcode`` 不同。
    """
    lang = _language(region)
    query = urllib.parse.urlencode(
        [
            ("device_platform", "web"),
            ("biz_id", "3"),
            ("app_id", "3001"),
            ("version_code", MINIMAX_SIGNIN_VERSION_CODE),
            ("unix", str(now_ms)),
            ("timezone_offset", str(int(timezone_offset))),
            ("sys_language", lang),
            ("lang", lang),
            ("device_id", "0"),
            ("user_id", "0"),
            ("client", "desktop"),
            ("region", "cn" if region == "cn" else "en"),
            ("is_desktop", "1"),
        ]
    )
    headers = _signed_headers(f"{MINIMAX_USER_INFO_PATH}?{query}", token, "", now_ms)
    return f"{origin}{MINIMAX_USER_INFO_PATH}?{query}", headers


def parse_real_user_id(payload: Any) -> str | None:
    """从 user/info 响应里取 ``realUserID``；取不到返回 None（调用方拒绝发请求）。"""
    if not isinstance(payload, dict):
        return None
    status_info = payload.get("statusInfo")
    if isinstance(status_info, dict):
        code = status_info.get("code")
        if isinstance(code, (int, float)) and code != 0:
            return None
    base = payload.get("base_resp")
    if isinstance(base, dict):
        code = base.get("status_code")
        if isinstance(code, (int, float)) and code != 0:
            return None
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    user = data.get("userInfo") or data.get("user_info")
    if not isinstance(user, dict):
        return None
    for key in ("realUserID", "real_user_id"):
        value = user.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None

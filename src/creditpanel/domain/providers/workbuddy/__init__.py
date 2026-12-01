"""WorkBuddy 计费域。

    protocol.py   路由与协议常量
    aggregate.py  纯函数：聚合、模型排序、包名修复
    client.py     BillingClient：凭证续期、退避、按窗口分片、缓存
"""

from __future__ import annotations

from .aggregate import _decode_name, _num
from .client import BillingClient
from .protocol import DEFAULT_PRODUCT_CODE, MAX_QUERY_DAYS, MAX_WINDOW_DAYS

__all__ = [
    "BillingClient",
    "DEFAULT_PRODUCT_CODE",
    "MAX_QUERY_DAYS",
    "MAX_WINDOW_DAYS",
    "_decode_name",
    "_num",
]

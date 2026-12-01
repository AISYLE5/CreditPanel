"""测试共用的假响应与假凭证。"""

from __future__ import annotations

import io
import urllib.error


def http_error(code: int, body: bytes = b'{"error_msg":"Too Many Requests"}', headers=None):
    """构造一个 urllib 的 HTTPError，模拟上游返回非 2xx。"""
    return urllib.error.HTTPError(
        "https://example.invalid/x", code, "err", headers or {}, io.BytesIO(body)
    )


class FakeResponse:
    """urlopen 的返回值替身。"""

    def __init__(self, payload: bytes, status: int = 200):
        self._payload = payload
        self.status = status

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

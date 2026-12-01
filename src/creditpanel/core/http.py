"""统一的 HTTP 请求层。

原项目有两套客户端：WorkBuddy 那套带 429 指数退避与按账号的并发协调，
MiniMax/Trae 那套什么都没有。两套的实现细节本来不冲突，问题在于"要不要重试"
这个决定被埋在了各自的调用点里，于是签到的领取 POST 必须绕开退避逻辑——否则
一次被限流的 POST 会被重试，而重试一个"可能已经成功"的写请求是危险的。

这里把决定显式化：`retry="auto"`（读请求，429 安全重试）或
`retry="never"`（写请求，原样返回 4xx/5xx，由调用方解释）。
"""

from __future__ import annotations

import json
import random
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

from . import config
from .errors import UpstreamError

# 这两种状态码意味着"请求根本没被处理"，重试是安全的。
RETRYABLE_STATUS = frozenset({429})


@dataclass
class Response:
    """一次上游响应。

    `body` 总是解析后的结果：JSON 能解析就是 JSON，否则是
    `{"_raw": "<前 400 字符>"}`——各上游的业务失败都可能在 200 里带着一个
    非 JSON 的错误页，调用方不该为此写两套分支。
    """

    status: int
    body: Any
    url: str = ""

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300


class RequestPacer:
    """按账号的在途请求保护。

    只保留一个温和的并发上限，防止一轮请求把上游网关打到 429；429 的
    共享冷却已移除，退避重试仍由 `http.request` / `client._post` 负责。
    """

    def __init__(self, *, max_in_flight: int | None = None) -> None:
        self._slots = threading.BoundedSemaphore(max_in_flight or config.MAX_IN_FLIGHT)

    def request(self, fn: Callable[[], Any]) -> Any:
        """在并发上限之下执行网络调用（无冷却等待）。"""
        with self._slots:
            return fn()


_pacers: dict[Any, RequestPacer] = {}
_pacers_lock = threading.Lock()


def pacer_for(key: Any) -> RequestPacer:
    """取（或新建）某个限流桶的 pacer。`key` 通常是 (uid, billing_base)。"""
    with _pacers_lock:
        pacer = _pacers.get(key)
        if pacer is None:
            pacer = RequestPacer()
            _pacers[key] = pacer
        return pacer


def reset_pacers() -> None:
    """丢弃所有 pacer。测试用，避免并发上限的信号量状态跨用例泄漏。"""
    with _pacers_lock:
        _pacers.clear()


def retry_after_seconds(headers: Any) -> float | None:
    """解析 Retry-After，秒数与 HTTP 日期两种形式都接受。

    线上的 429 通常不带这个头，但遵守它不要成本，而忽略它会在服务端真的
    给了提示时白白重试。
    """
    raw = None
    for name in ("Retry-After", "retry-after"):
        try:
            raw = headers.get(name)
        except AttributeError:
            raw = None
        if raw:
            break
    if not raw:
        return None
    raw = str(raw).strip()
    try:
        return min(float(raw), config.RETRY_MAX_SLEEP_SECONDS)
    except ValueError:
        pass
    try:
        import email.utils
        from datetime import datetime, timezone

        when = email.utils.parsedate_to_datetime(raw)
        if when is None:
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return min(
            max(0.0, (when - datetime.now(timezone.utc)).total_seconds()),
            config.RETRY_MAX_SLEEP_SECONDS,
        )
    except (TypeError, ValueError):
        return None


def backoff_seconds(attempt: int, retry_after: float | None) -> float:
    """下一次尝试前等多久（`attempt` 从 1 开始）。

    服务端给的更长时以它为准；否则指数退避加抖动，免得一批被同时限流的日
    请求在同一毫秒集体醒来。
    """
    base = config.RETRY_BASE_SECONDS * (2 ** (attempt - 1))
    delay = base + random.uniform(0, config.RETRY_JITTER_SECONDS)
    if retry_after is not None:
        delay = max(delay, retry_after)
    return min(delay, config.RETRY_MAX_SLEEP_SECONDS)


def _decode(raw: bytes) -> Any:
    text = raw.decode("utf-8", "replace")
    try:
        return json.loads(text)
    except ValueError:
        return {"_raw": text[:400]}


def request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    json_body: Any = None,
    form_body: dict[str, str] | None = None,
    timeout: float | None = None,
    pacer: RequestPacer | None = None,
    retry: str = "auto",
    max_attempts: int | None = None,
    provider: str | None = None,
) -> Response:
    """发一次请求，返回 `Response`。

    参数：

    * `retry="auto"` —— 429 指数退避重试（读请求，幂等）。
    * `retry="never"` —— 不重试，4xx/5xx 原样返回（写请求，例如签到领取）。
    * `pacer` —— 给了就受该限流桶的并发上限约束（不冷却，只排队）。
    * `provider` —— 只用于填充错误对象，方便上层区分是哪个上游。

    传输失败抛 `UpstreamError`；HTTP 层的失败（4xx/5xx）不抛，交给调用方
    判断——各上游的业务结论都在 body 里，抛出会丢掉它。
    """
    if retry not in ("auto", "never"):
        raise ValueError(f"未知的 retry 策略：{retry}")

    data: bytes | None = None
    request_headers = dict(headers or {})
    if form_body is not None:
        data = urllib.parse.urlencode(form_body).encode()
        request_headers.setdefault("content-type", "application/x-www-form-urlencoded")
    elif json_body is not None:
        data = json.dumps(json_body).encode()
        request_headers.setdefault("content-type", "application/json")

    attempts = max_attempts or (config.MAX_429_ATTEMPTS if retry == "auto" else 1)
    last_status: int | None = None
    last_body: Any = None

    for attempt in range(1, attempts + 1):
        req = urllib.request.Request(url, data=data, headers=request_headers, method=method)

        def send() -> tuple[int, bytes]:
            with urllib.request.urlopen(req, timeout=timeout or config.HTTP_TIMEOUT) as resp:
                return resp.status, resp.read()

        try:
            status, raw = pacer.request(send) if pacer else send()
        except urllib.error.HTTPError as exc:
            status = exc.code
            raw = exc.read()
            if status in RETRYABLE_STATUS and retry == "auto" and attempt < attempts:
                wait = backoff_seconds(attempt, retry_after_seconds(exc.headers))
                last_status, last_body = status, _decode(raw)
                time.sleep(wait)
                continue
            return Response(status=status, body=_decode(raw), url=url)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise UpstreamError(f"网络请求失败：{exc}", provider=provider) from exc

        if status in RETRYABLE_STATUS and retry == "auto" and attempt < attempts:
            wait = backoff_seconds(attempt, None)
            last_status, last_body = status, _decode(raw)
            time.sleep(wait)
            continue

        return Response(status=status, body=_decode(raw), url=url)

    # 只在 auto 策略下会走到这里：所有尝试都被限流。
    return Response(status=last_status or 429, body=last_body, url=url)

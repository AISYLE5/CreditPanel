"""按世代隔离的 TTL 缓存。相同的在途读取共享结果，领取后的读取独立取数。"""

from __future__ import annotations

import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from functools import partial
from typing import Any, Callable, Generic, TypeVar

T = TypeVar("T")


class CachedValue(Generic[T]):
    """单个值的缓存。每次加载用独立的 Future 标记世代，网络请求在锁外执行。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entry: tuple[float, T] | None = None
        self._pending: Future[T] | None = None

    def fresh(self, ttl: float) -> bool:
        with self._lock:
            return self._entry is not None and time.monotonic() - self._entry[0] < ttl

    def get(
        self,
        loader: Callable[[], T],
        *,
        ttl: float,
        force: bool = False,
        restore: Callable[[], T | None] | None = None,
        on_store: Callable[[T], None] | None = None,
    ) -> T:
        """先尝试恢复持久化的值。仅当本次加载仍有效时，在锁内执行 on_store。"""
        with self._lock:
            if not force and self._entry is not None:
                at, value = self._entry
                if time.monotonic() - at < ttl:
                    return value
            future = self._pending
            if force or future is None:
                self._entry = None
                self._pending = future = Future()
                owner = True
            else:
                owner = False

        if not owner:
            return future.result()

        try:
            restored = restore() if restore is not None and not force else None
            value = loader() if restored is None else restored
            with self._lock:
                # 领取或强制刷新发生后，旧结果只能返回原调用方，不能写回任一层缓存。
                if self._pending is future:
                    if restored is None and on_store is not None:
                        on_store(value)
                    self._entry = (time.monotonic(), value)
                    self._pending = None
        except BaseException as exc:
            with self._lock:
                if self._pending is future:
                    self._pending = None
            future.set_exception(exc)
            raise
        future.set_result(value)
        return value

    def invalidate(self, clear: Callable[[], None] | None = None) -> None:
        with self._lock:
            self._entry = None
            self._pending = None
            if clear is not None:
                clear()


class GenerationCache:
    """按 key 分组的快照缓存。

    每个 key 独立过期、独立重算，而且"部分命中"是常态——一个 provider 失败了，
    不能把健康的那个也拖回去重新问一遍。
    """

    def __init__(self, *, ttl: float, keys: list[str]) -> None:
        self._ttl = ttl
        self._values = {key: CachedValue[Any]() for key in keys}

    def get(
        self,
        key: str,
        loader: Callable[[str], Any],
        *,
        force: bool = False,
        restore: Callable[[], Any] | None = None,
        on_store: Callable[[Any], None] | None = None,
    ) -> Any:
        """只加载指定账号，其他账号的延迟不影响本次请求。"""
        return self._values[key].get(
            partial(loader, key), ttl=self._ttl, force=force, restore=restore, on_store=on_store,
        )

    def snapshot(self, loader: Callable[[str], Any], *, force: bool = False) -> dict[str, Any]:
        """返回 {key: value}，缺失或过期的用 `loader(key)` 重新计算。

        `loader` 抛出的异常由调用方在内部消化成字段——这里只保证：一个 key
        失败不会让另一个 key 的缓存被丢弃。
        """
        def read(name: str) -> Any:
            return self.get(name, loader, force=force)

        missing = [key for key, value in self._values.items() if force or not value.fresh(self._ttl)]
        if len(missing) < 2:
            return {name: read(name) for name in self._values}
        with ThreadPoolExecutor(max_workers=len(missing)) as pool:
            pending = {key: pool.submit(read, key) for key in missing}
            return {key: pending[key].result() if key in pending else read(key) for key in self._values}

    def invalidate(self, clear: Callable[[str], None] | None = None) -> None:
        for key, value in self._values.items():
            value.invalidate(partial(clear, key) if clear else None)

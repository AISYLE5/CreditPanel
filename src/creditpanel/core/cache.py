"""带世代计数的缓存。

两个需求叠在一起：

1. **TTL** —— 上游往返昂贵，几秒内重复问同一个问题没有意义。
2. **世代计数** —— 一次读请求从开始取数到写回缓存之间，可能正好发生了一次
   领取。那份结果描述的是领取之前的世界，写回去会让页面在 TTL 内一直显示
   "待领取"，而按钮点下去只会失败。所以读开始时记下世代号，写回前比对：
   不一致就丢弃这份结果。
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable


class GenerationCache:
    """按 key 分组的、带世代计数的缓存（账号快照用）。

    每个 key 独立过期、独立重算，而且"部分命中"是常态——一个 provider 失败了，
    不能把健康的那个也拖回去重新问一遍。
    """

    def __init__(self, *, ttl: float, keys: list[str]) -> None:
        self._ttl = ttl
        self._keys = list(keys)
        self._lock = threading.Lock()
        self._entries: dict[str, tuple[float, Any]] = {}
        self._generation = 0

    def snapshot(self, loader: Callable[[str], Any], *, force: bool = False) -> dict[str, Any]:
        """返回 {key: value}，缺失或过期的用 `loader(key)` 重新计算。

        `loader` 抛出的异常由调用方在内部消化成字段——这里只保证：一个 key
        失败不会让另一个 key 的缓存被丢弃。
        """
        with self._lock:
            generation = self._generation
            now = time.time()
            cached = {
                name: payload
                for name, (at, payload) in self._entries.items()
                if not force and now - at < self._ttl
            }

        missing = [name for name in self._keys if name not in cached]
        # 每个账号是独立的上游与凭证，没理由排队：串行时一次强制刷新要等
        # 各账号的往返之和，而并行只需等最慢的那个。
        if missing:
            with ThreadPoolExecutor(max_workers=len(missing)) as pool:
                futures = {pool.submit(loader, name): name for name in missing}
                for future, name in futures.items():
                    cached[name] = future.result()

        with self._lock:
            # 取数期间发生过领取，这份结果描述的是领取之前的状态。
            if generation == self._generation:
                stamp = time.time()
                for name in missing:
                    self._entries[name] = (stamp, cached[name])

        return {name: cached[name] for name in self._keys if name in cached}

    def invalidate(self) -> None:
        with self._lock:
            self._entries.clear()
            self._generation += 1

"""已完成日历日的磁盘缓存。

为什么要有它：`BillingClient._day_cache` 只在内存里，进程一重启就空，于是每次
启动都要把 30 天重新拉一遍——那是 30 次上游往返，冷启动实测 ~9 秒。而已经过去的
日历日数据不会再变（这正是 `invalidate()` 刻意保留 day cache 的前提），所以它们
可以跨进程复用。

边界很明确，只做一件事：

  * **只存已完成的日历日**（< 今天）。今天的用量还在增长，永远不落盘。
  * **按账号隔离**：不同账号是不同账本，混在一起会把别人的用量画出来。
  * **版本 + 结构校验**：上游字段变了，旧文件按版本号整体作废，而不是读出半截
    数据去画图。
  * **写失败不影响面板**：缓存是优化，不是依赖。任何 IO 错误都退化成"没有缓存"。

文件放在 `<app_root>/cache/`，一个账号一个 JSON。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

# 结构版本。字段含义变了就 +1，旧缓存整体作废。
CACHE_VERSION = 1

# 只保留最近这么多天，避免文件无限增长。
MAX_DAYS = 400


def _cache_dir() -> Path:
    """缓存目录：可写数据目录下的 cache/。

    打包版不能落在 `app_root()` 里——那是解包临时目录，进程退出即删除。
    """
    from .paths import data_dir

    return data_dir() / "cache"


def _safe_name(uid: str) -> str:
    """把账号 uid 变成安全的文件名。

    只保留字母数字与 -_，其余替换成 _，避免路径穿越或非法字符。
    """
    out = []
    for ch in str(uid or "unknown"):
        out.append(ch if (ch.isalnum() or ch in "-_") else "_")
    return "".join(out)[:80] or "unknown"


class DiskDayCache:
    """一个账号的历史日数据缓存。线程安全，惰性加载。"""

    def __init__(self, account_key: str, *, directory: Path | None = None) -> None:
        self._key = _safe_name(account_key)
        self._dir = directory or _cache_dir()
        self._lock = threading.Lock()
        self._loaded = False
        self._days: dict[str, tuple[list[dict[str, Any]], int, float]] = {}
        # 附带事实（目前只有「最早有数据的那天」）。它们不参与按天查询，
        # 但一样值得跨进程复用：`/api/coverage` 要花 3–14 秒向上游逐窗回探，
        # 而答案只可能往前移，存下来就不会每次重启都重问一遍。
        self._meta: dict[str, Any] = {}

    # ---------------- 内部 ----------------

    @property
    def path(self) -> Path:
        return self._dir / f"usage-{self._key}.json"

    def _load(self) -> None:
        """惰性读盘。任何异常都退化成空缓存。"""
        if self._loaded:
            return
        self._loaded = True
        try:
            with self.path.open("r", encoding="utf-8") as fh:
                payload = json.load(fh)
        except (OSError, ValueError):
            return
        if not isinstance(payload, dict):
            return
        if payload.get("version") != CACHE_VERSION:
            return
        days = payload.get("days")
        if not isinstance(days, dict):
            return
        meta = payload.get("meta")
        if isinstance(meta, dict):
            self._meta = dict(meta)
        clean: dict[str, tuple[list[dict[str, Any]], int, float]] = {}
        for key, value in days.items():
            # 每条都要能信：形状不对就整条丢掉，而不是带着坏数据往下走。
            if not isinstance(key, str) or not isinstance(value, dict):
                continue
            rows = value.get("rows")
            total = value.get("total")
            if not isinstance(rows, list) or not isinstance(total, (int, float)):
                continue
            clean[key] = (rows, int(total), float(value.get("at") or 0.0))
        self._days = clean

    def _save(self) -> None:
        """原子写盘：先写临时文件再替换，避免半截文件。失败静默。"""
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            # 按时间淘汰，只留最近的 MAX_DAYS 天。
            if len(self._days) > MAX_DAYS:
                keep = sorted(self._days, key=lambda k: self._days[k][2], reverse=True)[:MAX_DAYS]
                self._days = {k: self._days[k] for k in keep}
            payload = {
                "version": CACHE_VERSION,
                "savedAt": time.time(),
                "meta": self._meta,
                "days": {
                    key: {"rows": rows, "total": total, "at": at}
                    for key, (rows, total, at) in self._days.items()
                },
            }
            fd, tmp = tempfile.mkstemp(dir=str(self._dir), prefix=".usage-", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, ensure_ascii=False)
                os.replace(tmp, self.path)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        except Exception:  # noqa: BLE001 - 缓存失败绝不能影响面板
            pass

    # ---------------- 对外 ----------------

    def get(self, day: str) -> tuple[list[dict[str, Any]], int] | None:
        """某一天的历史数据，没有则 None。"""
        with self._lock:
            self._load()
            hit = self._days.get(day)
        return (hit[0], hit[1]) if hit else None

    def put(self, day: str, rows: list[dict[str, Any]], total: int) -> None:
        """写入某一天，并立即落盘。"""
        self.put_many({day: (rows, total)})

    def put_many(self, chunks: dict[str, tuple[list[dict[str, Any]], int]]) -> None:
        """批量写入若干天，只落盘一次。

        一次取数往往是整段区间（首屏 30 天、切到上个月又是 30 天）。逐天调用
        put() 会让同一个文件被完整重写 30 次：缓存文件 10MB 时那是 30 次
        json.dumps + 30 次 os.replace，实测 9.2 秒，而数据本身早就到手了——
        这正是「切到上月要等十秒」的原因。合并成一次写入后同样的数据只要
        0.1 秒量级。

        空字典直接返回：没有新数据时不该白写一次盘。
        """
        if not chunks:
            return
        with self._lock:
            self._load()
            now = time.time()
            for day, (rows, total) in chunks.items():
                self._days[day] = (rows, int(total), now)
            self._save()

    # ---------------- 附带事实 ----------------

    def meta_get(self, name: str) -> Any | None:
        """读一条附带事实，没有则 None。"""
        with self._lock:
            self._load()
            return self._meta.get(name)

    def meta_put(self, name: str, value: Any) -> None:
        """记一条附带事实并落盘（只在值真的变了时才写）。"""
        with self._lock:
            self._load()
            if self._meta.get(name) == value:
                return
            self._meta[name] = value
            self._save()

    def warm(self) -> None:
        """把缓存文件读进内存。启动时调用，让首屏不必在请求里等这 10MB。"""
        with self._lock:
            self._load()

    def clear(self) -> None:
        """丢弃这个账号的缓存文件。"""
        with self._lock:
            self._days = {}
            self._meta = {}
            self._loaded = True
            try:
                self.path.unlink()
            except OSError:
                pass


class DiskSnapshotCache:
    """单个账号（MiniMax / Trae）整份快照的磁盘缓存。

    与 `DiskDayCache` 的区别：那边按天拆，这边一份快照就是一个整体（签到态 +
    余额 + 批次），没有可增量复用的粒度。它存在的理由只是"重启后不用再等上游
    往返"，所以带 TTL：快照会随签到、消费而变化，太旧的数据不如没有。
    """

    def __init__(self, provider: str, *, ttl: float, directory: Path | None = None) -> None:
        self._key = _safe_name(provider)
        self._ttl = ttl
        self._dir = directory or _cache_dir()
        self._lock = threading.Lock()
        self._loaded = False
        self._entry: tuple[float, dict[str, Any]] | None = None

    @property
    def path(self) -> Path:
        return self._dir / f"account-{self._key}.json"

    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            with self.path.open("r", encoding="utf-8") as fh:
                payload = json.load(fh)
        except (OSError, ValueError):
            return
        if not isinstance(payload, dict) or payload.get("version") != CACHE_VERSION:
            return
        data = payload.get("snapshot")
        at = payload.get("at")
        if not isinstance(data, dict) or not isinstance(at, (int, float)):
            return
        self._entry = (float(at), data)

    def get(self) -> dict[str, Any] | None:
        """未过期的快照，否则 None。"""
        with self._lock:
            self._load()
            entry = self._entry
        if entry is None:
            return None
        at, data = entry
        if self._ttl > 0 and (time.time() - at) >= self._ttl:
            return None
        return data

    def put(self, data: dict[str, Any]) -> None:
        with self._lock:
            self._load()
            self._entry = (time.time(), data)
            try:
                self._dir.mkdir(parents=True, exist_ok=True)
                payload = {"version": CACHE_VERSION, "at": self._entry[0], "snapshot": data}
                fd, tmp = tempfile.mkstemp(dir=str(self._dir), prefix=".account-", suffix=".tmp")
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        json.dump(payload, fh, ensure_ascii=False)
                    os.replace(tmp, self.path)
                except Exception:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                    raise
            except Exception:  # noqa: BLE001 - 缓存失败绝不能影响面板
                pass

    def clear(self) -> None:
        with self._lock:
            self._entry = None
            self._loaded = True
            try:
                self.path.unlink()
            except OSError:
                pass

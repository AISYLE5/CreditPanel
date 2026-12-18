"""路由共享的依赖：账号池、计费客户端、账号快照缓存。

单独成文件是为了让启动器（`cli.py`）也能拿到同一个池与同一个缓存对象——它在
上行路径上领完签到后要主动让缓存失效，否则已经打开的页面会继续显示领取
之前的状态。
"""

from __future__ import annotations

import threading
from typing import Any

from fastapi import HTTPException

from creditpanel.core import config
from creditpanel.core.cache import GenerationCache
from creditpanel.core.daycache import DiskSnapshotCache
from creditpanel.core.errors import CheckinError
from creditpanel.domain import providers
from creditpanel.domain.providers.workbuddy import BillingClient, pool

# 这台机器上所有能对话的 WorkBuddy 账号。
wb_pool = pool.Pool(discovery_ttl=config.POOL_DISCOVERY_TTL_SECONDS)

# 各账号的快照缓存。按 provider 独立过期：一个坏掉的不能把健康的那个也
# 拖回去重新问一遍。世代计数由 GenerationCache 负责。
accounts_cache = GenerationCache(ttl=config.ACCOUNTS_TTL_SECONDS, keys=list(providers.GRANT_PROVIDERS))

# 各账号快照的磁盘缓存：内存缓存活不过重启，这一层让重启后首屏不必再等
# 上游往返。带 TTL，因为签到与消费会让快照变化。
_account_disk_cache = {
    name: DiskSnapshotCache(name, ttl=config.ACCOUNTS_DISK_TTL_SECONDS)
    for name in providers.GRANT_PROVIDERS
}


# ---------------- 启动领取闸 ----------------

# 启动器在上行路径上替所有账号领签到，而浏览器是同一时刻被打开的：页面首屏的
# /api/checkin 很可能跑在那轮领取前面，于是拿到领取之前的「今日可领」，画出一个
# 绿色按钮——按下去只会被告知今天已签到。刷新一次就正常了，因为那时领取早已落定。
#
# 所以页面取签到态时先等一下这轮领取（上限 STARTUP_CLAIM_WAIT_SECONDS）。闸只在
# 启动器显式打开时生效：作为库导入、或者直接 uvicorn 起服务时它一直是打开的，
# 页面行为与以前完全一样。
_startup_claim = threading.Event()
_startup_claim.set()


def startup_claiming() -> None:
    """启动器的领取 pass 开始了：在它结束前，签到态先别回答。"""
    _startup_claim.clear()


def finish_startup_claim() -> None:
    """领取 pass 结束（成功、失败、超时都算）：放行所有等待的请求。"""
    _startup_claim.set()


def wait_for_startup_claim(timeout: float | None = None) -> bool:
    """等启动领取落定。返回是否等到了（超时返回 False，调用方照常回答）。"""
    if timeout is None:
        timeout = config.STARTUP_CLAIM_WAIT_SECONDS
    if timeout <= 0:
        return _startup_claim.is_set()
    return _startup_claim.wait(timeout)


def default_client() -> BillingClient:
    """面板默认展示的那个账号的计费客户端。"""
    return wb_pool.client()


def client_for(account: str | None) -> BillingClient:
    """指定账号的计费客户端，省略则用默认账号。

    未知 id 是 404 而不是错误：那是过期书签（账号已经不在了），不是面板坏了。
    """
    if account:
        if wb_pool.get(account) is None:
            raise HTTPException(status_code=404, detail=f"未知账号：{account}")
        return wb_pool.client(account)
    return wb_pool.client()


def read(fn) -> tuple[Any, str | None]:
    """`(value, error)` 而不是异常。

    一个账号坏掉不能让整张账号池变空，而它坏掉的原因比一个破折号有用得多：
    "登录凭证已失效"和"网络请求失败"要做的事完全不同，只有前者是打开一次
    桌面端能解决的。
    """
    try:
        return fn(), None
    except CheckinError as exc:
        return None, str(exc)
    except Exception as exc:  # noqa: BLE001 - 账号池的列表绝不能 500
        return None, f"意外错误：{exc}"


def invalidate_accounts() -> None:
    """丢掉各账号的快照缓存。

    启动器在上行路径上领完签到后会调它，领取路由自己也会调：两者都改变了
    快照会说的话，否则面板会继续显示领取之前的状态。
    """
    accounts_cache.invalidate()
    for disk in _account_disk_cache.values():
        disk.clear()


def account_snapshot_loader(name: str) -> dict[str, Any]:
    """`GenerationCache` 的取数函数：一个账号的完整快照。

    容错放在调用方（`provider_snapshot`）而不是这里：换一个 loader 进来
    （测试、或者将来新增账号）也不该让整条路由变成 500。
    """
    return providers.snapshot(name, claim=False)


def _fallback_snapshot(name: str, reason: str) -> dict[str, Any]:
    return {
        **providers.CheckinResult(name, name, "error", False, reason).as_dict(),
        "balance": None,
        "balanceError": reason,
    }


def provider_snapshot(name: str, *, force: bool = False) -> dict[str, Any]:
    """一个账号的快照，带缓存。

    一个账号失败只影响它自己那一份：每个账号有各自的凭证、各自的上游、各自的
    失败方式，一个被吊销的令牌没有任何理由让别的账号也显示不出来。

    与 WorkBuddy 首屏同一个启动竞态：启动器在后台替所有账号领签到，页面同时
    打开，首屏的 /api/minimax、/api/trae 若跑在领取前面，会画出领取之前的
    绿色「签到」按钮。所以非强制刷新先等启动领取落定；refresh=true 是「现在就
    去问」，不被挡（与 /api/checkin 同语义）。
    """
    if not force:
        wait_for_startup_claim()

    def load(key: str) -> dict[str, Any]:
        disk = _account_disk_cache.get(key)
        # 磁盘缓存优先：重启后的首屏不必再等上游。force 时跳过它，
        # 与"刷新按钮就是要拿最新数据"的语义一致。
        if not force and disk:
            cached = disk.get()
            if cached is not None:
                return cached
        try:
            payload = account_snapshot_loader(key)
        except Exception as exc:  # noqa: BLE001 - 这条路由绝不 500
            return _fallback_snapshot(key, f"意外错误：{exc}")
        # 只缓存成功拿到的快照：一份全是错误字段的结果没有复用价值。
        if disk and payload.get("balance") is not None:
            disk.put(payload)
        return payload

    cached = accounts_cache.snapshot(load, force=force)
    return cached.get(name) or _fallback_snapshot(name, "快照缺失")


def claim_provider(name: str) -> dict[str, Any]:
    """领取某个上游的当日额度，返回它刷新后的快照。

    领取移动了余额与签到态，任何缓存副本都过时了——包括其他上游的，它的
    卡片上写着同一条"本次启动领取"。
    """
    result = providers.snapshot_one(name, claim=True)
    invalidate_accounts()
    return result


def _now_text() -> str:
    import time

    return time.strftime("%Y-%m-%d %H:%M:%S")

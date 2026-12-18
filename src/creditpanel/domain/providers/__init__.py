"""各上游的平级实现：WorkBuddy、MiniMax Code、Trae CN …

面板结算的是 WorkBuddy，但这台机器上还有两个"每天有一份免费额度、桌面端
却不会自己领"的账号。启动器因此在上行路径上把各上游一起领掉——双击一次，
什么都不漏。

对外只暴露四件事：

    GRANT_PROVIDERS provider id -> 工厂
    run_all()       各上游并发跑一轮签到，返回 CheckinResult 列表
    snapshot()      单个上游的签到态 + 余额 + 批次
    snapshot_one()  snapshot 加超时保护，给 HTTP 路由用
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from typing import Any

from creditpanel.core import config

from .base import CheckinError, CheckinResult
from .minimax import MiniMaxCheckin
from .trae import TraeCheckin

__all__ = [
    "CheckinError",
    "CheckinResult",
    "GRANT_PROVIDERS",
    "build",
    "run_all",
    "run_one",
    "snapshot",
    "snapshot_one",
]

# 每天有一份免费额度、桌面端自己不会领的那类账号。WorkBuddy 走的是计费
# 接口 + 账号池，签到是 BillingClient 的一个方法，不在这张表里。
GRANT_PROVIDERS = {"minimax": MiniMaxCheckin, "trae": TraeCheckin}


def build(provider: str):
    """按 provider id 建一个客户端。"""
    factory = GRANT_PROVIDERS.get(provider)
    if factory is None:
        raise KeyError(provider)
    return factory()


def run_one(provider: str, *, claim: bool = True) -> CheckinResult:
    """跑一个上游，把任何失败都变成一条可打印的结果。"""
    try:
        return build(provider).run(claim=claim)
    except CheckinError as exc:
        return CheckinResult(provider, provider, "error", False, str(exc))
    except Exception as exc:  # noqa: BLE001 - 启动器绝不能在这里崩
        return CheckinResult(provider, provider, "error", False, f"意外错误：{exc}")


def run_all(*, claim: bool = True) -> list[CheckinResult]:
    """各上游并发跑一轮，受 `TOTAL_TIMEOUT` 约束。

    串行会把最坏情况下的 40 秒加到一次原本瞬时的启动上。各上游是独立账号，
    没有理由排队；错过时限的那个报告成超时，而不是把面板卡住。
    """
    results: dict[str, CheckinResult] = {}
    pool = ThreadPoolExecutor(max_workers=len(GRANT_PROVIDERS), thread_name_prefix="checkin")
    futures = {pool.submit(run_one, name, claim=claim): name for name in GRANT_PROVIDERS}
    try:
        for future, name in futures.items():
            try:
                results[name] = future.result(timeout=config.TOTAL_TIMEOUT)
            except FutureTimeout:
                results[name] = CheckinResult(name, name, "error", False, "签到请求超时")
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    # 顺序固定，不随完成先后变化。
    return [results[name] for name in GRANT_PROVIDERS if name in results]


def _timeout_payload(provider: str, reason: str) -> dict[str, Any]:
    """超时时的完整快照形状：签到部分与余额部分各自有话说。"""
    return {
        **CheckinResult(provider, provider, "error", False, reason).as_dict(),
        "balance": None,
        "balanceError": reason,
    }


def snapshot(provider: str, *, claim: bool = False) -> dict[str, Any]:
    """单个上游的签到态、余额与批次，形状就是面板要的。

    `claim` 会先领取再读余额：领取会改变余额，所以顺序不能互换。两半各自
    降级——余额失败只是 `balance: None` 加原因，签到失败也仍然交回余额那半。
    """
    if claim:
        # 领取会改变余额：必须等领取落定后再读，否则余额可能仍是领取之前的
        # 那份（面板上就会看到「签到成功」但数字没动）。
        result = run_one(provider, claim=True)
        balance, balance_error = _safe_balance(provider)
    else:
        # 签到态与余额是两次独立的上游读取：串行时要等两者之和，并行只需等最慢的
        # 一个。余额失败仍只降级成字段，不影响签到态。
        with ThreadPoolExecutor(max_workers=2) as pool:
            checkin_future = pool.submit(run_one, provider, claim=False)
            balance_future = pool.submit(_safe_balance, provider)
            result = checkin_future.result()
            balance, balance_error = balance_future.result()
    payload = result.as_dict()
    payload["balance"] = balance
    payload["balanceError"] = balance_error
    return payload


def _safe_balance(provider: str) -> tuple[dict[str, Any] | None, str | None]:
    """余额读取失败时返回 (None, 原因)，不让整份快照失败。"""
    try:
        return build(provider).balance(), None
    except CheckinError as exc:
        return None, str(exc)
    except Exception as exc:  # noqa: BLE001 - 第三方返回的数据不能让路由 500
        return None, f"读取余额时出错：{exc}"


def snapshot_one(provider: str, *, claim: bool = False) -> dict[str, Any]:
    """`snapshot` 加一层超时，免得一个卡住的上游把路由吊死。"""
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"snapshot-{provider}")
    future = pool.submit(snapshot, provider, claim=claim)
    try:
        return future.result(timeout=config.SNAPSHOT_TIMEOUT)
    except FutureTimeout:
        return _timeout_payload(provider, "读取超时")
    except Exception as exc:  # noqa: BLE001 - 同上
        return _timeout_payload(provider, f"意外错误：{exc}")
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


if __name__ == "__main__":  # 手动探测：python -m creditpanel.domain.providers [--status|--login]
    import json
    import sys

    if "--login" in sys.argv:
        # 重新授权 MiniMax Code。refresh token 被消耗或吊销时，授权服务器会
        # 永久回 invalid_grant，重试没有意义，只能重新走一次设备码授权。
        MiniMaxCheckin().login()
        raise SystemExit(0)

    if "--accounts" in sys.argv:
        # 面板自己的载荷：签到态 + 余额 + 批次。只取一次，避免重复打上游。
        items = [snapshot(name, claim=False) for name in GRANT_PROVIDERS]
        for item in items:
            print(f"{item['label']}: [{item['state']}] {item['message']}")
        if "--json" in sys.argv:
            print(json.dumps(items, ensure_ascii=False, indent=2))
        raise SystemExit(0)

    do_claim = "--status" not in sys.argv
    results = run_all(claim=do_claim)
    for item in results:
        print(f"{item.label}: [{item.state}] {item.message}")
    if "--json" in sys.argv:
        print(json.dumps([item.as_dict() for item in results], ensure_ascii=False, indent=2))

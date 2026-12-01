"""MiniMax Code 的路由。

每个上游一个模块：新增一个上游 = 在这个目录里加一个同形状的文件，
再把它加进 `api/providers/__init__.py` 的 PROVIDERS。不需要动别的地方。

降级语义与其他上游一致：一个被吊销的令牌或一次上游改版只会让该账号的
`state` 变成 `error`、`balance` 变成 `null` 并给出 `balanceError`，
绝不 5xx——没有任何理由把整个面板拖下水。
"""

from __future__ import annotations

from fastapi import APIRouter, Query

from .. import deps

router = APIRouter(prefix="/api", tags=["minimax"])


@router.get("/minimax")
def minimax_snapshot(refresh: bool = Query(False, description="忽略缓存，强制重新拉取")):
    """MiniMax Code 的签到态、余额与积分批次。"""
    return deps.provider_snapshot("minimax", force=refresh)


@router.post("/minimax/checkin")
def minimax_claim():
    """领取 MiniMax Code 的当日额度，返回它刷新后的快照。

    上游按自然日幂等，所以连点两次不会重复发放；路由仍然把 `already` 当作
    普通结果而不是错误，并且绝不自己重试领取。
    """
    return deps.claim_provider("minimax")

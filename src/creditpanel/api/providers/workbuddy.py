"""WorkBuddy 路由。

响应字段是对外契约，前端直接依赖，所以这些函数的签名与返回结构保持原样；
改的只是它们的实现从哪来（`creditpanel.domain`）与错误怎么冒泡（统一 502）。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta

from fastapi import APIRouter, Body, HTTPException, Query

from creditpanel.core import config
from creditpanel.core.errors import WorkBuddyError
from creditpanel.domain.providers.workbuddy import MAX_QUERY_DAYS, BillingClient, pool

from .. import deps

router = APIRouter(prefix="/api", tags=["workbuddy"])

_ACCOUNT_DESCRIPTION = "账号 id，省略则用当前账号"


def _parse_date(value: str, field: str) -> date:
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{field} 需要 YYYY-MM-DD 格式")


@router.get("/health")
def health(account: str | None = Query(None, description=_ACCOUNT_DESCRIPTION)):
    """这台机器有没有可用的 WorkBuddy 凭证。"""
    return deps.client_for(account).session()


@router.get("/credits")
def credits(account: str | None = Query(None, description=_ACCOUNT_DESCRIPTION)):
    """每个积分包的剩余 / 总量 / 已用与到期时间。"""
    return deps.client_for(account).credits()


@router.get("/checkin")
def checkin(
    refresh: bool = Query(False, description="忽略缓存，强制重新拉取"),
    account: str | None = Query(None, description=_ACCOUNT_DESCRIPTION),
):
    """每日签到状态：今天那份积分还能不能领。"""
    client = deps.client_for(account)
    if refresh:
        client.invalidate()
    else:
        # 启动器正在替这台机器上的每个账号领签到。此刻回答，很可能答的是
        # 领取之前的世界（「今日可领」），而页面首屏正好只取这一次。
        deps.wait_for_startup_claim()
    return client.checkin()


@router.post("/checkin")
def claim_checkin(account: str | None = Query(None, description=_ACCOUNT_DESCRIPTION)):
    """领取今天的签到积分。

    普通业务结果（今天已签到、不符合条件、活动已结束）返回 200 + `ok: false`，
    让界面能解释原因；只有传输或凭证失败才冒泡成错误。
    """
    return deps.client_for(account).claim_checkin()


@router.get("/usage")
def usage(
    start: str = Query(..., description="YYYY-MM-DD"),
    end: str = Query(..., description="YYYY-MM-DD"),
    grain: str = Query("day", pattern="^(day|hour)$", description="day | hour"),
    refresh: bool = Query(False, description="忽略缓存，强制重新拉取"),
    account: str | None = Query(None, description=_ACCOUNT_DESCRIPTION),
):
    """[start, end] 的聚合用量，按天或按小时分桶。

    区间可以超过一个上游窗口：客户端按窗口拼块，窗口上限是它自己的实现细节，
    不是用户能查多长的限制。`MAX_QUERY_DAYS` 只是防御性兜底。
    """
    client = deps.client_for(account)
    s = _parse_date(start, "start")
    e = _parse_date(end, "end")
    if e < s:
        raise HTTPException(status_code=400, detail="结束日期不能早于开始日期")
    span = (e - s).days + 1
    if span > MAX_QUERY_DAYS:
        raise HTTPException(
            status_code=400,
            detail=f"查询区间最长 {MAX_QUERY_DAYS} 天，当前 {span} 天",
        )
    if refresh:
        client.invalidate()
    return _usage_with_extras(client, s, e, grain, include_checkin=False)


@router.get("/overview")
def overview(
    days: int = Query(31, ge=1, le=MAX_QUERY_DAYS),
    refresh: bool = Query(False, description="忽略缓存，强制重新拉取"),
    grain: str = Query("day", pattern="^(day|hour)$", description="day | hour"),
    account: str | None = Query(None, description=_ACCOUNT_DESCRIPTION),
):
    """首屏一次性载荷：积分 + 最近 N 天的用量 + 签到态。"""
    client = deps.client_for(account)
    if refresh:
        client.invalidate()
    end = date.today()
    start = end - timedelta(days=days - 1)
    return _usage_with_extras(client, start, end, grain, include_checkin=True)


def _usage_with_extras(
    client: BillingClient, start: date, end: date, grain: str, *, include_checkin: bool,
) -> dict:
    # 用量与领取无关，可在首屏等待启动签到的同时取。余额仍等领取落定后再读。
    with ThreadPoolExecutor(max_workers=2) as workers:
        usage_future = workers.submit(client.daily, start, end, grain)
        if include_checkin and deps.wait_for_startup_claim(config.STARTUP_CLAIM_SIDE_WAIT_SECONDS):
            checkin_future = workers.submit(_safe_checkin, client)
        else:
            # 超时后由前端独立的 /api/checkin 请求补齐，避免发出注定被丢弃的查询。
            checkin_future = None
        balance = _safe_credits(client)
        result = usage_future.result()
        result["credits"] = balance
        if include_checkin:
            result["checkin"] = checkin_future.result() if checkin_future else None
    return result


@router.get("/coverage")
def coverage(account: str | None = Query(None, description=_ACCOUNT_DESCRIPTION)):
    """最早有用量的那天，供「全部」预设定位起点。

    从今天往回探；进程生命周期内缓存。失败不致命——界面会回落到一个有界区间。
    """
    try:
        earliest = deps.client_for(account).earliest_day()
    except WorkBuddyError:
        earliest = None
    return {"earliest": earliest.isoformat() if earliest else None}


# ---------------------------------------------------------------------------
# 账号池
# ---------------------------------------------------------------------------


def _account_snapshot(account: pool.PoolAccount, *, current: str | None) -> dict:
    """一个账号的身份、余额与签到态。

    余额与签到态是两次独立的上游调用，并发跑；两者都不能把这一行拖垮：
    凭证已死的账号在自己的字段里写原因，别的账号照常渲染。
    """
    client = deps.wb_pool.client(account.id)
    with ThreadPoolExecutor(max_workers=2) as workers:
        credits_future = workers.submit(deps.read, client.credits)
        checkin_future = workers.submit(deps.read, client.checkin)
        credits, credits_error = credits_future.result()
        checkin_state, checkin_error = checkin_future.result()

    payload = account.as_dict(current=current)
    payload["credits"] = credits
    payload["checkin"] = checkin_state
    payload["creditsError"] = credits_error
    payload["checkinError"] = checkin_error
    return payload


@router.get("/workbuddy/accounts")
def workbuddy_accounts(
    refresh: bool = Query(False, description="忽略缓存，强制重新扫描账号"),
    balances: bool = Query(
        True,
        description="是否附带每个账号的余额与签到态（切换器用不到，省掉两次上游往返）",
    ),
):
    """这台机器上的每个 WorkBuddy 账号，带余额与签到态。

    一行是一个**账号**，不是一个凭证文件：插件凭据库里同一账号可能有多个副本
    （重登录时新旧文件并存），面板只列一次。
    """
    accounts = deps.wb_pool.accounts(force=refresh)
    if refresh:
        # 强制刷新也顺带丢掉每个账号的响应缓存：启动器在上行路径上会替所有
        # 账号领取，已经打开的面板不能继续显示领取之前的余额。
        deps.wb_pool.invalidate()
    current = deps.wb_pool.default_id()
    if not balances:
        # 首屏的账号切换器只要 id 与昵称。余额与签到态是每个账号两次上游往返
        # （实测 ~0.5s），而它们属于面板正文，`/api/overview` 已经在取了——
        # 在这里再取一遍只会让首屏多等半秒。
        return {
            "accounts": [a.as_dict(current=current) for a in accounts],
            "current": current,
            "problems": deps.wb_pool.problems(),
            "fetchedAt": deps._now_text(),
        }
    with ThreadPoolExecutor(max_workers=max(1, len(accounts))) as workers:
        snapshots = list(
            workers.map(lambda a: _account_snapshot(a, current=current), accounts)
        )
    return {
        "accounts": snapshots,
        "current": current,
        "problems": deps.wb_pool.problems(),
        "fetchedAt": deps._now_text(),
    }


@router.post("/workbuddy/accounts/{account_id}/checkin")
def workbuddy_claim(account_id: str):
    """领取指定账号的当日签到积分。

    一次一个账号，刻意的：领取花的是真实奖励，批量领会在没说清每个账号
    结果的情况下一次花掉好几个。
    """
    account = deps.wb_pool.get(account_id)
    if account is None:
        raise HTTPException(status_code=404, detail=f"未知账号：{account_id}")
    result = deps.wb_pool.client(account_id).claim_checkin()
    current = deps.wb_pool.default_id()
    return {**result, "account": _account_snapshot(account, current=current)}


@router.post("/workbuddy/select")
def workbuddy_select(payload: dict = Body(default_factory=dict)):
    """记住面板正在看哪个账号。

    服务端记着它，启动器的默认值才会跟着面板走：在另一个账号上工作的人，
    不该让快捷方式去领国内那个账号的额度。
    """
    account_id = (payload or {}).get("account")
    if not isinstance(account_id, str) or not account_id:
        raise HTTPException(status_code=400, detail="缺少 account")
    try:
        deps.wb_pool.select(account_id)
    except WorkBuddyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return {"current": account_id}


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def _safe_credits(client: BillingClient) -> dict | None:
    """余额是用量接口的附带信息，永远不该让请求失败。"""
    try:
        return client.credits()
    except WorkBuddyError:
        return None


def _safe_checkin(client: BillingClient) -> dict | None:
    """签到态同理：失败不能让首屏挂掉。"""
    try:
        return client.checkin()
    except WorkBuddyError:
        return None

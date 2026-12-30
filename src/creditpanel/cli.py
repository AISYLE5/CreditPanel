"""Start the CreditPanel dashboard.

Reads the DSH plugin's WorkBuddy credential vault and serves the dashboard on
localhost. No browser automation, no extra profile, no login step.

Today's check-in credits are claimed on the way up if there are any to claim
(see auto_claim_everything), so opening the panel is enough to keep the streak
alive. The same pass also claims the MiniMax Code and Trae CN daily grants (see
creditpanel/domain/providers): those two apps never claim on their own, and their cards live
behind another window, so the shortcut is the only place all three can happen
at once. All of it runs concurrently - every WorkBuddy account, MiniMax and
Trae at the same time - so the launch waits for the slowest provider instead of
for their sum. A second launch does not race the first for the port: the
running dashboard is reused and its page reopened.

Usage:
    creditpanel
    creditpanel --port 9000
    creditpanel --no-open      # don't open a browser tab

    python -m creditpanel works the same way.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import threading
import urllib.error
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


def _app_root() -> Path:
    """The directory the code is being read from.

    Frozen (the green build) and from source are different questions, and the
    bundle must not answer with the source one: under PyInstaller `__file__`
    lives in a temp extraction directory, so `_app_root() / "src"` would be
    a path that exists for as long as the process does and is wiped after it.

    * frozen  -> `sys._MEIPASS`, which is where `creditpanel/` and `web/` were
                 collected. Read-only, and that is fine: nothing here writes
                 next to the code.
    * source  -> the repository root (two levels above `src/creditpanel/`).
    """
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:
        return Path(bundle)
    return Path(__file__).resolve().parents[2]


ROOT = _app_root()
# 源码布局：包在 `src/` 下，直接跑 `python src/creditpanel/cli.py` 时
# 仓库根不在 import 路径上，必须自己补上 `src/`。冻结模式下包由
# PyInstaller 解析，这条路径不存在，插了也没用——所以先问一句。
_src = ROOT / "src"
if _src.is_dir():
    sys.path.insert(0, str(_src))

import uvicorn  # noqa: E402

from creditpanel import __version__  # noqa: E402
from creditpanel.api import deps  # noqa: E402
from creditpanel.core.console import say  # noqa: E402
from creditpanel.core.errors import WorkBuddyError  # noqa: E402
from creditpanel.domain import providers  # noqa: E402
from creditpanel.domain.providers.workbuddy import BillingClient  # noqa: E402
from creditpanel.main import app as fastapi_app  # noqa: E402


def default_client() -> BillingClient | None:
    """The pool's default account, or None when the machine has no credential.

    The pool raises when it finds nothing at all, but the launcher must not
    die on that: a machine with no WorkBuddy session is a normal state (the
    app was never installed, or the user has not signed in), and the panel
    still opens so the page can explain itself.
    """
    try:
        return deps.default_client()
    except WorkBuddyError as exc:
        say(f"⚠️  {exc}")
        return None


def _warm_disk_caches() -> None:
    """把每个账号的历史日缓存读进内存，失败一律忽略。

    启动路径上的一个后台步骤：它只影响首屏第一个请求要等多久，不参与任何
    判断，所以任何异常都吞掉——缓存是优化，不是依赖。
    """
    try:
        clients = [deps.wb_pool.client(a.id) for a in deps.wb_pool.accounts()]
    except Exception:  # noqa: BLE001 - 没有账号就没有缓存可预热
        return
    for client in clients:
        client.warm_disk_cache()


def report_credentials(client: BillingClient | None) -> None:
    """Report a credential problem, and stay silent when there is none.

    A healthy session used to print 「凭证正常：…」 on every launch. The claim
    lines immediately below already name every account that answered, so that
    line was a second copy of the same fact - and a console that prints a
    "everything is fine" line every day is a console people stop reading.
    Only the failure path speaks now.
    """
    if client is None:
        say("⚠️  未找到可用的 WorkBuddy 登录凭证。")
        say("   打开一次 WorkBuddy 桌面端登录，DSH 插件会把它写进凭据库，然后刷新页面。")
        return
    s = client.session()   # never raises; reports failures in `detail`
    if not s["loggedIn"]:
        say(f"⚠️  {s['detail']}")
        say("   打开一次 WorkBuddy 桌面端登录，DSH 插件会把它写进凭据库，然后刷新页面。")


def _claim_one(client: BillingClient) -> tuple[str, str]:
    """Ask one account for today's check-in credits.

    Returns (state, message), where state is one of:

        claimed  a claim was submitted and the upstream granted it
        already  today's credits were already collected
        none     there is no campaign running, so there is nothing to collect
        error    the status or the claim failed

    The state is separate from the message because "already collected" and
    "no campaign" are ordinary outcomes, not failures, and a launcher that
    prints a warning for them every day trains the reader to ignore warnings.
    """
    try:
        state = client.checkin()
    except WorkBuddyError as exc:
        return "error", f"无法确认签到状态：{exc}"

    if not state["active"]:
        return "none", "签到活动未开启，跳过签到。"
    if not state["claimable"]:
        return "already", "今天已签到，无需再领。"

    try:
        result = client.claim_checkin()
    except WorkBuddyError as exc:
        return "error", f"自动签到失败：{exc}"
    return "claimed", (result["message"] or "签到已提交")


# One mark per outcome. "already" counts as a success - the streak is alive,
# which is what the launch is for - and "none" gets a neutral mark, because an
# account with no campaign running is a normal state, not a fault.
_CLAIM_MARKS = {
    "claimed": "✅  ",
    "already": "✅  ",
    "none": "·  ",
    "error": "⚠️  ",
}


def _claim_account(account) -> tuple[str, str, str]:
    """Claim one account and return (label, state, message).

    Kept free of printing on purpose: the claims run concurrently, and a
    worker that printed as it finished would interleave its line with the
    others'. The caller prints in pool order once every account has answered.
    """
    try:
        client = deps.wb_pool.client(account.id)
    except WorkBuddyError as exc:
        return account.label, "error", str(exc)
    state, message = _claim_one(client)
    return account.label, state, message


def _claim_workbuddy_accounts() -> tuple[list[tuple[str, str, str]], bool]:
    """Ask every WorkBuddy account for today's grant, concurrently.

    Returns `(rows, found_any)` where each row is `(label, state, message)`.
    Printing is left to the caller: the three providers run side by side, and a
    worker that printed as it finished would interleave its line with theirs.
    """
    accounts = deps.wb_pool.accounts()
    if not accounts:
        return [], False
    with ThreadPoolExecutor(max_workers=len(accounts), thread_name_prefix="wb-claim") as pool:
        return list(pool.map(_claim_account, accounts)), True


def _print_workbuddy_rows(rows: list[tuple[str, str, str]]) -> bool:
    """Print one line per WorkBuddy account, in pool order."""
    claimed_any = False
    for label, state, message in rows:
        # The prefix names the provider: MiniMax and Trae print their own lines
        # in the same block, and a bare nickname does not say which service it
        # belongs to.
        say(f"{_CLAIM_MARKS.get(state, '⚠️  ')}WorkBuddy {label}：{message}")
        claimed_any = claimed_any or state == "claimed"
    return claimed_any


def _claim_minimax_trae() -> list:
    """Claim MiniMax Code and Trae CN, concurrently with each other."""
    try:
        return providers.run_all(claim=True)
    except Exception as exc:  # noqa: BLE001 - never block the dashboard
        say(f"⚠️  MiniMax / Trae 签到未执行：{exc}")
        return []


def auto_claim_everything() -> bool:
    """Claim all three providers in ONE concurrent pass.

    Every WorkBuddy account, MiniMax Code and Trae CN are independent services
    that each cost one or two HTTPS round trips. Running the three groups one
    after another made a launch wait for their sum; here they all start
    together and the launch waits for the slowest one instead.

    Printing stays ordered - WorkBuddy's accounts first (pool order), then
    MiniMax, then Trae - so the console reads the same on every launch no
    matter which worker happened to finish first.

    Returns whether any claim was actually submitted.
    """
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="claim") as pool:
        wb_future = pool.submit(_claim_workbuddy_accounts)
        others_future = pool.submit(_claim_minimax_trae)
        wb_rows, wb_found = wb_future.result()
        other_results = others_future.result()

    claimed_any = False
    if wb_found:
        claimed_any = _print_workbuddy_rows(wb_rows)
    else:
        say("⚠️  未找到任何 WorkBuddy 登录凭证，跳过签到。")

    for result in other_results:
        mark = "✅  " if result.ok and result.state in ("claimed", "already") else "⚠️  "
        say(f"{mark}{result.label}：{result.message or result.state}")
    # Unconditional: even a claim that failed changed the balance we may be
    # describing (a failed claim re-reads status, and the reason is worth
    # showing).
    deps.invalidate_accounts()
    return claimed_any


def _claim_pass() -> None:
    """启动时那一轮领取，外加一件必须做的事：无论结果如何都要放行等着的请求。

    领取抛异常（上游抽风、没网）时闸不能一直关着——那会让页面的签到按钮
    一直停在「加载中」直到超时。所以用 try/finally，而不是只写一个调用。
    """
    try:
        auto_claim_everything()
    except Exception as exc:  # noqa: BLE001 - 领取失败不该让启动器崩
        say(f"⚠️  启动签到未完成：{exc}")
    finally:
        deps.finish_startup_claim()


def running_dashboard(port: int) -> bool:
    """Is OUR dashboard already serving on this port?

    Double-clicking the shortcut while the panel is open used to end in a
    port-in-use traceback. Reusing the live instance is friendlier, but the
    probe has to be specific: an unrelated app that happens to hold the port
    must still fall through to uvicorn's own error instead of being adopted and
    sent a claim. `/api/health` answering with a `loggedIn` flag is specific
    enough to tell the two apart.
    """
    # 先做一次极短的 TCP 探测：这台机器上连一个没人监听的 127.0.0.1 端口要
    # 等满 2 秒才超时（不是立刻 refuse），于是每次冷启动都白等两秒才去绑端口。
    # 连上了再问 /api/health，语义不变，只是把「没人在听」这件事问得快一点。
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.25):
            pass
    except OSError:
        return False

    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/api/health", timeout=2
        ) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError):
        return False
    return isinstance(body, dict) and "loggedIn" in body


def refresh_running(port: int) -> None:
    """Make the running instance drop its caches.

    Its check-in answer is cached for 20 seconds, so a page opened right after
    the launcher's claim could still render a green 「签到」 button for the
    credits we just took - and then reject the click as already claimed. The
    existing `refresh=true` contract drops exactly the caches the claim moved.

    The accounts snapshot is a separate cache (see `deps.invalidate_accounts`)
    and is dropped the same way, so the MiniMax / Trae tabs cannot come up with
    a pre-claim balance either.

    The account pool is refreshed too, and that one covers every WorkBuddy
    account: the launcher claims for all of them, so a page that kept the
    pre-claim balance of an account other than the default would show a green
    「签到」 button for credits that were just taken.

    Best-effort throughout: the page works either way.
    """
    routes = (
        "/api/checkin?refresh=true",
        "/api/minimax?refresh=true",
        "/api/trae?refresh=true",
        "/api/workbuddy/accounts?refresh=true",
    )
    for route in routes:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}{route}", timeout=30).read()
        except (urllib.error.URLError, OSError, ValueError):
            pass


def main() -> None:
    ap = argparse.ArgumentParser(description="启动 CreditPanel 积分面板")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-open", action="store_true", help="不自动打开浏览器")
    args = ap.parse_args()

    # An env var is what a frozen build can actually receive: a double-clicked
    # exe has no command line to edit, which is precisely the case this exists
    # for. The flag still wins when both are given.
    port = args.port
    override = os.environ.get("CREDITPANEL_PORT", "").strip()
    if override:
        try:
            port = int(override)
        except ValueError:
            say(f"⚠️  CREDITPANEL_PORT 不是数字（{override}），改用 {port}")

    url = f"http://127.0.0.1:{port}"

    if running_dashboard(port):
        print(f"面板已在运行，复用现有实例 -> {url}")
        # One concurrent pass over all three providers, then a single refresh.
        # Refresh unconditionally: a claim can change state from "claimable" to
        # "already" (or fail after being accepted upstream), and the live
        # instance's snapshot cache has no other way to learn that.
        auto_claim_everything()
        refresh_running(port)
        if not args.no_open:
            webbrowser.open(url)
        return

    print(f"CreditPanel 积分面板 v{__version__} -> {url}")
    # One client for the launch-time checks and for the server itself: the
    # claim then leaves the page's first request holding a fresh post-claim
    # cache entry instead of refetching, or worse, rendering the pre-claim
    # state and offering a button that can only fail.
    client = default_client()
    report_credentials(client)
    # 签到与缓存预热都在后台跑，端口先开：一次签到 pass 要等上游（实测 ~1s，
    # 慢的时候更久），而它和首屏没有依赖关系——页面自己有签到按钮，也自己
    # 会取余额。把端口压在签到后面，等于让每一次启动都白等一个上游往返。
    threading.Thread(target=_warm_disk_caches, name="warm-cache", daemon=True).start()
    # 闸先关：页面是同一时刻被打开的，它首屏那次 /api/checkin 若跑在领取前面，
    # 就会画出领取之前的绿色「签到」。关着的那段时间里签到态会等，领取一结束
    # （成功、失败、超时都算）立刻放行——见 api/deps.wait_for_startup_claim。
    deps.startup_claiming()
    threading.Thread(
        target=_claim_pass,
        name="claim-pass",
        daemon=True,
    ).start()

    if not args.no_open:
        # The timer is only about the port being bound: uvicorn.run binds it
        # synchronously right below, so one second is generous and no longer
        # depends on how long the claim pass takes.
        threading.Timer(1.0, webbrowser.open, args=[url]).start()

    uvicorn.run(fastapi_app, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main()

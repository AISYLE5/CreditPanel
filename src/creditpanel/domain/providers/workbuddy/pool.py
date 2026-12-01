"""The WorkBuddy account pool.

The credentials come from one place: the DSH plugin's vault, one file per
account:

    $DSH_HOME/workbuddy-vault/cn/<accountId>.json

The panel used to read a second source - the desktop app's own session file,
`<CodeBuddyExtension>/Data/Public/auth/workbuddy-desktop.info` - and merged
the two by uid. That source is gone now (a regression test asserts it stays
gone). The desktop app seals its token with
a machine-local key, and the plugin already decrypts it and keeps the
plaintext copy in the vault, so reading the sealed file bought a second copy
of every account and a dependency on the desktop app's private storage format
for no extra account. The vault alone is what a signed-in machine has.

One machine usually has more than one WorkBuddy account signed in, and this
module finds all of them, so the panel can list them and let the user pick.

Nothing here writes. The plugin owns its vault; a panel that rewrote it would
be racing the owner for the same bytes. A token that has to be refreshed is
refreshed in memory only, so the plugin's copy stays the plugin's to write.

Only the CN channel is settled: its vault directory, its gateway and its
tokens. A credential pointing anywhere else is rejected rather than guessed
at - a wrong guess would bill against the wrong channel.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from creditpanel.core.errors import WorkBuddyError
from creditpanel.core.jsonio import read_json
from creditpanel.core.paths import dsh_home

from .client import BillingClient
from .credential import Credential, expiry_to_ms

# 这个面板唯一结算的计费通道。留着名字而不是字面量，因为 vault 目录按它排布。
REGION_CN = "cn"

# 支持的计费通道的域名。指向其它域名的凭证一律不读。
_CN_DOMAINS = ("workbuddy.cn", "codebuddy.cn")

# 凭证是在哪里找到的，以及面板怎么称呼那个来源。
_SOURCE_LABELS = {
    "vault": "DSH 插件凭据库",
}


def is_cn_domain(domain: str | None) -> bool:
    """Does this credential point at the CN channel?

    Matching is on the registrable domain, so `www.workbuddy.cn` and
    `workbuddy.cn` land in the same place, while a host that merely *contains*
    one of these names (`workbuddy.cn.example.com`) does not.
    """
    host = (domain or "").strip().lower()
    if not host:
        return False
    host = host.split("://", 1)[-1].split("/", 1)[0].split(":", 1)[0]
    return any(host == suffix or host.endswith("." + suffix) for suffix in _CN_DOMAINS)


@dataclass
class PoolAccount:
    """One WorkBuddy account, as the pool sees it."""

    id: str
    nickname: str | None
    uid: str
    domain: str
    sources: list[str]
    credential: Credential

    @property
    def label(self) -> str:
        """What to call this account in a list."""
        return self.nickname or self.uid

    def as_dict(self, *, current: str | None = None) -> dict[str, Any]:
        """The account's identity, without the token itself.

        The token never leaves the process: the panel shows which account is
        selected and how much credit it has, and that needs the identity and
        the balance, not the credential.
        """
        return {
            "id": self.id,
            "nickname": self.nickname,
            "uid": self.uid,
            "domain": self.domain,
            "expiresAt": self.credential.expires_local,
            "expired": self.credential.expired,
            "sources": [_SOURCE_LABELS.get(key, key) for key in self.sources],
            "current": self.id == current,
        }


def _account_from_document(
    document: dict[str, Any],
    *,
    source: str,
) -> PoolAccount:
    """Turn one credential document into an account.

    The vault's document is an `auth` block with the tokens and an `account`
    block with the identity. `expiresAt` is accepted in seconds or milliseconds
    (`expiry_to_ms` does not trust the position).
    """
    auth = document.get("auth") if isinstance(document.get("auth"), dict) else document
    account = document.get("account") if isinstance(document.get("account"), dict) else {}

    token = auth.get("accessToken")
    if not isinstance(token, str) or not token:
        raise ValueError("缺少可用的 accessToken")

    domain = auth.get("domain") or ""
    if not isinstance(domain, str):
        domain = ""
    # 域名为空只可能出现在很早以前的单文件副本里。这个面板只结算 CN 通道，
    # 所以缺省就是它。其余域名不在支持范围内，直接拒绝——猜错就是拿错通道
    # 去计费。
    if domain and not is_cn_domain(domain):
        raise ValueError(f"非国内版凭证（域名 {domain}），已跳过")

    uid = account.get("uid") or ""
    if not isinstance(uid, str) or not uid:
        raise ValueError("缺少 uid")

    nickname = account.get("nickname")
    if not isinstance(nickname, str) or not nickname:
        nickname = None

    refresh = auth.get("refreshToken")
    credential = Credential(
        access_token=token,
        uid=uid,
        domain=domain or "www.workbuddy.cn",
        nickname=nickname,
        expires_at=expiry_to_ms(auth.get("expiresAt")),
        refresh_token=refresh if isinstance(refresh, str) else "",
        refresh_expires_at=expiry_to_ms(auth.get("refreshExpiresAt")),
    )
    return PoolAccount(
        id=uid,
        nickname=nickname,
        uid=uid,
        domain=credential.domain,
        sources=[source],
        credential=credential,
    )


def _expiry(account: PoolAccount) -> int:
    return account.credential.expires_at or 0


def _merge(existing: PoolAccount, other: PoolAccount) -> PoolAccount:
    """Fold a second copy of the same account into the first.

    Two vault files can carry the same uid - a re-login writes the new file
    before the old one is removed - and the panel lists an account once. The
    fresher credential wins, because the plugin refreshes its copy on its own
    schedule. A nickname beats no nickname.
    """
    newer, older = (other, existing) if _expiry(other) > _expiry(existing) else (existing, other)
    return PoolAccount(
        id=newer.id,
        nickname=newer.nickname or older.nickname,
        uid=newer.uid or older.uid,
        domain=newer.domain or older.domain,
        sources=sorted(set(newer.sources) | set(older.sources)),
        credential=newer.credential,
    )


def _credential_files() -> list[tuple[Path, str]]:
    """Every file that might hold a WorkBuddy credential."""
    out: list[tuple[Path, str]] = []
    home = dsh_home()
    vault = home / "workbuddy-vault" / REGION_CN
    if vault.is_dir():
        for path in sorted(vault.glob("*.json")):
            out.append((path, "vault"))
    return out


def discover() -> tuple[list[PoolAccount], list[str]]:
    """Find every WorkBuddy account on this machine.

    Returns the accounts and the problems. The problems are part of the
    answer: a credential file that exists but cannot be read (an encrypted
    field with no desktop app installed to open it) is not the same as having
    no account at all, and the panel says which is which instead of quietly
    listing fewer accounts than there are.
    """
    accounts: dict[str, PoolAccount] = {}
    problems: list[str] = []

    for path, source in _credential_files():
        document = read_json(path)
        if document is None:
            continue
        try:
            account = _account_from_document(document, source=source)
        except ValueError as exc:
            problems.append(f"{path.name}：{exc}")
            continue
        existing = accounts.get(account.id)
        accounts[account.id] = _merge(existing, account) if existing else account

    return list(accounts.values()), problems


def _best(accounts: list[PoolAccount]) -> PoolAccount:
    """The account that should serve by default among these.

    A credential that is still valid beats one that has expired, and among
    those the one that lasts longest wins - the same order the single
    credential code has always used.
    """
    live = [a for a in accounts if not a.credential.expired]
    return max(live or accounts, key=_expiry)


class Pool:
    """Every WorkBuddy account this machine can talk to.

    The account list is re-read from disk on a short timer rather than on every
    request. A second account usually appears because somebody signed in, and
    the panel should notice that within seconds - but these files sit on the
    hot path of every billing request, and re-reading them for each one would
    be a lot of disk traffic for a list that changes twice a day.
    """

    def __init__(self, *, discovery_ttl: float = 15.0):
        self._lock = threading.RLock()
        self._ttl = discovery_ttl
        self._accounts: dict[str, PoolAccount] = {}
        self._clients: dict[str, BillingClient] = {}
        self._problems: list[str] = []
        self._discovered_at = 0.0
        self._current: str | None = None

    def _ensure(self, *, force: bool = False) -> None:
        with self._lock:
            if (
                not force
                and self._discovered_at
                and (time.time() - self._discovered_at) < self._ttl
            ):
                return
            accounts, problems = discover()
            self._accounts = {a.id: a for a in accounts}
            self._problems = problems
            self._discovered_at = time.time()
            # A client for an account that is gone must not keep serving it.
            for gone in [i for i in self._clients if i not in self._accounts]:
                self._clients.pop(gone, None)
            if self._current and self._current not in self._accounts:
                self._current = None

    def accounts(self, *, force: bool = False) -> list[PoolAccount]:
        self._ensure(force=force)
        with self._lock:
            return list(self._accounts.values())

    def get(self, account_id: str) -> PoolAccount | None:
        self._ensure()
        with self._lock:
            return self._accounts.get(account_id)

    def problems(self) -> list[str]:
        with self._lock:
            return list(self._problems)

    def invalidate(self) -> None:
        """Drop every account's cached responses.

        Used after a claim: the balances and the check-in states moved, so a
        panel that is already open must not keep serving the pre-claim copy
        for any of the accounts. The per-day usage cache is deliberately kept -
        completed calendar days are immutable.
        """
        with self._lock:
            for client in self._clients.values():
                client.invalidate()

    def default_id(self) -> str | None:
        """The account that serves when a request does not name one.

        The credential that lasts longest wins - it is the one least likely to
        need a refresh on the next request. An account the user picked in the
        panel outranks it - they said which one they meant.
        """
        self._ensure()
        with self._lock:
            chosen = self._current
            if chosen and chosen in self._accounts:
                return chosen
            accounts = list(self._accounts.values())

        if not accounts:
            return None
        return _best(accounts).id

    def select(self, account_id: str) -> None:
        """Remember which account the panel is showing."""
        self._ensure()
        with self._lock:
            if account_id not in self._accounts:
                raise WorkBuddyError(f"未知账号：{account_id}")
            self._current = account_id

    def client(self, account_id: str | None = None) -> BillingClient:
        """A billing client bound to one account.

        Each account gets its own client, and therefore its own caches: two
        accounts have two different balances, and sharing one cache between
        them would show one account's credits under the other account's name.
        """
        self._ensure()
        with self._lock:
            if account_id is None:
                account_id = self.default_id()
            if account_id is None:
                raise WorkBuddyError(
                    "未找到任何 WorkBuddy 登录凭证（DSH 插件凭据库为空）。"
                    "请打开一次 WorkBuddy 桌面端登录，DSH 插件会把它写进凭据库。"
                )
            account = self._accounts.get(account_id)
            if account is None:
                raise WorkBuddyError(f"未知账号：{account_id}")
            client = self._clients.get(account_id)
            if client is None:
                # Both callbacks look the account up in the pool by id rather
                # than closing over the object they were created with: a
                # re-discovery replaces the objects, and a client holding the
                # old one would keep serving a token the file has since
                # replaced - a fresh sign-in would then never be picked up.
                def _provider(pool=self, aid=account_id):
                    current = pool._accounts.get(aid)
                    if current is None:
                        raise WorkBuddyError(f"未知账号：{aid}")
                    return current.credential

                def _publish(cred, pool=self, aid=account_id):
                    current = pool._accounts.get(aid)
                    if current is not None:
                        current.credential = cred

                client = BillingClient(
                    credential_provider=_provider,
                    on_credential=_publish,
                )
                self._clients[account_id] = client
            return client

"""Trae CN：签到 + 积分批次 + 双登录态回退。

协议要点（2026-10 实测）：

* 鉴权是 `Authorization: Cloud-IDE-JWT <token>`，领取还要 `x-device-id`。
* 业务码在 HTTP 200 的 body 里：`code 0` 成功、`9095` 本机今天已领、
  `1001` 登录态失效。**先看 code 再看 enable**，否则鉴权失败会被误报成
  "该账号未开通签到活动"。
* `checked_in` 是账号今天领没领，`did_checked_in` 是这台机器用没用掉名额。
* 续期要用 `storage.json` 里的设备密钥签一段六字段消息（换行拼接），
  密钥类型可能是 P-256 而不是 RSA，签名算法跟随密钥类型。
* 批次时间是**秒**，凭证到期是**毫秒**，按量级判断而不是按字段名。
* 插件副本被吊销时，桌面端自己的登录态往往还能用，所以有一条只读的回退链；
  余额与签到必须走同一条链，否则会出现"签到能读、余额读不出"的分裂。
* 批次**不能按名字合并**：每天一笔 100 分、30 天后到期，本机同时挂着 31 笔
  「每日签到」；折成「×31」会把 2857 分挂到最早那笔的到期日，让整月积分
  看起来像两天后全没。一笔一行。
* **没有按天消耗接口**：实测 92 个路径（桌面端与网页端产物）全部返回空或 404，
  所以面板画的是入账而非消耗，「已花多少」只在「已用积分」卡里。不伪造曲线
  是刻意的决定。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import platform
import time
from pathlib import Path
from typing import Any

from creditpanel.core.errors import CheckinError
from creditpanel.core.jsonio import read_json
from creditpanel.core.paths import dsh_home

from ..base import (
    TRAE_AUTH_FAILED,
    CheckinResult,
    _amount,
    _amount_or_none,
    _days_left,
    _expiry_summary,
    _http,
    _iso,
    _jwt_expired,
    _local_ts,
    _now_ms,
    _squash_total,
    _trae_auth_rejected,
    _write_json_private,
    credential_lock,
)

# ---------------------------------------------------------------------------
# Trae CN
# ---------------------------------------------------------------------------

TRAE_STATUS_PATH = "/trae/api/v2/ug/checkin_credits/status"
TRAE_CLAIM_PATH = "/trae/api/v2/ug/checkin_credits/claim"
TRAE_EXCHANGE_PATH = "/trae/api/v3/oauth/ExchangeToken"
TRAE_USAGE_PATH = "/trae/api/v2/pay/web_user_ent_usage"

TRAE_PAY_CN = "https://api.trae.cn"
TRAE_ORIGIN_CN = "https://www.trae.cn"
# The desktop client's OAuth client id; the refresh token is bound to it.
_TRAE_DESKTOP_CLIENT_ID = "ono9krqynydwx5"
# The upstream's business code for "this device already used today's grant".
TRAE_DEVICE_ALREADY_CLAIMED = 9095
# `TRAE_AUTH_FAILED` 定义在 base.py：判定函数 `_trae_auth_rejected` 也在那里，
# 两个模块共用一个常量，避免改一处漏一处。
# The key the Trae desktop app stores its own login under, inside
# `User/globalStorage/storage.json`. Independent from the plugin's mirror, so it
# survives a revoked plugin copy (see `TraeCheckin._desktop_token`).
TRAE_STORAGE_AUTH_KEY = "iCubeAuthInfo://icube.cloudide"
# Refresh slightly before expiry, so a claim cannot start on a token that dies
# mid-flight.
TRAE_REFRESH_MARGIN_MS = 3_600_000

# Storage salts of Trae's `iCubeAuthInfo` envelope. It is AES-128-CBC over
# `sha512(body) || body`, keyed by `sha512(sha512(random) || salt)`, where the
# salt is the XOR of two fixed tables. Needed only to read the install's RSA
# keypair for a token refresh.
_SALT_A = bytes(
    [82, 9, 106, 213, 48, 54, 165, 56, 191, 64, 163, 158, 129, 243, 215, 251,
     124, 227, 57, 130, 155, 47, 255, 135, 52, 142, 67, 68, 196, 222, 233, 203,
     84, 123, 148, 50, 166, 194, 35, 61, 238, 76, 149, 11, 66, 250, 195, 78,
     8, 46, 161, 102, 40, 217, 36, 178, 118, 91, 162, 73, 109, 139, 209, 37]
)
_SALT_B = bytes(
    [31, 221, 168, 51, 136, 7, 199, 49, 177, 18, 16, 89, 39, 128, 236, 95,
     96, 81, 127, 169, 25, 181, 74, 13, 45, 229, 122, 159, 147, 201, 156, 239,
     160, 224, 59, 77, 174, 42, 245, 176, 200, 235, 187, 60, 131, 83, 153, 97,
     23, 43, 4, 126, 186, 119, 214, 38, 225, 105, 20, 99, 85, 33, 12, 125]
)


def _trae_storage_candidates() -> list[Path]:
    """Candidate `storage.json` paths, Windows spellings first.

    Trae is a VS Code-family app, so the directory name comes from the
    installer's product name (`Trae CN`), with the lowercase spelling probed as
    well because installers have been seen to use it.
    """
    roots: list[Path] = []
    appdata = os.environ.get("APPDATA")
    if appdata:
        roots.append(Path(appdata))
    roots.append(Path.home() / "AppData" / "Roaming")

    paths: list[Path] = []
    for root in roots:
        for name in ("Trae CN", "trae-cn"):
            paths.append(root / name / "User" / "globalStorage" / "storage.json")
    return paths


def _decrypt_trae_value(encoded: str) -> str:
    """Open one `iCubeAuthInfo://…` value from `storage.json`."""
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except ImportError as exc:  # pragma: no cover - dependency is declared
        raise CheckinError("缺少 cryptography，无法读取 Trae 设备密钥") from exc

    buffer = base64.b64decode(encoded)
    if len(buffer) <= 102:
        raise CheckinError("Trae 存储密文过短")
    random = buffer[6:38]
    encrypted = buffer[38:]
    salt = bytes(a ^ b for a, b in zip(_SALT_A, _SALT_B))
    first = hashlib.sha512(random).digest()
    derived = hashlib.sha512(first + salt).digest()
    decryptor = Cipher(algorithms.AES(derived[:16]), modes.CBC(derived[16:32])).decryptor()
    plain = decryptor.update(encrypted) + decryptor.finalize()

    # PKCS#7 padding first, then the sha512 header — the trailing pad bytes are
    # part of the ciphertext, not of the signed body.
    pad = plain[-1] if plain else 0
    if 0 < pad <= 16:
        plain = plain[:-pad]
    if len(plain) < 64 or hashlib.sha512(plain[64:]).digest() != plain[:64]:
        raise CheckinError("Trae 存储完整性校验失败")
    return plain[64:].decode("utf-8")


class TraeCheckin:
    """The daily credit grant behind Trae CN's 「签到」 card."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or (dsh_home() / ".trae-auth.cn.json")
        self._storage: dict[str, Any] | None | bool = False

    # -- local install data -------------------------------------------------

    def storage(self) -> dict[str, Any] | None:
        if self._storage is not False:
            return self._storage
        for path in _trae_storage_candidates():
            document = read_json(path)
            if document is not None:
                self._storage = document
                return document
        self._storage = None
        return None

    def device_id(self) -> str | None:
        """The installation id the claim is bound to.

        `did_checked_in` and the claim are answered per device, so this header
        is what tells a device that already claimed apart from one that never
        has. The device-centre id is the app's own choice; the telemetry id is
        the older spelling of the same thing.
        """
        storage = self.storage()
        if not storage:
            return None
        ids = [
            key.split(":", 2)[-1]
            for key in storage
            if isinstance(key, str) and key.startswith("iCubeAuthInfo://icube-dc:")
        ]
        ids = [value for value in ids if value]
        if len(ids) == 1:
            return ids[0]
        telemetry = storage.get("telemetry.devDeviceId")
        return telemetry if isinstance(telemetry, str) and telemetry else None

    def _identity(self) -> dict[str, Any]:
        storage = self.storage() or {}
        machine = storage.get("telemetry.machineId")
        if not isinstance(machine, str) or not machine:
            for path in _trae_storage_candidates():
                machine_file = path.parents[3] / "machineid"
                try:
                    text = machine_file.read_text(encoding="utf-8").strip()
                except OSError:
                    continue
                machine = text
                break
        keypair: dict[str, str] = {}
        for key, value in storage.items():
            if isinstance(key, str) and key.startswith("iCubeAuthInfo://icube-dc:") and isinstance(value, str):
                try:
                    parsed = json.loads(_decrypt_trae_value(value))
                except (CheckinError, ValueError):
                    continue
                if isinstance(parsed, dict) and parsed.get("privateKeyPEM") and parsed.get("publicKeyPEM"):
                    keypair = {
                        "privateKeyPEM": str(parsed["privateKeyPEM"]),
                        "publicKeyPEM": str(parsed["publicKeyPEM"]),
                    }
                break
        version = storage.get("iCubeLastVersion")
        return {
            "machineId": machine or "",
            "deviceId": self.device_id() or "",
            "appVersion": version if isinstance(version, str) else None,
            "keypair": keypair,
        }

    # -- credential ---------------------------------------------------------

    def credential(self) -> dict[str, Any] | None:
        document = read_json(self.path)
        if not document:
            return None
        rows = document.get("credentials")
        if not isinstance(rows, list):
            return None
        for row in rows:
            if not isinstance(row, dict):
                continue
            token = row.get("accessToken")
            if not isinstance(token, str) or not token:
                continue
            if self._is_cn(row):
                return row
        return None

    def _desktop_token(self) -> str | None:
        """The Trae CN desktop app's own token, if it is still signed in.

        The app keeps its own session chain, independent from the plugin's
        mirror, and refreshes it whenever the app runs. That makes it a genuine
        fallback when this file's token has been revoked: on 2026-10-26 the
        plugin copy answered `code 1001` on every route while the desktop copy
        still served the check-in routes fine.

        Read-only: the app's `storage.json` belongs to the app, so nothing here
        writes to it, and a rotated desktop token is never persisted back.
        """
        storage = self.storage()
        if not storage:
            return None
        raw = storage.get(TRAE_STORAGE_AUTH_KEY)
        if not isinstance(raw, str) or not raw:
            return None
        try:
            data = json.loads(_decrypt_trae_value(raw))
        except (CheckinError, ValueError):
            return None
        token = data.get("token") or data.get("accessToken")
        if not isinstance(token, str) or not token:
            return None
        # An expired desktop token is no help either; say so rather than hand
        # back something that will only produce a 401.
        if _jwt_expired(token):
            return None
        return token

    @staticmethod
    def _is_cn(row: dict[str, Any]) -> bool:
        host = str(row.get("host") or "")
        region = str(row.get("userRegion") or "").upper()
        if region == "CN" or "trae.cn" in host or "trae.com.cn" in host:
            return True
        # An edition label is the last resort: a row with neither a CN region
        # nor a CN host must not be mistaken for a CN account.
        return str(row.get("edition") or "").lower() in ("cn",) and not region

    def _save(self, row: dict[str, Any]) -> None:
        """Write the (possibly rotated) CN row back into the plugin's file."""
        document = read_json(self.path)
        if not document or not isinstance(document.get("credentials"), list):
            return
        rows = document["credentials"]
        for index, existing in enumerate(rows):
            if not isinstance(existing, dict):
                continue
            if existing.get("userId") and existing.get("userId") == row.get("userId"):
                rows[index] = row
                break
        else:
            rows[0] = row
        _write_json_private(self.path, document)

    def _refresh(self, row: dict[str, Any]) -> dict[str, Any]:
        """Trade the refresh token for a live one, proving the device.

        The proof is a signature over six newline-joined fields — the separator
        is load-bearing: the shipped client builds the message with
        `.join("\\n")`, and a space-joined message of the same fields is refused
        with `20403 Token device not match`.
        """
        identity = self._identity()
        keypair = identity.get("keypair") or {}
        if not keypair:
            raise CheckinError("Trae 凭证已过期，且本机 storage.json 没有可用的设备密钥，请打开一次 Trae 重新登录")

        refresh_token = str(row.get("refreshToken") or "")
        if not refresh_token:
            raise CheckinError("Trae 凭证已过期，且没有 refresh token，请打开一次 Trae 重新登录")

        timestamp = int(time.time())
        nonce = os.urandom(16).hex()
        message = "\n".join(
            ["POST", TRAE_EXCHANGE_PATH, _TRAE_DESKTOP_CLIENT_ID, refresh_token, str(timestamp), nonce]
        )
        signature = self._sign(message, keypair["privateKeyPEM"])

        body = {
            "ClientID": _TRAE_DESKTOP_CLIENT_ID,
            "ClientSecret": "",
            "RefreshToken": refresh_token,
            "DeviceInfo": {
                "DeviceID": identity["deviceId"],
                "MachineID": identity["machineId"],
                "PlatformCode": "IDE_PC",
                "DeviceType": "PC",
                "OSInfo": "windows",
                "OSVersion": f"Windows {platform.release()}",
            },
            "DeviceProof": {"Signature": signature, "Timestamp": timestamp, "Nonce": nonce},
        }
        if identity.get("appVersion"):
            body["IDEVersion"] = identity["appVersion"]
        if keypair.get("publicKeyPEM"):
            body["DeviceInfo"]["DevicePublicKey"] = keypair["publicKeyPEM"]

        status, payload = _http(
            f"{TRAE_PAY_CN}{TRAE_EXCHANGE_PATH}",
            method="POST",
            headers={"Content-Type": "application/json"},
            json_body=body,
        )
        result = payload.get("Result") if isinstance(payload, dict) else None
        token = result.get("Token") if isinstance(result, dict) else None
        if status != 200 or not isinstance(token, str) or not token:
            message_text = ""
            if isinstance(payload, dict):
                message_text = str(payload.get("Message") or payload.get("msg") or "")[:120]
            raise CheckinError(f"Trae 凭证续期失败（HTTP {status}）{message_text}".strip())

        expires_at = result.get("TokenExpireAt")
        expires_ms = None
        if isinstance(expires_at, (int, float)):
            expires_ms = int(expires_at)
        row["accessToken"] = token
        if isinstance(result.get("RefreshToken"), str) and result["RefreshToken"]:
            row["refreshToken"] = result["RefreshToken"]
        if expires_ms:
            row["expiresAtMs"] = expires_ms
        self._save(row)
        return row

    @staticmethod
    def _sign(message: str, private_key_pem: str) -> str:
        """Sign the device proof the way Node's `crypto.sign("sha256", …)` does.

        The algorithm follows the key, not the install: this machine's
        `storage.json` carries a P-256 EC pair, and Node's one-shot `sign()`
        emits a DER-encoded ECDSA signature for it. Assuming RSA here produced
        `ECPrivateKey.sign() takes 2 positional arguments` — a crash on the
        launch path rather than a request the server could have judged.
        """
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa

        key = serialization.load_pem_private_key(private_key_pem.encode(), password=None)
        data = message.encode()
        if isinstance(key, rsa.RSAPrivateKey):
            signature = key.sign(data, padding.PKCS1v15(), hashes.SHA256())
        elif isinstance(key, ec.EllipticCurvePrivateKey):
            signature = key.sign(data, ec.ECDSA(hashes.SHA256()))
        else:
            raise CheckinError(f"不支持的设备密钥类型：{type(key).__name__}")
        return base64.b64encode(signature).decode()

    def _token(self) -> dict[str, Any]:
        """The CN credential to call the claim routes with, refreshed if needed.

        Under the file's lock for the same reason as MiniMax: a refresh rotates
        the refresh token upstream, so a second, concurrent refresh would
        present a token the first has already spent.
        """
        with credential_lock(self.path):
            row = self.credential()
            if row is None:
                raise CheckinError("未找到 Trae CN 登录凭证（~/.dsh/.trae-auth.cn.json）")
            expires = row.get("expiresAtMs")
            if isinstance(expires, (int, float)) and expires - _now_ms() <= TRAE_REFRESH_MARGIN_MS:
                row = self._refresh(row)
            return row

    # -- endpoints ----------------------------------------------------------

    def _post(self, path: str, token: str) -> dict[str, Any]:
        headers = {
            "Authorization": f"Cloud-IDE-JWT {token}",
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0",
            "Origin": TRAE_ORIGIN_CN,
            "Referer": f"{TRAE_ORIGIN_CN}/",
        }
        device = self.device_id()
        if device:
            headers["x-device-id"] = device
        status, payload = _http(f"{TRAE_PAY_CN}{path}", method="POST", headers=headers, json_body={})
        if status != 200 or not isinstance(payload, dict):
            raise CheckinError(f"签到接口返回 HTTP {status}")
        return payload

    def _candidate_tokens(self) -> list[tuple[str, str]]:
        """`(source, token)` pairs to try, in order.

        The plugin's mirror first, then the desktop app's own session. They are
        independent chains, so one can be revoked while the other still works —
        on 2026-10-26 the mirror answered `code 1001` on every route while the
        desktop copy served the check-in routes normally.
        """
        try:
            row = self._token()
        except CheckinError:
            row = None
        pairs: list[tuple[str, str]] = []
        if row is not None and isinstance(row.get("accessToken"), str):
            pairs.append(("plugin", row["accessToken"]))
        desktop = self._desktop_token()
        if desktop is not None:
            pairs.append(("desktop", desktop))
        return pairs

    def status(self) -> CheckinResult:
        """Read today's check-in state, trying each login in turn.

        An authentication rejection arrives as **HTTP 200** with `code: 1001`
        and `enable: false`, so it is not a transport error and cannot be caught
        by an `except` — it has to be judged from the body, and only then is the
        next candidate tried. Reading just `enable` instead reports a revoked
        token as 「该账号未开通签到活动」, which is what misreported a perfectly
        normal account on 2026-10-26.
        """
        try:
            row = self._token()
        except CheckinError:
            row = None

        for source, token in self._candidate_tokens():
            try:
                payload = self._post(TRAE_STATUS_PATH, token)
            except CheckinError:
                continue
            if _trae_auth_rejected(payload):
                continue  # this login is dead; try the other one
            return self._status_from(payload, row, source)

        # Every login was rejected: say the useful thing (re-open Trae) rather
        # than a business state the account never actually reported.
        return CheckinResult(
            "trae", "Trae CN", "error", False,
            "Trae 登录态已失效，请打开一次 Trae 桌面端（随后会自动恢复）",
            expiry=_iso(row.get("expiresAtMs")) if row else None,
        )

    def _status_from(
        self, payload: dict[str, Any], row: dict[str, Any] | None, source: str
    ) -> CheckinResult:
        """Turn an accepted status payload into a result."""
        row = row or {}

        # A non-zero code that is NOT an auth rejection is a real answer about
        # the campaign or the day — report it, do not try the other login.
        code = payload.get("code")
        code = int(code) if isinstance(code, (int, float)) else None
        if code not in (0, None) and not _trae_auth_rejected(payload):
            upstream = payload.get("message")
            upstream = upstream if isinstance(upstream, str) else ""
            return CheckinResult(
                "trae", "Trae CN", "error", False,
                f"签到状态读取失败（code {code} {upstream}）".strip(),
                expiry=_iso(row.get("expiresAtMs")),
            )

        checked_in = payload.get("checked_in") is True
        did_checked_in = payload.get("did_checked_in") is True
        enabled = payload.get("enable") is not False
        credits = payload.get("credits")
        extra = payload.get("extra_credits")
        points = int(credits) if isinstance(credits, (int, float)) else 0

        # `checked_in` is the ACCOUNT's reward for today; `did_checked_in` is
        # this MACHINE having spent its check-in. Both block a claim, but they
        # mean different things and are reported separately.
        claimable = enabled and not checked_in and not did_checked_in
        if not enabled:
            state, message = "unavailable", "该账号未开通签到活动"
        elif checked_in:
            state, message = "already", f"今天已签到，本次奖励 {points} 积分"
        elif did_checked_in:
            state, message = "already", "本机今天已用掉签到机会"
        else:
            state, message = "ready", f"今天可领 {points} 积分"

        result = CheckinResult(
            "trae", "Trae CN", state, True, message,
            claimable=claimable, today_points=points,
            expiry=_iso(row.get("expiresAtMs")),
        )
        if isinstance(extra, (int, float)) and extra > 0:
            result.extra["extraCredits"] = int(extra)
        result.extra["account"] = row.get("accountName") or row.get("userId") or ""
        result.extra["deviceId"] = self.device_id() or ""
        # Which login actually served this read. Surfaced in the panel: a
        # fallback that silently works today is still a copy the user should
        # eventually refresh, so it is worth being able to see.
        result.extra["source"] = source
        if source != "plugin":
            result.message = f"{message}（用桌面端登录态读取）"
        return result

    def _working_token(self) -> tuple[str, str]:
        """The first login that actually authenticates, and its source.

        Shared by `status()` and `run()` so both pick the same credentials: a
        claim must never be sent with the plugin's copy when that copy is the
        thing that is broken, and a status read must not report "not enabled"
        when the real answer is "this login is dead".
        """
        errors = []
        for source, token in self._candidate_tokens():
            try:
                payload = self._post(TRAE_STATUS_PATH, token)
            except CheckinError as exc:
                errors.append(f"{source}: {exc}")
                continue
            if _trae_auth_rejected(payload):
                upstream = payload.get("message")
                errors.append(f"{source}: code {payload.get('code')} {upstream or ''}".strip())
                continue
            return source, token
        detail = "；".join(errors) or "无可用登录态"
        raise CheckinError(f"Trae 登录态已失效（{detail}）——请打开一次 Trae 桌面端")

    def run(self, *, claim: bool = True) -> CheckinResult:
        result = self.status()
        if not claim or not result.ok or not result.claimable:
            return result

        try:
            _source, token = self._working_token()
            payload = self._post(TRAE_CLAIM_PATH, token)
        except CheckinError as exc:
            result.state = "error"
            result.ok = False
            result.message = f"签到失败：{exc}"
            return result

        # A claim can be rejected for the same reason a read was: HTTP 200 with
        # a business code. Treat an auth rejection as such rather than as
        # "claimed false" plus a mystery code.
        if _trae_auth_rejected(payload):
            result.state = "error"
            result.ok = False
            result.message = "Trae 登录态已失效，请打开一次 Trae 桌面端（随后会自动恢复）"
            return result

        code = payload.get("code")
        code = int(code) if isinstance(code, (int, float)) else 0
        message = payload.get("message") if isinstance(payload.get("message"), str) else ""

        if code == 0:
            # Re-read so the reported state is the server's, not an assumption.
            after = self.status()
            result.state = "claimed"
            result.ok = True
            result.claimable = after.claimable
            result.today_points = after.today_points or result.today_points
            result.message = f"签到成功，领取 {result.today_points} 积分"
        elif code == TRAE_DEVICE_ALREADY_CLAIMED:
            result.state = "already"
            result.message = message or "本机今天已用掉签到机会"
            result.claimable = False
        else:
            result.state = "error"
            result.ok = False
            result.message = f"签到被拒绝（code {code}）{message}".strip()
        return result

    # -- balance ------------------------------------------------------------

    @staticmethod
    def _epoch_ms(value: Any) -> int | None:
        """Normalise an epoch that arrives in seconds OR milliseconds.

        Measured on 2026-10-31: the grants' `start_time` / `end_time` are in
        SECONDS (10 digits) while the credential's `expiresAtMs` is in
        MILLISECONDS (13 digits). Reading seconds as milliseconds puts every
        grant in 1970, where it sorts ahead of everything and reads as
        "expired 56 years ago", so the magnitude decides - the same test
        `dsh-connect-trae` applies.
        """
        if not isinstance(value, (int, float)) or value <= 0:
            return None
        return int(value if value > 1_000_000_000_000 else value * 1000)

    def _lots(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        """Flatten `user_entitlement_pack_list` into one row per grant.

        A pack's quota lives under `product_extra.package_extra.quota` for a
        purchased/granted pack and directly under `quota` for a subscription
        entitlement. The subscription rows carry no `credits_limit` at all -
        they are a capability grant, not credits - so they are returned with a
        `total` of None and the panel renders them as "—".
        """
        packs = payload.get("user_entitlement_pack_list")
        if not isinstance(packs, list):
            return []

        lots: list[dict[str, Any]] = []
        for pack in packs:
            if not isinstance(pack, dict):
                continue
            base = pack.get("entitlement_base_info")
            base = base if isinstance(base, dict) else {}
            extra = base.get("product_extra")
            extra = extra if isinstance(extra, dict) else {}
            package_extra = extra.get("package_extra")
            package_extra = package_extra if isinstance(package_extra, dict) else {}
            quota = package_extra.get("quota")
            if not isinstance(quota, dict):
                quota = base.get("quota")
            quota = quota if isinstance(quota, dict) else {}

            limit = _amount_or_none(quota.get("credits_limit"))
            usage = pack.get("usage")
            usage = usage if isinstance(usage, dict) else {}
            used = _amount_or_none(usage.get("credits_amount"))
            # A pack that carries a quota but no `usage` block has not been
            # drawn on at all - the key is simply omitted until the first
            # request. That is a zero, not "unknown": reporting it as unknown
            # would leave the 已用 column blank on an untouched grant.
            if limit is not None and used is None:
                used = 0.0
            # A capability entitlement (product_type 0) has no quota, so it has
            # no consumption to report either.
            if limit is None:
                used = None

            start_ms = self._epoch_ms(base.get("start_time"))
            end_ms = self._epoch_ms(base.get("end_time")) or self._epoch_ms(pack.get("expire_time"))

            group = pack.get("group_name") or pack.get("display_desc") or "其他"
            lots.append(
                {
                    "name": str(group),
                    "plan": str(pack.get("display_desc") or ""),
                    "total": round(limit, 4) if limit is not None else None,
                    "remain": round(max(0.0, limit - (used or 0.0)), 4) if limit is not None else None,
                    "used": round(used, 4) if used is not None else None,
                    "grantedAt": _local_ts(start_ms),
                    "expireAt": _local_ts(end_ms),
                    "days": _days_left(end_ms),
                    "grantedMs": start_ms or 0,
                    "expireMs": end_ms or 0,
                }
            )
        lots.sort(key=lambda lot: (lot["grantedAt"] or "", lot["expireAt"] or ""))
        return lots

    def balance(self) -> dict[str, Any]:
        """Remaining / total / used credits with the grants behind them.

        The token comes from `_working_token()`, not `credential()`: on this
        machine the plugin's copy of the credential answers `code 1001` on every
        route while the desktop app's own login still serves the pay routes
        normally, so the balance has to walk the same fallback chain the
        check-in does.
        """
        _source, token = self._working_token()
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0",
            "Origin": TRAE_ORIGIN_CN,
            "Referer": f"{TRAE_ORIGIN_CN}/",
        }
        device = self.device_id()
        if device:
            headers["x-device-id"] = device

        status, payload = _http(
            f"{TRAE_PAY_CN}{TRAE_USAGE_PATH}",
            method="POST",
            headers={"Authorization": f"Cloud-IDE-JWT {token}", **headers},
            json_body={"require_usage": True},
        )
        if status != 200 or not isinstance(payload, dict):
            raise CheckinError(f"积分余额返回 HTTP {status}")
        # The pay routes reject a dead login with HTTP 401 + `code 1001`. That is
        # the same verdict the status route gives, and it must not be reported as
        # an empty balance.
        if _trae_auth_rejected(payload) or payload.get("code") == TRAE_AUTH_FAILED:
            raise CheckinError("Trae 登录态已失效，请打开一次 Trae 桌面端（随后会自动恢复）")

        summary = payload.get("usage_summary")
        summary = summary if isinstance(summary, dict) else {}
        total = _amount(summary.get("total_amount"))
        used = _amount(summary.get("consumed_amount"))

        lots = self._lots(payload)
        credits = [lot for lot in lots if lot["total"] is not None]
        totals = _squash_total(
            [{**lot, "total": lot["total"] or 0.0, "remain": lot["remain"] or 0.0,
              "used": lot["used"] or 0.0} for lot in credits]
        )

        # The summary is the authority when it is present; the grants are the
        # fallback, and they are what the rows add up to.
        if total <= 0 and totals["granted"] > 0:
            total = totals["granted"]
            used = totals["used"]
        remain = max(0.0, total - used)

        # Free subscription entitlements are kept for display but stay out of the
        # credit arithmetic and out of the chart: they are a capability, not a
        # balance, and including them would invent 0-credit bars.
        return {
            "remain": round(remain, 4),
            "total": round(total, 4),
            "used": round(used, 4),
            "ratio": round(_amount(summary.get("consumption_ratio")), 4),
            "isCreditsBilling": payload.get("is_credits_billing") is True,
            "inTrial": (payload.get("trial_status") or {}).get("is_in_trial") is True,
            # One row per grant, never a merged 「每日签到 ×31」. Trae hands out
            # one 100-credit grant per check-in and each expires on its own
            # date, so folding them summed the credits (2857.41) while the row
            # could only show the soonest expiry (11-30): a month of credits
            # read as "expires in two days, all of it". The per-grant expiry is
            # the reason this table exists, so nothing is merged here - the
            # panel only folds the exhausted grants away, as WorkBuddy does.
            "items": credits,
            "itemDetail": credits,
            **_expiry_summary(credits),
        }



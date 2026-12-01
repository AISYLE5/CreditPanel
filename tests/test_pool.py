"""账号池：域名判定、按 uid 合并、信封失败路径。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from creditpanel.domain.providers.workbuddy import pool


class TestCnDomain(unittest.TestCase):
    def test_accepts_cn_hosts(self):
        for host in ("workbuddy.cn", "www.workbuddy.cn", "codebuddy.cn",
                     "https://www.codebuddy.cn", "WWW.WORKBUDDY.CN"):
            self.assertTrue(pool.is_cn_domain(host), host)

    def test_rejects_unsupported_and_lookalikes(self):
        for host in ("example.com", "www.example.com", "workbuddy.cn.example.com",
                     "notworkbuddy.cn", "", None):
            self.assertFalse(pool.is_cn_domain(host), host)

    def test_strips_scheme_port_and_path(self):
        self.assertTrue(pool.is_cn_domain("https://www.workbuddy.cn:443/profile"))


def _document(uid="u1", token="tok", expires=10_000_000_000_000, domain="www.workbuddy.cn", nickname="N"):
    return {
        "auth": {
            "accessToken": token,
            "refreshToken": "r",
            "domain": domain,
            "expiresAt": expires,
        },
        "account": {"uid": uid, "nickname": nickname},
    }


class TestMerge(unittest.TestCase):
    def test_same_uid_is_one_account_with_both_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            vault = home / "workbuddy-vault" / "cn"
            vault.mkdir(parents=True)
            (vault / "u1.json").write_text(
                json.dumps(_document(expires=10_000_000_000_000)), encoding="utf-8"
            )
            # 同一账号的另一个副本：重登录时先写新文件，旧文件还没被删。
            (vault / "u2.json").write_text(
                json.dumps(_document(expires=10_000_000_000_000)), encoding="utf-8"
            )
            from unittest.mock import patch

            with patch.object(pool, "dsh_home", return_value=home):
                accounts, problems = pool.discover()

        self.assertEqual(problems, [])
        self.assertEqual(len(accounts), 1, "同一账号只应出现一次")
        self.assertEqual(accounts[0].sources, ["vault"])

    def test_legacy_single_file_is_no_longer_read(self):
        """破坏性变更：旧的单文件副本不再被读取。"""
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / ".workbuddy-auth.json").write_text(
                json.dumps(_document()), encoding="utf-8"
            )
            (home / ".workbuddy-auth.cn.json").write_text(
                json.dumps(_document()), encoding="utf-8"
            )
            from unittest.mock import patch

            with patch.object(pool, "dsh_home", return_value=home):
                accounts, problems = pool.discover()

        self.assertEqual(accounts, [])
        self.assertEqual(problems, [])

    def test_desktop_session_file_is_no_longer_read(self):
        """破坏性变更：桌面端的会话文件不再是凭证来源（凭据只认插件的凭据库）。"""
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            auth = home / "CodeBuddyExtension" / "Data" / "Public" / "auth"
            auth.mkdir(parents=True)
            (auth / "workbuddy-desktop.info").write_text(
                json.dumps(_document()), encoding="utf-8"
            )
            from unittest.mock import patch

            with patch.object(pool, "dsh_home", return_value=home), \
                  patch.dict(os.environ, {"LOCALAPPDATA": str(home), "APPDATA": str(home)}):
                accounts, problems = pool.discover()

        self.assertEqual(accounts, [], "桌面端会话文件不该再被读成账号")
        self.assertEqual(problems, [])


class TestAccountParsing(unittest.TestCase):
    def test_missing_token_reports_why(self):
        with self.assertRaises(ValueError) as ctx:
            pool._account_from_document({"auth": {}, "account": {"uid": "u"}}, source="vault")
        self.assertIn("accessToken", str(ctx.exception))

    def test_unsupported_domain_is_refused(self):
        doc = _document(domain="www.example.com")
        with self.assertRaises(ValueError) as ctx:
            pool._account_from_document(doc, source="vault")
        self.assertIn("非国内版", str(ctx.exception))

    def test_empty_domain_defaults_to_cn(self):
        doc = _document(domain="")
        account = pool._account_from_document(doc, source="vault")
        self.assertEqual(account.domain, "www.workbuddy.cn")

    def test_expiry_in_seconds_is_normalised(self):
        doc = _document(expires=1_800_000_000)   # 秒
        account = pool._account_from_document(doc, source="vault")
        self.assertEqual(account.credential.expires_at, 1_800_000_000_000)


if __name__ == "__main__":
    unittest.main(verbosity=2)

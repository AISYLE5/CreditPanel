"""可写数据目录：打包版绝不能落在解包临时目录里。

这条曾经是真实故障：缓存写在 `app_root()/cache`，冻结模式下那是
`%TEMP%\\_MEIxxxxx`，进程退出即删，于是每次双击 exe 都从零重拉 30 天用量。
"""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from unittest.mock import patch

from creditpanel.core import paths


class TestDataDir(unittest.TestCase):
    def test_source_run_uses_the_repo_root(self):
        """源码运行时缓存仍留在项目里，与之前一致。"""
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CREDITPANEL_DATA", None)
            self.assertEqual(paths.data_dir(), paths.app_root())

    def test_frozen_build_uses_localappdata(self):
        """冻结模式：解包目录会被删除，数据必须落到用户目录。"""
        tmp = Path(os.environ.get("TEMP", ".")) / "creditpanel-test-data"
        with patch.object(paths.sys, "frozen", True, create=True), \
             patch.dict(os.environ, {"LOCALAPPDATA": str(tmp)}, clear=False), \
             patch.object(paths, "app_root", return_value=Path(r"C:\Temp\_MEI123")):
            target = paths.data_dir()
        self.assertEqual(target, tmp / "creditpanel")
        self.assertNotIn("_MEI", str(target))

    def test_explicit_override_wins(self):
        """CREDITPANEL_DATA 让用户把数据放到别处（便携模式、测试）。"""
        with patch.dict(os.environ, {"CREDITPANEL_DATA": r"D:\portable\creditpanel"}, clear=False):
            self.assertEqual(paths.data_dir(), Path(r"D:\portable\creditpanel"))


if __name__ == "__main__":
    unittest.main(verbosity=2)

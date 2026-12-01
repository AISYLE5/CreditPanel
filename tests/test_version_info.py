"""版本资源：exe 属性页里的版本号必须与 src/creditpanel/__init__.py 一致。

这条容易腐坏：版本号写在 Python 里，而资源在打包时嵌入 exe。两边对不上时
没有任何运行时报错，只有用户右键看属性才会发现。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "packaging"))

import version_info  # noqa: E402
from creditpanel import __version__  # noqa: E402


class TestVersionInfo(unittest.TestCase):
    def test_reads_the_package_version(self):
        self.assertEqual(version_info.app_version(), __version__)

    def test_three_part_version_becomes_a_quad(self):
        self.assertEqual(version_info._quad("0.1.0"), (0, 1, 0, 0))
        self.assertEqual(version_info._quad("1.2.3.4"), (1, 2, 3, 4))
        self.assertEqual(version_info._quad("1.2"), (1, 2, 0, 0))

    def test_garbage_segments_do_not_break_the_build(self):
        """预发布后缀之类不该让打包失败。"""
        self.assertEqual(version_info._quad("1.2.3-rc1"), (1, 2, 3, 0))

    @unittest.skipUnless(sys.platform == "win32", "版本资源只在 Windows 上嵌入")
    def test_build_produces_a_resource_with_both_versions(self):
        vi = version_info.build()
        self.assertIsNotNone(vi)
        text = str(vi)
        self.assertIn(f"filevers=({', '.join(str(n) for n in version_info._quad(__version__))})", text)
        self.assertIn(__version__, text)


if __name__ == "__main__":
    unittest.main(verbosity=2)

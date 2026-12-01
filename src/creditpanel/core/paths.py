"""进程用到的几处路径。

原来有三个地方各自算 DSH 主目录（pool 一份、providers 两份，其中一份还是
模块级常量且无人使用），两处各自算前端目录。冻结模式（PyInstaller）下
`__file__` 指向解压出来的临时目录，所以"源码运行"与"打包运行"必须分开
判断——这个判断只应该存在一处。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def app_root() -> Path:
    """代码所在的根目录。

    冻结模式下是 `sys._MEIPASS`（PyInstaller 把 web/ 与 creditpanel/ 解到这里）；
    源码运行时是仓库根（本文件位于 src/creditpanel/core/paths.py，往上四层）。

    `_MEIPASS` 必须显式先判断：冻结模式下它是唯一存在的路径，源码运行时
    它不存在，两个分支不会互相掩盖。
    """
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:
        return Path(bundle)
    return Path(__file__).resolve().parents[3]


def frontend_dir() -> Path:
    """index.html / styles / js 所在目录。"""
    return app_root() / "web"


def data_dir() -> Path:
    r"""可写的数据目录（缓存等）。

    冻结模式下 `app_root()` 是 PyInstaller 的解包目录 `_MEIPASS`，进程退出就被
    整个删除——把缓存写在它下面等于每次启动都从零开始，实测每次运行都会在
    `%TEMP%\_MEIxxxxx\cache` 留下几 MB 缓存然后一起消失，30 天用量反复重拉。
    所以可写数据必须落到用户目录，而不是代码目录。

    源码运行仍然用仓库根，行为与之前一致（`cache/` 就在项目里）。
    """
    override = os.environ.get("CREDITPANEL_DATA", "").strip()
    if override:
        return Path(override)
    if getattr(sys, "frozen", False):
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        if base:
            return Path(base) / "creditpanel"
        return Path.home() / ".creditpanel"
    return app_root()


def dsh_home() -> Path:
    """DSH 的状态目录，凭证文件都在这里。`DSH_HOME` 优先。

    惰性计算而不是模块级常量：测试与一次性的命令行探测会改这个环境变量，
    模块级常量会让它们改不动。
    """
    override = os.environ.get("DSH_HOME", "").strip()
    return Path(override) if override else Path.home() / ".dsh"

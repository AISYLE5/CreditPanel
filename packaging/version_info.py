"""Windows 版本资源（VSVersionInfo）。

为什么单独一个文件：`creditpanel.spec` 是 PyInstaller 的脚本，里面写死一串
`StringStruct` 会让「改版本号」变成改两个地方——而两处版本号迟早不一致。
这里只做一件事：从 `creditpanel.__version__` 生成版本资源，spec 直接调它。

版本号形如 `0.1.0`，Windows 的四段数字缺位补 0（`0.1.0.0`）；`FileVersion`
与 `ProductVersion` 用同一个值，避免属性页里两个字段对不上。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

PRODUCT_NAME = "CreditPanel"
COMPANY_NAME = "AISYLE"
FILE_DESCRIPTION = "WorkBuddy / MiniMax Code / Trae CN 积分与签到面板"
INTERNAL_NAME = "CreditPanel"
ORIGINAL_FILENAME = "CreditPanel.exe"


def app_version() -> str:
    """读 `creditpanel.__version__`。

    不走 `import creditpanel`：spec 运行时 `sys.path` 未必含 `src/`，而这里
    只需要一个字符串。直接读源码也避免把整个包（及其依赖）拉进打包进程。
    """
    path = ROOT / "src" / "creditpanel" / "__init__.py"
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("__version__"):
            return line.split("=", 1)[1].strip().strip("\"'")
    raise RuntimeError(f"{path} 里没有 __version__")


def _quad(version: str) -> tuple[int, int, int, int]:
    """`0.1.0` -> `(0, 1, 0, 0)`；非数字段按 0 处理，不让打包因为版本号失败。"""
    parts = [p for p in version.replace("-", ".").split(".") if p]
    nums = []
    for part in parts[:4]:
        try:
            nums.append(int(part))
        except ValueError:
            nums.append(0)
    while len(nums) < 4:
        nums.append(0)
    return tuple(nums[:4])  # type: ignore[return-value]


def build(version: str | None = None):
    """返回一个 `VSVersionInfo`，直接喂给 `EXE(version=...)`。

    非 Windows 平台返回 None：PyInstaller 只在 Windows 上嵌版本资源，别的
    平台给了也只会被忽略（并在日志里警告）。
    """
    if sys.platform != "win32":
        return None

    from PyInstaller.utils.win32.versioninfo import (
        FixedFileInfo, StringFileInfo, StringStruct, StringTable,
        VarFileInfo, VarStruct, VSVersionInfo,
    )

    ver = version or app_version()
    quad = _quad(ver)

    return VSVersionInfo(
        ffi=FixedFileInfo(
            filevers=quad,
            prodvers=quad,
            mask=0x3F,
            flags=0x0,
            OS=0x40004,          # VOS_NT_WINDOWS32
            fileType=0x1,        # VFT_APP
            subtype=0x0,
            date=(0, 0),
        ),
        kids=[
            StringFileInfo([
                StringTable(
                    "080404b0",  # 简体中文（0804）+ Unicode（04b0）
                    [
                        StringStruct("CompanyName", COMPANY_NAME),
                        StringStruct("FileDescription", FILE_DESCRIPTION),
                        StringStruct("FileVersion", ver),
                        StringStruct("InternalName", INTERNAL_NAME),
                        StringStruct("OriginalFilename", ORIGINAL_FILENAME),
                        StringStruct("ProductName", PRODUCT_NAME),
                        StringStruct("ProductVersion", ver),
                    ],
                )
            ]),
            VarFileInfo([VarStruct("Translation", [0x0804, 1200])]),
        ],
    )


if __name__ == "__main__":
    print(f"version={app_version()} quad={_quad(app_version())}")

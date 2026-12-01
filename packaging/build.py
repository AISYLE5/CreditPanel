"""打包面板，产物输出到仓库根的 dist/。

用法：
    python packaging/build.py

前提：已安装依赖与 PyInstaller（pip install -e ".[build]"）。
产物：dist/CreditPanel.exe（单文件，双击即可运行，浏览器会自动打开）。
端口可用环境变量 CREDITPANEL_PORT 覆盖；双击的 exe 没有命令行，这一点在
src/creditpanel/cli.py 里已处理。--noconfirm 会覆盖 dist 里的旧产物而不打断交互。
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _version() -> str:
    """读 `creditpanel.__version__`——发布文件名里要带它。

    不 `import creditpanel`：打包脚本跑在仓库根之外时未必在 sys.path 上，
    而这里只需要一个字符串。读源码比导入整个包便宜，也顺带避免副作用。
    """
    text = (ROOT / "src" / "creditpanel" / "__init__.py").read_text(encoding="utf-8")
    for line in text.splitlines():
        if line.startswith("__version__"):
            return line.split("=", 1)[1].strip().strip("\"'")
    raise RuntimeError("src/creditpanel/__init__.py 里没有 __version__")


def main() -> int:
    try:
        import PyInstaller  # noqa: F401  —— 只探测是否存在
    except ImportError:
        print("缺少 PyInstaller：pip install pyinstaller")
        return 1

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm",
        "--distpath", str(ROOT / "dist"),
        "--workpath", str(ROOT / "build"),
        str(ROOT / "packaging" / "creditpanel.spec"),
    ]
    print("打包：" + " ".join(cmd), flush=True)
    done = subprocess.run(cmd, cwd=ROOT)
    if done.returncode:
        print(f"打包失败（退出码 {done.returncode}）")
        return done.returncode

    exe = ROOT / "dist" / ("CreditPanel.exe" if sys.platform == "win32" else "CreditPanel")
    print(f"完成：{exe}")

    # 再存一份带版本号与架构的发布名，与 GitHub release 正文里写的下载名一致
    # （CreditPanel-0.1.0-x64.exe）。名字对不上时，release 里给的就是一个
    # 404，版本号又只有这一处能取到，所以在这里生成而不是手工改。
    version = _version()
    release = ROOT / "dist" / f"CreditPanel-{version}-x64.exe"
    shutil.copyfile(exe, release)
    print(f"发布文件：{release}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

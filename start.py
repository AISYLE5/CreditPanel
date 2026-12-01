"""`python start.py` —— 不装依赖也能跑的源码入口。

包在 `src/` 下（src 布局），仓库根不在 import 路径上，先补上再导入。
装过之后用 `creditpanel` 或 `python -m creditpanel` 也一样。
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from creditpanel.cli import main  # noqa: E402

if __name__ == "__main__":
    main()

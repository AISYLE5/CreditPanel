"""`python -m creditpanel` 入口。

安装后（pip install -e .）直接可用；未安装时需要 PYTHONPATH=src。
"""

from __future__ import annotations

from .cli import main

if __name__ == "__main__":
    main()

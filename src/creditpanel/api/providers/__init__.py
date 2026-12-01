"""各上游的 HTTP 路由：每个上游一个模块。

    workbuddy.py  WorkBuddy 的计费与账号路由
    minimax.py    MiniMax Code 的免费额度路由
    trae.py       Trae CN 的免费额度路由

**新增一个上游** = 在这个目录里加一个同形状的模块，再把它加进下面的
`PROVIDERS`。`main.py` 按这个列表逐个挂路由，所以新模块不需要在别处登记。

删掉一个上游同理：删掉文件、从 `PROVIDERS` 里去掉、前端删掉对应标签页。
没有哪一处硬编码着上游的数量。
"""

from __future__ import annotations

from . import minimax, trae, workbuddy

# 顺序即挂载顺序：WorkBuddy 在前，它的面板是首屏。
PROVIDERS = (workbuddy, minimax, trae)

__all__ = ["PROVIDERS", "minimax", "trae", "workbuddy"]

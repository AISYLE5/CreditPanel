"""读 JSON 文件的小工具。

两个地方都要「读一个 JSON 对象，读不到或坏掉就返回 None」：账号池读凭据库、
签到层读凭证文件。坏掉的文件不是异常，是一种正常状态——少一个账号、少一次
签到，都比整个面板崩掉好。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def read_json(path: Path) -> dict[str, Any] | None:
    """A JSON object, or None when the file is missing, unreadable or not an object."""
    try:
        with path.open("r", encoding="utf-8") as handle:
            document = json.load(handle)
    except (OSError, ValueError):
        return None
    return document if isinstance(document, dict) else None

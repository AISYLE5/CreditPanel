"""WorkBuddy 的纯函数：聚合、模型排序、包名修复。

单独成文件是因为它们是唯一值得逐条单测的部分：`daily()` 的分桶规则
（单日按小时、多日按天、空桶补零）是图表形状的定义，改错一处会让三个面板
一起画错，而且错得不明显。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any


def _num(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _is_sentinel_expiry(text: str) -> bool:
    """True for the far-future placeholder some packages use for 'no expiry'.

    个人体验版 reports DeductionEndTime around 2034 while its real cycle ends
    within the current month; showing that as an expiry date misleads.
    """
    try:
        year = int(text[:4])
    except (ValueError, TypeError):
        return False
    return year >= datetime.now().year + 5


def _fmt_ms(ms: Any) -> str | None:
    if ms in (None, "", 0):
        return None
    try:
        return datetime.fromtimestamp(int(ms) / 1000).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def _decode_name(raw: Any) -> str | None:
    """Repair package names.

    The service returns names whose UTF-8 bytes were decoded as latin-1, so
    they arrive mojibake'd. Re-encode and decode as UTF-8 to restore the text.
    """
    if not raw or not isinstance(raw, str):
        return None
    if not any(ord(c) > 127 for c in raw):
        return raw
    text = raw
    for _ in range(2):
        for enc in ("latin-1", "cp1252"):
            try:
                candidate = text.encode(enc).decode("utf-8")
            except (UnicodeEncodeError, UnicodeDecodeError):
                continue
            if candidate != text and _looks_better(candidate, text):
                text = candidate
                break
        else:
            break
    return text


def _looks_better(candidate: str, current: str) -> bool:
    markers = ("Ã", "Â", "â", "ä¸", "å", "æ", "ç", "é", "è", "\ufffd")
    return sum(candidate.count(m) for m in markers) < sum(current.count(m) for m in markers)

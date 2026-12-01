"""控制台输出。

启动器要打印中文与 ✅/⚠️ 标记，而 Windows 控制台默认是 GBK，这些字符表示
不了：`print` 会抛 UnicodeEncodeError，把整个启动过程带下去——看起来像
签到失败，实际只是那行状态打不出来。降级字符，而不是降级启动。
"""

from __future__ import annotations

import sys


def say(text: str) -> None:
    """打印一行，永不因为编码问题抛异常。"""
    try:
        print(text)
    except UnicodeEncodeError:
        encoding = sys.stdout.encoding or "utf-8"
        print(text.encode(encoding, "replace").decode(encoding, "replace"))

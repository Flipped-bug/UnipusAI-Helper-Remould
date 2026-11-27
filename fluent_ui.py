# -*- coding: utf-8 -*-
"""GUI 入口（兼容壳）。

阶段 A 起，窗口实现搬到 `ui/shell.py`，页面拆到 `ui/pages/`，设计令牌在 `ui/theme.py`。
本文件只保留一行转出，保证 `UnipusAI_Helper.py:96` 的

    from fluent_ui import FluentModernGUI

一个字节都不用改。

回滚：`git checkout v3.9.7-baseline -- fluent_ui.py`（改造前的完整实现留在该 tag 上）。
"""

from ui.shell import FluentModernGUI

__all__ = ["FluentModernGUI"]

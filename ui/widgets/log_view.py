# -*- coding: utf-8 -*-
"""日志面板（阶段 C）。

和原来一样把 gui_log_queue 里的文本贴到 TextEdit 上，另外多两件事：
1. 过滤器：全部 / 待人工 —— 分段控件，只影响显示，不丢原始行
   （原来的「仅失败」已取消：失败项本来就会自动跳过并归进人工列，
   两档的命中集合几乎重合，留着纯属重复。）
2. 原始行留在内存环形缓冲里，切过滤器时立刻重画，不用等下一次日志
"""
from collections import deque

from PyQt5.QtGui import QTextCursor
from PyQt5.QtWidgets import QVBoxLayout, QWidget
from qfluentwidgets import SegmentedWidget, TextEdit

# 「待人工」看需要人接手的那几类（都是项目里真实会出现的文案）
MANUAL_KEYWORDS = (
    "待人工", "未完整填写", "【跳过】", "manual_todo",
    "没有有效的选项组合", "需要一个有效选项",
)


def _hit(text, keywords):
    return any(word in text for word in keywords)


class LogView(QWidget):
    """带过滤器的日志视图。外部只需要 append() 和 area。"""

    MAX_LINES = 800      # 界面上最多留这么多行（与原来一致）
    MAX_BUFFER = 4000    # 内存里留这么多行，切过滤器时重画用

    def __init__(self, scale: float = 1.0, parent=None):
        super().__init__(parent)
        self._buffer = deque(maxlen=self.MAX_BUFFER)
        self._filter = "all"
        self._scale = scale

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(int(round(8 * scale)))

        # 过滤器控件总是建出来（自检要查 filter_bar.items），但不塞进本控件的
        # 布局 —— 由 shell 把它搬进日志卡的标题行，和「日志」二字平齐
        # （用户 m00818）。自检或其它地方单独用 LogView 时，自己 addWidget。
        self.filter_bar = SegmentedWidget()
        try:
            self.filter_bar.setItemFontSize(int(round(12.5 * scale)))
        except Exception:
            pass
        for key, text in (("all", "全部"), ("manual", "待人工")):
            self.filter_bar.addItem(key, text, lambda k=key: self.set_filter(k))
        self.filter_bar.setCurrentItem("all")
        self.filter_bar.setFixedWidth(int(round(190 * scale)))

        self.area = TextEdit()
        self.area.setReadOnly(True)
        # 空白日志看起来像挂了：给一句占位，写进文档后 Qt 自动隐藏。
        # 注意：这里不设 background/border —— 卡面样式统一由 shell 的
        # _style_log_area()（QTextEdit#logArea）管，两处都设会互相盖。
        self.area.setPlaceholderText("等待操作…日志会按时间顺序出现在这里。")
        layout.addWidget(self.area, 1)

    # ------------------------------------------------------------------ 对外

    def lines(self):
        return list(self._buffer)

    def append(self, text):
        text = str(text)
        self._buffer.append(text)
        if not self._matches(text):
            return
        scrollbar = self.area.verticalScrollBar()
        was_at_bottom = scrollbar.value() >= scrollbar.maximum() - 4
        self.area.append(text)
        self._trim()
        if was_at_bottom:
            self.area.moveCursor(QTextCursor.End)

    def set_filter(self, key: str):
        if key == self._filter:
            return
        self._filter = key
        try:
            self.filter_bar.setCurrentItem(key)
        except Exception:
            pass
        self._rerender()

    def visible_text(self) -> str:
        return self.area.toPlainText()

    # ---------------------------------------------------------------- 内部
    def _matches(self, text) -> bool:
        if self._filter == "manual":
            return _hit(text, MANUAL_KEYWORDS)
        return True

    def _trim(self):
        document = self.area.document()
        while document.blockCount() > self.MAX_LINES:
            cursor = QTextCursor(document)
            cursor.movePosition(QTextCursor.Start)
            cursor.select(QTextCursor.BlockUnderCursor)
            cursor.removeSelectedText()
            cursor.deleteChar()

    def _rerender(self):
        self.area.clear()
        shown = [line for line in self._buffer if self._matches(line)][-self.MAX_LINES:]
        if shown:
            self.area.setPlainText("\n".join(shown))
            self.area.moveCursor(QTextCursor.End)
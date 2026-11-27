# -*- coding: utf-8 -*-
"""导航占位页。

阶段 A 只把导航壳搭起来，页面内容留空；阶段 B/D 分别替换成设置页与刷课时页。
占位页不注册任何业务回调，点进去不影响正在跑的流程。
"""

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QLabel, QVBoxLayout, QWidget

from ui import theme


class PlaceholderPage(QWidget):
    """一个居中的说明占位页。"""

    def __init__(self, object_name: str, title: str, detail: str, parent=None):
        super().__init__(parent)
        self.setObjectName(object_name)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(48, 48, 48, 48)
        layout.setSpacing(theme.SPACING["sm"])

        head = QLabel(title)
        head.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        head.setStyleSheet(theme.label_qss(24, 700, theme.TEXT_PRIMARY))
        layout.addWidget(head)

        body = QLabel(detail)
        body.setWordWrap(True)
        body.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        body.setStyleSheet(theme.label_qss(14, 400, theme.TEXT_SECONDARY))
        layout.addWidget(body)
        layout.addStretch(1)

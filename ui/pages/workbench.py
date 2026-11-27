# -*- coding: utf-8 -*-
"""工作台页面容器。

阶段 A 只做"搬家不改内容"：把原来直接挂在窗口上的那块 UI 变成一个独立页面对象，
内部布局与控件仍由 `ui.shell.FluentModernGUI._build_workbench` 原样搭建，
所以这里只有容器、内边距与间距，取值与 3.9.7 的 `_build_ui:158-160` 完全一致。
阶段 C 会把 `_build_workbench` 的函数体整体搬进本类。
"""

from PyQt5.QtWidgets import QLayout, QVBoxLayout, QWidget


class WorkbenchPage(QWidget):
    """工作台：任务树 + 控制面板 + 运行日志。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("workbench")
        # 原 _build_ui 里 root 的三个参数：margins(28, 0, 28, 24) / spacing(12)
        self.body_layout = QVBoxLayout(self)
        self.body_layout.setContentsMargins(28, 0, 28, 24)
        self.body_layout.setSpacing(12)
        # 默认的 SetDefaultConstraint 会把「内容的最小尺寸」当成窗口的最小尺寸：
        # 控制面板一列 9 个控件加起来 534px，日志区再加 235px，窗口就被锁在
        # 1142×990，用户怎么拖都缩不小。改成不约束，窗口尺寸完全由
        # setMinimumSize() 决定，内容靠滚动区域和收缩来适配。
        self.body_layout.setSizeConstraint(QLayout.SetNoConstraint)

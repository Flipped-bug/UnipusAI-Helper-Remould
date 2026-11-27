# -*- coding: utf-8 -*-
"""左侧图标轨（第八部分批 2）。

qfluentwidgets 的 NavigationInterface 只有「折叠 48px 纯图标 / 展开 220px 带文字」
两档，做不出效果图里那条常显的 86px 轨道：图标在上、小字在下、选中态是一块
圆角底色。所以这里自绘一条轨道，NavigationInterface 保留但不显示——
FluentWindow 内部的 setCurrentItem / 路由表还要用它。

轨道只做导航，不碰任何业务：点了哪一项就 emit routeSelected(route_key)，
由 shell 自己去 switchTo。

轨道底部原本还有版本号 / 署名 / 退出三样（批 2）；用户 m00502 要求把版本与
署名挪到工作台右侧页头、退出删掉（页头右上角本来就有），所以现在底部是空的。
选中态由 shell.switchTo 统一同步，不再只在点轨道时更新 —— 否则从别的入口
切页（例如以后的按钮）会出现「页面变了、橙底没动」。
"""
from PyQt5.QtCore import QSize, Qt, pyqtSignal
from PyQt5.QtGui import QColor
from PyQt5.QtWidgets import QLabel, QVBoxLayout, QWidget

from qfluentwidgets import Theme

from ui import theme

# 效果图（_dir_D4.png）里的实测值，乘 scale 之后才是真实像素
RAIL_WIDTH = 86
AVATAR_SIZE = 44
ITEM_HEIGHT = 58


class _RailItem(QWidget):
    """一条导航项：上面图标、下面小字，选中态是圆角底色 + 琥珀色。"""

    clicked = pyqtSignal(str)

    def __init__(self, key: str, icon, text: str, scale: float = 1.0, parent=None):
        super().__init__(parent)
        self.key = key
        self._icon = icon
        self._scale = max(0.8, float(scale or 1.0))
        self._active = False
        self.setObjectName("railItem")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setAttribute(Qt.WA_Hover, True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedHeight(int(round(ITEM_HEIGHT * self._scale)))

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, int(round(8 * self._scale)), 0, int(round(7 * self._scale)))
        lay.setSpacing(int(round(3 * self._scale)))
        self.icon_label = QLabel(self)
        self.icon_label.setAlignment(Qt.AlignCenter)
        lay.addWidget(self.icon_label)
        self.text_label = QLabel(text, self)
        self.text_label.setAlignment(Qt.AlignCenter)
        lay.addWidget(self.text_label)
        self.set_active(False)

    # ------------------------------------------------------------ 状态
    def set_active(self, active: bool):
        self._active = bool(active)
        size = int(round(20 * self._scale))
        color = theme.ACCENT if self._active else theme.TEXT_SECONDARY
        try:
            self.icon_label.setPixmap(self._icon.icon(Theme.DARK, QColor(color)).pixmap(QSize(size, size)))
        except Exception:
            pass
        text_color = theme.ACCENT if self._active else theme.TEXT_MUTED
        self.text_label.setStyleSheet(
            theme.label_qss(11 * self._scale, 600 if self._active else 400, text_color))
        self._apply_bg()

    def _apply_bg(self):
        if self._active:
            bg = "background: %s;" % theme.PALETTE["panel_border"]
        else:
            bg = "background: transparent;"
        self.setStyleSheet(
            "QWidget#railItem { %s border: none; border-radius: %dpx; }"
            "QWidget#railItem:hover { background: rgba(255, 255, 255, 0.05); }"
            % (bg, int(round(12 * self._scale))))

    # ------------------------------------------------------------ 事件
    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.clicked.emit(self.key)
        super().mousePressEvent(event)


class NavRail(QWidget):
    """常显的 86px 图标轨：头像 + 三个页面。"""

    routeSelected = pyqtSignal(str)

    def __init__(self, items, version: str = "", author: str = "optimized by Moon",
                 scale: float = 1.0, parent=None):
        super().__init__(parent)
        self.setObjectName("navRail")
        self._scale = max(0.8, float(scale or 1.0))
        s = self._scale
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setFixedWidth(int(round(RAIL_WIDTH * s)))
        self.setStyleSheet(
            "QWidget#navRail { background: %s; border: none; border-right: 1px solid %s; }"
            % (theme.PALETTE["bg"], theme.PALETTE["panel_border"]))

        lay = QVBoxLayout(self)
        lay.setContentsMargins(int(round(4 * s)), int(round(14 * s)),
                               int(round(4 * s)), int(round(12 * s)))
        lay.setSpacing(int(round(6 * s)))

        # 头像：琥珀方块 + 白色 U，和效果图一致
        self.avatar = QLabel("U", self)
        self.avatar.setAlignment(Qt.AlignCenter)
        self.avatar.setFixedSize(int(round(AVATAR_SIZE * s)), int(round(AVATAR_SIZE * s)))
        self.avatar.setStyleSheet(
            "background: %s; color: %s; border-radius: %dpx; font-size: %dpx;"
            " font-family: %s; font-weight: 700;"
            % (theme.ACCENT, theme.PALETTE["bg"], int(round(14 * s)),
               int(round(22 * s)), theme.FONT_UI))
        lay.addWidget(self.avatar, 0, Qt.AlignHCenter)
        lay.addSpacing(int(round(12 * s)))

        self._items = {}
        for key, icon, text in items:
            item = _RailItem(key, icon, text, s, self)
            item.clicked.connect(self.routeSelected.emit)
            lay.addWidget(item)
            self._items[key] = item
        lay.addStretch(1)

        # 版本号与署名已按用户 m00502 挪到工作台页头右侧，轨道底部只留空白
        # （原来这里塞着版本 / 署名 / 退出三样，挤成两行小字看不清）。
        # 保留构造参数 version / author，免得调用方漏改。
        self.version = str(version or "")
        self.author = str(author or "")
        lay.addSpacing(int(round(6 * s)))

        # 用户 m00502：轨道底部的安全退出删掉 —— 页头右上角已经有一个，
        # 两处入口容易点错，也把轨道底部挤满了。

    # ------------------------------------------------------------ 对外
    def set_active(self, route_key: str):
        for key, item in self._items.items():
            item.set_active(key == route_key)

    def items(self):
        return dict(self._items)

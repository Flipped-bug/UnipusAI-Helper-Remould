# -*- coding: utf-8 -*-
"""空状态：图标底托 + 强调色短线 + 标题 + 提示 +（可选）一个"下一步"按钮。

照 DownKyi DownloadEmptyState 的骨架，但补了两件原来没有的东西：
1. 一个**可点的下一步**：空状态最该回答的是"我现在该点哪里"，
   只给一句话等于把问题丢回给用户；
2. 一个圆形图标底托：任务卡整块是空的时候，纯文字压不住 300+ 像素的空白。

3.9.52（批次 5）：短线从 40×4 固定像素改成随 scale 走，并补上
set_title / set_detail / 动作按钮的显隐。公开属性 title_label / detail_label
一个都没改名 —— 阶段 B 的自检就是按这两个名字查的。
"""
from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtWidgets import (QFrame, QHBoxLayout, QLabel, QPushButton,
                             QSizePolicy, QSpacerItem, QVBoxLayout, QWidget)

from ui import theme


class EmptyState(QWidget):
    """空状态块。action 不传就是一个纯说明块，传了就多一颗主色按钮。"""

    actionClicked = pyqtSignal()

    def __init__(self, title: str, detail: str = "", parent=None, scale: float = 1.0,
                 icon_text: str = "", action_text: str = ""):
        super().__init__(parent)
        self._scale = float(scale or 1.0)
        self.setStyleSheet("background: transparent;")
        # 紧凑档（见 set_compact）要把图标、短线、细则一起收掉，它们之间的
        # 间距也得跟着归零——留着的话光空白就 56px，120px 的可视高度塞不下。
        # 间距统一登记成可改尺寸的 QSpacerItem，收放只动 changeSize，不动结构。
        self._spacers = {}
        layout = QVBoxLayout(self)
        layout.setContentsMargins(int(24 * self._scale), 0, int(24 * self._scale), 0)
        layout.setSpacing(0)
        layout.addStretch(1)

        # 图标底托：没有图标字体依赖，就用一个字母/符号居中放在圆角方块里，
        # 颜色取抬升面 + 琥珀字，和左轨徽标同一套语言。
        self.icon_label = QLabel(icon_text or "", self)
        self.icon_label.setAlignment(Qt.AlignCenter)
        side = int(52 * self._scale)
        self.icon_label.setFixedSize(side, side)
        self.icon_label.setStyleSheet(
            f"background: {theme.PALETTE['metric']}; color: {theme.ACCENT};"
            f" border: 1px solid {theme.PALETTE['panel_border']};"
            f" border-radius: {side // 2}px;"
            f" font-size: {int(round(22 * self._scale))}px; font-weight: 700;")
        self.icon_label.setVisible(bool(icon_text))
        layout.addWidget(self.icon_label, 0, Qt.AlignHCenter)
        layout.addItem(self._spacer("icon", theme.SPACING["md"]))

        rule = QFrame(self)
        rule.setFixedSize(int(40 * self._scale), int(4 * self._scale))
        rule.setStyleSheet(
            f"background: {theme.ACCENT}; border: none;"
            f" border-radius: {int(2 * self._scale)}px;")
        self.rule = rule
        layout.addWidget(rule, 0, Qt.AlignHCenter)
        layout.addItem(self._spacer("rule", theme.SPACING["md"]))

        # 标签铺满整行、靠内部对齐居中：带 wordWrap 的 QLabel 若再套
        # Qt.AlignHCenter 只按 sizeHint（单行）给高度，长文案会被直接截断
        self.title_label = QLabel(title, self)
        self.title_label.setAlignment(Qt.AlignHCenter | Qt.AlignVCenter)
        self.title_label.setWordWrap(True)
        self.title_label.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["title"] * self._scale, 700, theme.TEXT_PRIMARY))
        layout.addWidget(self.title_label)

        self.detail_label = QLabel(detail, self)
        self.detail_label.setAlignment(Qt.AlignHCenter | Qt.AlignVCenter)
        self.detail_label.setWordWrap(True)
        self.detail_label.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["body"] * self._scale, 400, theme.TEXT_SECONDARY))
        self.detail_label.setVisible(bool(detail))
        layout.addItem(self._spacer("detail", theme.SPACING["sm"]))
        layout.addWidget(self.detail_label)

        # 下一步：默认隐藏，不给 action_text 就完全不占位。
        self.action_button = QPushButton(action_text or "", self)
        self.action_button.setCursor(Qt.PointingHandCursor)
        self.action_button.setFixedHeight(int(34 * self._scale))
        self.action_button.setStyleSheet(
            "QPushButton {"
            f"  background: {theme.ACCENT}; color: {theme.PALETTE['bg']};"
            "  border: none;"
            f"  border-radius: {theme.RADIUS['sm']}px;"
            f"  padding: 0 {int(18 * self._scale)}px;"
            f"  font-size: {int(round(theme.FONT_SIZE['body'] * self._scale))}px;"
            "  font-weight: 600;"
            "}"
            f"QPushButton:hover {{ background: {theme.mix(theme.ACCENT, '#ffffff', 0.16)}; }}"
            f"QPushButton:pressed {{ background: {theme.mix(theme.ACCENT, '#000000', 0.12)}; }}")
        self.action_button.clicked.connect(self.actionClicked.emit)
        self.action_button.setVisible(bool(action_text))
        if action_text:
            layout.addItem(self._spacer("action", theme.SPACING["md"]))
            row = QHBoxLayout()
            row.addStretch(1)
            row.addWidget(self.action_button)
            row.addStretch(1)
            layout.addLayout(row)

        layout.addStretch(1)

    # ------------------------------------------------------------------ 对外
    def _spacer(self, key, height):
        """登记一个可收放的纵向间距（高 = height * scale），返回 QSpacerItem。"""
        item = QSpacerItem(0, int(round(height * self._scale)),
                           QSizePolicy.Minimum, QSizePolicy.Fixed)
        self._spacers[key] = (item, int(round(height * self._scale)))
        return item

    def _resize_spacer(self, key, height=None):
        """height=None 表示恢复登记时的原始高度。"""
        item, base = self._spacers.get(key, (None, 0))
        if item is None:
            return
        item.changeSize(0, base if height is None else int(round(height * self._scale)),
                        QSizePolicy.Minimum, QSizePolicy.Fixed)

    def set_title(self, title: str):
        self.title_label.setText(str(title or ""))

    def set_detail(self, detail: str):
        """长按文案会变短会说「还没有扫描」，空态也要能跟着改字。"""
        text = str(detail or "")
        self.detail_label.setText(text)
        self.detail_label.setVisible(bool(text))

    def set_compact(self, compact: bool):
        """矮窗紧凑档（3.9.52 批 6）。

        1000×660 下任务卡只剩 238px，卡片标题与工具条拿走 118px，留给空态的
        只有约 120px；完整空态（图标 52 + 短线 4 + 标题 + 两行提示 + 按钮）
        要 217px，硬塞会把标题裁成半行（批 6 截图就是这个）。紧凑档只留
        「标题 + 下一步按钮」—— 空态最该回答的是「现在点哪里」，图标与细则
        在这时候是装饰，可以让位。按钮不隐藏，功能一个不少。
        """
        compact = bool(compact)
        if getattr(self, "_compact", None) == compact:
            return
        self._compact = compact
        self.icon_label.setVisible(bool(self.icon_label.text()) and not compact)
        self.rule.setVisible(not compact)
        self.detail_label.setVisible(bool(self.detail_label.text()) and not compact)
        # 隐藏掉的那几块的间距一起归零，否则空白还在（16+16+8 = 40px）
        for key in ("icon", "rule", "detail"):
            self._resize_spacer(key, 0 if compact else None)
        self.updateGeometry()

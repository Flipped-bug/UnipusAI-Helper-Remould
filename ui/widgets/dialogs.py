# -*- coding: utf-8 -*-
"""统一弹窗体系（阶段 B；批次 5 换成方向 D 的皮肤）。

三种形态，对应方案 §3.4 第 3 条：
1. 轻提示          —— 直接用 qfluentwidgets 的 InfoBar（本模块提供 toast_* 薄封装，
                      保证全工程弹提示的位置/时长/文案风格一致）。
2. 破坏性确认      —— ConfirmDialog：红主按钮 + 可选「不再提示」（记到 ui_state.json）。
3. 耗时操作遮罩    —— WorkingOverlay：照 LosslessCut 的 Working 组件，
                      动画 + 「已用时 N 秒」每 100ms 刷新 + 中止按钮。
                      计时是为了让人知道"没卡死"，不是装饰。

3.9.52（批次 5）改的是皮肤，不是行为：
- 遮罩的压暗层从冷黑 rgba(10,12,15,170) 换成主题里的暖黑 SCRIM，卡面底色改走 PALETTE；
- 确认弹窗的卡面走 theme.dialog_qss()（原来是库默认灰 #202020，与页面脱节）；
- 危险按钮的 hover / 按下不再写死 #ff8585 / #e25555，改由 theme.mix 从 DANGER 推导；
- 三种弹窗的圆角统一取 RADIUS 令牌（原来卡写 lg、按钮写死 6px）；
- toast 改成「内容超长自动折行、窗口宽度夹在 320~520」「最多 5 条、先进先出」。

不改任何业务判断：确认弹窗只负责"问一句"，遮罩只负责"显示进度和收中止信号"。
"""
import time

from PyQt5.QtCore import QEvent, QObject, QPoint, QRect, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QPainter
from PyQt5.QtWidgets import QFrame, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from qfluentwidgets import (
    BodyLabel,
    CheckBox,
    InfoBar,
    InfoBarPosition,
    IndeterminateProgressBar,
    MessageBoxBase,
    PushButton,
    SubtitleLabel,
)

from ui import theme
from ui.config_store import load_state, save_state


# ---------------------------------------------------------------- 轻提示
_TOAST_MS = {"info": 1800, "success": 1800, "warning": 2200, "error": 2400}
# 同屏最多挂几条：原来不分级别地一路往上叠，连着报三条就把页头压住了。
_TOAST_MAX = 5


def _live_toasts(parent):
    """父窗口上还挂着的 InfoBar（库把它们都建成 parent 的子控件）。"""
    if parent is None:
        return []
    return [w for w in parent.findChildren(InfoBar) if not w.isHidden()]


def toast(parent, kind: str, title: str, content: str = "", duration: int = 0):
    """统一风格的轻提示。位置固定在窗口右上，时长按级别区分。

    超出 _TOAST_MAX 条时把最老的一条立刻关掉：库自己只负责往上叠，
    没有上限，连续点几次保存就会糊满右上角。
    """
    live = _live_toasts(parent)
    for stale in live[:max(0, len(live) - _TOAST_MAX + 1)]:
        try:
            stale.close()
        except Exception:
            pass
    fn = {"info": InfoBar.info, "success": InfoBar.success,
          "warning": InfoBar.warning, "error": InfoBar.error}.get(kind, InfoBar.info)
    bar = fn(title, content, duration=duration or _TOAST_MS.get(kind, 1800),
             position=InfoBarPosition.TOP_RIGHT, parent=parent)
    _skin_toast(bar, kind)
    return bar


# 每种提示在左边留一条状态色：原来四条提示长得一模一样，
# 只有图标差一点，扫一眼分不出是「成功」还是「失败」。
_TOAST_STRIPE = {"info": theme.ACCENT, "success": theme.SUCCESS,
                 "warning": theme.WARNING, "error": theme.DANGER}


def _skin_toast(bar, kind: str):
    """把库的 InfoBar 刷成方向 D 的皮肤。

    库的 paintEvent 会自己画一块圆角底（半径写死 6），QSS 的 background
    压不住它，所以只能走 setCustomBackgroundColor 这条路 —— 这是库给的
    唯一官方口子。左侧状态条用一条 3px 的 QFrame 叠上去。
    """
    if bar is None:
        return
    try:
        bar.setCustomBackgroundColor(theme.PALETTE["panel"], theme.PALETTE["panel"])
    except Exception:
        return
    size = int(round(14 * float(getattr(bar, "_scale", 1.0) or 1.0)))
    for label, weight, color in ((getattr(bar, "titleLabel", None), 700, theme.TEXT_PRIMARY),
                                 (getattr(bar, "contentLabel", None), 400, theme.TEXT_SECONDARY)):
        if label is None:
            continue
        label.setStyleSheet("background: transparent; color: %s; font-size: %dpx;"
                            " font-weight: %d; font-family: %s;"
                            % (color, size, weight, theme.FONT_UI))
    try:
        stripe = QFrame(bar)
        stripe.setObjectName("toastStripe")
        stripe.setStyleSheet(
            "QFrame#toastStripe { background: %s; border: none;"
            " border-top-left-radius: 6px; border-bottom-left-radius: 6px; }"
            % _TOAST_STRIPE.get(kind, theme.ACCENT))
        stripe.setGeometry(0, 0, 3, bar.height())
        stripe.show()
        stripe.raise_()
        bar.installEventFilter(_StripeFitter(stripe))
    except Exception:
        pass


class _StripeFitter(QObject):
    """跟着 InfoBar 的高度走（文案长的时候 InfoBar 会自己 adjustSize）。"""

    def __init__(self, stripe):
        super().__init__(stripe)
        self._stripe = stripe

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Resize:
            self._stripe.setGeometry(0, 0, 3, obj.height())
        return False


# ---------------------------------------------------------------- "不再提示"
def was_skipped(key: str) -> bool:
    if not key:
        return False
    return bool(load_state().get("skip_confirm", {}).get(key, False))


def set_skipped(key: str, skipped: bool = True) -> None:
    if not key:
        return
    state = load_state()
    bucket = dict(state.get("skip_confirm") or {})
    bucket[key] = bool(skipped)
    state["skip_confirm"] = bucket
    save_state(state)


# ---------------------------------------------------------------- 破坏性确认
class ConfirmDialog(MessageBoxBase):
    """破坏性二次确认。

    用法：
        dlg = ConfirmDialog(self, "安全退出软件",
                            "会关闭浏览器并结束当前处理。确定现在退出吗？",
                            yes_text="确认退出", skip_key="quit")
        if dlg.exec():
            ...

    skip_key 不为空时显示「不再提示」，勾了之后 was_skipped(key) 为真。
    """

    def __init__(self, parent, title: str, content: str,
                 yes_text: str = "确认", cancel_text: str = "取消",
                 skip_key: str = "", skip_text: str = "不再提示",
                 danger: bool = True, check_text: str = ""):
        super().__init__(parent)
        self._scale = float(getattr(parent, "font_scale", 1.0) or 1.0)
        self._apply_skin()

        self.titleLabel = SubtitleLabel(title, self)
        self.titleLabel.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["section"] * self._scale, 700, theme.TEXT_PRIMARY))
        self.contentLabel = BodyLabel(content, self)
        self.contentLabel.setWordWrap(True)
        self.contentLabel.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["body"] * self._scale, 400, theme.TEXT_SECONDARY))
        self.viewLayout.addWidget(self.titleLabel)
        self.viewLayout.addWidget(self.contentLabel)

        self.extra_check = None
        if check_text:
            self.extra_check = self._check(check_text)
            self.viewLayout.addWidget(self.extra_check)

        self.skip_check = None
        if skip_key:
            self.skip_check = self._check(skip_text)
            self.viewLayout.addWidget(self.skip_check)
            self.skip_key = skip_key
        else:
            self.skip_key = ""

        self.yesButton.setText(yes_text)
        self.cancelButton.setText(cancel_text)
        if danger:
            self._paint_danger_button()
        else:
            self._paint_primary_button()
        self._paint_cancel_button()
        self.widget.setMinimumWidth(int(400 * self._scale))
        self.buttonGroup.setFixedHeight(int(78 * self._scale))

    # ---- 皮肤
    def _apply_skin(self):
        """卡面与背幕换成方向 D 的令牌（原来是库默认灰 + 冷黑遮罩）。"""
        self.widget.setStyleSheet(theme.dialog_qss(self._scale))
        self.setShadowEffect(48, (0, 12), QColor(0, 0, 0, 150))
        r, g, b, a = theme.DIALOG_MASK_RGBA
        self.setMaskColor(QColor(r, g, b, a))

    def _check(self, text: str) -> CheckBox:
        """对话框里的勾选框。

        MessageBox 的 viewLayout 不走全局 QSS，CheckBox 会自己刷一条深色底，
        看起来像黑条压在正文上。这里单独把背景刷成透明。
        """
        box = CheckBox(text, self)
        box.setStyleSheet(
            "CheckBox { background: transparent; color: %s; font-size: %dpx;"
            " font-weight: 400; }"
            % (theme.TEXT_SECONDARY,
               int(round(theme.FONT_SIZE["body"] * self._scale))))
        # 勾选框默认取库里那套蓝，勾上以后和琥珀主色打架；
        # setCheckedColor 是 CheckBox 自绘指示器唯一认的接口（QSS 改不动它）。
        try:
            box.setCheckedColor(theme.mix(theme.ACCENT, "#ffffff", 0.25), theme.ACCENT)
            box.setTextColor(theme.TEXT_SECONDARY, theme.TEXT_SECONDARY)
        except Exception:
            pass
        return box

    def _button_qss(self, base: str, fg: str, border: str, hover: str, pressed: str) -> str:
        size = int(round(theme.FONT_SIZE["body"] * self._scale))
        return (
            "PushButton {"
            f"  background: {base};"
            f"  color: {fg};"
            f"  border: 1px solid {border};"
            f"  border-radius: {theme.RADIUS['sm']}px;"
            f"  padding: 6px 20px;"
            f"  font-size: {size}px;"
            "  font-weight: 700;"
            "}"
            f"PushButton:hover {{ background: {hover}; border-color: {hover}; }}"
            f"PushButton:pressed {{ background: {pressed}; border-color: {pressed}; }}"
        )

    def _paint_danger_button(self):
        """危险操作主按钮：底色 DANGER，hover / 按下从 DANGER 用 mix 推出来。

        原来写死 #ff8585 / #e25555 —— 那两个数是冷灰蓝主题时期抄的，
        换到暖炭黑后和 DANGER (#f97a7a) 已经不是一条色阶。
        """
        self.yesButton.setStyleSheet(self._button_qss(
            theme.DANGER, theme.PALETTE["bg"],
            theme.mix(theme.DANGER, "#000000", 0.10),
            theme.mix(theme.DANGER, "#ffffff", 0.18),
            theme.mix(theme.DANGER, "#000000", 0.18)))

    def _paint_primary_button(self):
        """非破坏性确认（例如「仍然重启」以外的普通确认）用主色。"""
        self.yesButton.setStyleSheet(self._button_qss(
            theme.ACCENT, theme.PALETTE["bg"],
            theme.mix(theme.ACCENT, "#000000", 0.10),
            theme.mix(theme.ACCENT, "#ffffff", 0.18),
            theme.mix(theme.ACCENT, "#000000", 0.14)))

    def _paint_cancel_button(self):
        """取消键是「退路」，视觉上必须比主键弱：透明底 + 描边。"""
        panel = theme.PALETTE["panel"]
        border = theme.PALETTE["panel_border"]
        self.cancelButton.setStyleSheet(self._button_qss(
            "transparent", theme.TEXT_SECONDARY, border,
            theme.rgba("#ffffff", 0.06), theme.rgba("#ffffff", 0.10)))

    # ---- 定位：铺满父窗口。
    # 库 __init__ 里是 self.setGeometry(0, 0, parent.width(), parent.height())，
    # 对独立顶层窗口是对的。但 windows 平台下 MessageBoxBase 这个 FramelessWindowHint
    # 的 QDialog 实测 isWindow() 为假（windowType=0），被 Qt 当成父控件的子部件 ——
    # 这时 geometry 是「相对父控件」的坐标，塞一个全局坐标进去会被再加一次父偏移：
    # 主窗口摆在 (600,300) 时弹窗卡片实际落到 (1667,988)，1280×800 的屏直接看不见，
    # 用户 m00597 第 3 条说的「退出键被挤出窗口、缩小页面点不到」就是它。
    # 所以按 dlg 自己是顶层还是子部件分开算，两种口径都要能铺满父窗口。
    def _align_to_parent(self):
        parent = self.parentWidget() or self.parent()
        if parent is None:
            return
        if self.isWindow():
            # 真顶层窗口：几何是屏幕坐标，对齐父窗口的 frame（含边框）。
            if parent.isWindow():
                rect = parent.frameGeometry()
            else:
                rect = QRect(parent.mapToGlobal(QPoint(0, 0)), parent.size())
        else:
            # 被当成子部件：几何相对父控件，从 (0,0) 铺满父控件即可。
            rect = QRect(QPoint(0, 0), parent.rect().size())
        if rect.width() > 0 and rect.height() > 0:
            self.setGeometry(rect)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # 背幕是独立子控件，只跟一次 init 尺寸，改 geometry 后必须同步。
        try:
            self.windowMask.resize(self.size())
        except Exception:
            pass

    def showEvent(self, event):
        self._align_to_parent()
        super().showEvent(event)

    def exec(self) -> bool:
        self._align_to_parent()
        accepted = super().exec()
        if accepted and self.skip_check is not None and self.skip_check.isChecked():
            set_skipped(self.skip_key, True)
        return bool(accepted)


# ---------------------------------------------------------------- 耗时遮罩
class WorkingOverlay(QWidget):
    """耗时操作遮罩：动画 + 已用时 + 中止。

    parent 一般是主窗口。遮罩自己跟着 parent 的 resize 走（装了事件过滤器）。
    """

    cancelled = pyqtSignal()

    def __init__(self, parent, scale: float = 1.0):
        super().__init__(parent)
        # 自己画背景（半透明压暗），别让 Qt 先刷一层浅色底
        self.setAttribute(Qt.WA_NoSystemBackground, True)
        self.setAttribute(Qt.WA_StyledBackground, True)
        # 遮罩为它自己绘制背景。没有它，子控件命中的地方会透出下面的界面，
        # 点得到底下的按钮 —— 遮罩就不再是"挡住"而是"盖住"。
        self.setAttribute(Qt.WA_TransparentForMouseEvents, False)
        self._scale = scale
        self._started_at = 0.0
        self._parent = parent
        self._build()
        self._timer = QTimer(self)
        self._timer.setInterval(100)
        self._timer.timeout.connect(self._tick)
        parent.installEventFilter(self)
        self.hide()

    # ---- 构建
    def paintEvent(self, event):
        # 自己当垫层：整块半透明压暗，顺便吃掉底下控件的点击
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(*theme.SCRIM_RGBA))

    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        card = QFrame(self)
        card.setObjectName("workingCard")
        card.setStyleSheet(
            f"QFrame#workingCard {{ background: {theme.PALETTE['dialog']};"
            f" border: 1px solid {theme.PALETTE['panel_border']};"
            f" border-radius: {theme.RADIUS['lg']}px; }}"
        )
        card.setFixedWidth(int(420 * self._scale))

        inner = QVBoxLayout(card)
        inner.setContentsMargins(int(26 * self._scale), int(22 * self._scale),
                                 int(26 * self._scale), int(20 * self._scale))
        inner.setSpacing(int(12 * self._scale))

        self.title_label = QLabel("正在处理…", card)
        self.title_label.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["section"] * self._scale, 700, theme.TEXT_PRIMARY))
        inner.addWidget(self.title_label)

        self.hint_label = QLabel("", card)
        self.hint_label.setWordWrap(True)
        self.hint_label.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["body"] * self._scale, 400, theme.TEXT_SECONDARY))
        inner.addWidget(self.hint_label)
        self.hint_label.hide()

        # 不定长进度条：库的实现自带相位动画（833 / 1167ms 两段错位），
        # 但它画的是 themeColor()——显式钉成琥珀，避免某一版库又退回默认色。
        self.bar = IndeterminateProgressBar(card, start=False)
        self.bar.setFixedHeight(int(4 * self._scale))
        try:
            self.bar.setCustomBarColor(QColor(theme.ACCENT), QColor(theme.ACCENT))
        except Exception:
            pass
        inner.addWidget(self.bar)

        foot = QHBoxLayout()
        foot.setSpacing(int(10 * self._scale))
        self.elapsed_label = QLabel("已用时 0 秒", card)
        self.elapsed_label.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["caption"] * self._scale, 400, theme.TEXT_MUTED))
        foot.addWidget(self.elapsed_label)
        foot.addStretch(1)
        self.cancel_button = PushButton("中止", card)
        self.cancel_button.setFixedWidth(int(96 * self._scale))
        self.cancel_button.setStyleSheet(
            "PushButton { background: transparent; color: %s; border: 1px solid %s;"
            " border-radius: %dpx; padding: 5px 16px; font-size: %dpx; }"
            "PushButton:hover { background: %s; color: %s; }"
            "PushButton:pressed { background: %s; }"
            "PushButton:disabled { color: %s; border-color: %s; }"
            % (theme.DANGER, theme.mix(theme.DANGER, "#000000", 0.45),
               theme.RADIUS["sm"],
               int(round(theme.FONT_SIZE["body"] * self._scale)),
               theme.rgba(theme.DANGER, 0.12), theme.mix(theme.DANGER, "#ffffff", 0.20),
               theme.rgba(theme.DANGER, 0.18),
               theme.TEXT_FAINT, theme.PALETTE["panel_border"]))
        self.cancel_button.clicked.connect(self._on_cancel)
        foot.addWidget(self.cancel_button)
        inner.addLayout(foot)

        outer.addStretch(1)
        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(card)
        row.addStretch(1)
        outer.addLayout(row)
        outer.addStretch(1)

    # ---- 跟随父窗口
    def eventFilter(self, obj, event):
        if obj is self._parent and event.type() == QEvent.Resize:
            self.setGeometry(self._parent.rect())
        return super().eventFilter(obj, event)

    # ---- 对外
    def start(self, title: str, hint: str = "", cancellable: bool = True):
        self.title_label.setText(title)
        if hint:
            self.hint_label.setText(hint)
            self.hint_label.show()
        else:
            self.hint_label.hide()
        # 上一次点过中止的话按钮文案还停在「正在中止…」，重开时要复位
        self.cancel_button.setText("中止")
        self.cancel_button.setVisible(cancellable)
        self.cancel_button.setEnabled(cancellable)
        self._started_at = time.monotonic()
        self.elapsed_label.setText("已用时 0 秒")
        self.setGeometry(self._parent.rect())
        self.show()
        self.raise_()
        self.bar.show()
        self.bar.start()
        self._timer.start()

    def set_title(self, title: str):
        self.title_label.setText(title)

    def set_hint(self, text: str):
        """只换副标题：退出这类分步骤的操作靠它报「正在进行哪一步」。"""
        text = str(text or "")
        if text:
            self.hint_label.setText(text)
            self.hint_label.show()
        else:
            self.hint_label.hide()

    def elapsed_seconds(self) -> int:
        if not self._started_at:
            return 0
        return int(time.monotonic() - self._started_at)

    def finish(self):
        self._timer.stop()
        self.bar.stop()
        self.bar.hide()
        self._started_at = 0.0
        self.hide()

    def _tick(self):
        self.elapsed_label.setText(f"已用时 {self.elapsed_seconds()} 秒")

    def _on_cancel(self):
        self.cancel_button.setEnabled(False)
        self.cancel_button.setText("正在中止…")
        self.cancelled.emit()
# -*- coding: utf-8 -*-
import os
import subprocess
import sys
import threading
import time
import traceback
try:
    import winsound
except ImportError:
    class _MockWinsound:
        @staticmethod
        def MessageBeep(*args, **kwargs):
            try:
                print('\a', end='', flush=True)
            except Exception:
                pass
    winsound = _MockWinsound()
from typing import Dict

from PyQt5.QtCore import QObject, QEvent, Qt, QTimer, pyqtSignal, QRect, QSize
from PyQt5.QtGui import QColor, QFont, QFontMetrics, QKeySequence
from PyQt5.QtWidgets import QApplication, QFrame, QGridLayout, QHBoxLayout, QLabel, QSizePolicy, QVBoxLayout, QWidget, QShortcut
from qfluentwidgets import (
    CardWidget,
    CheckBox,
    FluentIcon as FIF,
    FluentWindow,
    NavigationItemPosition,
    PrimaryPushButton,
    ProgressBar,
    ProgressRing,
    PushButton,
    ScrollArea,
    SearchLineEdit,
    SwitchButton,
    Theme,
    setTheme,
    setThemeColor,
)
from qfluentwidgets.common.font import getFont, setFont as setWidgetFont

from controllers.run_controller import RunController
from core import browser as browser_mod
from core import scanner
from core import shutdown as shutdown_mod
from ui.state import TaskStore
from ui import adaptive, config_store, theme
from ui.pages.boost_page import BoostPage
from ui.pages.settings_page import SettingsPage
from ui.pages.workbench import WorkbenchPage
from ui.widgets.dialogs import ConfirmDialog, WorkingOverlay, toast, was_skipped
from ui.widgets.empty_state import EmptyState
from ui.widgets.log_view import LogView
from ui.widgets.rail import NavRail

# 标题栏高度：macOS 要给原生红绿灯留出竖直空间，Windows 保持原来的 30
TITLE_BAR_HEIGHT = adaptive.title_bar_height()
# macOS 原生红绿灯按钮区域（左边距 / 单个按钮宽度 / 按钮高度），用于 systemTitleBarRect
TITLE_BAR_LIGHTS_LEFT = 10
TITLE_BAR_LIGHTS_WIDTH = 75
TITLE_BAR_LIGHTS_HEIGHT = 28

# 任务树标题字号（用户 m01523）：单元头和任务工具条那一行持平，目录层只比它小一档。
# 工具条按钮是 13.5 基准（渲染 14px），单元头比它略大一点点 → 15 基准渲染 17px，
# 行高靠 _header_row 的内边距压到与工具条一致（34px）。
UNIT_HEADER_SIZE = 15
SECTION_HEADER_SIZE = 13.5

# 滚动区透明底：任务树与控制面板两处要完全一致，抽出来改一处即全改
SCROLL_TRANSPARENT_QSS = ("ScrollArea { background: transparent; border: none; }"
                          " QWidget { background: transparent; }")

# 任务状态胶囊的两种底色（文字色由 theme 常量给出，调用处自己拼）
# 3.9.49：底色跟着语义色走，不再写死旧版 rgba——
# WARNING 已从琥珀改成浅蓝（琥珀留给主按钮），写死的话胶囊会和文字撞色。
PILL_QSS_WARNING = "padding: 3px 8px; border-radius: 8px; background: rgba(108,184,246,0.14);"
PILL_QSS_SUCCESS = "padding: 3px 8px; border-radius: 8px; background: rgba(110,231,168,0.13);"


class _MainThreadBridge(QObject):
    invoke = pyqtSignal(object)


def _safe_index(items, index):
    """按下标取任务；越界或已重建时返回 None（筛选循环不必再套 try）。"""
    try:
        if isinstance(index, int) and 0 <= index < len(items):
            return items[index]
    except TypeError:
        return None
    return None


def _strip_profile_args(items) -> list:
    """把命令行里的 --profile X / --profile=X 剔掉（3.9.62）。

    「保存并重启」要把**这一组**重新传给新进程，可 sys.argv 里本来就带着
    上一次重启留下的 --profile。不剔就会越叠越多，而 parse_profile_arg()
    认第一个 —— 新进程于是永远回到最早那一组，用户在设置页换的组白换
    （用户 m00500）。这里连同它的值一起摘掉，值由调用方重新追加。
    """
    out = []
    skip_next = False
    for item in items:
        text = str(item)
        if skip_next:
            skip_next = False
            continue
        if text == "--profile":
            skip_next = True
            continue
        if text.startswith("--profile="):
            continue
        out.append(item)
    return out


class _ClickableRow(QWidget):
    """整行可点击的容器，用来折叠/展开目录层级。"""

    clicked = pyqtSignal()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)


class _ElidedLabel(QLabel):
    """页头摘要这类「一窄就让位」的单行文字。

    普通 QLabel 的 minimumSizeHint 等于整句话的宽度，页头一旦按最小宽度算需求，
    摘要就会把版本号和署名一起挤掉（用户 m00502 要求署名任何时候都在）。
    这里把最小宽度交给外部（setMinimumWidth），文字超出时自己画省略号，
    全文仍留在 tooltip 上 —— 与任务名 _elide() 是同一套取舍。
    """

    def __init__(self, text="", parent=None, min_width=90):
        super().__init__("", parent)
        self._full_text = str(text or "")
        self._min_width = int(min_width)
        # 只压「最小宽度」，自然宽度仍按整句算：页头够宽时它就是一句话，
        # 窄到放不下时布局才把它收到 _min_width 并补省略号。
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)
        self.setMinimumWidth(self._min_width)
        self._sync_tooltip()

    def minimumSizeHint(self):
        hint = super().minimumSizeHint()
        return QSize(min(self._min_width, hint.width()), hint.height())

    def full_text(self) -> str:
        return self._full_text

    def setFullText(self, text):
        self._full_text = str(text or "")
        self._sync_tooltip()
        self._repaint_text()

    # 老调用点还在写 setText()/text()，两个都要能对上
    def setText(self, text):
        self.setFullText(text)

    def text(self) -> str:
        return self._full_text

    def _sync_tooltip(self):
        self.setToolTip(self._full_text)

    def _repaint_text(self):
        width = max(0, self.width())
        metrics = QFontMetrics(self.font())
        super().setText(metrics.elidedText(self._full_text, Qt.ElideRight, width))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._repaint_text()

    def sizeHint(self):
        # 自然宽度按整句算：页头够宽时它就是一句话，不用提前省略
        metrics = QFontMetrics(self.font())
        hint = super().sizeHint()
        return QSize(metrics.horizontalAdvance(self._full_text) + 2,
                     max(hint.height(), metrics.height()))


class _MetricBox(QWidget):
    """概览里的一行「标签在左、值在右」。

    单独一个类只为一件事：让 stats 那一格有 text()/setText()。
    自检历来按「已选 / 剩余」的文字做断言（_verify_stage_a.py:140、
    _verify_stage_c.py:181），换成新布局后这些断言不能假失败。
    """

    def __init__(self, parent=None):
        super().__init__(parent)

    def text(self) -> str:
        value = getattr(self, "value_label", None)
        return value.text() if value is not None else ""

    def setText(self, text):
        value = getattr(self, "value_label", None)
        if value is not None:
            value.setText(str(text))


class FluentModernGUI(FluentWindow):
    """Modern Fluent workbench for the existing UnipusAI automation workflow."""

    def __init__(self, driver, solver, bot, app_globals: Dict):
        # 高 DPI 必须在 QApplication 之前设，否则 Qt 已经锁定初值（150% / 200% 屏会糊或挤）
        adaptive.configure_high_dpi()
        self._qt_app = QApplication.instance() or QApplication(sys.argv)
        adaptive.apply_app_font(self._qt_app)
        setTheme(Theme.DARK)
        super().__init__()

        self.driver = driver
        self.solver = solver
        self.bot = bot
        self._globals = app_globals
        self.app_version = app_globals.get("APP_VERSION", "")
        self._closing = False
        self._shutdown_done = False
        self._restart_done = False
        self._restart_aborted = False

        self.gui_log_queue = app_globals["gui_log_queue"]
        self.logger = app_globals.get("logger")
        self.WebDriverWait = app_globals["WebDriverWait"]
        self.EC = app_globals["EC"]
        self.By = app_globals["By"]
        self.WebDriverHelper = app_globals["WebDriverHelper"]

        self._bridge = _MainThreadBridge()
        self._bridge.invoke.connect(lambda fn: fn())

        self.store = TaskStore(self)
        self.run_controller = RunController(self)
        self._labels = []
        self._panel_cards = []
        self._metric_boxes = []
        self._auto_total = 0
        # 字号倍数按平台/屏幕缩放算：1080p 仍是 1.15，高 DPI 屏自动收敛
        self.font_scale = adaptive.font_scale(self)
        self._scan_cancelled = False

        self.store.selectionChanged.connect(self._refresh_selection_ui)
        self._init_window()
        self._build_ui()
        self._apply_theme()
        self.after(100, self._poll_logs)

    # ---------------------------------------------------------------- 状态转发
    # 阶段 C：四个集合字段搬进 ui/state.py 的 TaskStore，这里 property 转发，
    # 老的调用点（含 tests/_verify_stage_a.py）继续用原来的名字。
    @property
    def _all_tabs(self):
        return self.store.all_tabs

    @_all_tabs.setter
    def _all_tabs(self, value):
        self.store.all_tabs = list(value or [])

    @property
    def _selected_tab_keys(self):
        return self.store.selected

    @_selected_tab_keys.setter
    def _selected_tab_keys(self, value):
        self.store.selected = set(value or ())

    @property
    def _tab_widget_items(self):
        return self.store.widget_items

    @_tab_widget_items.setter
    def _tab_widget_items(self, value):
        self.store.widget_items = list(value or [])

    @property
    def _section_items(self):
        return self.store.section_items

    @_section_items.setter
    def _section_items(self, value):
        self.store.section_items = list(value or [])

    @property
    def _auto_running(self):
        return self.run_controller.auto_running

    @_auto_running.setter
    def _auto_running(self, value):
        self.run_controller.auto_running = bool(value)

    @property
    def _quick_running(self):
        return self.run_controller.quick_running

    @_quick_running.setter
    def _quick_running(self, value):
        self.run_controller.quick_running = bool(value)

    @property
    def _boost_running(self):
        return self.run_controller.boost_running

    @_boost_running.setter
    def _boost_running(self, value):
        self.run_controller.boost_running = bool(value)

    @property
    def _done_tabs(self):
        return self.store.done_titles

    @property
    def _last_done_tab(self):
        return self.store.last_done

    @_last_done_tab.setter
    def _last_done_tab(self, value):
        self.store.last_done = value

    def systemTitleBarRect(self, size: QSize) -> QRect:
        """macOS 原生红绿灯的位置。

        只有 macOS 会用到；其它平台原样交回父类，保持 Windows 行为不变。
        纵向跟着标题栏实际高度居中，不写死坐标——全屏或改字体缩放时按钮不会跑偏。
        """
        if not adaptive.IS_MACOS:
            return super().systemTitleBarRect(size)
        bar_height = size.height() or TITLE_BAR_HEIGHT
        lights_height = min(TITLE_BAR_LIGHTS_HEIGHT, bar_height)
        return QRect(TITLE_BAR_LIGHTS_LEFT, max(0, (bar_height - lights_height) // 2),
                     TITLE_BAR_LIGHTS_WIDTH, lights_height)

    def _init_window(self):
        self.setWindowTitle("UnipusAI Helper" if adaptive.IS_MACOS else "")
        # 默认 1330×860；屏幕装不下（1366×768 笔记本、缩放放大的高分屏）
        # 就按可用区域收，免得标题栏和底部条跑到屏幕外。
        width, height = adaptive.clamp_geometry(1330, 860)
        self.resize(width, height)
        self.setMinimumSize(*adaptive.min_window_size())
        self.setMicaEffectEnabled(False)
        if adaptive.IS_MACOS:
            self.setSystemTitleBarButtonVisible(True)
        else:
            self.setSystemTitleBarButtonVisible(False)
        # 阶段 A：打开左侧导航（折叠态 48px 纯图标，菜单键展开到 220px）
        self.navigationInterface.setExpandWidth(220)
        self.navigationInterface.setMinimumExpandWidth(1080)
        self.navigationInterface.setCollapsible(True)
        self.navigationInterface.setMenuButtonVisible(True)
        self.navigationInterface.setReturnButtonVisible(False)
        self.titleBar.raise_()
        self.titleBar.setTitle("")
        self.titleBar.titleLabel.hide()
        self.titleBar.titleLabel.setStyleSheet(
            "font-size: 18px; font-weight: 700; "
            f"font-family: {theme.FONT_UI};"
        )
        self.titleBar.setFixedHeight(TITLE_BAR_HEIGHT)
        if adaptive.IS_MACOS:
            # macOS 习惯用 Cmd+M / Cmd+W；Qt 里 Ctrl 在 darwin 上映射到 Command 键
            for seq, slot in (("Ctrl+M", self.showMinimized), ("Ctrl+W", self.close)):
                try:
                    QShortcut(QKeySequence(seq), self, slot)
                except Exception:
                    pass

    def _build_ui(self):
        self._build_workbench()
        self._build_pages()
        self._build_overlay()
        self._build_rail()
        self._bind_shortcuts()

    # 快捷键：与刷课时页 SHORTCUT_TABLE 里展示的那张表一一对应，
    # 加一条要两边一起加，否则页面上写了但按不出来。
    # macOS 上 Qt 把 Ctrl 映射到 Command，所以这里统一写 Ctrl 即可。
    SHORTCUTS = (
        ("F5", "_shortcut_scan"),
        ("Ctrl+R", "_shortcut_scan"),
        ("Ctrl+Return", "_shortcut_auto"),
        ("Ctrl+Enter", "_shortcut_auto"),
        ("Esc", "_shortcut_stop"),
        ("Ctrl+,", "_shortcut_settings"),
    )

    def _bind_shortcuts(self):
        """把四个动作挂到窗口级快捷键上。

        用 WindowShortcut（QShortcut 默认）而不是全局热键：只在软件前台时生效，
        不会抢别的程序的 F5。按钮本该是灰的就什么都不做——不绕过任何状态机。
        """
        self.shortcuts = {}
        for seq, slot_name in self.SHORTCUTS:
            try:
                shortcut = QShortcut(QKeySequence(seq), self)
                shortcut.setContext(Qt.WindowShortcut)
                shortcut.activated.connect(getattr(self, slot_name))
            except Exception as exc:
                self._emit(f"快捷键 {seq} 注册失败：{str(exc)[:60]}")
                continue
            self.shortcuts[seq] = shortcut

    def _shortcut_scan(self):
        if self.btn_scan.isEnabled():
            self._on_scan_clicked()

    def _shortcut_auto(self):
        if self.btn_auto.isEnabled():
            self._on_auto_clicked()

    def _shortcut_stop(self):
        if self.run_controller.is_busy():
            self._on_stop_clicked()

    def _shortcut_settings(self):
        try:
            self.switchTo(self.settings_page)
        except Exception:
            pass

    def _build_workbench(self):
        # 阶段 A：整块工作台原封不动搬进 WorkbenchPage，只换成导航里的第一页
        self.workbench = WorkbenchPage()
        self.addSubInterface(self.workbench, FIF.HOME, "工作台")
        root = self.workbench.body_layout

        # ------------------------------------------------------------ 页头
        # 3.9.50（批 2）：原来那条深色横条（标题 + 版本 + 署名 + 状态 + 调试 + 退出）
        # 拆成「页面自己的页头」：左边是页面标题 + 一行摘要，右边只留操作与状态。
        # 版本号与署名搬到左侧图标轨底部（用户要求署名任何时候都保留）。
        top = QWidget()
        top.setObjectName("topStrip")
        self._top_strip = top
        # 顶栏自己的宽度会变，但窗口不一定跟着变：留着这条重算钩子，
        # 窄窗口下「调试模式」四个字让位给功能按钮。
        top.installEventFilter(self)
        top_layout = QHBoxLayout(top)
        top_layout.setContentsMargins(2, 0, 2, 0)
        top_layout.setSpacing(10)

        head_text = QVBoxLayout()
        head_text.setContentsMargins(0, 0, 0, 0)
        head_text.setSpacing(2)
        self._top_title = self._label("工作台", 26, theme.TEXT_PRIMARY, 700)
        head_text.addWidget(self._top_title)
        # 摘要是页头里唯一「可以让位」的活文字：窗口一窄，与其把署名和版本号
        # 一起收掉，不如让它自己缩（批 6 实测：1000 宽时全收之后需求仍超 845，
        # 用户的「署名任何时候都保留」就被牺牲了）。_ElidedLabel 压最小宽度、
        # 超出画省略号、全文留在 tooltip 上，与任务名 _elide() 同一套取舍。
        self.head_summary = self._elided_label(
            "还没有任务：先扫描任务列表", 13, theme.TEXT_MUTED, min_width=90)
        head_text.addWidget(self.head_summary)
        top_layout.addLayout(head_text)
        top_layout.addSpacing(int(round(14 * self.font_scale)))

        # 版本号与署名（用户 m00502：从左侧轨道底部挪到工作台右侧）。
        # 贴着标题块放，和右侧的「状态 + 操作」簇用弹簧隔开 —— 它们是
        # 静态元信息，混在活状态里会让人误读成运行状态。
        # 用户 m00724「字体大一点」：原来 11 基准（渲染 13px）比旁边的「调试模式」
        # （15px）小一档，看着像脚注。提到 14 基准（渲染 16px），并把颜色从
        # FAINT 提到 SOFT —— 它现在是页头的一等信息，不该用最淡那一档。
        self.version_label = self._label("v%s" % (self.app_version or ""), 14,
                                         theme.TEXT_SOFT, 600)
        self.version_label.setToolTip("当前版本")
        top_layout.addWidget(self.version_label, 0, Qt.AlignVCenter)
        self.author_label = self._label("optimized by Moon", 14, theme.TEXT_SOFT, 400)
        self.author_label.setToolTip("界面优化：Moon")
        top_layout.addWidget(self.author_label, 0, Qt.AlignVCenter)
        top_layout.addStretch(1)

        self.status_pill = self._status_pill("初始化", theme.ACCENT)
        # 用户 m00724「高度和右边一致」：胶囊原来没设高度，被 QHBoxLayout 拉成
        # 整行 63px，比右侧 37px 的按钮高出一大截，看着像块背景板。
        # 固定成与按钮同高（32×scale），并显式垂直居中。
        top_layout.addWidget(self.status_pill, 0, Qt.AlignVCenter)
        top_layout.addSpacing(4)

        # 登录没成功时这里给一个「重新检测登录」：用户在浏览器里自己登好后
        # 不用重开软件，点一下就能继续（默认隐藏，登录失败才出现）。
        self.btn_recheck_login = PushButton("重新检测登录")
        self.btn_recheck_login.setFixedHeight(int(round(30 * self.font_scale)))
        self.btn_recheck_login.setToolTip("在浏览器里手动登录后，点这里重新检测登录状态")
        self.btn_recheck_login.clicked.connect(self._on_recheck_login_clicked)
        self.btn_recheck_login.hide()
        top_layout.addWidget(self.btn_recheck_login)
        top_layout.addSpacing(2)

        self.debug_caption = self._label("调试模式", 13, theme.TEXT_SECONDARY, 600)
        top_layout.addWidget(self.debug_caption)
        self.debug_switch = SwitchButton()
        self.debug_switch.setText("")
        self.debug_switch.setChecked(bool(self._globals.get("DEBUG_MODE", False)))
        self.debug_switch.checkedChanged.connect(self._on_debug_toggle)
        top_layout.addWidget(self.debug_switch)
        top_layout.addSpacing(8)

        # 「重启浏览器」从控制卡搬到页头（用户标注：控制卡里删掉它，页头有入口）。
        # 浏览器卡死 / 登出 / 占内存时不必退出软件，换一台干净的浏览器重新登录。
        self.btn_restart_browser = PushButton("重启浏览器")
        self.btn_restart_browser.setIcon(FIF.SYNC)
        self.btn_restart_browser.setToolTip(
            "关闭当前浏览器并重新启动、重新登录（任务勾选与进度保留）")
        self.btn_restart_browser.clicked.connect(self._on_restart_browser_clicked)
        self.btn_restart_browser.setFixedHeight(max(28, int(round(32 * self.font_scale))))
        top_layout.addWidget(self.btn_restart_browser)

        self.btn_quit = PushButton("安全退出")
        self.btn_quit.setIcon(FIF.POWER_BUTTON)
        self.btn_quit.setToolTip("关闭浏览器并退出软件")
        self.btn_quit.clicked.connect(self.on_quit_clicked)
        self.btn_quit.setFixedHeight(max(28, int(round(32 * self.font_scale))))
        top_layout.addWidget(self.btn_quit)
        root.addWidget(top)

        # ------------------------------------------------------------ 三卡网格
        main = QGridLayout()
        main.setSpacing(14)
        main.setContentsMargins(0, 4, 0, 0)
        root.addLayout(main, 1)

        # ---- 已完成（大数字 + 进度条）
        self.progress_card = self._panel_card("已完成")
        pb = self.progress_card.body_layout
        num_row = QHBoxLayout()
        num_row.setContentsMargins(0, 0, 0, 0)
        num_row.setSpacing(6)
        # 两个数字都贴底对齐：行高由大字决定，小字自然落在同一基线上。
        # 别只给其中一个设 minimumHeight —— 另一个会在行里垂直居中，看着像错行。
        self.progress_value = self._label("0", 56, theme.TEXT_PRIMARY, 700)
        self.progress_value.setAlignment(Qt.AlignLeft | Qt.AlignBottom)
        num_row.addWidget(self.progress_value, 0)
        self.progress_total = self._label("/ 0", 20, theme.TEXT_MUTED, 600)
        self.progress_total.setAlignment(Qt.AlignLeft | Qt.AlignBottom)
        num_row.addWidget(self.progress_total, 0)
        self.progress_caption_row = num_row
        num_row.addStretch(1)
        self.progress_caption = self._label("任务", 13, theme.TEXT_MUTED)
        num_row.addWidget(self.progress_caption, 0, Qt.AlignBottom)
        pb.addLayout(num_row)

        self.progress_bar = ProgressBar()
        self.progress_bar.setFixedHeight(max(5, int(round(7 * self.font_scale))))
        try:
            self.progress_bar.setCustomBarColor(QColor(theme.ACCENT), QColor(theme.ACCENT))
        except Exception:
            pass
        pb.addWidget(self.progress_bar)

        self.progress_hint = self._label("完成度 0% · 剩余必修 0 项", 12, theme.TEXT_MUTED)
        pb.addWidget(self.progress_hint)
        pb.addStretch(1)
        main.addWidget(self.progress_card, 0, 0)

        # ---- 概览（计数 + 身份信息，全部是「标签在左、值在右」的单行）
        self.overview_card = self._panel_card("概览")
        # 与控制卡同一套兜底：六行内容要 233px 正文，而矮窗（1000×660）里
        # 行 0 只分到 257px、正文区只剩 181px，差 52px 会把「账号 / 模型 /
        # 浏览器」三行压成互相重叠（批 6 实测 meta_box h=52 而 hint=104，
        # 三行 y=0/19/38 各高 32，直接叠字）。包一层可纵滚的 ScrollArea：
        # 够高时看不出区别，矮窗里靠滚动条而不是靠压扁。
        overview_scroll = ScrollArea()
        overview_scroll.setWidgetResizable(True)
        overview_scroll.setFrameShape(QFrame.NoFrame)
        overview_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        overview_scroll.setStyleSheet(SCROLL_TRANSPARENT_QSS)
        overview_body = QWidget()
        overview_body.setStyleSheet("background: transparent;")
        ob = QVBoxLayout(overview_body)
        ob.setContentsMargins(0, 0, 10, 0)
        ob.setSpacing(8)
        overview_scroll.setWidget(overview_body)
        self.overview_scroll = overview_scroll
        self.overview_card.body_layout.addWidget(overview_scroll, 1)
        self.selected_label = self._metric("已选任务", "0 / 0")
        self.task_value = self._metric("剩余任务", "0")
        self.elapsed_value = self._metric("累计刷课", "0.0 min")
        ob.addWidget(self.selected_label)
        ob.addWidget(self.task_value)
        ob.addWidget(self.elapsed_value)

        divider = QFrame()
        divider.setFixedHeight(1)
        divider.setStyleSheet(
            "background: %s; border: none;" % theme.PALETTE["panel_border"])
        ob.addWidget(divider)

        meta = QWidget()
        meta.setStyleSheet("background: transparent;")
        self.meta_box = meta
        meta_layout = QVBoxLayout(meta)
        meta_layout.setContentsMargins(0, 0, 0, 0)
        meta_layout.setSpacing(4)
        self.account_value = self._metric("账号", self._mask_account(self.bot.config.username))
        self.model_value = self._metric("模型", self.bot.config.model or "-")
        self.browser_value = self._metric("浏览器", self._browser_caption())
        for _m in (self.account_value, self.model_value, self.browser_value):
            meta_layout.addWidget(_m)
        ob.addWidget(meta)
        ob.addStretch(1)
        main.addWidget(self.overview_card, 0, 1)

        # ---- 操作（状态文字 + 五个按钮）
        self.control_card = self._panel_card("操作")
        # 滚动条别埋在卡片内边距里（用户 m00604 画线指出）：把这一卡的右内边距
        # 从 18px 收到 4px，竖向滚动条就贴到卡片右缘、不再被内容区「框住」。
        self.control_card.layout().setContentsMargins(18, 16, 4, 18)
        # 控制面板内容多、最小高度高，窗口一缩小它就顶着不让窗口变矮。
        # 套一层可滚动区域：窗口够大时看不出区别，窗口拉小时按钮可以滚动查看。
        control_scroll = ScrollArea()
        control_scroll.setWidgetResizable(True)
        control_scroll.setFrameShape(QFrame.NoFrame)
        control_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        control_scroll.setStyleSheet(SCROLL_TRANSPARENT_QSS)
        control_body = QWidget()
        control_body.setStyleSheet("background: transparent;")
        control_layout = QVBoxLayout(control_body)
        # 右侧留 10px 给滚动条（滚动条别压在按钮/统计块上）。
        control_layout.setContentsMargins(0, 0, 10, 0)
        control_layout.setSpacing(8)
        control_scroll.setWidget(control_body)
        self.control_card.body_layout.addWidget(control_scroll, 1)
        self.control_scroll = control_scroll

        status_row = QHBoxLayout()
        status_row.setContentsMargins(0, 0, 0, 0)
        status_row.setSpacing(8)
        self.progress_ring = ProgressRing()
        self.progress_ring.setFixedSize(42, 42)
        self.progress_ring.hide()
        status_row.addWidget(self.progress_ring)
        self.status_label = self._label("初始化中，等待登录流程。", 13, theme.TEXT_SOFT)
        self.status_label.setWordWrap(True)
        # 扫描完「范围：全部单元，发现 202 个任务…」这类长句会换到 4~5 行，
        # 把操作卡高度吃掉一大截，按钮就被挤到滚动区下面去了。
        # 这里限高两行（全文仍在 tooltip 里），按钮优先占地方。
        self.status_label.setMaximumHeight(int(round(46 * self.font_scale)))
        self.status_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        status_row.addWidget(self.status_label, 1)
        control_layout.addLayout(status_row)

        self.btn_scan = PrimaryPushButton("扫描任务列表")
        self.btn_scan.setEnabled(False)
        self.btn_scan.clicked.connect(self._on_scan_clicked)
        self.btn_scan_unit = PushButton("扫描当前单元")
        self.btn_scan_unit.setEnabled(False)
        self.btn_scan_unit.setToolTip("只扫描当前已经打开的单元，不切换其它单元")
        self.btn_scan_unit.clicked.connect(self._on_scan_unit_clicked)
        self.btn_quick = PushButton("快速处理当前页")
        self.btn_quick.setEnabled(False)
        self.btn_quick.clicked.connect(self._on_quick_clicked)
        self.btn_auto = PushButton("处理选中任务")
        self.btn_auto.setEnabled(False)
        self.btn_auto.clicked.connect(self._on_auto_clicked)
        # 「刷课时」不再是工作台按钮：阶段 D 已把它做成独立页面（导航第二项），
        # 两个入口并存会让状态机有两套按钮要同步，这里只留停止。
        self.btn_stop = PushButton("停止")
        self.btn_stop.setEnabled(False)
        self.btn_stop.clicked.connect(self._on_stop_clicked)

        # 单列竖排：一屏只有一个主操作（扫描任务列表），其余按重要性降高度。
        btn_col = QVBoxLayout()
        btn_col.setContentsMargins(0, 0, 0, 0)
        btn_col.setSpacing(8)
        for _b, _h in ((self.btn_scan, 46), (self.btn_auto, 42),
                       (self.btn_scan_unit, 36), (self.btn_quick, 36),
                       (self.btn_stop, 36)):
            _b.setFixedHeight(max(26, int(round(_h * self.font_scale))))
            btn_col.addWidget(_b)
        control_layout.addLayout(btn_col)
        control_layout.addStretch(1)
        main.addWidget(self.control_card, 0, 2)

        # ---- 任务清单（跨两列）
        self.tasks_card = self._panel_card("任务清单")
        task_layout = self.tasks_card.body_layout
        # 用户 m01957（截图箭头从「任务清单」标题指向工具条那行）：「挪到和任务清单
        # 同行」——工具条不再单独占一行，而是挂到卡片标题右侧，下面直接就是任务树。
        task_toolbar = QHBoxLayout()
        task_toolbar.setContentsMargins(0, 0, 0, 0)
        task_toolbar.setSpacing(8)
        self.task_search = SearchLineEdit()
        self.task_search.setPlaceholderText("筛选任务")
        # 筛选框只要够输入一两个词，剩下的宽度留给按钮。
        self.task_search.setMaximumWidth(int(round(170 * self.font_scale)))
        # 与标题同行时宽度会比较紧（见 _layout_task_bar），允许筛框先让一点，
        # 90 仍够显示「筛选任务」占位文案。
        self.task_search.setMinimumWidth(int(round(90 * self.font_scale)))
        self.task_search.textChanged.connect(self._on_search_key)
        task_toolbar.addWidget(self.task_search)
        self._graded_only = False
        # 这四个按钮按内容宽度排（用户 m00567：「框住的按钮不用这么大一个…
        # 留点空如果有新功能可以加进去」）。
        self.btn_select_all = PushButton("全选")
        self.btn_select_all.clicked.connect(self._on_select_all)
        task_toolbar.addWidget(self.btn_select_all)
        self.btn_select_compulsory = PushButton("必修")
        self.btn_select_compulsory.clicked.connect(self._on_select_compulsory)
        task_toolbar.addWidget(self.btn_select_compulsory)
        self.btn_select_pending = PushButton("仅未完成必修")
        self.btn_select_pending.setToolTip("只勾选还没完成的必修任务")
        self.btn_select_pending.clicked.connect(self._on_select_pending)
        task_toolbar.addWidget(self.btn_select_pending)
        self.btn_deselect_all = PushButton("清空")
        self.btn_deselect_all.clicked.connect(self._on_deselect_all)
        task_toolbar.addWidget(self.btn_deselect_all)
        self.btn_select_visible = PrimaryPushButton("全选筛选结果")
        self.btn_select_visible.clicked.connect(self._on_select_visible)
        self.btn_select_visible.hide()
        task_toolbar.addWidget(self.btn_select_visible)
        for _b in (self.btn_select_all, self.btn_select_compulsory,
                   self.btn_select_pending, self.btn_deselect_all,
                   self.btn_select_visible):
            _b.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
            _b.setFixedHeight(int(round(30 * self.font_scale)))
        # 尾部留白：以后加新按钮直接 addWidget 到这条 stretch 前面即可
        task_toolbar.addStretch(1)
        # P1-4：「只看计分」默认藏起来，扫到计分标记才出现。读不到标记的
        # 任务永远算「计分未知」，不会被这个开关过滤掉——判错会漏做计分任务。
        self.grade_caption = self._label("只看计分", 13, theme.TEXT_SECONDARY, 600)
        task_toolbar.addWidget(self.grade_caption)
        self.grade_switch = SwitchButton()
        self.grade_switch.setChecked(False)
        self.grade_switch.setToolTip("隐藏明确标记为「不计分」的任务；计分未知的照常显示")
        self.grade_switch.checkedChanged.connect(self._on_grading_filter_changed)
        task_toolbar.addWidget(self.grade_switch)
        self.grade_caption.hide()
        self.grade_switch.hide()
        # 工具条塞进一个 QWidget 才能挂进标题行（QLayout 只能进布局，不能直接
        # addWidget）。标题行本身由 _attach_title_row 组装。
        self.task_bar = QWidget()
        self.task_bar.setStyleSheet("background: transparent;")
        self.task_bar.setLayout(task_toolbar)
        self._attach_title_row(self.tasks_card, self.task_bar, grow=True)

        self.task_scroll = ScrollArea()
        self.task_scroll.setWidgetResizable(True)
        self.task_scroll.setFrameShape(QFrame.NoFrame)
        # 120px 是空状态（强调短线 + 标题 + 两行提示）完整不裁切的最小高度。
        self.task_scroll.setMinimumHeight(int(round(120 * self.font_scale / 1.15)))
        self.task_scroll.setStyleSheet(SCROLL_TRANSPARENT_QSS)
        self._tab_list_frame = QWidget()
        self._tab_list_layout = QVBoxLayout(self._tab_list_frame)
        self._tab_list_layout.setContentsMargins(0, 6, 0, 6)
        self._tab_list_layout.setSpacing(5)
        # 空状态自己按 stretch 撑满，内部再用上下 addStretch 居中；
        # 这里再补一个尾部 stretch 会把高度分走，文案就贴到卡片顶部了
        self._tab_list_layout.addWidget(self._empty_state(), 1)
        self.task_scroll.setWidget(self._tab_list_frame)
        # 空态按可视高度定档（见 _layout_empty_state），必须盯 viewport 的
        # Resize —— 窗口 resizeEvent 里的高度是上一轮布局的旧值
        self.task_scroll.viewport().installEventFilter(self)
        task_layout.addWidget(self.task_scroll, 1)
        # 卡片宽度变了（窗口缩放 / 从隐藏页切回来）都要重算工具条与空态档位：
        # 只靠窗口 resizeEvent 会漏掉「隐藏期间尺寸已变、再切回来」这一路。
        self.tasks_card.installEventFilter(self)
        main.addWidget(self.tasks_card, 1, 0, 1, 2)

        # ---- 日志（右下角整块，和任务清单并排）
        self.log_card = self._panel_card("日志")
        log_layout = self.log_card.body_layout
        self.log_view = LogView(scale=self.font_scale)
        # 用户 m00818：「全部 / 待人工」挪到与「日志」标题平齐的位置。
        # 和任务卡共用同一套标题行组装（_attach_title_row）。
        self.log_title_row = self._attach_title_row(
            self.log_card, self.log_view.filter_bar)

        # 老的调用点还在用 self.log_area（含 tests），继续指向同一个 TextEdit
        self.log_area = self.log_view.area
        self._style_log_area(self.log_area)
        # 窗口压到最小时它会被挤成一条缝，留 70px（约四行）保证还能看住最新几行。
        self.log_area.setMinimumHeight(int(round(70 * self.font_scale / 1.15)))
        log_layout.addWidget(self.log_view, 1)
        main.addWidget(self.log_card, 1, 2)

        # 三列等宽：任务清单跨两列，宽度正好是操作卡的两倍；日志和任务清单并排。
        # 上行（三个概览卡）按内容定高，下行吃掉剩下的全部高度。
        for _c in range(3):
            main.setColumnStretch(_c, 1)
        main.setRowStretch(0, 0)
        main.setRowStretch(1, 1)

    def _group_id(self) -> str:
        """本进程用的配置组 id（没有就返回空，重启时不带 --profile）。"""
        return str(getattr(self.bot, "group_id", "") or "").strip()

    def _config_file(self) -> str:
        """本进程真正在读写的配置文件。

        3.9.33（Moon）：多开时每个实例用不同的配置组，各自一份 JSON；
        这里取 bot 启动时拿到的那个路径，而不是死写项目根的 config.json，
        否则第二个实例的设置页会把第一组的文件改掉。
        """
        path = str(getattr(self.bot, "config_path", "") or "").strip()
        return path or config_store.config_path()

    def _build_pages(self):
        # 刷课时专属页（阶段 D）：参数直接读写 config.json 的同名字段，开始 / 中止
        # 走 startRequested / stopRequested 转给 RunController，业务侧一行没动。
        self.boost_page = BoostPage(
            config_path=self._config_file(), scale=self.font_scale)
        self.boost_page.startRequested.connect(self._on_boost_page_start)
        self.boost_page.stopRequested.connect(self._on_stop_clicked)
        self.boost_page.configSaved.connect(self._on_config_saved)
        self.boost_page.selectRequested.connect(self._on_boost_page_select)
        self.boost_page.unitSelectRequested.connect(self._on_boost_page_unit_select)
        self.addSubInterface(self.boost_page, FIF.SPEED_HIGH, "刷课时")

        # 设置页：吸收 config_editor.py 的全部字段，仍写同一个 config.json
        # 3.9.36：把 group_id 一起传进去 —— 有组时设置页顶部多一张「配置组」卡片，
        # 保存/切组都写当前组自己的文件；没有组（离线自检、老调用方）时卡片不出现。
        self.settings_page = SettingsPage(
            config_path=self._config_file(), scale=self.font_scale,
            group_id=self._group_id())
        self.settings_page.configSaved.connect(self._on_config_saved)
        self.settings_page.restartRequested.connect(self._on_restart_requested)
        self.settings_page.profileChanged.connect(self._on_profile_changed)
        self.addSubInterface(
            self.settings_page, FIF.SETTING, "设置",
            position=NavigationItemPosition.BOTTOM)
        # 页面建好就把「已选 N / M」写进去（工作台可能已经有勾选）
        self._update_task_stats()

    def _build_overlay(self):
        # 扫描这类长操作的遮罩（不等宽进度，只给"还活着"的证据 + 中止）
        self.working = WorkingOverlay(self, scale=self.font_scale)
        self.working.cancelled.connect(self._on_scan_cancel)

    def _build_rail(self):
        """3.9.50（批 2）：左侧 86px 常显图标轨，替换折叠式 NavigationInterface。

        qfluentwidgets 的 NavigationInterface 只有「48px 纯图标 / 220px 带文字」
        两档，做不出效果图里那条常显轨道。这里自绘一条塞进 hBoxLayout 最左侧，
        原导航栏只 hide 不删除 —— addSubInterface / setCurrentItem / 路由表
        都还要靠它，删了页面切换就断。
        """
        self.navigationInterface.hide()
        self.rail = NavRail(
            items=[
                ("workbench", FIF.HOME, "工作台"),
                ("boostPage", FIF.SPEED_HIGH, "刷课时"),
                ("settingsPage", FIF.SETTING, "设置"),
            ],
            version=str(self.app_version or ""),
            author="optimized by Moon",
            scale=self.font_scale,
        )
        self.rail.routeSelected.connect(self._on_rail_route)
        self.hBoxLayout.insertWidget(0, self.rail)
        # 版本号与署名现在挂在工作台页头（批 2 曾在轨道底部）。轨道里那两份
        # 只作为极窄窗下的兜底，默认隐藏，不覆盖 self.version_label。
        self.rail.set_active("workbench")

    def switchTo(self, interface):
        """切页的唯一入口：切完顺手把左轨选中态刷成对应那一项。

        用户 m00482：点「刷课时」时橙色底还在「工作台」上不跟着动。原因是
        原来只有点了轨道才会 set_active —— 实际上「刷课时」还有别的入口
        （页头按钮、代码里的 switchTo、以后的快捷键），任何一条都不能让
        轨道状态和真实页面脱节。所以把同步放进 switchTo 本身。
        """
        super().switchTo(interface)
        self._sync_rail_active(interface)
        # 工作台在别的页上时是隐藏的，隐藏期间它的卡片宽度不会跟着窗口更新，
        # 于是在设置页把窗口放大再切回来，任务工具条会停在旧的「独立一行」档位
        # （实测 1330 宽下仍不收回标题行，任务卡白占 38px 高）。切回来先重排一次。
        if interface is getattr(self, "workbench", None):
            self.after(0, self._relayout_workbench)

    def _sync_rail_active(self, interface=None):
        """把左轨选中态对齐到当前页（找不到对应项就整条清空）。"""
        rail = getattr(self, "rail", None)
        if rail is None:
            return
        page = interface if interface is not None else self.stackedWidget.currentWidget()
        key = page.objectName() if page is not None else ""
        try:
            rail.set_active(key)
        except Exception:
            pass

    def _on_rail_route(self, route_key: str):
        """图标轨点了哪一项就切到哪一页；找不到就什么都不做。"""
        for page in (self.workbench, self.boost_page, self.settings_page):
            if page is not None and page.objectName() == route_key:
                try:
                    self.switchTo(page)
                except Exception:
                    pass
                return

    def _on_profile_changed(self, group_id: str, path: str):
        """设置页里切了 / 新建 / 复制 / 删除了配置组（3.9.36）。

        本进程从现在起按这一组走：bot.group_id 决定重启命令行要不要带
        --profile、带哪一组；bot.config_path 决定刷课时页读写哪个文件。
        两个都改掉，「保存并重启」才会落到新组，而不是回到默认组。
        """
        group_id = str(group_id or "").strip()
        path = str(path or "").strip()
        if not group_id:
            return
        try:
            if getattr(self, "bot", None) is not None:
                self.bot.group_id = group_id
                if path:
                    self.bot.config_path = path
        except Exception:
            pass
        boost = getattr(self, "boost_page", None)
        if boost is not None and path:
            try:
                boost._config_path = path
                boost.reload()
            except Exception:
                pass
        name = ""
        try:
            from ui import profiles as ui_profiles
            name = (ui_profiles.get_group(group_id) or {}).get("name", "")
        except Exception:
            name = ""
        self._emit("已切换到配置组「%s」；点「保存并重启」会按这一组重新登录"
                   % (name or group_id))

    def _on_config_saved(self, data: Dict):
        """设置页保存后刷新界面上受影响的几处显示；运行中的任务仍用旧配置。"""
        self._refresh_identity(data)
        if "debug_mode" in data:
            want = bool(data.get("debug_mode"))
            if self.debug_switch.isChecked() != want:
                self.debug_switch.blockSignals(True)
                self.debug_switch.setChecked(want)
                self.debug_switch.blockSignals(False)
            self._globals["DEBUG_MODE"] = want
        self._emit("配置已保存（账号 / 模型 / 调试开关已刷新显示），重启软件后完全生效")

    def _on_restart_requested(self):
        """设置页点了「保存并重启」：配置已经落盘，这里只负责换一个进程。"""
        scanning = getattr(self, "working", None) is not None and self.working.isVisible()
        busy = self._auto_running or self._quick_running or self._boost_running or scanning
        if busy:
            dlg = ConfirmDialog(
                self, "重启会中断当前任务",
                "现在还有任务在跑，重启会直接中断它并关闭浏览器。配置已经保存好了，"
                "确定现在就重启吗？",
                yes_text="仍然重启", cancel_text="稍后手动重启", danger=True)
            if not dlg.exec():
                return
        if self.start_restart_with_animation():
            self._emit("配置已保存，正在重启软件…")

    @staticmethod
    def _launch_command(group_id: str = ""):
        """拼出重新拉起自己的命令行：打包成 exe 与直接跑 py 两种情况。

        3.9.33（Moon）：重启必须沿用同一个配置组，否则「保存并重启」之后
        会跳回默认组、用别的账号密码重新登录。group_id 为空时保持老行为。

        3.9.62（用户 m00500）：继承下来的 argv 里可能已经有 --profile 老组，
        必须先剔掉再追加，否则命令行里会出现两个 --profile，而解析只认第一个
        —— 换组后重启会回到「第一次重启时那一组」。
        """
        extra = []
        if group_id:
            extra = ["--profile", str(group_id)]
        if getattr(sys, "frozen", False):
            return [sys.executable] + _strip_profile_args(sys.argv[1:]) + extra
        script = os.path.abspath(sys.argv[0]) if sys.argv and sys.argv[0] else ""
        if not script or not script.lower().endswith(".py"):
            # 从解释器交互式启动时拿不到脚本名，退回项目里的主程序
            root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            script = os.path.join(root, "UnipusAI_Helper.py")
        args = [a for a in _strip_profile_args(sys.argv[1:]) if a != "--skip-check"]
        # 环境在第一次启动时已经验过，重启直接跳过检查，免得白等一遍
        return [sys.executable, script, "--skip-check"] + args + extra

    def start_restart_with_animation(self) -> bool:
        """「保存并重启」的动画版：先转圈收资源，再报「稍后自动重启」，最后退出（3.9.23）。

        原来走 restart_application() 是同步的：点完按钮界面立刻定住几秒，
        然后窗口直接消失，用户完全看不出软件在干活。现在改成和「安全退出」
        同一套做法——主线程只负责转圈和报进度，关浏览器 / 结束驱动 / 清临时
        目录放到后台线程，收完再拉起新进程，并留一段「本窗口稍后自动关闭」
        的提示，避免突然消失。
        """
        if self._closing:
            return False
        self._closing = True
        self._restart_done = False
        self._restart_aborted = False
        try:
            self._set_busy(False)
        except Exception:
            pass
        self._set_status("重启中", "配置已保存，正在关闭浏览器并重新启动…", theme.WARNING)
        overlay = getattr(self, "working", None)
        if overlay is not None:
            try:
                overlay.start("正在重启软件",
                              "配置已保存，正在关闭浏览器…",
                              cancellable=False)
            except Exception:
                pass
        self._emit("正在重启：关闭浏览器 -> 结束驱动进程 -> 清理临时目录 -> 拉起新窗口")
        try:
            threading.Thread(target=self._restart_worker, name="SafeRestart",
                             daemon=True).start()
        except Exception as exc:
            # 起不了线程就退回同步重启，至少别把用户卡在这儿
            self._emit(f"启动重启线程失败: {str(exc)[:100]}，改用同步重启")
            self._closing = False
            return self.restart_application()
        self.after(self.RESTART_TIMEOUT_MS, self._restart_watchdog)
        return True

    def _restart_worker(self):
        """后台收资源；收完回到主线程拉起新进程（3.9.23）。"""
        def on_step(text):
            try:
                self.after(0, lambda t=text: self._restart_step(t))
            except Exception:
                pass

        note = ""
        try:
            shutdown_mod.SafeShutdown(
                driver=getattr(self, "driver", None),
                bot=getattr(self, "bot", None),
                on_step=on_step,
                # 重启要快：只清本次会话的临时 profile，不扫历史残留
                sweep_stale=False).run()
        except Exception as exc:
            note = f"清理有异常({str(exc)[:60]})，仍然重启"
        try:
            self.after(0, lambda n=note: self._restart_launch(n))
        except Exception:
            pass

    def _restart_step(self, text):
        overlay = getattr(self, "working", None)
        if overlay is not None:
            try:
                overlay.set_hint(text)
            except RuntimeError:
                pass

    def _restart_launch(self, note: str = ""):
        """资源收完了：拉起新进程，再留几秒「稍后自动关闭」的提示（3.9.23）。"""
        if getattr(self, "_restart_done", False):
            return
        self._restart_done = True
        overlay = getattr(self, "working", None)
        if overlay is not None:
            try:
                overlay.set_title("正在重新启动")
                overlay.set_hint((note + "；" if note else "")
                                 + "新窗口马上就会打开，这个窗口稍后自动关闭，不用手动操作。")
            except RuntimeError:
                pass
        self._emit("资源已释放，正在拉起新窗口…")
        if not self._spawn_new_process():
            # 拉不起来就别关自己，否则用户面对的是一个空桌面。
            # 这里置 _restart_aborted 是为了让 20 秒看门狗别再来一次。
            self._restart_aborted = True
            self._restart_done = False
            self._closing = False
            if overlay is not None:
                try:
                    overlay.finish()
                except RuntimeError:
                    pass
            self._set_status("就绪", "重启失败，软件仍在运行", theme.DANGER)
            return
        self._restart_countdown(self.RESTART_DWELL_TICKS)

    def _restart_countdown(self, left: int):
        """最后几拍：报「N 秒后自动关闭」，然后才真的退出（3.9.23）。"""
        overlay = getattr(self, "working", None)
        if overlay is not None:
            try:
                if left <= 0:
                    overlay.set_hint("正在关闭本窗口…新窗口会自动出现，请稍候。")
                else:
                    overlay.set_hint("新窗口正在打开，这个窗口 %d 秒后自动关闭…" % left)
            except RuntimeError:
                pass
        if left <= 0:
            self._emit("配置已保存，本次窗口关闭，稍后会自动启动新窗口")
            QApplication.quit()
            return
        self.after(self.RESTART_DWELL_MS, lambda: self._restart_countdown(left - 1))

    def _restart_watchdog(self):
        """兜底：收资源卡住（驱动不响应）也不许把用户挂在遮罩上（3.9.23）。"""
        if getattr(self, "_restart_done", False) or getattr(self, "_restart_aborted", False):
            return
        self._restart_done = True
        self._emit("重启超时，跳过剩余清理直接重启（临时目录可稍后手动删除）")
        self._closing = False
        self.restart_application()

    def _spawn_new_process(self) -> bool:
        """拉起自己的新进程。成功返回 True；失败只报错，不退出当前进程。"""
        work_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        cmd = self._launch_command(self._group_id())
        try:
            # 从终端启动时保留输出，双击 / 无控制台时丢弃，避免子进程往已关闭的管道里写
            inherit = bool(getattr(sys.stdout, "isatty", lambda: False)())
            sink = dict(stdout=None, stderr=None) if inherit else dict(
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.Popen(cmd, cwd=work_dir, close_fds=True, **sink)
            return True
        except Exception as exc:
            # 拉不起来就别把自己关了，否则用户面对的是一个空桌面
            self._emit(f"重启失败: {str(exc)[:120]}，请手动关闭后重新打开")
            toast(self, "error", "重启失败", f"{str(exc)[:80]}，请手动重新打开软件。")
            return False

    def restart_application(self) -> bool:
        """关掉浏览器 -> 起一个新进程 -> 退出自己。返回是否成功拉起新进程。"""
        if self._closing:
            return False
        work_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        cmd = self._launch_command(self._group_id())
        self._closing = True
        self._set_status("重启中", "配置已保存，正在重新启动软件…", theme.WARNING)
        # 重启也算一次完整退场：旧浏览器 / 驱动 / 临时 profile 一起收掉，
        # 否则每重启一次就在 %TEMP% 里多留一个 ucampus_* 目录。
        # sweep_stale=False：只清本次会话建的，不扫历史残留（重启要快）。
        try:
            shutdown_mod.SafeShutdown(
                driver=getattr(self, "driver", None),
                bot=getattr(self, "bot", None),
                sweep_stale=False).run()
        except Exception:
            try:
                self.driver.quit()
            except Exception:
                pass
        try:
            # 从终端启动时保留输出，双击 / 无控制台时丢弃，避免子进程往已关闭的管道里写
            inherit = bool(getattr(sys.stdout, "isatty", lambda: False)())
            sink = dict(stdout=None, stderr=None) if inherit else dict(
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.Popen(cmd, cwd=work_dir, close_fds=True, **sink)
        except Exception as exc:
            # 拉不起来就别把自己关了，否则用户面对的是一个空桌面
            self._closing = False
            self._emit(f"重启失败: {str(exc)[:120]}，请手动关闭后重新打开")
            toast(self, "error", "重启失败", f"{str(exc)[:80]}，请手动重新打开软件。")
            return False
        QApplication.quit()
        return True

    def _refresh_identity(self, data: Dict = None):
        data = data or {}
        username = data.get("username") or getattr(self.bot.config, "username", "")
        model = data.get("model") or getattr(self.bot.config, "model", "")
        if hasattr(self, "account_value"):
            self.account_value.value_label.setText(self._mask_account(username))
            self.account_value.value_label.setToolTip(self._mask_account(username))
        if hasattr(self, "model_value"):
            self.model_value.value_label.setText(model or "-")
            self.model_value.value_label.setToolTip(model or "-")

    def _elided_label(self, text, size=14, color=None, weight=400, min_width=90):
        """和 _label 同一套字号/颜色托管，只是最小宽度可以压、超出画省略号。"""
        label = _ElidedLabel(text, min_width=int(round(min_width * self.font_scale)))
        color = color or theme.TEXT_DEFAULT
        tone = ("primary" if color.lower() in (theme.TEXT_DEFAULT.lower(), theme.TEXT_PRIMARY.lower(),
                                    theme.TEXT_STRONG.lower()) else "secondary")
        label.setProperty("tone", tone)
        label.setProperty("fontSize", size)
        label.setProperty("fontWeight", weight)
        self._labels.append(label)
        self._style_label(label)
        return label

    def _label(self, text, size=14, color=None, weight=400):
        label = QLabel(text)
        color = color or theme.TEXT_DEFAULT
        tone = ("primary" if color.lower() in (theme.TEXT_DEFAULT.lower(), theme.TEXT_PRIMARY.lower(),
                                    theme.TEXT_STRONG.lower()) else "secondary")
        label.setProperty("tone", tone)
        label.setProperty("fontSize", size)
        label.setProperty("fontWeight", weight)
        self._labels.append(label)
        self._style_label(label)
        return label

    def _style_label(self, label):
        kind = label.property("labelKind")
        if kind == "taskStatus":
            self._style_task_status(label)
            return
        if kind == "groupHeader":
            self._style_group_header(label)
            return
        if kind == "sectionHeader":
            self._style_section_header(label)
            return
        tone = label.property("tone") or "primary"
        size = (label.property("fontSize") or 14) * self.font_scale
        weight = label.property("fontWeight") or 400
        color = theme.TEXT_PRIMARY if tone == "primary" else theme.TEXT_SECONDARY
        label.setStyleSheet(theme.label_qss(size, weight, color))

    def _log_text_px(self) -> int:
        """日志正文字号：夹在「正在处理选中任务」与「扫描任务列表」之间（用户 m01523）。

        状态文字是 13 基准（渲染 15px），工具条按钮是 13.5 基准（渲染 14px），
        用户要求「和状态文字差不多、比它大一点点、比按钮小一点点」，取 13 基准。
        """
        return max(12, int(round(13 * self.font_scale)))

    def _style_log_area(self, area):
        """日志正文：等宽字体，比页面正文小一档（用户 m00818 / m01523）。

        全局 QSS 里 TextEdit 是 13.5×1.3×scale ≈ 20px，一行只放得下三十来个
        汉字，平台那种长句会反复折行。这里单独给本控件设样式，不影响其它
        TextEdit（日志卡标题「日志」仍是原来的 18px，不动）。

        选择器必须带对象名：只写 TextEdit 与全局 QSS 里那条同权重，
        后应用的全局表会把 font-size 盖回去（实测日志一直是 20px）。
        """
        if area is None:
            return
        size = self._log_text_px()
        area.setObjectName("logArea")
        area.setStyleSheet(
            "QTextEdit#logArea { background: %s; border: 1px solid %s;"
            " border-radius: %dpx; color: %s; font-family: %s; font-size: %dpx;"
            " padding: 6px 4px; }"
            "QTextEdit#logArea:focus { border: 1px solid %s; }"
            % (theme.PALETTE["log"], theme.PALETTE["log_border"],
               theme.RADIUS["sm"], theme.TEXT_BODY, theme.FONT_MONO, size,
               theme.ACCENT))
        # 文档默认字体也钉一遍：QSS 只管控件，落进文档的字符走文档字体，
        # 不设的话富文本回填会退回库默认。
        doc_font = QFont(theme.FONT_MONO)
        doc_font.setPixelSize(size)
        doc_font.setStyleHint(QFont.Monospace)
        area.document().setDefaultFont(doc_font)

    def _relayout_workbench(self):
        """工作台重新可见时按真实尺寸重排一遍（隐藏期间宽度是旧的）。"""
        self._layout_task_bar()
        self._layout_empty_state()

    def _layout_task_bar(self):
        """任务工具条：宽窗与「任务清单」同行，窄窗自动退回独立一行。

        用户 m01957 要求工具条挪到与标题同行（默认 1330 宽下成立）。但工具条
        最小宽度约 605px，最小窗口 1000 时卡片只剩 623px 内宽 587px，硬挤会把
        「仅未完成必修」截成「仅完成必」。所以这里按实际可用宽度二选一：
        放得进就同行，放不进就退回标题下方自己一行——两种状态下都不裁字。
        """
        bar = getattr(self, "task_bar", None)
        card = getattr(self, "tasks_card", None)
        if bar is None or card is None:
            return
        row = getattr(card, "title_row", None)
        body = getattr(card, "body_layout", None)
        if row is None or body is None:
            return
        inner = card.width() - 36               # _panel_card 左右各 18px 内边距
        gap = int(round(12 * self.font_scale))
        need = (bar.minimumSizeHint().width()
                + card.title_label.sizeHint().width() + gap + 8)
        inline = need <= inner
        if inline == getattr(self, "_task_bar_inline", None):
            self._layout_empty_state()
            return
        self._task_bar_inline = inline
        # 筛框在窄窗只剩 100px 上下，占位文案「筛选任务」放不下就被 Qt 截成「…」，
        # 看着像控件坏了。退回独立一行时干脆不给占位文案——放大镜图标本身就是
        # 「搜索」的意思，点进去输入时也照样能用。
        try:
            self.task_search.setPlaceholderText("筛选任务" if inline else "")
        except RuntimeError:
            pass
        if inline:
            body.removeWidget(bar)
            row.setSpacing(gap)
            row.addWidget(bar, 1)
        else:
            row.removeWidget(bar)
            body.insertWidget(0, bar)
        bar.show()
        self._layout_empty_state()

    # 完整空状态（图标 52 + 短线 4 + 标题 + 两行提示 + 按钮 + 间距）在
    # font_scale 1.15 下实测要 217px，换成基准缩放约 189px。
    _EMPTY_STATE_FULL_H = 189

    def _layout_empty_state(self):
        """空状态按任务滚动的实际可用高度二选一：完整档 / 紧凑档。

        1000×660 是允许的最小窗口，这时任务卡只有 238px：卡片标题 + 工具条
        占掉约 118px，任务滚动区只剩 120px，而完整空状态要 217px——硬塞的
        结果就是标题「还没有扫描到课程任务」被切成半行（批 6 截图）。紧凑档
        只留标题与「扫描任务列表」按钮：这个高度下用户要的就是「点哪里」，
        图标与细则让位，功能一个不少。
        """
        state = getattr(self, "empty_state", None)
        scroll = getattr(self, "task_scroll", None)
        if state is None or scroll is None:
            return
        try:
            avail = scroll.viewport().height()
        except RuntimeError:
            return
        need = int(round(self._EMPTY_STATE_FULL_H * self.font_scale))
        try:
            state.set_compact(avail < need)
        except RuntimeError:
            # 空态刚被 _restore_empty_state 换掉，旧 C++ 对象已释放
            pass

    def _attach_title_row(self, card, right_widget, grow=False):
        """把卡片标题与右侧控件放进同一行，替换掉原来独占一行的标题。

        用户 m01957（任务清单工具条）/ m00818（日志过滤器）都要求「和标题同行」。
        原来各自在调用点手工 itemAt(0).widget() 取标题再重排，两处写法容易漂，
        统一收在这里：标题留在最左，right_widget 接在后面。
        grow=True 时让 right_widget 吃掉剩余宽度（工具条内部自带弹簧，能把
        「只看计分」顶到卡片右缘）；否则先垫一个弹簧再放控件，控件贴右。
        """
        outer = card.layout()
        title = getattr(card, "title_label", None)
        if outer is None or title is None or right_widget is None:
            return None
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(0)
        outer.removeWidget(title)
        row.addWidget(title, 0, Qt.AlignVCenter)
        if grow:
            # 间距走布局而不是 addSpacing：窄窗退回独立一行时这一项要能干净移除，
            # 留一个孤儿 spacer 会让标题右侧多出 12px 空档。
            row.setSpacing(int(round(12 * self.font_scale)))
            row.addWidget(right_widget, 1)
        else:
            row.addStretch(1)
            row.addWidget(right_widget, 0, Qt.AlignVCenter)
        outer.insertLayout(0, row)
        card.title_row = row
        return row

    def _panel_card(self, title):
        card = CardWidget()
        card.setObjectName("panelCard")
        self._panel_cards.append(card)
        outer = QVBoxLayout(card)
        outer.setContentsMargins(18, 16, 18, 18)
        outer.setSpacing(10)
        # 标题控件的引用留下来：任务卡 / 日志卡要把自己的工具条挂到标题同一行
        # （用户 m01957 / m00818），取 itemAt(0).widget() 太脆。
        title_label = self._label(title, 18, theme.TEXT_PRIMARY, 700)
        outer.addWidget(title_label)
        body = QVBoxLayout()
        body.setSpacing(8)
        outer.addLayout(body, 1)
        card.body_layout = body
        card.title_label = title_label
        return card

    def _status_pill(self, text, color):
        """状态胶囊：高度固定成与页头按钮同高（32×scale），不再被布局拉伸。"""
        frame = QFrame()
        frame.setObjectName("statusPill")
        frame.setFixedHeight(max(26, int(round(32 * self.font_scale))))
        # 本控件级样式：窗口级 QSS 的 QFrame#statusPill 在这条父链上不生效
        # （实测胶囊底色一直没画出来），写在自己身上才可靠。
        frame.setStyleSheet(
            "QFrame#statusPill { background: %s; border: 1px solid %s;"
            " border-radius: %dpx; }"
            % (theme.PALETTE["pill_bg"], theme.PALETTE["pill_border"],
               theme.RADIUS["sm"]))
        layout = QHBoxLayout(frame)
        layout.setContentsMargins(int(round(12 * self.font_scale)), 0,
                                  int(round(12 * self.font_scale)), 0)
        layout.setSpacing(8)
        dot = QFrame()
        dot.setFixedSize(9, 9)
        dot.setStyleSheet(f"background: {color}; border-radius: 4px;")
        self.status_dot = dot
        self.status_text = self._label(text, 14, theme.TEXT_STRONG, 700)
        layout.addWidget(dot)
        layout.addWidget(self.status_text)
        return frame

    def _set_status(self, text, detail=None, color=None):
        color = color or theme.ACCENT
        self.status_text.setText(text)
        self.status_dot.setStyleSheet(f"background: {color}; border-radius: 4px;")
        if detail is not None:
            self.status_label.setText(detail)
            # 限高两行后长句会被裁，全文挂 tooltip 备查
            self.status_label.setToolTip(detail)

    @staticmethod
    def _mask_account(value: str) -> str:
        """账号脱敏：只显示前三后四，中间用 * 代替（13800000000 → 138****0000）。"""
        text = (value or "").strip()
        if not text:
            return "-"
        if len(text) <= 7:
            return text[0] + "*" * max(1, len(text) - 1)
        return f"{text[:3]}{'*' * (len(text) - 7)}{text[-4:]}"

    def _browser_caption(self) -> str:
        """概览里「浏览器」一行：形如「Microsoft Edge 1400×900」。"""
        try:
            choice = getattr(self.bot.config, "browser", "auto")
        except Exception:
            choice = "auto"
        try:
            name = browser_mod.display_name(browser_mod.resolve_choice(choice))
        except Exception:
            name = "Microsoft Edge"
        return "%s 1400×900" % name

    def _metric(self, label, value):
        box = _MetricBox()
        # 窗口变矮时布局会把 metric 压到只剩几像素，文字直接被裁掉；
        # 给一个下限高度，宁可让下面的 addStretch 先让位
        box.setFixedHeight(int(round(28 * self.font_scale)))
        box.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self._metric_boxes.append(box)
        # 三块竖排成一列（用户 2026-11-20 的要求）之后，如果每块内部还是
        # 「值在上、标签在下」，三块就要吃 180px，控制卡在默认窗口里装不下、
        # 得上下拉。改成「标签在左、值在右」的单行式：同样是一列三块，
        # 高度压到 32px×3，一屏刚好放得下全部按钮。
        layout = QHBoxLayout(box)
        layout.setContentsMargins(12, 4, 12, 4)
        layout.setSpacing(8)
        label_widget = self._label(label, 12, theme.TEXT_MUTED)
        layout.addWidget(label_widget, 0)
        value_label = self._label(str(value), 14, theme.TEXT_PRIMARY, 700)
        # 模型名可能是 workerbuddy-ai/hy4flash-free 这种长串，原来会按文本宽度
        # 撑开 295px，把三块小卡一起推到卡片外，控制面板就出了横向滚动条、
        # 右侧按钮被切掉。这里允许压缩 + 省略号，全文挂 tooltip。
        value_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        value_label.setMinimumWidth(0)
        value_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        value_label.setToolTip(str(value))
        layout.addWidget(value_label, 1)
        box.value_label = value_label
        return box

    def _empty_state(self):
        self.empty_state = EmptyState(
            "还没有扫描到课程任务",
            "登录后点「扫描任务列表」，或先进入某个课程页再点「扫描当前单元」。",
            scale=self.font_scale, icon_text="U", action_text="扫描任务列表")
        # 空状态最该回答的是「现在点哪里」——按钮直接接扫描，不必回页头找。
        self.empty_state.actionClicked.connect(self._scan_from_empty_state)
        return self.empty_state

    def _apply_theme(self):
        palette = theme.PALETTE
        setTheme(Theme.DARK)
        # 3.9.49：把 qfluentwidgets 自己的主题色也换成琥珀——
        # PrimaryPushButton / SwitchButton / 滚动条 / SegmentedWidget 用的是库内
        # themeColor()，不设的话它们会保持默认蓝，和我们的主色打架。
        try:
            setThemeColor(theme.ACCENT)
        except Exception:
            pass

        self.setBackgroundColor(QColor(palette["bg"]))
        self.setCustomBackgroundColor(QColor(palette["bg"]), QColor(palette["bg"]))
        self.stackedWidget.setStyleSheet(f"background: {palette['bg']}; border: none;")
        self.workbench.setStyleSheet(f"QWidget#workbench {{ background: {palette['bg']}; }}")
        self.setStyleSheet(theme.build_qss(self.font_scale))
        for card in self._panel_cards:
            card.setStyleSheet(
                f"CardWidget#panelCard {{ background: {palette['panel']};"
                f" border: 1px solid {palette['panel_border']};"
                f" border-radius: {theme.RADIUS['lg']}px; }}")
        for box in self._metric_boxes:
            box.setStyleSheet(
                f"background: {palette['metric']}; border-radius: {theme.RADIUS['sm']}px;")
        for label in self._labels:
            self._style_label(label)
        # 日志正文必须放在最后重刷：上面 setTheme() / setThemeColor() 会触发
        # qfluentwidgets 的 FluentStyleSheet.updateStyleSheet()，把每个已注册
        # TextEdit 的样式表整体换回库模板（1356 字节那一大段），我们写的
        # 字号就没了。实测顺序：_build_ui 里设 15px → setTheme 后变 20px。
        self._style_log_area(getattr(self, "log_area", None))
        for item in self._tab_widget_items:
            badge = item.get("badge")
            if badge is not None:
                self._style_task_badge(badge)
        # 批 2：署名与版本号搬进左侧导航栏（NavRail），不再吃顶栏的 metric 底色，
        # 否则 rail 底部那两行会被 padding 推出边界。
        self._apply_top_layout()

    # ------------------------------------------------------------ 顶栏自适应
    # 1080 宽 + 左侧导航展开 220 时，顶栏只剩八百来像素，标题 / 版本 / 作者 /
    # 仓库 / 状态 / 调试 / 退出挤在一行会被裁掉。这里按实际需要的宽度逐级收起
    # 「可省略的说明文字 + 仓库按钮」，功能一个不减：状态胶囊、调试开关、退出按钮
    # 与作者署名永远都在，只是先让出冗余的文字。
    #
    # 收起顺序的取舍（署名 author 永不移除，用户明确要求保留）：
    #   1. debug_caption —— 「调试模式」四个字，右边紧跟着开关和 Off 字样，
    #      意思已经表达完整，是重复信息；
    #   2. version —— 排在最后，因为版本号是真有用（报问题时要看它）。
    # 3.9.49 起「GitHub 仓库」按钮已按用户要求删除，不在收起名单里了。
    # 窄窗时按这个顺序一级一级收：先让「调试模式」四个字走（开关还在），
    # 再收版本号与署名。署名是用户明确要求「任何时候都保留」的，
    # 所以排最后，且只有在 1000px 最小档都放不下时才真的收。
    TOP_COMPACT_ORDER = ("debug_caption", "version", "author")
    TOP_COMPACT_SLACK = 6

    @staticmethod
    def _top_refresh(top):
        layout = top.layout()
        if layout is None:
            return
        try:
            layout.invalidate()
            layout.activate()
        except Exception:
            pass
        top.updateGeometry()

    @staticmethod
    def _top_width_hint(top) -> int:
        """当前可见元素需要的宽度。

        不能直接用 QBoxLayout.sizeHint()：它会缓存，隐藏一个控件之后仍然返回
        隐藏前的值，于是「还放得下」的判断永远成立，一级都收不掉。
        这里按 item 逐个累加，只算可见的控件和可见的弹簧。
        """
        layout = top.layout()
        if layout is None:
            return top.sizeHint().width()
        widths = []
        for index in range(layout.count()):
            item = layout.itemAt(index)
            if item is None:
                continue
            widget = item.widget()
            if widget is not None:
                # 用 isHidden() 而不是 isVisible()：后者要等窗口真显示出来才为真，
                # 复原可见性后的那一轮会全部判成「不可见」，需求被算小，
                # 于是顶栏以为放得下、一级都不收，实际却溢出。
                if widget.isHidden():
                    continue
                widths.append(widget.sizeHint().width())
                continue
            # 布局项：顶栏第一个 item 就是「标题 + 摘要」这个 QVBoxLayout。
            # 漏掉它等于把摘要的 195px 当成 0（批 6 实测：真实需求 1002，
            # 这里只报 797），于是「放得下」永远成立、一级都收不掉，
            # 结果摘要被压成「还没有任务：先扫」、署名被压成「optimized by Mo」。
            # 用 minimumSize() 而不是 sizeHint()：嵌套布局里可能有像页头摘要
            # 那样「可以让位」的控件。按自然宽度算会把需求算大，于是继续把
            # 版本号和署名一级级收掉；按最小宽度算，收掉「调试模式」这四个字
            # 之后就能停下，署名与版本号得以保留（用户 m00502 的硬要求）。
            nested = item.layout()
            if nested is not None:
                widths.append(nested.minimumSize().width())
                continue
            spacer = item.spacerItem()
            if spacer is not None:
                widths.append(spacer.sizeHint().width())
        margins = layout.contentsMargins()
        total = margins.left() + margins.right()
        total += sum(widths)
        if len(widths) > 1:
            total += layout.spacing() * (len(widths) - 1)
        return total

    def _top_optional_widgets(self):
        # 批 2 版本号与署名挂在轨道上、不参与收起；用户 m00502 把它们挪回页头，
        # 于是重新进收起名单（顺序见 TOP_COMPACT_ORDER）。
        return {
            "debug_caption": getattr(self, "debug_caption", None),
            "version": getattr(self, "version_label", None),
            "author": getattr(self, "author_label", None),
        }

    def _apply_top_layout(self):
        top = getattr(self, "_top_strip", None)
        if top is None or getattr(self, "_top_busy", False):
            return
        available = top.width()
        if available <= 1:
            return
        optional = self._top_optional_widgets()
        self._top_busy = True
        try:
            # 署名在 rail 底部，本来就不参与收起（批 2 起不再需要每轮强制显示）
            for widget in optional.values():
                if widget is not None and not widget.isVisible():
                    widget.setVisible(True)
            hidden = []
            for key in self.TOP_COMPACT_ORDER:
                widget = optional.get(key)
                if widget is None:
                    continue
                if self._top_width_hint(top) + self.TOP_COMPACT_SLACK <= available:
                    break
                widget.setVisible(False)
                hidden.append(key)
                # setVisible 之后 QLayout 不会立刻重算 sizeHint，不手动刷新
                # 就会以为「还放得下」，于是一级都不收
                self._top_refresh(top)
            self._top_compact = hidden
        finally:
            self._top_busy = False

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # 布局要等这一轮事件处理完才稳定，直接读 sizeHint 会拿到旧值
        self.after(0, self._apply_top_layout)
        self.after(0, self._layout_task_bar)
        self.after(0, self._layout_empty_state)

    def eventFilter(self, obj, event):
        # 顶栏自身宽度变了（窗口缩放、导航展开/收起）都重算一次收起档位
        if obj is getattr(self, "_top_strip", None) and event.type() == QEvent.Resize:
            self.after(0, self._apply_top_layout)
            return super().eventFilter(obj, event)
        # 任务滚动区的可视高度才是空态真正的可用空间：窗口 resizeEvent 里读它
        # 常常是切页瞬间的旧值（1330 宽被误判成紧凑档就是这个），改成盯 viewport。
        scroll = getattr(self, "task_scroll", None)
        if (scroll is not None and obj is scroll.viewport()
                and event.type() == QEvent.Resize):
            self.after(0, self._layout_empty_state)
            return super().eventFilter(obj, event)
        if obj is getattr(self, "tasks_card", None) and event.type() == QEvent.Resize:
            self.after(0, self._layout_task_bar)
        return super().eventFilter(obj, event)

    def _refresh_selection_ui(self):
        """勾选集合变了：刷新「处理选中任务 (N)」与控制卡里的已选计数。"""
        try:
            self.btn_auto.setText(f"处理选中任务 ({len(self._selected_tab_keys)})")
        except RuntimeError:
            return
        self._update_task_stats()

    def _update_task_stats(self):
        total = len(self._all_tabs)
        selected = len(self._selected_tab_keys)
        self.selected_label.value_label.setText(f"{selected} / {total}")
        if self._auto_running:
            self.task_value.value_label.setText(str(self._auto_total))
        else:
            self.task_value.value_label.setText(str(selected))
        # 批 2 新增的三处：页头摘要（已完成 / 总数）与「已完成」大数字卡。
        counts = self.store.counts()
        done = counts["done"]
        if total:
            percent = int(round(done * 100.0 / total))
            self.progress_value.setText(str(done))
            self.progress_total.setText("/ %d" % total)
            self.progress_bar.setMaximum(max(1, total))
            self.progress_bar.setValue(min(done, max(1, total)))
            self.progress_hint.setText(
                "完成度 %d%% · 剩余必修 %d 项" % (percent, counts["pending_count"]))
            self.head_summary.setText(
                "已完成 %d / %d · 必修 %d · 选修 %d"
                % (done, total, counts["compulsory"], counts["elective"]))
        else:
            self.progress_value.setText("0")
            self.progress_total.setText("/ 0")
            self.progress_bar.setMaximum(1)
            self.progress_bar.setValue(0)
            self.progress_hint.setText("完成度 0% · 剩余必修 0 项")
            self.head_summary.setText("还没有任务：先扫描任务列表")
        # 刷课时页有自己的「已选 N / M」与右列「已勾选任务」清单：
        # 勾选一变就同步，省得回工作台才知道勾了几个、勾了哪些。
        page = getattr(self, "boost_page", None)
        if page is not None:
            page.set_selection(selected, total)
            push = getattr(page, "set_picked_tasks", None)
            if push is not None:
                push(self._picked_task_names())
            push_units = getattr(page, "set_units", None)
            if push_units is not None:
                push_units(self._unit_options())
            push_selected = getattr(page, "set_selected_units", None)
            if push_selected is not None:
                full, partial = self._unit_selection_state()
                push_selected(full, partial)
            else:
                mark_unit = getattr(page, "set_active_unit", None)
                if mark_unit is not None:
                    mark_unit(self._single_selected_unit())

    def _picked_task_names(self):
        """按任务列表顺序取已勾选任务的显示名，供刷课时页右列展示。

        勾选集合是按 key 存的，这里用 _all_tabs 的顺序还原，用户看到的顺序
        与工作台任务清单一致；读不到名字的用 display 兜底。
        """
        keys = self._selected_tab_keys
        names = []
        for index, tab in enumerate(self._all_tabs):
            try:
                key = self._tab_key(index, tab)
            except Exception:
                continue
            if key not in keys:
                continue
            names.append(str(tab.get("display") or tab.get("l1_title") or "").strip()
                         or "（未命名任务）")
        return names

    def after(self, ms, callback):
        if threading.current_thread() is threading.main_thread():
            QTimer.singleShot(ms, callback)
        else:
            self._bridge.invoke.emit(lambda: QTimer.singleShot(ms, callback))

    def mainloop(self):
        self.show()
        return self._qt_app.exec_()

    def enable_scan_button(self):
        if hasattr(self, "btn_recheck_login"):
            self.btn_recheck_login.hide()
        self.btn_scan.setEnabled(True)
        self.btn_scan_unit.setEnabled(True)
        self.btn_quick.setEnabled(True)
        self._set_status("就绪", "登录完成，可以扫描任务列表或直接处理当前页面。", theme.SUCCESS)
        self._emit("\n" + "=" * 60)
        self._emit("系统就绪")
        self._emit("模式1: 点击[扫描任务列表] 或 [扫描当前单元] -> 勾选 -> 自动处理")
        self._emit("模式2: 手动翻到题目页 -> 点击[快速处理当前页]")
        try:
            winsound.MessageBeep()
        except Exception:
            pass

    def notify_login_failed(self, detail: str = ""):
        """登录没成功时给一条看得见的提示，而不是让界面停在「初始化中」。

        原来登录失败只在日志区留一行「登录执行流阻断」，状态胶囊一直挂在
        「初始化中，等待登录流程」，用户看不出该干什么。这里把状态和提示
        都点明：去浏览器里手动登录，成功后点「重新检测登录」。
        """
        self._set_status("未登录", "请在打开的浏览器里手动完成登录，然后点「重新检测登录」。", theme.DANGER)
        toast(self, "warning", "尚未登录",
              "请在浏览器窗口里手动完成登录；点「重新检测登录」可再检测一次。",
              duration=8000)
        for button in (self.btn_scan, self.btn_scan_unit, self.btn_quick):
            button.setEnabled(False)
        if hasattr(self, "btn_recheck_login"):
            self.btn_recheck_login.setEnabled(True)
            self.btn_recheck_login.show()
        text = (detail or "").strip()
        if text:
            self._emit(f"登录未完成：{text[:120]}")

    def _on_recheck_login_clicked(self):
        """手动重试登录检测：用户可能在浏览器里自己登好了，不必重开软件。"""
        button = getattr(self, "btn_recheck_login", None)
        if button is not None:
            button.setEnabled(False)
        self._set_status("检测中", "正在重新检测登录状态（有表单会直接替你点登录）...", theme.ACCENT)
        self._emit("\n正在重新检测登录状态...")
        threading.Thread(target=self._recheck_login_worker, daemon=True).start()

    def _login_state_ok(self, bot) -> bool:
        """只看登录态，不做任何导航（3.9.21 / m00809 第 2 条）。

        先问「浏览器里现在有没有可用会话」，有就绝不再 driver.get()——
        否则用户刚手登好、页面还没渲染完就被冲回登录页。
        """
        probe = getattr(bot, '_session_ready', None)
        if probe is not None:
            try:
                if probe(1.0):
                    return True
            except Exception:
                pass
        driver = getattr(bot, 'driver', None)
        if driver is None:
            return False
        try:
            return not bool(bot._login_required(driver))
        except Exception:
            return False

    def _recheck_login_worker(self):
        """「重新检测登录」：探登录态 → 有表单就直接点登录 → 再探 → 才走配置登录。

        3.9.32（用户 m01172）：原来的顺序是「探登录态 → 没登录就直接按配置重新
        填账号密码登录」。但用户自己已经把手输的账号、密码、验证码都填好了，
        只差最后一下「登录」——再让他回浏览器点一次太啰嗦。所以插一步：

        1. 先探登录态，已经登好就直接复用（原来就有）；
        2. 页面上有账号表单 → **替他点一次「登录」**，然后轮询登录态；
        3. 这一步没成，才退回原本按 config 填账号密码的完整登录流程。

        全程不填字段、不导航，绝不覆盖用户手输的内容。
        """
        bot = self.bot
        try:
            # 顺序反过来：先轮询登录态，确认没登录才走后面的登录动作。
            if self._login_state_ok(bot):
                self._emit(" 检测到浏览器里已经有登录态，直接复用，不再重新登录。")
                # 3.9.22：有会话不等于页面渲染好了。SSO 回落时地址带着一次性
                # ticket（/home?ticket=ST-...），ticket 被消费掉后 SPA 会一直卡在
                # 「加载中」骨架屏上，cookie 里的 jwt 却是好的。这里补上「去掉
                # ticket 并等首页真的渲染出来」，否则用户看到浏览器一直在转。
                ensure = getattr(bot, '_ensure_home_rendered', None)
                if ensure is not None:
                    try:
                        ensure(45.0)
                    except Exception:
                        pass
                self.after(0, self._on_recheck_login_ok)
                return

            # 3.9.32（m01172）：页面上已经有账号表单时，先替用户点一次「登录」。
            # 用户把账号密码验证码都填好了，只是不想再点一下；这一步不填字段、
            # 不导航，失败就退回下面按 config 的完整登录流程。
            submit = getattr(bot, 'try_submit_login_form', None)
            if submit is not None:
                try:
                    if submit():
                        self.after(0, self._on_recheck_login_ok)
                        return
                except Exception as exc:
                    self._emit(f"直接点登录异常（继续按配置登录）: {str(exc)[:100]}")

            ok = bool(bot._login())
        except Exception as exc:
            ok = False
            self._emit(f"重新检测登录异常: {str(exc)[:100]}")
        if ok:
            self.after(0, self._on_recheck_login_ok)
        else:
            detail = getattr(bot, '_login_last_error', '') or "重新检测仍未通过"
            self.after(0, lambda: self.notify_login_failed(detail))

    def _on_recheck_login_ok(self):
        button = getattr(self, "btn_recheck_login", None)
        if button is not None:
            button.setEnabled(True)
        toast(self, "success", "登录成功", "已确认登录态，可以扫描任务了。", duration=2600)
        self.enable_scan_button()

    def _emit(self, message):
        """GUI 日志与文件日志走同一个口子。

        原来 44 处只往 gui_log_queue 塞，日志文件里就缺了「找到 N 个 Unit」
        「发现 N 个任务」这些关键行，事后排查拿不到证据。
        """
        text = str(message)
        self.gui_log_queue.put(text)
        logger = self.logger
        if logger is not None:
            try:
                logger.info(text.strip())
            except Exception:
                pass

    def _set_busy(self, busy: bool):
        page = getattr(self, "boost_page", None)
        if page is not None:
            page.set_busy(busy)
        self.progress_ring.setVisible(busy)
        if busy:
            self.progress_ring.setRange(0, 0)
            self.progress_ring.resume()
        else:
            self.progress_ring.pause()
            self.progress_ring.setRange(0, 100)
            self.progress_ring.setValue(0)

    def _start_auto_progress(self, total: int):
        self._auto_total = total
        self.progress_ring.setVisible(True)
        self.progress_ring.pause()
        self.progress_ring.setRange(0, 100)
        self.progress_ring.setValue(0)
        self.selected_label.setText(f"进度 0 / {total}")
        self.task_value.value_label.setText(str(total))

    def _finish_auto_progress(self):
        self.progress_ring.setVisible(True)
        self.progress_ring.setRange(0, 100)
        self.progress_ring.setValue(100 if self._auto_total else 0)
        self.task_value.value_label.setText("0")
        self.selected_label.setText(f"进度 {self._auto_total} / {self._auto_total}")

    def _scan_from_empty_state(self):
        """空态里的「扫描任务列表」按钮。

        按钮在未登录 / 正在跑的时候必须给一句话，不能像原来那样
        直接转给 _on_scan_clicked —— 那里对 disabled 是静默 return，
        用户会觉得按钮没反应。
        """
        if not self.btn_scan.isEnabled():
            toast(self, "warning", "现在还不能扫描",
                  "请先在浏览器里完成登录；登录状态确认后再点这里。")
            return
        self._on_scan_clicked()

    def _on_scan_clicked(self):
        if not self.btn_scan.isEnabled():
            return
        self.btn_scan.setEnabled(False)
        self.btn_scan.setText("扫描中...")
        self.btn_scan_unit.setEnabled(False)
        self._set_status("扫描中", "正在扫描课程目录和章节任务。", theme.WARNING)
        self._set_busy(True)
        self._start_scan(False)

    def _on_scan_unit_clicked(self):
        if not self.btn_scan_unit.isEnabled():
            return
        self.btn_scan_unit.setEnabled(False)
        self.btn_scan_unit.setText("扫描中...")
        self.btn_scan.setEnabled(False)
        self._set_status("扫描当前单元", "只扫描当前已经打开的单元，不切换其它单元。", theme.WARNING)
        self._set_busy(True)
        self._start_scan(True)

    def _start_scan(self, current_unit_only: bool):
        self._scan_cancelled = False
        if getattr(self, "working", None) is not None:
            self.working.start(
                "正在扫描课程目录",
                "逐个单元读取任务列表，单元多的时候要等一会儿。中途可以点中止。"
                if not current_unit_only else "正在读取当前单元的任务列表。",
                cancellable=True)
        threading.Thread(target=self._scan_tabs_thread,
                         args=(current_unit_only,), daemon=True).start()

    def _stop_working(self):
        working = getattr(self, "working", None)
        if working is not None:
            working.finish()

    def _on_scan_cancel(self):
        self._scan_cancelled = True
        self._emit("已请求中止扫描，当前单元读完就停")

    def _scan_cancelled_done(self):
        """扫描被用户中止后的收尾：按钮复位，但状态说清是「已取消」不是失败。"""
        self._set_busy(False)
        self._stop_working()
        self.btn_scan.setEnabled(True)
        self.btn_scan.setText("扫描任务列表")
        self.btn_scan_unit.setEnabled(True)
        self.btn_scan_unit.setText("扫描当前单元")
        self._set_status("已取消", "扫描已中止，已读到的任务仍可用。", theme.WARNING)

    def _scan_tabs_thread(self, current_unit_only: bool = False):
        try:
            tabs = []
            course_tabs = self._scan_course_directory(current_unit_only=current_unit_only)
            if course_tabs:
                tabs = course_tabs
                self._emit(f"课程目录页发现 {len(tabs)} 个任务")
            elif not current_unit_only:
                level1 = self.solver._get_level1_tabs()
                if level1:
                    for l1_idx, l1_tab in enumerate(level1):
                        if not self.WebDriverHelper.safe_click(self.driver, l1_tab["element"]):
                            continue
                        time.sleep(1.2)
                        level2 = self.solver._get_level2_tabs()
                        if not level2:
                            tabs.append({"l1_idx": l1_idx, "l2_idx": -1, "l1_title": l1_tab["title"], "l2_title": "", "display": l1_tab["title"], "is_l2": False, "is_compulsory": True, "status": "unknown"})
                        else:
                            for l2_idx, l2_tab in enumerate(level2):
                                tabs.append({"l1_idx": l1_idx, "l2_idx": l2_idx, "l1_title": l1_tab["title"], "l2_title": l2_tab["title"], "display": f"  - {l2_tab['title']}", "is_l2": True, "is_compulsory": True, "status": "unknown"})
                    self._emit(f"章节内部页发现 {len(tabs)} 个任务")
            self._all_tabs = tabs
            self.after(0, self._stop_working)
            if self._scan_cancelled:
                # 中止时把已经读到的任务照常建出来，别让用户白等一场
                if tabs:
                    self._emit(f"扫描已中止，保留已读到的 {len(tabs)} 个任务")
                    self.after(0, lambda: self._build_tab_list_ui(
                        current_unit_only=current_unit_only))
                else:
                    self.after(0, self._scan_cancelled_done)
                return
            self.after(0, lambda: self._build_tab_list_ui(current_unit_only=current_unit_only))
        except Exception as e:
            self._emit(f"扫描失败: {str(e)[:80]}")
            if self.logger:
                self.logger.error(f"扫描异常: {e}", exc_info=True)
            self.after(0, self._stop_working)
            self.after(0, self._reset_scan_button)

    # 阶段 C：目录扫描与平台文本解析搬到 core/scanner.py，这里只留薄壳，
    # 让老的调用点（测试、外部脚本）继续能用。
    TASK_ITEM_SELECTOR = scanner.TASK_ITEM_SELECTOR
    READ_TASKS_JS = scanner.READ_TASKS_JS
    UNIT_LABEL_JS = scanner.UNIT_LABEL_JS
    READ_COURSE_NAME_JS = scanner.READ_COURSE_NAME_JS

    def _make_scanner(self):
        return scanner.CourseScanner(
            driver=self.driver,
            solver=self.solver,
            by=self.By,
            wait_cls=self.WebDriverWait,
            ec=self.EC,
            emit=self._emit,
            should_cancel=lambda: bool(getattr(self, "_scan_cancelled", False)),
            log_debug=(self.logger.debug if getattr(self, "logger", None) else None),
        )

    def _scan_course_directory(self, current_unit_only: bool = False):
        return self._make_scanner().scan_course_directory(current_unit_only=current_unit_only)

    def _clear_task_list(self):
        while self._tab_list_layout.count():
            item = self._tab_list_layout.takeAt(0)
            widget = item.widget()
            if widget:
                # 先脱离父级再 deleteLater，避免重新扫描时旧内容（含空状态提示）残留在列表上
                widget.setParent(None)
                widget.deleteLater()
        # 列表内的分组标题与状态胶囊由 _labels 托管样式，重建前先摘掉旧引用，
        # 否则切主题刷新样式时会访问到已销毁的控件
        alive = []
        for label in self._labels:
            try:
                if label.property("labelKind") is None:
                    alive.append(label)
            except RuntimeError:
                continue
        self._labels = alive

    def _restore_empty_state(self):
        """列表被清空后把空状态放回去（_clear_task_list 会把它摘掉）。"""
        if getattr(self, "empty_state", None) is not None:
            try:
                self.empty_state.setParent(None)
                self.empty_state.deleteLater()
            except RuntimeError:
                pass
        self._tab_list_layout.insertWidget(0, self._empty_state(), 1)
        # 新实例不继承上一份的紧凑状态，按当前可用高度重新定档
        self.after(0, self._layout_empty_state)

    def _build_tab_list_ui(self, current_unit_only: bool = False):
        self._set_busy(False)
        self._stop_working()
        if not self._all_tabs:
            self._emit("未扫描到任何 Tab")
            self._restore_empty_state()
            self._reset_scan_button()
            return

        self._clear_task_list()
        self._tab_widget_items = []
        self._section_items = []
        done_count = sum(1 for t in self._all_tabs if t.get("status") == "done")
        pending_compulsory = [
            i for i, t in enumerate(self._all_tabs)
            if t.get("is_compulsory", False) and t.get("status") != "done"
        ]
        if current_unit_only:
            self.store.set_selected({self._tab_key(i, self._all_tabs[i]) for i in pending_compulsory})
        else:
            self.store.set_selected({
                self._tab_key(i, tab)
                for i, tab in enumerate(self._all_tabs)
                if tab.get("is_compulsory", False) and tab.get("status") != "done"
            })
        compulsory_count = sum(1 for t in self._all_tabs if t.get("is_compulsory", False))
        self._emit(
            f"必修: {compulsory_count}, 选修: {len(self._all_tabs) - compulsory_count}, "
            f"已完成: {done_count}, 未完成必修: {len(pending_compulsory)}")

        groups = {}
        for i, tab in enumerate(self._all_tabs):
            unit_key = tab.get("unit_label") or "其他任务"
            groups.setdefault(unit_key, []).append(i)

        for unit_name, indices in groups.items():
            self._tab_list_layout.addWidget(self._build_unit_block(unit_name, indices))

        self._tab_list_layout.addStretch(1)
        self._refresh_grading_controls()
        self.btn_auto.setEnabled(True)
        self.btn_auto.setText(f"处理选中任务 ({len(self._selected_tab_keys)})")
        self.btn_scan.setEnabled(True)
        self.btn_scan.setText("扫描任务列表")
        self.btn_scan_unit.setEnabled(True)
        self.btn_scan_unit.setText("扫描当前单元")
        scope = "当前单元" if current_unit_only else "全部单元"
        self._set_status(
            "已扫描",
            f"范围：{scope}；发现 {len(self._all_tabs)} 个任务（已完成 {done_count}），"
            f"已勾选未完成必修 {len(self._selected_tab_keys)} 项。再次点击对应按钮可重新扫描。",
            theme.SUCCESS)
        self._emit(f"\n扫描完成（范围：{scope}），共 {len(self._all_tabs)} 个任务可供选择")
        self._update_task_stats()

    @staticmethod
    def _task_section_parts(tab: Dict):
        """把目录路径拆成层级标题：Unit preview / Quotation / Quotation -> [Unit preview, Quotation]。"""
        section = (tab.get("section") or tab.get("l2_title") or "").strip()
        parts = [part.strip() for part in section.split("/") if part.strip()]
        # 目录里的折叠标题经常重复（Quotation / Quotation），去重后层级更清爽
        parts = list(dict.fromkeys(parts))
        name = (tab.get("l1_title") or "").strip()
        if parts and name and parts[-1].lower() == name.lower():
            parts = parts[:-1]
        return parts

    @staticmethod
    def _node_indices(node) -> list:
        """收集一棵目录子树下的全部任务下标。"""
        found = list(node["tasks"])
        for child in node["children"].values():
            found.extend(FluentModernGUI._node_indices(child))
        return found

    def _indent(self, depth: int) -> int:
        return round(depth * 16 * self.font_scale)

    def _elide(self, text: str, indent: int = 0) -> str:
        fm = QFontMetrics(getFont(self._task_text_px(), QFont.Weight.Medium))
        viewport = self.task_scroll.viewport().width() if getattr(self, "task_scroll", None) else 0
        # 徽章 + 勾选框 + 状态胶囊约占 175px；viewport 还没完成布局时退回保守值
        base = viewport - 175 if viewport >= 520 else 500
        return fm.elidedText(text or "", Qt.ElideRight, max(180, base - indent))

    def _collapsible(self, header_row, body, indices):
        """标题行 + 内容容器绑成可折叠块，点击标题切换展开/收起。"""
        box = QWidget()
        box.setStyleSheet("background: transparent;")
        layout = QVBoxLayout(box)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        layout.addWidget(header_row)
        layout.addWidget(body)

        state = {"open": True}

        def toggle():
            state["open"] = not state["open"]
            body.setVisible(state["open"])
            arrow = getattr(header_row, "arrow_label", None)
            if arrow is not None:
                arrow.setText("▾" if state["open"] else "▸")

        header_row.clicked.connect(toggle)
        self._section_items.append(
            {"row": header_row, "body": body, "state": state, "tasks": list(indices)})
        return box

    def _header_row(self, text, depth, size, trailing=""):
        """带折叠箭头的层级标题行。"""
        row = _ClickableRow()
        row.setCursor(Qt.PointingHandCursor)
        layout = QHBoxLayout(row)
        # 上下边距按层级分开给：单元头（depth 0）要和任务工具条那一行持平
        # （用户 m01523），工具条按钮是 30×scale = 34px，这里用 5/4 加上
        # 标题自身的 24px 行高与 1px 分隔线正好 34px；目录层没有分隔线，
        # 收紧到 4/2，视觉上更贴近它下面那一串任务行。
        _top, _bottom = (5, 4) if depth <= 0 else (4, 2)
        layout.setContentsMargins(self._indent(depth), _top, 28, _bottom)
        layout.setSpacing(6)

        arrow = self._label("▾", size - 4, theme.TEXT_FAINT, 700)
        arrow.setFixedWidth(round(12 * self.font_scale))
        arrow.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        layout.addWidget(arrow, 0)

        label = self._label(text, size, theme.TEXT_BODY, 600)
        label.setProperty("labelKind", "sectionHeader")
        label.setProperty("sectionDepth", depth)
        self._style_section_header(label)
        label.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        layout.addWidget(label, 1)

        if trailing:
            tip = self._label(trailing, size - 4, theme.TEXT_FAINT, 600)
            tip.setAttribute(Qt.WA_TransparentForMouseEvents, True)
            layout.addWidget(tip, 0)

        row.arrow_label = arrow
        return row

    def _build_unit_block(self, unit_name, indices):
        unit_tabs = [self._all_tabs[i] for i in indices]
        comp = sum(1 for t in unit_tabs if t.get("is_compulsory", False))
        done = sum(1 for t in unit_tabs if t.get("status") == "done")
        # 单元头字号（用户 m01523）：「单元（如预备单元、unit1 等）字体可以缩小
        # 一点，框住那一行可以与任务清单那一行持平」——原来 19 基准渲染 22px，
        # 比工具条那行（14px）高出一大截；收到 15 基准后与工具条行高一致。
        header = self._header_row(
            f"{unit_name}", 0, UNIT_HEADER_SIZE, f"{len(indices)} 任务 · {comp} 必修 · 完成 {done}")
        header.setProperty("unitHeader", True)
        header.arrow_label.setText("▾")
        # 行高钉住工具条那一行（30×scale=34px，与四颗勾选按钮同高）：
        # 用户 m01523 明确要求单元头「与任务清单那一行持平」，靠内边距凑
        # 会随字体度量漂移，直接定高最稳。
        header.setFixedHeight(int(round(30 * self.font_scale)))

        # 按 section 路径建树：同名前缀只出现一次标题，任务点挂在最深层
        tree = {"children": {}, "tasks": []}
        for idx in indices:
            node = tree
            for part in self._task_section_parts(self._all_tabs[idx]):
                node = node["children"].setdefault(part, {"children": {}, "tasks": []})
            node["tasks"].append(idx)

        body = QWidget()
        body.setStyleSheet("background: transparent;")
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(0, 0, 0, 6)
        body_layout.setSpacing(2)
        for title, child in tree["children"].items():
            body_layout.addWidget(self._build_section_block(title, child, 1))
        for idx in tree["tasks"]:
            body_layout.addWidget(self._build_task_row(idx, 1))

        return self._collapsible(header, body, indices)

    def _build_section_block(self, title, node, depth):
        indices = self._node_indices(node)
        header = self._header_row(title, depth, SECTION_HEADER_SIZE, f"{len(indices)} 项")

        body = QWidget()
        body.setStyleSheet("background: transparent;")
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(0, 0, 0, 2)
        body_layout.setSpacing(2)
        for child_title, child in node["children"].items():
            body_layout.addWidget(self._build_section_block(child_title, child, depth + 1))
        for idx in node["tasks"]:
            body_layout.addWidget(self._build_task_row(idx, depth + 1))

        return self._collapsible(header, body, indices)

    def _build_task_row(self, idx, depth):
        tab = self._all_tabs[idx]
        key = self._tab_key(idx, tab)
        compulsory = bool(tab.get("is_compulsory", False))
        indent = self._indent(depth)

        row = QWidget()
        row.setStyleSheet("background: transparent;")
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(indent, 0, 28, 0)
        row_layout.setSpacing(8)

        badge = self._task_type_badge(compulsory)
        row_layout.addWidget(badge, 0)

        # P1-4：计分的任务不额外标注（绝大多数都是），只把「不计分」和
        # 「计分未知」显出来——后者要人肉确认，藏起来等于让用户漏做。
        grade_badge = self._task_grading_badge(tab)
        if grade_badge is not None:
            row_layout.addWidget(grade_badge, 0)

        name = (tab.get("l1_title") or tab.get("display") or "").strip()
        checkbox = CheckBox(self._elide(name, indent))
        self._style_task_checkbox(checkbox, compulsory)
        checkbox.setToolTip(tab.get("display") or name)
        checkbox.setChecked(key in self._selected_tab_keys)
        checkbox.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        checkbox.stateChanged.connect(
            lambda _=None, k=key, cb=checkbox: self._sync_tab_selection(k, cb))
        row_layout.addWidget(checkbox, 1)

        status_pill = self._task_status_label(tab)
        row_layout.addWidget(status_pill, 0)

        self._tab_widget_items.append({
            "index": idx, "key": key, "checkbox": checkbox,
            "row": row, "status": status_pill, "badge": badge,
        })
        return row

    def _task_text_px(self) -> int:
        return max(14, round(15.5 * self.font_scale))

    def _style_task_checkbox(self, checkbox, compulsory: bool):
        """任务行文字：必修更亮更粗（暖黄），选修常规；勾选框颜色也随类型区分。"""
        setWidgetFont(
            checkbox,
            self._task_text_px(),
            QFont.Weight.Bold if compulsory else QFont.Weight.Medium,
        )
        if compulsory:
            checkbox.setTextColor(theme.mix(theme.ACCENT, "#000000", 0.45), theme.TEXT_STRONG)
            checkbox.setCheckedColor(theme.mix(theme.ACCENT, "#000000", 0.28), theme.ACCENT)
        else:
            checkbox.setTextColor(theme.TEXT_MUTED, theme.TEXT_BODY)

    def _task_grading_badge(self, tab: Dict):
        """计分标记小标签：只画「不计分」与「计分未知」，计分的返回 None。

        整份列表一条标记都没读到时（平台接口挂了）不画任何标记 —— 每行都挂
        「计分未知」只会让人以为功能坏了。
        """
        scored = tab.get("is_scored")
        if not self._grading_known():
            return None
        if scored is True:
            return None
        text = "不计分" if scored is False else "计分未知"
        badge = QLabel(text)
        badge.setAlignment(Qt.AlignCenter)
        badge.setFixedWidth(round((52 if scored is False else 66) * self.font_scale))
        badge.setProperty("gradeKind", "ungraded" if scored is False else "unknown")
        self._style_grading_badge(badge)
        badge.setToolTip("平台学习记录里这个任务是"
                         + ("不计分的" if scored is False else "读不到计分标记（按计分任务处理）"))
        return badge

    def _badge_qss(self, badge, fg, bg, border, size, weight):
        """徽章统一样式：文字色 + 底色 + 1px 描边 + 圆角 + 字号字重。"""
        badge.setStyleSheet(
            "QLabel {"
            f" color: {fg}; background: {bg}; border: 1px solid {border};"
            f" border-radius: 7px; padding: 2px 0px; font-size: {size}px;"
            f" font-weight: {weight};"
            f" font-family: {theme.FONT_UI};"
            " }"
        )

    def _style_grading_badge(self, badge):
        ungraded = badge.property("gradeKind") == "ungraded"
        fg, bg, border = (
            (theme.TEXT_FAINT, theme.rgba("#ffffff", 0.04), theme.rgba("#ffffff", 0.10))
            if ungraded else
            (theme.TODO, theme.rgba(theme.TODO, 0.10), theme.rgba(theme.TODO, 0.35))
        )
        size = max(10, round(10.5 * self.font_scale))
        self._badge_qss(badge, fg, bg, border, size, 600)

    def _task_type_badge(self, compulsory: bool) -> QLabel:
        badge = QLabel("必修" if compulsory else "选修")
        badge.setAlignment(Qt.AlignCenter)
        badge.setFixedWidth(round(44 * self.font_scale))
        badge.setProperty("taskKind", "compulsory" if compulsory else "elective")
        self._style_task_badge(badge)
        return badge

    def _style_task_badge(self, badge):
        compulsory = badge.property("taskKind") == "compulsory"
        fg, bg, border = (
            (theme.mix(theme.ACCENT, "#ffffff", 0.45),
             theme.rgba(theme.ACCENT, 0.16), theme.rgba(theme.ACCENT, 0.45))
            if compulsory else
            (theme.TEXT_MUTED, theme.rgba("#ffffff", 0.05), theme.rgba("#ffffff", 0.12))
        )
        size = max(11, round(11.5 * self.font_scale))
        self._badge_qss(badge, fg, bg, border, size, 700)

    def _task_status_label(self, tab: Dict):
        status = tab.get("status", "unknown")
        text = tab.get("status_text") or ("已完成" if status == "done" else "未完成" if status != "unknown" else "")
        if not text:
            text = "未标记"
        # 低分只在「已完成」上加旁注，不新增 status 取值，三态机与断点续跑不受影响
        low_score = bool(tab.get("low_score")) and status == "done"
        if low_score:
            text = f"{text} · 低分"
        label = self._label(text, 12, theme.TEXT_DEFAULT, 600)
        label.setProperty("labelKind", "taskStatus")
        label.setProperty("taskStatus", status)
        label.setProperty("lowScore", low_score)
        self._style_task_status(label)
        return label

    def _style_task_status(self, label):
        """状态胶囊：底色/文字色固定深色主题配色。"""
        status = label.property("taskStatus") or "unknown"
        palette = {"done": theme.SUCCESS, "doing": theme.WARNING, "partial": theme.WARNING,
                   "failed": theme.DANGER, "todo": theme.TODO, "unknown": theme.TEXT_MUTED}
        color = palette.get(status, palette["unknown"])
        if label.property("lowScore"):
            # 做完了但分数低：用告警色，提示人工复核
            color = theme.WARNING
        bg = theme.rgba("#ffffff", 0.06)
        size = (label.property("fontSize") or 12) * self.font_scale
        label.setStyleSheet(
            f"background: {bg}; color: {color}; font-size: {int(round(size))}px; font-weight: 600;"
            f" font-family: {theme.FONT_UI};"
            " padding: 3px 8px; border-radius: 8px;"
        )

    def _style_group_header(self, label):
        """分组标题：字号更大、加粗，底部一条分隔线。"""
        color = theme.TEXT_BODY
        border = theme.rgba("#ffffff", 0.08)
        size = (label.property("fontSize") or 19) * self.font_scale
        label.setStyleSheet(
            f"background: transparent; color: {color}; font-size: {int(round(size))}px; font-weight: 700;"
            f" font-family: {theme.FONT_UI};"
            " padding: 6px 4px 2px 4px; margin-bottom: 2px;"
            f" border-bottom: 1px solid {border};"
        )

    def _style_section_header(self, label):
        """目录层级标题：越深越淡、字号逐级收小，靠缩进表达结构。

        字号（用户 m01523）：单元头与任务工具条那行持平（15 基准），
        目录层只比它小一档（13.5），第三层再收 0.5，靠缩进区分层级，
        不靠字号拉开——原来 19/16/14.5 三档落差太大，视觉上像三个标题。
        """
        depth = label.property("sectionDepth") or 0
        if depth <= 0:
            size, color, weight = UNIT_HEADER_SIZE, theme.TEXT_BODY, 700
        elif depth == 1:
            size, color, weight = SECTION_HEADER_SIZE, theme.TEXT_STRONG, 600
        else:
            size, color, weight = SECTION_HEADER_SIZE - 0.5, theme.TEXT_SOFT, 600
        border = (" border-bottom: 1px solid %s;" % theme.rgba("#ffffff", 0.08)) if depth <= 0 else ""
        label.setStyleSheet(
            f"background: transparent; color: {color}; font-size: {int(round(size * self.font_scale))}px;"
            f" font-weight: {weight};"
            f" font-family: {theme.FONT_UI};"
            f" padding: {'0 0 4px 0' if depth <= 0 else '0'};{border}"
        )

    def _tab_key(self, index: int, tab: Dict) -> str:
        return "|".join(str(tab.get(part, "")) for part in ("l1_idx", "l2_idx", "display")) or str(index)

    def _sync_tab_selection(self, key: str, checkbox):
        if checkbox.isChecked():
            self.store.add_selected(key)
        else:
            self.store.remove_selected(key)
        self.btn_auto.setText(f"处理选中任务 ({len(self._selected_tab_keys)})")
        self._update_task_stats()

    def _set_task_selected(self, item: Dict, selected: bool):
        item["checkbox"].setChecked(selected)
        if selected:
            self.store.add_selected(item["key"])
        else:
            self.store.remove_selected(item["key"])
        self.btn_auto.setText(f"处理选中任务 ({len(self._selected_tab_keys)})")
        self._update_task_stats()

    def _task_matches_query(self, tab: Dict, query: str) -> bool:
        if not query:
            return True
        haystack = " ".join(str(tab.get(part) or "") for part in
                            ("l1_title", "section", "unit_label", "status_text"))
        return query in haystack.lower()

    # ---------------------------------------------------------- 计分标记（P1-4）
    def _grading_known(self) -> bool:
        """这次扫描到底有没有拿到计分标记；一条都没读到就不显示这个开关。"""
        return any(tab.get("is_scored") is True or tab.get("is_scored") is False
                   for tab in self._all_tabs)

    def _task_passes_grading(self, tab: Dict) -> bool:
        """「只看计分」只管明确标记为不计分的任务。

        is_scored 为 None（读不到 / 重复名）时一律放行 —— 判错把计分任务
        藏起来，用户就会漏做，比多看几个任务严重得多。
        """
        if not self._graded_only:
            return True
        return tab.get("is_scored") is not False

    def _refresh_grading_controls(self):
        """扫到计分标记才把开关放出来；扫不到就收起来并复位。"""
        known = self._grading_known()
        for widget in (getattr(self, "grade_caption", None),
                       getattr(self, "grade_switch", None)):
            if widget is not None:
                widget.setVisible(known)
        if not known and getattr(self, "grade_switch", None) is not None:
            self.grade_switch.blockSignals(True)
            self.grade_switch.setChecked(False)
            self.grade_switch.blockSignals(False)
            self._graded_only = False

    def _on_grading_filter_changed(self, checked=None):
        checked = self.grade_switch.isChecked() if checked is None else bool(checked)
        self._graded_only = bool(checked)
        hidden = sum(1 for tab in self._all_tabs if tab.get("is_scored") is False)
        if self._graded_only:
            self._emit(f"只看计分：已隐藏 {hidden} 个明确标注「不计分」的任务"
                       "（计分未知的照常显示）")
        else:
            self._emit("已显示全部任务（含不计分）")
        self._apply_task_filter()

    def _visible_tab_indices(self) -> set:
        """当前筛选条件下该显示哪些任务下标（搜索词 + 只看计分一起算）。"""
        query = self.task_search.text().strip().lower()
        return {item["index"] for item in self._tab_widget_items
                if _safe_index(self._all_tabs, item["index"]) is not None
                and self._task_matches_query(self._all_tabs[item["index"]], query)
                and self._task_passes_grading(self._all_tabs[item["index"]])}

    def _apply_task_filter(self):
        """把搜索词与「只看计分」一起作用到任务行和目录层级上。"""
        query = self.task_search.text().strip().lower()
        visible_idx = set()
        for item in self._tab_widget_items:
            tab = _safe_index(self._all_tabs, item["index"])
            if tab is None:
                continue
            visible = (self._task_matches_query(tab, query)
                       and self._task_passes_grading(tab))
            item["row"].setVisible(visible)
            if visible:
                visible_idx.add(item["index"])

        # 目录层级跟着子项走：没有命中任务的层级整块收起，命中时保持原有的展开状态
        for section in reversed(list(self._section_items)):
            try:
                tasks = section["tasks"]
            except (RuntimeError, KeyError):
                continue
            if query or self._graded_only:
                hit = any(idx in visible_idx for idx in tasks)
                section["row"].setVisible(hit)
                section["body"].setVisible(hit and section["state"]["open"])
            else:
                section["row"].setVisible(True)
                section["body"].setVisible(section["state"]["open"])

        self.btn_select_visible.setVisible(bool(query) or bool(self._graded_only))

    # ---------------------------------------------------------- 批量勾选（性能）
    def _apply_bulk_selection(self, decide) -> int:
        """一次性批量改勾选：只发一次 selectionChanged，只刷一次统计。

        原来四颗勾选按钮都是逐个 _set_task_selected：每调一次就
        selectionChanged -> _update_task_stats -> boost_page.set_picked_tasks，
        而 set_picked_tasks 会把整张「已勾选任务」列表拆掉重建。202 个任务时
        全选 = 202 次调用 x 每次重建 N 行 = 4 万行控件创建销毁，
        实测主线程阻塞 40~55 秒（用户 m00118「点一下直接卡死」）。

        这里改成：改勾选期间屏蔽 checkbox 与 store 的信号，全部改完再发一次。
        """
        items = list(self._tab_widget_items)
        if not items:
            return 0
        tabs = self._all_tabs
        store = self.store
        picked = set(store.selected)
        hit = 0
        store.blockSignals(True)
        try:
            for item in items:
                index = item["index"]
                if not 0 <= index < len(tabs):
                    continue
                want = bool(decide(index, tabs[index]))
                checkbox = item["checkbox"]
                checkbox.blockSignals(True)
                try:
                    checkbox.setChecked(want)
                finally:
                    checkbox.blockSignals(False)
                if want:
                    picked.add(item["key"])
                    hit += 1
                else:
                    picked.discard(item["key"])
        finally:
            store.blockSignals(False)
        store.selected = picked
        store.selectionChanged.emit()
        return hit

    def _on_select_all(self):
        self._apply_bulk_selection(lambda index, tab: True)

    def _on_boost_page_select(self, kind: str):
        """刷课时页那三颗勾选按钮：'pending' 选未完成 / 'all' 全选 / 'clear' 清空。

        与工作台的「仅未完成必修」不同——刷课时不看必修选修，只要是还没刷过的都选上，
        这样中止后点一下「选择未完成」就能从中断处接着刷。
        """
        # 空列表时 _build_tab_list_ui 会提前返回，_tab_widget_items 里可能还留着上一轮
        # 的旧控件（index 已越界），所以两个都判。
        if not self._all_tabs or not self._tab_widget_items:
            self.boost_page.end_run(False, "还没有任务：先到「工作台」扫描任务列表。")
            self._emit("任务列表是空的，请先扫描")
            return
        if kind == "clear":
            self._on_deselect_all()
            self._emit("已清空刷课时勾选（任务状态不受影响）")
            return
        if kind == "all":
            decide = lambda index, tab: True
        elif kind == "compulsory_pending":
            # 批 3：「选择仅必修」= 必修 且 未完成。与工作台的
            # 「仅未完成必修」同一套判定，避免两页对同一批任务给出不同结果。
            decide = lambda index, tab: (bool(tab.get("is_compulsory", False))
                                         and tab.get("status") != "done")
        else:
            decide = lambda index, tab: tab.get("status") != "done"
        # 批量化：原来逐个 _set_task_selected 会触发 N 次整表重建，见 _apply_bulk_selection
        picked = self._apply_bulk_selection(decide)
        if kind == "all":
            self._emit(f"已勾选全部 {picked} 个任务（整门课重刷）")
        elif kind == "compulsory_pending":
            self._emit(f"已勾选未完成必修 {picked} 个任务")
        else:
            self._emit(f"已勾选未刷过的 {picked} 个任务（已完成的自动跳过）")

    def _unit_label_of(self, tab) -> str:
        """任务属于哪个单元（缺字段的落到「其他任务」，与 _unit_options 一致）。"""
        return str(tab.get("unit_label") or "其他任务").strip() or "其他任务"

    def _selected_keys(self) -> set:
        """当前勾选集合的拷贝（_apply_bulk_selection 会整体替换 store.selected）。"""
        return set(self._selected_tab_keys)

    def _unit_selection_state(self):
        """每个单元现在是「整块勾满」还是「只勾了一部分」，供刷课时页给按钮上灯。"""
        selected = self._selected_tab_keys
        totals = {}
        picked = {}
        for index, tab in enumerate(self._all_tabs):
            label = self._unit_label_of(tab)
            totals[label] = totals.get(label, 0) + 1
            try:
                key = self._tab_key(index, tab)
            except Exception:
                continue
            if key in selected:
                picked[label] = picked.get(label, 0) + 1
        full = []
        partial = []
        for label, total in totals.items():
            got = picked.get(label, 0)
            if got <= 0:
                continue
            if got >= total:
                full.append(label)
            else:
                partial.append(label)
        return full, partial

    def _unit_all_selected(self) -> bool:
        """是不是每个单元都整块勾满了（决定「全选」那颗再点是取消还是补齐）。"""
        if not self._all_tabs:
            return False
        full, partial = self._unit_selection_state()
        return not partial and bool(full) and (
            len(self._selected_tab_keys) == len(self._all_tabs))

    def _set_unit_selected(self, label: str, want: bool) -> int:
        """把某个单元整块勾上（want=True）或整块取消（False），别的单元一律不动。

        3.9.59（用户 m02182）：原来点单元是「整组替换」，点 U5 会把手上的 U1 清掉，
        与截图批注「可以多选单元，点一下选，再次点击则取消勾选」不符。现在按单元
        做并集 / 差集，只改这个单元的勾选状态，其余保持原样。
        """
        keep = self._selected_keys()
        in_unit = set()
        for index, tab in enumerate(self._all_tabs):
            if self._unit_label_of(tab) != label:
                continue
            try:
                key = self._tab_key(index, tab)
            except Exception:
                continue
            in_unit.add(key)
        target = (keep | in_unit) if want else (keep - in_unit)
        return self._apply_bulk_selection(
            lambda index, tab: self._tab_key_safe(index, tab) in target)

    def _tab_key_safe(self, index, tab) -> str:
        """_tab_key 的静默版：算不出来就返回空串（不会误命中任何勾选）。"""
        try:
            return self._tab_key(index, tab)
        except Exception:
            return ""

    def _on_boost_page_unit_select(self, unit_label: str):
        """刷课时页「按单元选择」：点一下把这个单元勾上，再点同一颗取消。

        用户 m02182 的截图批注：「可以多选单元，点一下选，再次点击则取消勾选」。
        所以这里不再是「点 U5 = 只留 U5」（整组替换会把人已经勾好的单元清掉），
        而是按单元做并集 / 差集：

        - 点 U5：U5 的全部任务勾上，别的单元原来勾着的保持不动；
        - 再点 U5：U5 的任务全部掉勾，别的单元仍不动；
        - 单元里只勾了一部分时点它 = 补齐（不来回翻），补满之后才整块取消；
        - 「全选」那颗：没全勾满时全勾，已经全勾满则清空。

        不看完成状态、也不看必修选修 —— 用户点的是「这个单元」，就该拿到它的
        全部任务，否则「点 U5 只有一半被勾上」会让人以为按钮坏了。
        """
        if not self._all_tabs or not self._tab_widget_items:
            self.boost_page.end_run(False, "还没有任务：先到「工作台」扫描任务列表。")
            self._emit("任务列表是空的，请先扫描")
            return
        label = str(unit_label or "").strip()
        if not label:
            return
        if label == "__all__":
            if self._unit_all_selected():
                self._apply_bulk_selection(lambda index, tab: False)
                self._emit("已取消全部勾选")
                return
            picked = self._apply_bulk_selection(lambda index, tab: True)
            self._emit(f"已勾选全部单元共 {picked} 个任务（整门课重刷）")
            return
        full, _partial = self._unit_selection_state()
        want = label not in full
        picked = self._set_unit_selected(label, want)
        total = sum(1 for tab in self._all_tabs if self._unit_label_of(tab) == label)
        if not total:
            self._emit(f"{label} 下没有任务")
        elif want:
            if picked > total:
                self._emit(f"已勾上 {label} 的 {total} 个任务（共 {picked} 个）")
            else:
                self._emit(f"已勾上 {label} 的 {picked} 个任务")
        elif picked:
            self._emit(f"已取消 {label}（还剩 {picked} 个任务勾着）")
        else:
            self._emit(f"已取消 {label}")

    def _unit_options(self):
        """按任务清单顺序给出 [(unit_label, 任务数, 已勾数), ...]，供刷课时页做单元按钮。"""
        order = []
        totals = {}
        for tab in self._all_tabs:
            label = str(tab.get("unit_label") or "其他任务").strip() or "其他任务"
            if label not in totals:
                order.append(label)
                totals[label] = 0
            totals[label] += 1
        picked = {}
        keys = self._selected_tab_keys
        for index, tab in enumerate(self._all_tabs):
            try:
                key = self._tab_key(index, tab)
            except Exception:
                continue
            if key not in keys:
                continue
            label = str(tab.get("unit_label") or "其他任务").strip() or "其他任务"
            picked[label] = picked.get(label, 0) + 1
        return [(label, totals[label], picked.get(label, 0)) for label in order]

    def _single_selected_unit(self) -> str:
        """已勾选的任务全部落在同一个单元里时返回该单元名，否则返回空串。"""
        if not self._selected_tab_keys:
            return ""
        labels = set()
        for index, tab in enumerate(self._all_tabs):
            try:
                key = self._tab_key(index, tab)
            except Exception:
                continue
            if key in self._selected_tab_keys:
                labels.add(self._unit_label_of(tab))
            if len(labels) > 1:
                return ""
        return labels.pop() if len(labels) == 1 else ""

    def _on_select_compulsory(self):
        self._apply_bulk_selection(
            lambda index, tab: bool(tab.get("is_compulsory", False)))

    def _on_select_pending(self):
        selected = self._apply_bulk_selection(
            lambda index, tab: bool(tab.get("is_compulsory", False))
            and tab.get("status") != "done")
        self._emit(f"已勾选未完成必修 {selected} 项")

    def _on_deselect_all(self):
        self._apply_bulk_selection(lambda index, tab: False)

    def _on_select_visible(self):
        """全选当前筛选结果：搜索词与「只看计分」都算筛选条件。"""
        visible_idx = self._visible_tab_indices()
        self._apply_bulk_selection(lambda index, tab: index in visible_idx)

    def _on_search_key(self, *_):
        self._apply_task_filter()

    def _uncheck_tab(self, tab: Dict):
        """找到任务行，取消勾选并返回它的状态标签（找不到返回 None）。"""
        for item in list(self._tab_widget_items):
            current = self._all_tabs[item["index"]]
            if current is not tab:
                continue
            item["checkbox"].blockSignals(True)
            item["checkbox"].setChecked(False)
            item["checkbox"].blockSignals(False)
            self.store.remove_selected(item["key"])
            return item
        return None

    def _on_task_skipped(self, tab: Dict, reason: str = ""):
        """任务跑完了但没做全：取消勾选，但状态写成「未完成」，不冒充已完成。"""
        tab["status"] = "partial"
        tab["status_text"] = "未完成"
        item = self._uncheck_tab(tab)
        if item is not None:
            status = item.get("status")
            if status is not None:
                status.setText("未完成")
                status.setStyleSheet(
                    status.styleSheet().split("color:")[0]
                    + f"color: {theme.WARNING}; " + PILL_QSS_WARNING)
        self.btn_auto.setText(f"处理选中任务 ({len(self._selected_tab_keys)})")
        self._update_task_stats()
        label = tab.get("display", "")[:60]
        suffix = f"（{reason}）" if reason else ""
        self._emit(f"【跳过】{label}{suffix} —— 已取消勾选，状态标记为未完成，需手动补做")

    def _on_task_done(self, tab: Dict):
        """某个任务处理完：打勾状态、取消勾选，剩下的自然就是「还没做」的。"""
        tab["status"] = "done"
        tab["status_text"] = "已完成"
        self._done_tabs.add(tab.get("l1_title", ""))
        self._last_done_tab = tab
        key = None
        for item in list(self._tab_widget_items):
            current = self._all_tabs[item["index"]]
            if current is tab:
                key = item["key"]
                item["checkbox"].blockSignals(True)
                item["checkbox"].setChecked(False)
                item["checkbox"].blockSignals(False)
                self.store.remove_selected(item["key"])
                status = item.get("status")
                if status is not None:
                    low_score = bool(tab.get("low_score"))
                    if low_score:
                        # 低分：文案加旁注、颜色改告警橙，任务状态本身仍是已完成
                        status.setText("已完成 · 低分")
                        status.setStyleSheet(
                            status.styleSheet().split("color:")[0]
                            + f"color: {theme.WARNING}; " + PILL_QSS_WARNING)
                    else:
                        status.setText("已完成")
                        status.setStyleSheet(
                            status.styleSheet().split("color:")[0]
                            + f"color: {theme.SUCCESS}; " + PILL_QSS_SUCCESS)
                break
        self.btn_auto.setText(f"处理选中任务 ({len(self._selected_tab_keys)})")
        self._update_task_stats()
        if key:
            score = tab.get("score")
            if tab.get("low_score") and score is not None:
                self._emit(f"【完成·低分】本次得分 {score:g}，已提交并取消勾选，"
                           f"建议人工复核: {tab.get('display', '')[:60]}")
            else:
                self._emit(f"【完成】已提交并取消勾选: {tab.get('display', '')[:60]}")

    # ---------------------------------------------------------- 运行控制转发
    # 阶段 C：三个入口 + 停止按钮的状态机搬到 controllers/run_controller.py。
    # 这里只做转发，界面文案与按钮流程一行未改。
    def _on_auto_clicked(self):
        return self.run_controller.on_auto_clicked()

    def _on_quick_clicked(self):
        return self.run_controller.on_quick_clicked()

    def _on_boost_clicked(self):
        return self.run_controller.on_boost_clicked()

    def _on_boost_page_start(self):
        """刷课时页的「开始刷课时」：与工作台按钮同一条状态机，只是入口不同。"""
        if not self._selected_tab_keys:
            self.boost_page.end_run(False, "还没有勾选任务：先到「工作台」勾选要刷课时的任务。")
            self._emit("没有勾选任何任务，请先在工作台勾选")
            return
        return self.run_controller.on_boost_clicked()

    def _on_stop_clicked(self):
        return self.run_controller.on_stop_clicked()

    def _on_restart_browser_clicked(self):
        """P1-5：重启浏览器（换一台干净浏览器并重新登录），与三个运行入口共用状态机。"""
        return self.run_controller.on_restart_browser_clicked()

    def _restart_browser_step(self, text):
        """重启浏览器的步骤文案：状态胶囊说明行 + 遮罩副标题都跟着走（3.9.26）。

        用户 m01540 反馈「点重启浏览器没有动画」——只改一行小字根本看不出软件在
        干活。现在挂着扫描/退出那条遮罩，这里负责把「正在关闭浏览器… → 正在
        重新登录…」一步步换到遮罩的副标题上，用户能看见在动。
        """
        try:
            self.status_label.setText(text)
            self.status_label.setToolTip(text)
        except Exception:
            pass
        overlay = getattr(self, "working", None)
        if overlay is not None:
            try:
                overlay.set_hint(text)
            except Exception:
                pass

    def _on_boost_task_status(self, tab, status, reason):
        display = (tab.get("display") or tab.get("l1_title") or "")[:60]
        if status == "boost":
            self._emit(f"【刷课时】{display} -> 已刷 {reason}")
        elif status == "skip":
            self._emit(f"【刷课时】{display} -> 跳过（{reason}）")
        else:
            self._emit(f"【刷课时】{display} -> 失败（{reason}）")
        # 任务树里逐个落标记：刷过的算已完成，跳过/失败算未完成，两种都自动取消勾选，
        # 于是「再点一次开始」只会跑还没处理过的那些——这就是续跑，不用另存进度。
        self._mark_boost_task(tab, status)
        # 刷课时页自己记进度：日志照旧，页面上也能看到第几个、累计多少分钟
        page = getattr(self, "boost_page", None)
        if page is not None:
            page.update_task(display, status, reason)

    def _mark_boost_task(self, tab, status: str):
        """刷课时每处理完一个任务就落一次状态：一律「已完成」。

        用户口径：刷课时只要这一趟走完了就算完成——有音视频的播完了，
        没音视频/播不动的也已经在页面上停留过 3 分钟，点一次就该翻篇，
        不再区分「未完成」，省得橙标反复勾人去重刷。
        各状态的真实结果仍逐条打在日志里（_on_boost_task_status），需要追查去看日志。
        与做题路径的 _on_task_done / _on_task_skipped 分开：那边 skip 照旧算未完成。
        """
        tab["status"] = "done"
        tab["status_text"] = "已完成"
        self._done_tabs.add(tab.get("l1_title", ""))
        self._last_done_tab = tab
        item = self._uncheck_tab(tab)
        if item is not None:
            pill = item.get("status")
            if pill is not None:
                pill.setText("已完成")
                pill.setStyleSheet(
                    pill.styleSheet().split("color:")[0]
                    + f"color: {theme.SUCCESS}; " + PILL_QSS_SUCCESS)
        self._update_task_stats()
        return item

    def _reset_scan_button(self):
        self._set_busy(False)
        self._stop_working()
        self.btn_scan.setEnabled(True)
        self.btn_scan.setText("扫描任务列表")
        self.btn_scan_unit.setEnabled(True)
        self.btn_scan_unit.setText("扫描当前单元")
        self._set_status("扫描失败", "请确认已进入课程页面后重试。", theme.DANGER)
        toast(self, "error", "扫描失败", "请确认已进入课程页面后重试。", duration=2200)

    def _on_debug_toggle(self, checked=None):
        checked = self.debug_switch.isChecked() if checked is None else bool(checked)
        self._globals["DEBUG_MODE"] = checked
        self._emit(f"调试模式: {'开启' if checked else '关闭'}")

    def _poll_logs(self):
        while not self.gui_log_queue.empty():
            msg = self.gui_log_queue.get()
            self.log_view.append(str(msg))
        self.after(100, self._poll_logs)

    def on_quit_clicked(self) -> bool:
        """退出前问一句，确认后开始安全退出。返回 True 表示已经在退了。"""
        if self._closing:
            return True
        busy = self._auto_running or self._quick_running or self._boost_running
        # 有任务在跑时无条件问一遍：skip_confirm 的「不再提示」只对空闲退出生效。
        # 之前用户报过「点了刷课时页的中止，窗口自己没了」——中止只应停任务，
        # 不该顺手退软件；这条确认是那道闸，不能再被勾选绕过。
        if busy or not was_skipped("quit"):
            content = ("当前还有任务在跑，退出会直接中断它并关闭浏览器。"
                       "只想停下任务请用「中止」而不是退出。确定现在退出吗？"
                       if busy else "会关闭浏览器并结束当前处理。确定现在退出吗？")
            dlg = ConfirmDialog(self, "安全退出软件", content,
                                yes_text="退出", cancel_text="继续用",
                                skip_key="quit", danger=True)
            if not dlg.exec():
                return False
        self.start_safe_shutdown()
        return True

    # ------------------------------------------------------------ 安全退出
    # 以前是同步 driver.quit() 然后立刻 quit()，浏览器关闭的几秒钟界面完全假死，
    # 用户看不出软件是在干活还是卡住了。现在改成：主线程只负责转圈和报进度，
    # 关闭浏览器 / 结束驱动 / 删临时 profile 全放到后台线程，做完再退出。
    SHUTDOWN_TIMEOUT_MS = 20000
    # 重启（3.9.23）：收资源超时兜底 + 「N 秒后自动关闭」的停留节奏
    RESTART_TIMEOUT_MS = 20000
    RESTART_DWELL_MS = 900        # 每拍多久
    RESTART_DWELL_TICKS = 4       # 共 4 拍 ≈ 3.6 秒，让用户看清提示再关窗

    def start_safe_shutdown(self):
        """启动退场流程。重复调用只生效一次。"""
        if self._closing:
            return False
        self._closing = True
        self._shutdown_done = False
        # 退场是不可逆的：把触发处的调用栈落到日志里。真机上再出现
        # 「窗口自己关了」，看这行就知道是点 X、按退出、还是别处调进来的。
        try:
            stack = "".join(traceback.format_stack()[-8:])
            if self.logger is not None:
                self.logger.info("安全退出触发栈：\n%s", stack)
        except Exception:
            pass
        try:
            self._set_busy(False)
        except Exception:
            pass
        self._set_status("正在退出", "正在关闭浏览器并清理资源…", theme.WARNING)
        overlay = getattr(self, "working", None)
        if overlay is not None:
            overlay.start("正在安全退出",
                          shutdown_mod.SafeShutdown.STEPS[0],
                          cancellable=False)
        self._emit("正在安全退出：关闭浏览器 -> 结束驱动进程 -> 回收残留浏览器进程 -> 清理临时目录")
        try:
            threading.Thread(target=self._shutdown_worker, name="SafeShutdown",
                             daemon=True).start()
        except Exception as exc:
            self._emit(f"启动退出线程失败: {str(exc)[:100]}，直接退出")
            self._shutdown_finished({}, "直接退出")
            return True
        # 兜底：任何一步卡住（驱动不响应、目录删不掉）都不许把用户挂在遮罩上
        self.after(self.SHUTDOWN_TIMEOUT_MS, self._shutdown_watchdog)
        return True

    def _shutdown_worker(self):
        def on_step(text):
            try:
                self.after(0, lambda t=text: self._shutdown_step(t))
            except Exception:
                pass

        try:
            result = shutdown_mod.SafeShutdown(
                driver=getattr(self, "driver", None),
                bot=getattr(self, "bot", None),
                on_step=on_step,
                sweep_stale=True).run()
            message = shutdown_mod.summarize(result)
        except Exception as exc:
            result, message = {}, f"清理异常({str(exc)[:80]})，仍然退出"
        try:
            self.after(0, lambda: self._shutdown_finished(result, message))
        except Exception:
            pass

    # 与 _restart_step 同一件事：把「正在做哪一步」写到遮罩副标题上。
    # 方法体曾逐字重复，这里直接复用，避免改一处漏一处。
    _shutdown_step = _restart_step

    def _shutdown_finished(self, result, message):
        if self._shutdown_done:
            return
        self._shutdown_done = True
        overlay = getattr(self, "working", None)
        if overlay is not None:
            try:
                overlay.set_hint(message or "资源已释放，正在退出…")
            except RuntimeError:
                pass
        self._emit(f"安全退出：{message}")
        # 让遮罩上的最后一行字停留一下再消失，不要闪一下就没了
        self.after(320, self._shutdown_quit)

    def _shutdown_quit(self):
        QApplication.quit()

    def _shutdown_watchdog(self):
        if self._shutdown_done:
            return
        self._shutdown_done = True
        self._emit("安全退出超时，跳过剩余清理直接退出（临时目录可稍后手动删除）")
        QApplication.quit()

    def closeEvent(self, event):
        # 点 X 一律不立刻关窗：先问一句，确认后走「正在安全退出」的遮罩，
        # 真正结束程序由 _shutdown_quit() 里的 QApplication.quit() 负责。
        # 如果这里直接 accept，窗口会先消失，遮罩动画就白做了。
        if not self._closing:
            self.on_quit_clicked()
        event.ignore()








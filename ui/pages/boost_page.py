# -*- coding: utf-8 -*-
"""刷课时专属页（阶段 D）。

把「刷课时」从工作台里的一个按钮升级成独立页面：

- 左列三个参数（目标分钟数 / 倍速 / 最大轮次）直接读写 config.json 的同名字段，
  key 名、取值范围、含义全部沿用 ui/config_store.py 的 FIELD_SPECS，一个都不新造。
- 右列是运行态：当前任务、任务级进度、完成 / 跳过 / 累计时长，以及开始 / 中止。

本页还带一行勾选入口（选择未完成 / 全选 / 清空）：被刷过的任务在 shell 里会
自动取消勾选，所以要重刷全部时不必回工作台，这里点「全选」即可。

业务侧一行没动：DurationBooster.boost_current_page 与 AISolver.boost_selected_tabs
仍是原实现，这里只换入口与显示。页面自己不碰浏览器、不碰 solver，
所有动作通过 startRequested / stopRequested 两个信号交给 shell 的 RunController。
"""
import re
import threading

from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtGui import QFont, QFontMetrics
from PyQt5.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from qfluentwidgets import (
    DoubleSpinBox,
    IndeterminateProgressRing,
    PrimaryPushButton,
    ProgressBar,
    PushButton,
    ScrollArea,
    SpinBox,
)

from ui import config_store, theme

# 本页接管的三个人工可调参数（顺序即显示顺序）
BOOST_KEYS = ("boost_target_minutes", "boost_speed", "boost_max_rounds")

# 快捷键对照表：与 shell._bind_shortcuts 注册的完全一致，改一处要改两处
SHORTCUT_TABLE = (
    ("F5 / Ctrl+R", "扫描任务列表"),
    ("Ctrl+Enter", "处理选中任务"),
    ("Esc", "停止当前操作"),
    ("Ctrl+,", "打开设置页"),
)

# 单元按钮上的短标签最长几个字符（超出截断，全名在 tooltip 里）
UNIT_CHIP_MAX_CHARS = 5


def unit_chip_text(label: str) -> str:
    """单元名 → 按钮上的短标签。

    用户 m00753：「这里可以缩写，比如：全选，u1，u2 等」。财经英语 12 个单元时，
    按钮上写「Unit 10」一列只放得下 3 颗、还要上下滚；缩成 U10 一列 6 颗，
    12 个单元两行就排完。取值仍是完整的 unit_label（按钮的 unitValue 属性），
    缩写只影响画在按钮上的字和悬停提示。
    """
    text = str(label or "").strip()
    match = re.fullmatch(r"unit\s*([0-9]+)", text, re.I)
    if match:
        return "U%s" % match.group(1)
    if text.startswith("预备单元") or text.startswith("预习单元"):
        return "预备"
    if text in ("其他任务", "其他单元"):
        return "其他"
    if len(text) > UNIT_CHIP_MAX_CHARS:
        return text[:UNIT_CHIP_MAX_CHARS - 1] + "…"
    return text or "—"


class _ParamCard(QFrame):
    """三个参数 + 保存：一列三行，每行「标签 + 控件」。"""

    def __init__(self, scale=1.0, parent=None):
        super().__init__(parent)
        self.setObjectName("boostCard")
        self.setStyleSheet(
            "QFrame#boostCard {"
            f"  background: {theme.PALETTE['panel']};"
            f"  border: 1px solid {theme.PALETTE['panel_border']};"
            f"  border-radius: {theme.RADIUS['md']}px;"
            "}"
        )
        outer = QVBoxLayout(self)
        outer.setContentsMargins(int(20 * scale), int(15 * scale),
                                 int(20 * scale), int(13 * scale))
        outer.setSpacing(int(5 * scale))

        head = QLabel("播放参数", self)
        head.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["section"] * scale, 700, theme.TEXT_PRIMARY))
        outer.addWidget(head)

        sub = QLabel("改完保存写回 config.json，重启软件后生效；运行中的任务仍用启动时的值。",
                     self)
        sub.setWordWrap(True)
        sub.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["caption"] * scale, 400, theme.TEXT_SECONDARY))
        outer.addWidget(sub)

        rule = QFrame(self)
        rule.setFixedHeight(1)
        rule.setStyleSheet(f"background: {theme.PALETTE['panel_border']}; border: none;")
        outer.addWidget(rule)

        self.rows_layout = QVBoxLayout()
        self.rows_layout.setContentsMargins(0, int(3 * scale), 0, 0)
        self.rows_layout.setSpacing(int(4 * scale))
        outer.addLayout(self.rows_layout)

    def add_row(self, row):
        self.rows_layout.addWidget(row)


class _ParamRow(QWidget):
    """一行参数：左标签 + 右侧说明，下面一行控件。窄窗也不会被挤掉。"""

    def __init__(self, spec, widget, scale=1.0, parent=None):
        super().__init__(parent)
        self.setStyleSheet("background: transparent;")
        box = QVBoxLayout(self)
        box.setContentsMargins(0, 2, 0, 2)
        box.setSpacing(1)

        name = QLabel(spec.get("label", spec["key"]), self)
        name.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["body"] * scale, 600, theme.TEXT_PRIMARY))
        box.addWidget(name)

        widget.setParent(self)
        box.addWidget(widget)

        hint = spec.get("hint") or ""
        if hint:
            hint_label = QLabel(hint, self)
            hint_label.setWordWrap(True)
            hint_label.setStyleSheet(
                theme.label_qss(theme.FONT_SIZE["caption"] * scale, 400, theme.TEXT_MUTED))
            box.addWidget(hint_label)


class BoostPage(QWidget):
    """刷课时页面。参数写 config.json，运行态由 shell 推过来。"""

    # 点「开始刷课时」/「中止」时发出，由 shell 转给 RunController
    startRequested = pyqtSignal()
    stopRequested = pyqtSignal()
    # 勾选入口：'pending' 选未完成 / 'all' 全选 / 'clear' 清空，交给 shell 操作任务树
    selectRequested = pyqtSignal(str)
    # 按单元快选：值就是任务里的 unit_label（如 'Unit 5'），'__all__' 表示全部单元。
    # 点一颗 = 只勾这个单元的任务（整组替换，不追加），见 shell._on_boost_page_unit_select。
    unitSelectRequested = pyqtSignal(str)
    # 保存成功：shell 用它刷新其它页面的显示（与设置页同一套处理）
    configSaved = pyqtSignal(dict)

    # 跨线程回主线程用的搬运信号。RunController 的刷课时线程会在收尾时直接
    # 调 end_run()，而 end_run 第一件事就是停环形动画（QPropertyAnimation）。
    # 从工作线程停一个由主线程驱动中的动画，Qt5Core 里会直接 0xc0000005
    # 把进程干掉——表现就是「点中止，窗口自己没了，浏览器还在」。
    # 所有改界面的公开方法因此都先过 _run_on_ui()：不在主线程就排队回主线程。
    _uiCall = pyqtSignal(object)

    def __init__(self, config_path: str = "", scale: float = 1.0, parent=None):
        super().__init__(parent)
        self.setObjectName("boostPage")
        self._scale = scale
        self._config_path = config_path
        self.fields = {}
        self._total = 0
        self._done = 0
        self._skipped = 0
        self._failed = 0
        self._minutes = 0.0
        self._running = False
        self._sel_selected = 0
        self._sel_total = 0
        # 记下构造本页的线程（= Qt 主线程），后面用来判断要不要搬运
        self._ui_thread = threading.current_thread()
        self._uiCall.connect(self._invoke_ui)
        self._build()
        self.reload()

    # ------------------------------------------------------------ 线程边界
    def _invoke_ui(self, fn):
        """信号槽在本页（主线程）执行时落地，排队过来的回调都在这里跑。"""
        try:
            fn()
        except Exception as exc:      # 回调炸了不能连累事件循环
            print(f"刷课时页回调异常: {str(exc)[:80]}")

    def _run_on_ui(self, fn) -> bool:
        """不在主线程就排队回主线程，返回 True 表示「已经排好队，别再往下走」。"""
        if threading.current_thread() is self._ui_thread:
            return False
        self._uiCall.emit(fn)
        return True

    # ------------------------------------------------------------ 构建
    def _build(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(int(26 * self._scale), int(16 * self._scale),
                                int(26 * self._scale), int(22 * self._scale))
        root.setSpacing(int(14 * self._scale))

        head = QVBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(2)
        title = QLabel("刷课时", self)
        title.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["display"] * self._scale, 700, theme.TEXT_PRIMARY))
        head.addWidget(title)
        # 批 3：8 行长句压成一行。细节（保活 90 秒、逐分支算、续跑语义）移到
        # 下方「说明」卡与各控件的 tooltip 里，页头只留一句能一眼读完的定位。
        tip = QLabel("只播放音视频、保持页面活跃。不解析题目、不填答案、不提交。", self)
        tip.setWordWrap(True)
        tip.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["caption"] * self._scale, 400, theme.TEXT_MUTED))
        head.addWidget(tip)
        root.addLayout(head)

        # 1000×660 这种矮窗下三列内容要 544px，页面只剩约 500px 可用，
        # 直接铺会把卡片压扁到互相叠字。整个网格包一层 ScrollArea：
        # 默认 1330×860 完全装得下（不出滚动条），矮窗就纵向滚动。
        self.grid_scroll = ScrollArea(self)
        self.grid_scroll.setWidgetResizable(True)
        self.grid_scroll.setFrameShape(QFrame.NoFrame)
        self.grid_scroll.setStyleSheet(
            "ScrollArea { background: transparent; border: none; }")
        self.grid_scroll.setMinimumHeight(int(120 * self._scale))
        host = QWidget()
        host.setStyleSheet("background: transparent;")
        host_layout = QVBoxLayout(host)
        host_layout.setContentsMargins(0, 0, 0, 0)
        host_layout.setSpacing(0)

        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(int(14 * self._scale))
        grid.setVerticalSpacing(int(14 * self._scale))
        grid.setColumnStretch(0, 5)
        grid.setColumnStretch(1, 4)
        grid.setColumnStretch(2, 5)
        grid.setRowStretch(0, 6)
        grid.setRowStretch(1, 4)

        # ---- 第一列：播放参数
        self.param_card = _ParamCard(self._scale, self)
        for key in BOOST_KEYS:
            spec = config_store.SPEC_BY_KEY[key]
            widget = self._make_widget(spec)
            self.fields[key] = widget
            self.param_card.add_row(_ParamRow(spec, widget, self._scale, self.param_card))

        save_row = QHBoxLayout()
        save_row.setContentsMargins(0, int(theme.SPACING["sm"] * self._scale), 0, 0)
        save_row.setSpacing(int(theme.SPACING["sm"] * self._scale))
        self.btn_save = PrimaryPushButton("保存参数", self.param_card)
        self.btn_save.clicked.connect(self._on_save_clicked)
        save_row.addWidget(self.btn_save, 1)
        self.btn_reload = PushButton("重新载入", self.param_card)
        self.btn_reload.setToolTip("放弃未保存的修改，重新从 config.json 读取")
        self.btn_reload.clicked.connect(self.reload)
        save_row.addWidget(self.btn_reload, 1)
        self.param_card.rows_layout.addLayout(save_row)
        # 1000×660 这种矮窗下，第一行只能分到约 390px，而参数卡内容要 420px，
        # 直接塞进网格会把三行参数叠在一起（实测文字互相压）。包一层可纵滚的
        # ScrollArea，高度不够就滚动，永远不叠。
        self.param_scroll = ScrollArea(self)
        self.param_scroll.setWidgetResizable(True)
        self.param_scroll.setFrameShape(QFrame.NoFrame)
        self.param_scroll.setStyleSheet(
            "ScrollArea { background: transparent; border: none; }")
        # ScrollArea 的 minimumSizeHint 会跟着内容走，矮窗下把整页最小高度
        # 撑到 647（窗口只有 612 可用）。这里显式给一个很小的下限，
        # 高度不够时靠滚动条而不是靠撑破窗口。
        self.param_scroll.setMinimumHeight(int(90 * self._scale))
        self.param_scroll.setWidget(self.param_card)
        grid.addWidget(self.param_scroll, 0, 0)

        # ---- 第二列：运行状态
        grid.addWidget(self._build_run_card(), 0, 1)

        # ---- 第三列：操作 + 已勾选任务（跨两行）
        rc = QVBoxLayout()
        rc.setContentsMargins(0, 0, 0, 0)
        rc.setSpacing(int(14 * self._scale))
        rc.addWidget(self._build_action_card())
        rc.addWidget(self._build_picked_card(), 1)
        grid.addLayout(rc, 0, 2, 2, 1)

        # ---- 第二行左侧：说明 + 快捷键（一张卡两栏）
        grid.addWidget(self._build_merged_card(), 1, 0, 1, 2)
        host_layout.addLayout(grid, 1)
        self.grid_scroll.setWidget(host)
        root.addWidget(self.grid_scroll, 1)

    # ---------------------------------------------------------------- 运行状态
    def _build_run_card(self):
        card = QFrame(self)
        card.setObjectName("boostRunCard")
        card.setStyleSheet(
            "QFrame#boostRunCard {"
            f"  background: {theme.PALETTE['panel']};"
            f"  border: 1px solid {theme.PALETTE['panel_border']};"
            f"  border-radius: {theme.RADIUS['lg']}px;"
            "}"
        )
        outer = QVBoxLayout(card)
        outer.setContentsMargins(int(20 * self._scale), int(16 * self._scale),
                                 int(20 * self._scale), int(16 * self._scale))
        outer.setSpacing(int(8 * self._scale))

        head = QLabel("运行状态", card)
        head.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["section"] * self._scale, 700, theme.TEXT_PRIMARY))
        outer.addWidget(head)

        # 勾选入口：四颗按钮同一行。刷过的任务会自动取消勾选，这里给出
        # 「只挑必修 / 只挑没做的 / 全部重刷 / 全清」四条路，不用为改勾选回工作台。
        # 四颗都只发信号，勾选真身在 shell 的任务树里。
        sel_row = QHBoxLayout()
        sel_row.setContentsMargins(0, 0, 0, 0)
        sel_row.setSpacing(int(5 * self._scale))
        self.btn_select_compulsory = PushButton("选择仅必修", card)
        self.btn_select_compulsory.setToolTip("勾选所有必修且还没刷完的任务")
        self.btn_select_compulsory.clicked.connect(
            lambda: self._request_select("compulsory_pending"))
        self.btn_select_pending = PushButton("选择未完成", card)
        self.btn_select_pending.setToolTip("勾选所有还没刷过的任务，已完成的会自动跳过")
        self.btn_select_pending.clicked.connect(lambda: self._request_select("pending"))
        self.btn_select_all = PushButton("全选", card)
        self.btn_select_all.setToolTip("把所有任务重新勾上，用于整门课从头再刷一遍")
        self.btn_select_all.clicked.connect(lambda: self._request_select("all"))
        self.btn_select_clear = PushButton("清空", card)
        self.btn_select_clear.setToolTip("取消所有勾选（不影响任务状态）")
        self.btn_select_clear.clicked.connect(lambda: self._request_select("clear"))
        for button in (self.btn_select_compulsory, self.btn_select_pending,
                       self.btn_select_all, self.btn_select_clear):
            button.setStyleSheet(
                "PushButton { padding: 0 %dpx; font-size: %dpx; }"
                % (int(6 * self._scale), int(round(12 * self._scale))))
            sel_row.addWidget(button, 1)
        outer.addLayout(sel_row)

        hint = QLabel("「仅必修」= 必修且未完成；「未完成」= 全部没做完的，用于中断后续跑",
                      card)
        hint.setWordWrap(True)
        hint.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["caption"] * self._scale, 400, theme.TEXT_FAINT))
        outer.addWidget(hint)
        outer.addSpacing(int(4 * self._scale))

        # 当前任务：大字标题，长标题省略，全文进 tooltip
        self.task_label = QLabel("等待开始", card)
        self.task_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.task_label.setMinimumWidth(0)
        self.task_label.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["title"] * self._scale, 700, theme.TEXT_PRIMARY))
        outer.addWidget(self.task_label)

        self.select_label = QLabel("已选 0 / 0", card)
        self.select_label.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["caption"] * self._scale, 600, theme.TEXT_MUTED))
        outer.addWidget(self.select_label)
        outer.addSpacing(int(4 * self._scale))

        # 指标改成竖排 kv（效果图 D4）：一行一项，右对齐数字，等宽字体不跳动。
        # metric_label 仍然维护同一份文字（无障碍 + 自检读它），但不占版面。
        self.metric_label = QLabel("", card)
        self.metric_label.setVisible(False)
        outer.addWidget(self.metric_label)

        self._metric_rows = {}
        for key, name, color in (
                ("handled", "已处理", theme.TEXT_BODY),
                ("skipfail", "跳过 / 失败", theme.TEXT_BODY),
                ("minutes", "累计时长", theme.TEXT_BODY),
                ("done", "完成", theme.SUCCESS)):
            row = QHBoxLayout()
            row.setContentsMargins(0, int(2 * self._scale), 0, int(2 * self._scale))
            row.setSpacing(int(8 * self._scale))
            label = QLabel(name, card)
            label.setStyleSheet(
                theme.label_qss(theme.FONT_SIZE["body"] * self._scale, 400, theme.TEXT_MUTED))
            row.addWidget(label)
            row.addStretch(1)
            value = QLabel("0", card)
            value.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            value.setStyleSheet(
                f"background: transparent; color: {color}; "
                f"font-size: {int(round(theme.FONT_SIZE['body'] * self._scale))}px; "
                f"font-weight: 600; font-family: {theme.FONT_MONO};")
            row.addWidget(value)
            outer.addLayout(row)
            self._metric_rows[key] = value

        # 进度一行两件：左边确定型长条（第几个任务），右边环形转圈（运行 / 中止中）。
        # 中止时 Qt 主线程一旦被业务线程的等待拖住，长条只会僵在原地看不出还在动，
        # 环形动画由动画组驱动、不依赖更新数值，能明确回答「它还在收尾，没卡死」。
        outer.addSpacing(int(4 * self._scale))
        progress_row = QHBoxLayout()
        progress_row.setContentsMargins(0, 0, 0, 0)
        progress_row.setSpacing(int(theme.SPACING["sm"] * self._scale))
        self.bar = ProgressBar(card)
        self.bar.setRange(0, 100)
        self.bar.setValue(0)
        self.bar.setFixedHeight(int(7 * self._scale))
        progress_row.addWidget(self.bar, 1)
        self.ring = IndeterminateProgressRing(card, start=False)
        side = int(round(20 * self._scale))
        self.ring.setFixedSize(side, side)
        self.ring.setStrokeWidth(3 if self._scale < 1.3 else 4)
        self.ring.hide()
        progress_row.addWidget(self.ring, 0)
        outer.addLayout(progress_row)

        self.state_label = QLabel("还没有开始。先在工作台勾选任务，再点「开始刷课时」。", card)
        self.state_label.setWordWrap(True)
        self.state_label.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["caption"] * self._scale, 400, theme.TEXT_MUTED))
        outer.addWidget(self.state_label)
        outer.addStretch(1)
        self._refresh_metrics()
        return card

    # ---------------------------------------------------------------- 操作
    def _build_action_card(self):
        card = QFrame(self)
        card.setObjectName("boostActCard")
        card.setStyleSheet(
            "QFrame#boostActCard {"
            f"  background: {theme.PALETTE['panel']};"
            f"  border: 1px solid {theme.PALETTE['panel_border']};"
            f"  border-radius: {theme.RADIUS['lg']}px;"
            "}"
        )
        outer = QVBoxLayout(card)
        outer.setContentsMargins(int(20 * self._scale), int(16 * self._scale),
                                 int(20 * self._scale), int(16 * self._scale))
        outer.setSpacing(int(10 * self._scale))

        head = QLabel("操作", card)
        head.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["section"] * self._scale, 700, theme.TEXT_PRIMARY))
        outer.addWidget(head)

        self.btn_start = PrimaryPushButton("开始刷课时", card)
        self.btn_start.setFixedHeight(int(46 * self._scale))
        self.btn_start.clicked.connect(self._on_start_clicked)
        outer.addWidget(self.btn_start)

        self.btn_stop = PushButton("中止", card)
        self.btn_stop.setFixedHeight(int(42 * self._scale))
        self.btn_stop.setEnabled(False)
        # 危险操作按作用域上色：停止用红描边，主操作用主题色实心
        self.btn_stop.setStyleSheet(
            f"PushButton {{ color: {theme.DANGER}; border: 1px solid {theme.DANGER};"
            f" border-radius: {theme.RADIUS['md']}px;"
            f" background: transparent; font-size: {int(round(14 * self._scale))}px; }}"
            f"PushButton:disabled {{ color: {theme.TEXT_FAINT};"
            f" border: 1px solid {theme.PALETTE['panel_border']}; }}")
        self.btn_stop.clicked.connect(self._on_stop_clicked)
        outer.addWidget(self.btn_stop)
        return card

    # ---------------------------------------------------------------- 已勾选任务
    def _build_picked_card(self):
        card = QFrame(self)
        card.setObjectName("boostPickedCard")
        card.setStyleSheet(
            "QFrame#boostPickedCard {"
            f"  background: {theme.PALETTE['panel']};"
            f"  border: 1px solid {theme.PALETTE['panel_border']};"
            f"  border-radius: {theme.RADIUS['lg']}px;"
            "}"
        )
        outer = QVBoxLayout(card)
        outer.setContentsMargins(int(20 * self._scale), int(16 * self._scale),
                                 int(16 * self._scale), int(12 * self._scale))
        outer.setSpacing(int(8 * self._scale))

        head_row = QHBoxLayout()
        head_row.setContentsMargins(0, 0, 0, 0)
        head_row.setSpacing(int(8 * self._scale))
        head = QLabel("已勾选任务", card)
        head.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["section"] * self._scale, 700, theme.TEXT_PRIMARY))
        head_row.addWidget(head)
        head_row.addStretch(1)
        self.picked_count = QLabel("0 项", card)
        self.picked_count.setStyleSheet(
            f"background: {theme.PALETTE['metric']}; color: {theme.ACCENT};"
            f" border-radius: {int(9 * self._scale)}px; padding: 2px 8px;"
            f" font-size: {int(round(theme.FONT_SIZE['caption'] * self._scale))}px;"
            f" font-weight: 600;")
        head_row.addWidget(self.picked_count)
        outer.addLayout(head_row)

        # 按单元快选（用户 m00560）：右列这块本来大片留白，而整门 200+ 个任务
        # 逐条勾太笨。一个单元一颗小按钮，点 U5 就只勾 U5 的课。
        # 单元列表与「已勾几个」都由 shell 推过来，本页不碰任务数据。
        # 标题与提示并成一行（用户 m00753 的截图里这两行也占了不少高度）。
        unit_row = QHBoxLayout()
        unit_row.setContentsMargins(0, 0, 0, 0)
        unit_row.setSpacing(int(8 * self._scale))
        self.unit_head = QLabel("按单元选择", card)
        self.unit_head.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["caption"] * self._scale, 600,
                            theme.TEXT_SECONDARY))
        unit_row.addWidget(self.unit_head)
        unit_row.addStretch(1)
        self.unit_hint = QLabel("点一下勾上，再点取消", card)
        self.unit_hint.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["caption"] * self._scale, 400,
                            theme.TEXT_FAINT))
        unit_row.addWidget(self.unit_hint)
        outer.addLayout(unit_row)

        self.unit_scroll = ScrollArea(card)
        self.unit_scroll.setWidgetResizable(True)
        self.unit_scroll.setFrameShape(QFrame.NoFrame)
        self.unit_scroll.setStyleSheet(
            "ScrollArea { background: transparent; border: none; }")
        # 单元多起来（财经英语 12 个单元）一颗一行会把卡片撑爆：给个上限，
        # 超出部分在框里滚，不挤占下面「已勾选任务」清单。
        self.unit_scroll.setMaximumHeight(int(104 * self._scale))
        self.unit_scroll.setMinimumHeight(int(34 * self._scale))
        self.unit_host = QWidget()
        self.unit_host.setStyleSheet("background: transparent;")
        self.unit_grid = QGridLayout(self.unit_host)
        self.unit_grid.setContentsMargins(0, 0, 4, 0)
        self.unit_grid.setHorizontalSpacing(int(6 * self._scale))
        self.unit_grid.setVerticalSpacing(int(6 * self._scale))
        self.unit_scroll.setWidget(self.unit_host)
        outer.addWidget(self.unit_scroll)
        self._unit_buttons = []
        self._unit_sig = ()
        # 用户 m02182：单元按钮要能多选（点一下选、再点取消）。两组标签：
        # _unit_full 里的单元整块勾满了（点亮实心），_unit_partial 里只勾了
        # 一部分（描边不实心）。
        self._unit_full = frozenset()
        self._unit_partial = frozenset()

        self.picked_scroll = ScrollArea(card)
        self.picked_scroll.setWidgetResizable(True)
        self.picked_scroll.setFrameShape(QFrame.NoFrame)
        self.picked_scroll.setStyleSheet(
            "ScrollArea { background: transparent; border: none; }")
        self.picked_host = QWidget()
        self.picked_host.setStyleSheet("background: transparent;")
        self.picked_list = QVBoxLayout(self.picked_host)
        self.picked_list.setContentsMargins(0, 0, 4, 0)
        self.picked_list.setSpacing(int(4 * self._scale))
        self.picked_empty = QLabel("还没有勾选任务。回工作台点「扫描任务列表」再勾选，"
                                  "或点上面「选择未完成」。", self.picked_host)
        self.picked_empty.setWordWrap(True)
        self.picked_empty.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["caption"] * self._scale, 400, theme.TEXT_FAINT))
        self.picked_list.addWidget(self.picked_empty)
        self.picked_list.addStretch(1)
        self.picked_scroll.setMinimumHeight(int(80 * self._scale))
        self.picked_scroll.setWidget(self.picked_host)
        outer.addWidget(self.picked_scroll, 1)
        self._picked_widgets = []
        self._picked_sig = ()
        return card

    def set_picked_tasks(self, rows):
        """shell 把当前勾选的任务名推过来，本页只负责显示（不参与勾选逻辑）。

        内容没变就直接返回：勾选一个任务时 shell 会推一次全量清单，若每次都
        拆掉重建，202 个任务下每个勾选动作都是 200+ 次控件创建销毁（实测
        全选 40~55 秒，用户 m00118 报「点一下卡死」）。整表只在清单真变了时重建。
        """
        if self._run_on_ui(lambda: self.set_picked_tasks(rows)):
            return
        rows = [str(r or "").strip() for r in (rows or [])]
        rows = [r for r in rows if r]
        if tuple(rows) == self._picked_sig:
            return
        self._picked_sig = tuple(rows)
        for widget in self._picked_widgets:
            widget.setParent(None)
            widget.deleteLater()
        self._picked_widgets = []
        self.picked_empty.setVisible(not rows)
        self.picked_count.setText("%d 项" % len(rows))
        for name in rows:
            row = QWidget(self.picked_host)
            row.setStyleSheet("background: transparent;")
            line = QHBoxLayout(row)
            line.setContentsMargins(0, int(2 * self._scale), 0, int(2 * self._scale))
            line.setSpacing(int(8 * self._scale))
            dot = QLabel("", row)
            dot.setFixedSize(int(8 * self._scale), int(8 * self._scale))
            dot.setStyleSheet(
                f"background: {theme.ACCENT}; border-radius: {int(4 * self._scale)}px;")
            line.addWidget(dot, 0, Qt.AlignVCenter)
            label = QLabel(name, row)
            label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            label.setMinimumWidth(0)
            label.setToolTip(name)
            label.setStyleSheet(
                theme.label_qss(theme.FONT_SIZE["caption"] * self._scale, 500,
                                theme.TEXT_BODY))
            line.addWidget(label, 1)
            tag = QLabel("待处理", row)
            tag.setStyleSheet(
                f"background: {theme.PALETTE['metric']}; color: {theme.TEXT_FAINT};"
                f" border-radius: {int(8 * self._scale)}px; padding: 1px 6px;"
                f" font-size: {int(round(11 * self._scale))}px;")
            line.addWidget(tag, 0)
            self.picked_list.insertWidget(self.picked_list.count() - 1, row)
            self._picked_widgets.append(row)

    # ---------------------------------------------------------------- 按单元快选
    def set_units(self, units):
        """shell 推过来的单元清单：[(unit_label, total, selected), ...]。

        顺序跟工作台任务清单一致。内容没变就直接返回 —— 理由同 set_picked_tasks：
        勾选一次会推一次全量，每次都重建按钮的话，勾选会明显发卡。
        """
        if self._run_on_ui(lambda: self.set_units(units)):
            return
        rows = []
        for item in (units or []):
            try:
                label = str(item[0] or "").strip()
                total = int(item[1])
                selected = int(item[2])
            except (TypeError, ValueError, IndexError):
                continue
            if not label:
                continue
            rows.append((label, total, selected))
        signature = tuple(rows)
        if signature == self._unit_sig:
            return
        self._unit_sig = signature
        for button in self._unit_buttons:
            button.setParent(None)
            button.deleteLater()
        self._unit_buttons = []
        # 「全选」固定第一颗，等价于运行卡里的「全选」，放这儿少跑一趟；
        # 其余一颗单元一颗，按钮上只写短标签（U5 / 预备），全名进 tooltip。
        entries = [("全选", "__all__", -1, "勾选全部单元的任务（整门课重刷）")]
        for label, total, _sel in rows:
            entries.append((unit_chip_text(label), label, total,
                            "%s：%d 个任务" % (label, total)))
        # 先按 6 列（高分屏 5 列）摆，摆不进两行就把列数往上抬 —— 13 颗
        # （12 个单元 + 全选）正好 7 列两行，不用在框里滚。
        columns = 5 if self._scale >= 1.15 else 6
        while columns < 8 and -(-len(entries) // columns) > 2:
            columns += 1
        for index, (chip, value, _total, tip) in enumerate(entries):
            button = PushButton(chip, self.unit_host)
            button.setCursor(Qt.PointingHandCursor)
            button.setProperty("unitValue", value)
            button.setToolTip(tip)
            button.clicked.connect(lambda _=False, v=value: self._request_unit(v))
            self.unit_grid.addWidget(button, index // columns, index % columns)
            self._unit_buttons.append(button)
        for column in range(columns):
            self.unit_grid.setColumnStretch(column, 1)
        # 短标签一列能放 6 颗，12 个单元 + 全选正好两行；超过三行才在框里滚
        rows_used = min(3, -(-len(entries) // columns))
        row_height = int(round(30 * self._scale))
        spacing = int(6 * self._scale)
        self.unit_scroll.setMaximumHeight(
            rows_used * row_height + max(0, rows_used - 1) * spacing + spacing)
        self._restyle_unit_chips()
        # 重建出来的按钮默认是亮的；跑起来时勾选入口应该保持灰着，
        # 否则中途刷新任务清单会凭空冒出几颗能点的单元按钮。
        for button in self._unit_buttons:
            button.setEnabled(not self._running)

    def set_active_unit(self, unit_label: str):
        """老接口：只点亮一个单元（多选改造后由 set_selected_units 代理）。"""
        self.set_selected_units([unit_label] if str(unit_label or "").strip() else [])

    def set_selected_units(self, full_units, partial_units=None):
        """按「哪些单元整块勾满 / 哪些只勾了一部分」重刷按钮。

        用户 m02182 的截图批注：「可以多选单元，点一下选，再次点击则取消勾选」。
        所以这里不再是「唯一单元」，而是两组标签：
        - full_units 里的单元整块勾满 → 实心主题色（看上去就是「点上了」）；
        - partial_units 里的单元只勾了一部分 → 描边主题色、底色不变（提示还有没勾的）；
        - 其余回落底色。
        """
        if self._run_on_ui(lambda: self.set_selected_units(full_units, partial_units)):
            return
        full = frozenset(
            str(label or "").strip() for label in (full_units or [])
            if str(label or "").strip())
        partial = frozenset(
            str(label or "").strip() for label in (partial_units or [])
            if str(label or "").strip()) - full
        if full == self._unit_full and partial == self._unit_partial:
            return
        self._unit_full = full
        self._unit_partial = partial
        self._restyle_unit_chips()

    def _restyle_unit_chips(self):
        """重刷单元按钮配色：勾满实心、部分勾描边、没勾底色。"""
        full = self._unit_full
        partial = self._unit_partial
        for button in getattr(self, "_unit_buttons", []):
            try:
                value = button.property("unitValue")
            except RuntimeError:
                continue
            if value in full:
                background, color = theme.ACCENT, theme.PALETTE["panel"]
                border, weight = theme.ACCENT, 600
            elif value in partial:
                background, color = theme.PALETTE["metric"], theme.ACCENT
                border, weight = theme.ACCENT, 600
            else:
                background, color = theme.PALETTE["metric"], theme.TEXT_BODY
                border, weight = theme.PALETTE["panel_border"], 500
            button.setStyleSheet(
                "PushButton {"
                f"  background: {background}; color: {color};"
                f"  border: 1px solid {border};"
                f"  border-radius: {theme.RADIUS['sm']}px;"
                f"  padding: 0 {int(6 * self._scale)}px;"
                f"  font-size: {int(round(12 * self._scale))}px;"
                f"  font-weight: {weight};"
                "}")

    def _request_unit(self, value: str):
        """按单元按钮：跑起来以后改勾选没意义，跟其它勾选入口一样只在空闲时发。"""
        if self._running:
            return
        self.unitSelectRequested.emit(str(value or ""))

    def unit_buttons(self):
        """自检用：拿到当前的单元按钮（第一颗是「全选」，文字是短标签）。"""
        return list(getattr(self, "_unit_buttons", []))

    def selected_units(self):
        """自检用：(整块勾满的单元, 只勾了一部分的单元)，都是冻结集合。"""
        return (set(self._unit_full), set(self._unit_partial))

    # ---------------------------------------------------------------- 说明 + 快捷键
    def _build_merged_card(self):
        """说明与快捷键合成一张卡，中间一条竖分隔线（用户 m01053 的 A 方案）。"""
        card = QFrame(self)
        card.setObjectName("boostKeyCard")
        card.setStyleSheet(
            "QFrame#boostKeyCard {"
            f"  background: {theme.PALETTE['panel']};"
            f"  border: 1px solid {theme.PALETTE['panel_border']};"
            f" border-radius: {theme.RADIUS['lg']}px;"
            "}"
        )
        outer = QVBoxLayout(card)
        outer.setContentsMargins(int(20 * self._scale), int(14 * self._scale),
                                 int(20 * self._scale), int(14 * self._scale))
        outer.setSpacing(0)
        cols = QHBoxLayout()
        cols.setContentsMargins(0, 0, 0, 0)
        cols.setSpacing(int(22 * self._scale))
        outer.addLayout(cols)

        # ---- 左：说明
        left_host = QWidget(card)
        left_host.setStyleSheet("background: transparent;")
        left = QVBoxLayout(left_host)
        left.setContentsMargins(0, 0, 0, 0)
        left.setSpacing(int(2 * self._scale))
        head = QLabel("说明", left_host)
        head.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["section"] * self._scale, 700, theme.TEXT_PRIMARY))
        left.addWidget(head)
        for name, value in (("保活", "无音视频分支停 90 秒"),
                            ("轮数", "每段播 2 轮"),
                            ("续跑", "中途停下可接着刷"),
                            ("重刷", "点「全选」整门重来")):
            row = QHBoxLayout()
            row.setContentsMargins(0, int(3 * self._scale), 0, int(3 * self._scale))
            row.setSpacing(int(8 * self._scale))
            label = QLabel(name, left_host)
            label.setFixedWidth(int(46 * self._scale))
            label.setStyleSheet(
                theme.label_qss(theme.FONT_SIZE["caption"] * self._scale, 400,
                                theme.TEXT_MUTED))
            row.addWidget(label)
            text = QLabel(value, left_host)
            text.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            text.setStyleSheet(
                theme.label_qss(theme.FONT_SIZE["caption"] * self._scale, 600,
                                theme.TEXT_BODY))
            row.addWidget(text, 1)
            left.addLayout(row)
        left.addStretch(1)
        cols.addWidget(left_host, 1)

        # ---- 竖分隔线
        rule = QFrame(card)
        rule.setFixedWidth(1)
        rule.setStyleSheet(
            f"background: {theme.PALETTE['panel_border']}; border: none;")
        cols.addWidget(rule)

        # ---- 右：快捷键
        right_host = QWidget(card)
        right_host.setStyleSheet("background: transparent;")
        right = QVBoxLayout(right_host)
        right.setContentsMargins(0, 0, 0, 0)
        right.setSpacing(int(2 * self._scale))
        key_head = QLabel("快捷键", right_host)
        key_head.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["section"] * self._scale, 700, theme.TEXT_PRIMARY))
        right.addWidget(key_head)
        # 键帽宽度按最长那条的实测文字宽度算，别写死 84px：12px 等宽下
        # 「F5 / Ctrl+R」要 124px，写死 84 会把它截成「5 / Ctrl+R」
        # （用户 m00588 报「F5 被挡住了看不见」）。
        key_font = QFont(str(theme.FONT_MONO).split(",")[0].strip().strip("'\""))
        key_font.setPixelSize(int(round(theme.FONT_SIZE["caption"] * self._scale)))
        metrics = QFontMetrics(key_font)
        self._keycap_width = max(
            metrics.horizontalAdvance(keys) for keys, _ in SHORTCUT_TABLE
        ) + int(round(20 * self._scale))
        self.shortcut_labels = []
        for keys, action in SHORTCUT_TABLE:
            row = QHBoxLayout()
            row.setContentsMargins(0, int(3 * self._scale), 0, int(3 * self._scale))
            row.setSpacing(int(10 * self._scale))
            key_label = QLabel(keys, right_host)
            key_label.setAlignment(Qt.AlignCenter)
            key_label.setFixedWidth(self._keycap_width)
            key_label.setStyleSheet(
                f"background: {theme.PALETTE['metric']}; color: {theme.TEXT_BODY};"
                f" border: 1px solid {theme.PALETTE['panel_border']};"
                f" border-radius: {theme.RADIUS['sm']}px; padding: 2px 6px;"
                f" font-size: {int(round(theme.FONT_SIZE['caption'] * self._scale))}px;"
                f" font-family: {theme.FONT_MONO};")
            row.addWidget(key_label, 0)
            action_label = QLabel(action, right_host)
            action_label.setStyleSheet(
                theme.label_qss(theme.FONT_SIZE["caption"] * self._scale, 400,
                                theme.TEXT_SECONDARY))
            row.addWidget(action_label, 1)
            right.addLayout(row)
            self.shortcut_labels.append((key_label, action_label))
        right.addStretch(1)
        cols.addWidget(right_host, 1)
        return card

    def _make_widget(self, spec):
        kind = spec.get("kind", "float")
        if kind == "int":
            spin = SpinBox()
            spin.setRange(int(spec.get("min", 1)), int(spec.get("max", 50)))
            spin.setSingleStep(int(spec.get("step", 1)))
            spin.setMinimumWidth(int(140 * self._scale))
            return spin
        spin = DoubleSpinBox()
        spin.setDecimals(int(spec.get("decimals", 1)))
        spin.setRange(float(spec.get("min", 0.0)), float(spec.get("max", 600.0)))
        spin.setSingleStep(float(spec.get("step", 1.0)))
        spin.setMinimumWidth(int(140 * self._scale))
        return spin

    # ------------------------------------------------------------ 读写
    def reload(self):
        """从 config.json 读回三个参数。"""
        path = self._config_path or config_store.config_path()
        data = config_store.load_config(path)
        self._config = data
        self.set_config(data)
        self.state_label.setText("还没有开始。先在工作台勾选任务，再点「开始刷课时」。")

    def set_config(self, data):
        """外部（设置页保存后）推过来的新配置，同步到三个输入框。"""
        data = dict(data or {})
        for key, widget in self.fields.items():
            kind = config_store.SPEC_BY_KEY.get(key, {}).get("kind", "float")
            value = data.get(key, config_store.DEFAULT_CONFIG.get(key))
            try:
                if kind == "int":
                    widget.setValue(int(float(value)))
                else:
                    widget.setValue(float(value))
            except (TypeError, ValueError):
                widget.setValue(config_store.DEFAULT_CONFIG.get(key, 0))

    def collect(self) -> dict:
        """只收敛本页三个参数，其余字段沿用磁盘上的原值。"""
        path = self._config_path or config_store.config_path()
        data = dict(config_store.load_config(path))
        for key, widget in self.fields.items():
            kind = config_store.SPEC_BY_KEY.get(key, {}).get("kind", "float")
            data[key] = int(widget.value()) if kind == "int" else float(widget.value())
        return data

    def _on_save_clicked(self) -> bool:
        path = self._config_path or config_store.config_path()
        try:
            written = config_store.save_config(self.collect(), path)
        except Exception as exc:
            self.state_label.setText(f"保存失败：{str(exc)[:120]}")
            return False
        self._config = config_store.load_config(written)
        self.configSaved.emit(dict(self._config))
        self.state_label.setText("参数已写入 config.json，重启软件后完全生效。")
        return True

    # ------------------------------------------------------------ 运行态
    def _on_start_clicked(self):
        if self._running:
            return
        self.startRequested.emit()

    def _request_select(self, kind: str):
        """勾选入口：只在空闲时可用（跑起来以后改勾选没意义）。"""
        if self._running:
            return
        self.selectRequested.emit(kind)

    def set_selection(self, selected: int, total: int):
        """shell 每次勾选变化都推一次，本页只显示「已选 N / M」。"""
        if self._run_on_ui(lambda: self.set_selection(selected, total)):
            return
        self._sel_selected = max(0, int(selected))
        self._sel_total = max(0, int(total))
        self.select_label.setText(f"已选 {self._sel_selected} / {self._sel_total}")

    def selection(self):
        return self._sel_selected, self._sel_total

    def _on_stop_clicked(self):
        if not self._running:
            # 运行态已经收尾时按钮本该是灰的；真被点到就顺手清一次，别留死状态
            self.btn_stop.setEnabled(False)
            self.btn_stop.setText("中止")
            return
        self.stopRequested.emit()
        self.btn_stop.setEnabled(False)
        self.btn_stop.setText("正在中止…")
        self.state_label.setText("已请求中止，当前音视频会尽快停下。")
        # 长条会把停在原位的数值冻住，此时只有环形还在转，一眼能看出「在收尾」
        self._spin(True)

    def begin_run(self, total: int):
        """shell 在真正起线程前调用。"""
        if self._run_on_ui(lambda: self.begin_run(total)):
            return
        self._running = True
        self._total = max(0, int(total))
        self._done = 0
        self._skipped = 0
        self._failed = 0
        self._minutes = 0.0
        self.task_label.setText("准备中…")
        self.task_label.setToolTip("")
        self.bar.setRange(0, max(1, self._total))
        self.bar.setValue(0)
        self.state_label.setText(f"共 {self._total} 个任务，只刷音视频，不做题、不提交。")
        self.btn_start.setEnabled(False)
        self.btn_start.setText("刷课时中…")
        self.btn_stop.setText("中止")
        self.btn_stop.setEnabled(True)
        self._set_select_enabled(False)
        self._spin(True)
        self._refresh_metrics()

    def update_task(self, display: str, status: str, reason: str = ""):
        """一个任务结束时推一条：status = boost / skip / error。"""
        if self._run_on_ui(lambda: self.update_task(display, status, reason)):
            return
        display = str(display or "").strip() or "（未命名任务）"
        self.task_label.setText(display)
        self.task_label.setToolTip(display)
        if status == "boost":
            self._done += 1
            self._minutes += _parse_minutes(reason)
        elif status == "skip":
            # 没有音视频 / 播不动的那类会在 reason 里带「保活 90 秒」或
            # 「保活 1.5 分钟」，时间照记；「未能打开该任务」这类抠不出数字，
            # 按 0 算，不会虚增。
            self._skipped += 1
            if "保活" in str(reason or ""):
                self._minutes += _parse_minutes(reason)
        else:
            self._failed += 1
        handled = self._done + self._skipped + self._failed
        self.bar.setValue(min(handled, self.bar.maximum()))
        self._refresh_metrics()
        tail = {"boost": "已完成", "skip": "跳过", "error": "失败"}.get(status, status)
        detail = f"（{reason}）" if reason else ""
        self.state_label.setText(f"上一个任务：{tail}{detail}")

    def end_run(self, stopped: bool, summary: str = ""):
        # 这一条是「点中止 → 窗口消失」的直接入口：以前 RunController 的刷课时
        # 线程会直接调到这里，_spin(False) 在工作线程里停主线程的动画，进程崩。
        if self._run_on_ui(lambda: self.end_run(stopped, summary)):
            return
        self._running = False
        self._spin(False)
        self.btn_start.setEnabled(True)
        self.btn_start.setText("开始刷课时")
        self.btn_stop.setEnabled(False)
        self.btn_stop.setText("中止")
        self._set_select_enabled(True)
        if stopped:
            self.state_label.setText(summary or "刷课时已停止。")
        else:
            self.state_label.setText(summary or "刷课时结束。")
        self.task_label.setText("等待开始")
        self.task_label.setToolTip("")
        self._refresh_metrics()

    def _spin(self, on: bool):
        """环形转圈只管「还在动」这件事：开始、中止中亮，结束灭。"""
        ring = getattr(self, "ring", None)
        if ring is None:
            return
        if on:
            ring.show()
            ring.start()
        else:
            ring.stop()
            ring.hide()

    def set_busy(self, busy: bool):
        """别的入口（扫描 / 自动处理 / 退出）占着时，本页按钮一起灰掉。"""
        if self._run_on_ui(lambda: self.set_busy(busy)):
            return
        if busy and not self._running:
            self.btn_start.setEnabled(False)
        elif not busy and not self._running:
            self.btn_start.setEnabled(True)
        self.btn_save.setEnabled(not busy)
        self.btn_reload.setEnabled(not busy)
        if not self._running:
            self._set_select_enabled(not busy)

    def _set_select_enabled(self, enabled: bool):
        """跑起来或别的入口占着时，勾选按钮一起灰掉。"""
        for name in ("btn_select_compulsory", "btn_select_pending",
                     "btn_select_all", "btn_select_clear"):
            button = getattr(self, name, None)
            if button is not None:
                button.setEnabled(enabled)
        for button in getattr(self, "_unit_buttons", []):
            try:
                button.setEnabled(enabled)
            except RuntimeError:
                continue

    def _refresh_metrics(self):
        handled = self._done + self._skipped + self._failed
        text = (f"已处理 {handled}/{self._total} · 完成 {self._done} · "
                f"跳过 {self._skipped} · 失败 {self._failed} · "
                f"累计 {self._minutes:.1f} 分钟")
        self.metric_label.setText(text)
        rows = getattr(self, "_metric_rows", None)
        if not rows:
            return
        rows["handled"].setText("%d / %d" % (handled, self._total))
        rows["skipfail"].setText("%d / %d" % (self._skipped, self._failed))
        rows["minutes"].setText("%.1f min" % self._minutes)
        rows["done"].setText(str(self._done))

    # ------------------------------------------------------------ 自检用
    def is_running(self) -> bool:
        return bool(self._running)


def _parse_minutes(text: str) -> float:
    """从「保活 1.5 分钟」「保活 90 秒」这类回调文案里抠出**分钟数**。

    带「秒」的按 60 折算：否则「保活 90 秒」会被当成 90 分钟，累计时长虚高一大截。
    抠不到（例如「未能打开该任务」）按 0 算。
    """
    raw = str(text or "")
    digits = ""
    start = -1
    for index, char in enumerate(raw):
        if char.isdigit() or (char == "." and digits and "." not in digits):
            if not digits:
                start = index
            digits += char
        elif digits:
            break
    if not digits:
        return 0.0
    try:
        value = float(digits)
    except ValueError:
        return 0.0
    # 数字后面紧跟「秒」就折算成分钟；「分钟」或没写单位的按分钟算
    tail = raw[start + len(digits):] if start >= 0 else ""
    if tail.lstrip().startswith("秒"):
        return round(value / 60.0, 2)
    return value

# -*- coding: utf-8 -*-
"""设置页（阶段 B）：把 config_editor.py 的孤岛窗口吸收进主界面。

布局照 LosslessCut 的 Settings：左标签 + 右控件的两列表格，按功能分组，
每个设置块统一的竖直节奏；高级项默认收起。
保存仍走 config.json 原路径、原 key 名——Config.from_json 一个字节没动。
"""
import os

from PyQt5.QtCore import QEasingCurve, QPropertyAnimation, Qt, pyqtSignal
from PyQt5.QtGui import QFontMetrics
from PyQt5.QtWidgets import (
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from qfluentwidgets import (
    ComboBox,
    DoubleSpinBox,
    LineEdit,
    PasswordLineEdit,
    PlainTextEdit,
    PrimaryPushButton,
    PushButton,
    ScrollArea,
    SpinBox,
    SwitchButton,
)

from core import answer_bank as answer_bank_mod
from core import browser as browser_mod
from ui import config_store, profiles, theme
from ui.widgets.dialogs import ConfirmDialog, toast

LABEL_COL_WIDTH = 190


class _NavItem(QWidget):
    """设置页左侧的分类项。

    不用 PushButton：qfluentwidgets 的按钮是自绘的，QSS 的 background 与
    text-align 都不生效，一排分类会变成等高灰块、文字居中。这里用普通 QWidget
    + WA_StyledBackground，样式完全走 QSS，和左轨的导航项观感一致。
    """

    clicked = pyqtSignal(str)

    def __init__(self, key: str, text: str, scale: float = 1.0, parent=None):
        super().__init__(parent)
        self.key = key
        self._scale = scale
        self._active = False
        self.setObjectName("settingsNavItem")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedHeight(int(34 * scale))
        line = QHBoxLayout(self)
        line.setContentsMargins(int(10 * scale), 0, int(10 * scale), 0)
        line.setSpacing(0)
        self.label = QLabel(text, self)
        self.label.setStyleSheet("background: transparent;")
        line.addWidget(self.label)
        self._apply()

    def set_active(self, active: bool):
        self._active = bool(active)
        self._apply()

    def _apply(self):
        scale = self._scale
        size = int(round(theme.FONT_SIZE["body"] * scale))
        radius = int(9 * scale)
        if self._active:
            self.setStyleSheet(
                "QWidget#settingsNavItem { background: %s; border-radius: %dpx; }"
                % (theme.PALETTE["metric"], radius))
            color, weight = theme.ACCENT, 600
        else:
            self.setStyleSheet(
                "QWidget#settingsNavItem { background: transparent;"
                " border-radius: %dpx; }" % radius)
            color, weight = theme.TEXT_SECONDARY, 400
        self.label.setStyleSheet(
            theme.label_qss(size, weight, color))

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.clicked.emit(self.key)
        super().mousePressEvent(event)


class _PathPicker(QWidget):
    """一行路径输入：左边可手输/粘贴，右边一颗「选择题库…」按钮。

    3.9.58（用户 m02081）：「题库目录」原来是纯手输，Windows 路径又长、反斜杠
    在输入框里还容易打成两个，用户得先开资源管理器复制路径再粘回来。现在点按钮
    直接选那个 .md，文件夹和书名一起自动填好，不用碰路径。

    只负责摆控件，选完之后的读取与填值都留在 SettingsPage 里做，
    这样离线自检可以把文件框换成固定路径，不会卡在模态框上。
    """

    def __init__(self, spec, scale=1.0, parent=None):
        super().__init__(parent)
        self.setStyleSheet("background: transparent;")
        line = QHBoxLayout(self)
        line.setContentsMargins(0, 0, 0, 0)
        line.setSpacing(int(theme.SPACING["sm"] * scale))
        self.line_edit = LineEdit(self)
        self.line_edit.setPlaceholderText(spec.get("placeholder", ""))
        self.line_edit.setClearButtonEnabled(True)
        self.line_edit.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        line.addWidget(self.line_edit, 1)
        self.button = PushButton(spec.get("browse_text") or "浏览…", self)
        self.button.setToolTip(spec.get("browse_hint") or "")
        line.addWidget(self.button)


class _FieldRow(QWidget):
    """一行设置：左标签（+可选说明），右控件。"""

    def __init__(self, spec, widget, scale=1.0, parent=None):
        super().__init__(parent)
        self.setStyleSheet("background: transparent;")
        self.spec = spec
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 6, 0, 6)
        row.setSpacing(int(theme.SPACING["md"] * scale))

        left = QVBoxLayout()
        left.setContentsMargins(0, 0, 0, 0)
        left.setSpacing(2)
        name = QLabel(spec["label"], self)
        name.setFixedWidth(int(LABEL_COL_WIDTH * scale))
        name.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        name.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["body"] * scale, 600, theme.TEXT_PRIMARY))
        left.addWidget(name)
        hint = spec.get("hint") or ""
        if hint:
            hint_label = QLabel(hint, self)
            hint_label.setFixedWidth(int(LABEL_COL_WIDTH * scale))
            hint_label.setWordWrap(True)
            hint_label.setStyleSheet(
                theme.label_qss(theme.FONT_SIZE["caption"] * scale, 400, theme.TEXT_MUTED))
            left.addWidget(hint_label)
        left.addStretch(1)
        row.addLayout(left)

        widget.setParent(self)
        row.addWidget(widget, 1)


class _CardFrame(QFrame):
    """设置页卡片外壳：标题 + 可选副标题 + 一条分隔线 + 内容区。

    _GroupCard 与 _ProfileCard 原来各写了一份完全相同的外壳（背景、圆角、
    内边距、标题字号、分隔线），差别只有内容区放什么。外壳收在这里，子类
    构造完直接往 self.body 里塞控件。

    spacing 是内容区的行距名（theme.SPACING 的键）：一组设置项要贴紧（None
    = 0），配置组那三行要松一点（"sm"）。
    """

    def __init__(self, title, subtitle="", scale=1.0, parent=None, spacing=None):
        super().__init__(parent)
        self.setObjectName("settingsCard")
        self.setStyleSheet(
            "QFrame#settingsCard {"
            f"  background: {theme.PALETTE['panel']};"
            f"  border: 1px solid {theme.PALETTE['panel_border']};"
            f"  border-radius: {theme.RADIUS['lg']}px;"
            "}"
        )
        outer = QVBoxLayout(self)
        outer.setContentsMargins(int(20 * scale), int(18 * scale),
                                 int(20 * scale), int(16 * scale))
        outer.setSpacing(int(theme.SPACING["sm"] * scale))

        head = QLabel(title, self)
        head.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["section"] * scale, 700, theme.TEXT_PRIMARY))
        outer.addWidget(head)
        if subtitle:
            sub = QLabel(subtitle, self)
            sub.setWordWrap(True)
            sub.setStyleSheet(
                theme.label_qss(theme.FONT_SIZE["caption"] * scale, 400, theme.TEXT_SECONDARY))
            outer.addWidget(sub)
        rule = QFrame(self)
        rule.setFixedHeight(1)
        rule.setStyleSheet(f"background: {theme.PALETTE['panel_border']}; border: none;")
        outer.addSpacing(int(theme.SPACING["xs"] * scale))
        outer.addWidget(rule)

        self.body = QVBoxLayout()
        self.body.setContentsMargins(0, int(theme.SPACING["xs"] * scale), 0, 0)
        self.body.setSpacing(0 if spacing is None else int(theme.SPACING[spacing] * scale))
        outer.addLayout(self.body)


class _GroupCard(_CardFrame):
    """一组设置卡片：标题 + 副标题 + 若干行。"""

    def __init__(self, title, subtitle, scale=1.0, parent=None):
        super().__init__(title, subtitle, scale, parent)
        # 一组里的设置项贴着排，不留行距（原来就是 setSpacing(0)）
        self.rows_layout = self.body
        self.rows = []

    def add_row(self, row):
        self.rows_layout.addWidget(row)
        self.rows.append(row)


class _ProfileCard(_CardFrame):
    """配置组卡片（3.9.36）：在设置页里改 / 存 / 切配置组。

    以前只有启动配置页能选组：进了主界面想换一组账号密码，得先关掉软件重开。
    这张卡把组切换搬进设置页，行为与启动页一致：

    1. **切组先存盘**：换下拉之前先把当前组的编辑写回它自己的 JSON，
       避免「改了没保存就切走」丢改动；
    2. **一个组一份完整配置**：组文件里是 17 个键的全量 config，
       保存写的是当前组的路径，不是死写项目根 config.json；
    3. **第一组不能删**：它固定对应项目根的 config.json，老用户升级上来就在这组。

    本类只摆控件，所有读写与提示都留在 SettingsPage 里做，方便离线自检。
    """

    def __init__(self, scale: float = 1.0, parent=None):
        super().__init__(
            "配置组",
            "一个配置组 = 一份完整配置（账号 / 模型 / 语音 / 刷课时）。"
            "换组前会自动把当前组存盘；切换后用「保存并重启」才会按新组重新登录。",
            scale, parent, spacing="sm")
        body = self.body

        # ---- 第一行：选组 + 新建 / 复制 / 删除
        pick = QHBoxLayout()
        pick.setContentsMargins(0, 0, 0, 0)
        pick.setSpacing(int(theme.SPACING["sm"] * scale))
        pick_label = QLabel("当前组", self)
        pick_label.setFixedWidth(int(LABEL_COL_WIDTH * scale))
        pick_label.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["body"] * scale, 600, theme.TEXT_PRIMARY))
        pick.addWidget(pick_label)
        self.group_box = ComboBox(self)
        # 窄窗下让下拉自己缩，别把右侧三颗按钮顶出去
        self.group_box.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.group_box.setMinimumWidth(int(160 * scale))
        pick.addWidget(self.group_box, 1)
        self.btn_new = PushButton("新建组", self)
        self.btn_new.setToolTip("新建一份空配置组（默认值起步）")
        pick.addWidget(self.btn_new)
        self.btn_copy = PushButton("复制组", self)
        self.btn_copy.setToolTip("把当前组整份复制成一个新组，改账号不用从零填")
        pick.addWidget(self.btn_copy)
        self.btn_delete = PushButton("删除组", self)
        self.btn_delete.setToolTip("删掉当前组和它的配置文件（第一组不能删）")
        pick.addWidget(self.btn_delete)
        body.addLayout(pick)

        # ---- 第二行：组名 + 改名
        rename = QHBoxLayout()
        rename.setContentsMargins(0, 0, 0, 0)
        rename.setSpacing(int(theme.SPACING["sm"] * scale))
        rename_label = QLabel("组名", self)
        rename_label.setFixedWidth(int(LABEL_COL_WIDTH * scale))
        rename_label.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["body"] * scale, 600, theme.TEXT_PRIMARY))
        rename.addWidget(rename_label)
        self.name_edit = LineEdit(self)
        self.name_edit.setPlaceholderText("这个配置组的名字（只用于显示，可以重名）")
        self.name_edit.setClearButtonEnabled(True)
        self.name_edit.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.name_edit.setMinimumWidth(int(160 * scale))
        rename.addWidget(self.name_edit, 1)
        self.btn_rename = PushButton("改名", self)
        self.btn_rename.setToolTip("只改显示名，组 id 与配置文件位置不动")
        rename.addWidget(self.btn_rename)
        body.addLayout(rename)

        # ---- 第三行：设为下次启动 + 状态
        foot = QHBoxLayout()
        foot.setContentsMargins(0, 0, 0, 0)
        foot.setSpacing(int(theme.SPACING["sm"] * scale))
        self.btn_use_next = PushButton("设为下次启动", self)
        self.btn_use_next.setToolTip("记住这一组，下次启动配置页默认选中它")
        foot.addWidget(self.btn_use_next)
        self.status_label = QLabel("", self)
        self.status_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.status_label.setMinimumWidth(0)
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["caption"] * scale, 500, theme.TEXT_MUTED))
        foot.addWidget(self.status_label, 1)
        body.addLayout(foot)


class SettingsPage(QWidget):
    """设置页。保存后发 configSaved(dict)，由 shell 刷新账号/模型/调试开关。"""

    configSaved = pyqtSignal(dict)
    # 保存成功后再发这个信号，由 shell 负责真正重启进程
    restartRequested = pyqtSignal()
    # 3.9.36：在设置页里切了配置组。带出去 (组 id, 该组配置文件绝对路径)，
    # 由 shell 更新 bot.group_id / bot.config_path —— 之后「保存并重启」才能
    # 用 --profile 拉起新组，而不是回到默认组用别的账号重新登录。
    profileChanged = pyqtSignal(str, str)

    def __init__(self, config_path: str = "", scale: float = 1.0, parent=None,
                 group_id: str = ""):
        super().__init__(parent)
        self.setObjectName("settingsPage")
        self._scale = scale
        self._config_path = config_path
        # 空 = 没绑定配置组（离线自检 / 老调用方）：行为与 3.9.35 完全一致，
        # 只写 config_path 指的那个文件，不碰 profiles。非空才启用配置组卡片。
        self._group_id = str(group_id or "").strip()
        self._profile_groups = []
        self._profile_loading = False
        self._pending_delete = ""
        self.fields = {}
        self.rows = []
        # 3.9.58：带「选文件」按钮的路径行（键 -> _PathPicker），离线自检也靠它
        self.pickers = {}
        self._build()
        self.reload()
        self.reload_profiles(select=self._group_id)

    # ------------------------------------------------------------ 构建
    def _build(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(int(28 * self._scale), int(16 * self._scale),
                                int(28 * self._scale), int(20 * self._scale))
        root.setSpacing(int(14 * self._scale))

        # ---- 顶部条：标题 + 高级开关 + 保存
        top = QWidget(self)
        top.setStyleSheet("background: transparent;")
        top_row = QHBoxLayout(top)
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(int(theme.SPACING["md"] * self._scale))

        title_box = QVBoxLayout()
        title_box.setContentsMargins(0, 0, 0, 0)
        title_box.setSpacing(2)
        title = QLabel("设置", top)
        title.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["display"] * self._scale, 700, theme.TEXT_PRIMARY))
        title_box.addWidget(title)
        self.path_label = QLabel("", top)
        self.path_label.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["caption"] * self._scale, 400, theme.TEXT_MUTED))
        # 完整路径有 300 多像素，窗口一窄它就把顶行撑出可视区（右侧按钮被挤掉）。
        # 这里让它能省略、能被压缩，完整路径放到 tooltip 里。
        self.path_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.path_label.setMinimumWidth(int(150 * self._scale))
        title_box.addWidget(self.path_label)
        top_row.addLayout(title_box)
        top_row.addStretch(1)

        adv_label = QLabel("高级选项", top)
        adv_label.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["body"] * self._scale, 600, theme.TEXT_SECONDARY))
        top_row.addWidget(adv_label)
        self.advanced_switch = SwitchButton(top)
        self.advanced_switch.setChecked(False)
        self.advanced_switch.checkedChanged.connect(self._on_advanced_toggle)
        top_row.addWidget(self.advanced_switch)
        top_row.addSpacing(int(theme.SPACING["md"] * self._scale))

        self.btn_reset = PushButton("恢复默认", top)
        self.btn_reset.clicked.connect(self._on_reset_clicked)
        top_row.addWidget(self.btn_reset)
        self.btn_reload = PushButton("重新载入", top)
        self.btn_reload.setToolTip("放弃未保存的修改，重新从 config.json 读取")
        self.btn_reload.clicked.connect(self.reload)
        top_row.addWidget(self.btn_reload)
        self.btn_save = PrimaryPushButton("保存配置", top)
        self.btn_save.clicked.connect(self._on_save_clicked)
        top_row.addWidget(self.btn_save)
        # 重启是常用动作（改配置后总要重开一次），排在最右、和「保存配置」并排
        self.btn_restart = PushButton("保存并重启", top)
        self.btn_restart.setToolTip("保存 config.json 后自动关闭并重新启动软件，免去手动重开")
        self.btn_restart.clicked.connect(self._on_restart_clicked)
        top_row.addWidget(self.btn_restart)
        root.addWidget(top)

        # ---- 主体：左分类锚点 + 右单列长滚（批 4）
        # 用户 m00987：「留白太多，可以把其他设置一起在这，然后点左边的分类，
        # 自动跳转到那个设置页面」——所以不再分页，全部设置铺成一列，
        # 左侧分类只做滚动定位。
        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(int(14 * self._scale))

        self.nav_card = QFrame(self)
        self.nav_card.setObjectName("settingsNav")
        self.nav_card.setFixedWidth(int(190 * self._scale))
        self.nav_card.setStyleSheet(
            "QFrame#settingsNav {"
            f"  background: {theme.PALETTE['panel']};"
            f"  border: 1px solid {theme.PALETTE['panel_border']};"
            f"  border-radius: {theme.RADIUS['lg']}px;"
            "}"
        )
        nav = QVBoxLayout(self.nav_card)
        nav.setContentsMargins(int(10 * self._scale), int(12 * self._scale),
                               int(10 * self._scale), int(12 * self._scale))
        nav.setSpacing(int(2 * self._scale))
        nav_head = QLabel("设置分组", self.nav_card)
        nav_head.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["caption"] * self._scale, 600, theme.TEXT_FAINT))
        nav.addWidget(nav_head)
        nav.addSpacing(int(4 * self._scale))

        # ---- 滚动区（先建，导航要拿它做跳转）
        self.scroll = ScrollArea(self)
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setStyleSheet("ScrollArea { background: transparent; border: none; }")
        host = QWidget()
        host.setStyleSheet("background: transparent;")
        host_layout = QVBoxLayout(host)
        host_layout.setContentsMargins(0, 0, 8, 0)
        host_layout.setSpacing(int(14 * self._scale))

        # ---- 配置组卡片（3.9.36）：没绑定配置组时整张卡不出现，
        # 离线自检与老调用方的界面和 3.9.35 一模一样。批 4 把它提到最顶。
        self.profile_card = _ProfileCard(self._scale, host)
        self.profile_card.group_box.currentIndexChanged.connect(self._on_group_changed)
        self.profile_card.btn_new.clicked.connect(self._on_new_group)
        self.profile_card.btn_copy.clicked.connect(self._on_copy_group)
        self.profile_card.btn_delete.clicked.connect(self._on_delete_group)
        self.profile_card.btn_rename.clicked.connect(self._on_rename_group)
        self.profile_card.name_edit.editingFinished.connect(self._on_rename_group)
        self.profile_card.btn_use_next.clicked.connect(self._on_use_next_group)
        self.profile_card.setVisible(bool(self._group_id))
        host_layout.addWidget(self.profile_card)

        cards = {}
        for group in config_store.GROUP_SPECS:
            card = _GroupCard(group["title"], group.get("subtitle", ""), self._scale, host)
            cards[group["key"]] = card
            host_layout.addWidget(card)

        for spec in config_store.FIELD_SPECS:
            card = cards.get(spec["group"])
            if card is None:
                continue
            widget = self._make_widget(spec)
            row = _FieldRow(spec, widget, self._scale, card)
            card.add_row(row)
            if isinstance(widget, _PathPicker):
                # 值仍在 LineEdit 里，fields 指向它，collect / reload 一个字不用改
                self.pickers[spec["key"]] = widget
                widget.button.clicked.connect(
                    lambda _checked=False, key=spec["key"]: self._on_pick_path(key))
                self.fields[spec["key"]] = widget.line_edit
            else:
                self.fields[spec["key"]] = widget
            self.rows.append(row)

        # ---- 题库只读说明（用户 m00146）：装了就能用，这里只告诉他现在用的是哪份、
        # 里面有几本。放在题库卡的最下面，一行；填了自定义目录时下面还会写明。
        self.bank_summary_label = QLabel("", cards["bank"] if "bank" in cards else host)
        self.bank_summary_label.setWordWrap(True)
        self.bank_summary_label.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["caption"] * self._scale, 400, theme.TEXT_SECONDARY))
        if "bank" in cards:
            cards["bank"].body.addSpacing(int(theme.SPACING["xs"] * self._scale))
            cards["bank"].body.addWidget(self.bank_summary_label)

        host_layout.addStretch(1)
        self.scroll.setWidget(host)
        self.section_cards = cards
        self.section_host = host

        # ---- 左侧分类项：点一下滚到对应卡
        self.nav_items = {}
        nav_specs = [("profile", "配置组")]
        for group in config_store.GROUP_SPECS:
            nav_specs.append((group["key"], group["title"]))
        for key, label in nav_specs:
            item = _NavItem(key, label, self._scale, self.nav_card)
            item.clicked.connect(self._jump_to)
            nav.addWidget(item)
            self.nav_items[key] = item
        nav.addStretch(1)
        nav_foot = QLabel("点分组跳到对应设置", self.nav_card)
        nav_foot.setWordWrap(True)
        nav_foot.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["caption"] * self._scale, 400, theme.TEXT_FAINT))
        nav.addWidget(nav_foot)

        body.addWidget(self.nav_card, 0, Qt.AlignTop)
        body.addWidget(self.scroll, 1)
        root.addLayout(body, 1)

        self.hint_label = QLabel("", self)
        self.hint_label.setWordWrap(True)
        # 至少两行高：矮窗里 ScrollArea 会抢走剩余空间，不给下限会被压成半行
        self.hint_label.setMinimumHeight(int(34 * self._scale))
        self.hint_label.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["caption"] * self._scale, 400, theme.TEXT_MUTED))
        root.addWidget(self.hint_label)
        self._refresh_visibility()
        self._highlight_nav("profile" if self._group_id else
                            (config_store.GROUP_SPECS[0]["key"] if config_store.GROUP_SPECS
                             else ""))

    def _highlight_nav(self, key: str):
        for name, item in getattr(self, "nav_items", {}).items():
            item.set_active(name == key)

    def _jump_to(self, key: str, animate: bool = True):
        """点左侧分类：把滚动条挪到那张卡的顶部（卡不存在就忽略）。

        用户 m00480：「也可以做个动画跟随移动」—— 直接 setValue 是一下跳过去，
        眼睛跟不上；这里用 240ms OutCubic 滑过去，短距离（<40px）仍然直接跳，
        否则会看到一段几乎不动的慢动作。animate=False 给自检与程序化定位用。
        """
        card = None
        if key == "profile":
            card = self.profile_card
        else:
            card = getattr(self, "section_cards", {}).get(key)
        self._highlight_nav(key)
        if card is None:
            return
        bar = self.scroll.verticalScrollBar()
        try:
            offset = card.mapTo(self.section_host, card.rect().topLeft()).y()
        except Exception:
            return
        target = max(0, min(bar.maximum(), offset - int(4 * self._scale)))
        if not animate or abs(target - bar.value()) < int(40 * self._scale):
            self._stop_nav_anim()
            bar.setValue(target)
            return
        self._stop_nav_anim()
        anim = QPropertyAnimation(bar, b"value", self)
        anim.setDuration(240)
        anim.setStartValue(bar.value())
        anim.setEndValue(target)
        anim.setEasingCurve(QEasingCurve.OutCubic)
        anim.finished.connect(self._on_nav_anim_done)
        self._nav_anim = anim
        anim.start()

    def _stop_nav_anim(self):
        """同一时刻只允许一条滚动动画：连点两个分类时先把上一条停掉。"""
        anim = getattr(self, "_nav_anim", None)
        if anim is not None:
            try:
                anim.stop()
            except Exception:
                pass
            self._nav_anim = None

    def _on_nav_anim_done(self):
        self._nav_anim = None

    def _make_widget(self, spec):
        kind = spec.get("kind", "text")
        if spec.get("browse"):
            # 3.9.58：带「选文件」按钮的路径行（题库目录）。
            return _PathPicker(spec, self._scale)
        if kind == "bool":
            switch = SwitchButton()
            switch.setOnText("开")
            switch.setOffText("关")
            return switch
        if kind == "int":
            spin = SpinBox()
            spin.setRange(int(spec.get("min", 0)), int(spec.get("max", 1000000)))
            spin.setSingleStep(int(spec.get("step", 1)))
            spin.setMinimumWidth(int(160 * self._scale))
            return spin
        if kind == "float":
            spin = DoubleSpinBox()
            spin.setDecimals(int(spec.get("decimals", 2)))
            spin.setRange(float(spec.get("min", 0.0)), float(spec.get("max", 1e6)))
            spin.setSingleStep(float(spec.get("step", 0.1)))
            spin.setMinimumWidth(int(160 * self._scale))
            return spin
        if kind == "choice":
            combo = ComboBox()
            # 选项来自 core.browser（3.9.47）：只列本机真装了的浏览器，
            # 没装的不出现，避免选到注定起不来的后端。
            for option in browser_mod.choice_options():
                combo.addItem(option["label"], userData=option["value"])
            combo.setMinimumWidth(int(160 * self._scale))
            combo.setEnabled(combo.count() > 1)
            return combo
        if kind == "password":
            edit = PasswordLineEdit()
            edit.setPlaceholderText(spec.get("placeholder", ""))
            return edit
        if kind == "multiline":
            edit = PlainTextEdit()
            edit.setPlaceholderText(spec.get("placeholder", ""))
            edit.setFixedHeight(int(88 * self._scale))
            return edit
        edit = LineEdit()
        edit.setPlaceholderText(spec.get("placeholder", ""))
        edit.setClearButtonEnabled(True)
        return edit

    # ------------------------------------------------------------ 题库选文件（3.9.58）
    def _ask_bank_file(self, start: str = "") -> str:
        """弹系统文件框挑一个题库 md。选完返回绝对路径，取消返回空串。

        单独拆出来是为了自检：离屏跑时把本方法换成固定路径，不用真弹模态框。
        """
        path, _ = QFileDialog.getOpenFileName(
            self, "选择题库文件", start or "",
            "题库文件 (*.md *.markdown);;所有文件 (*.*)")
        return path or ""

    def _apply_bank_file(self, key: str, path: str) -> bool:
        """选完 md：目录填它所在文件夹，书名填它的一级标题。"""
        if not path or not os.path.isfile(path):
            self._show_pick_status("没找到这个文件：%s" % path, "error")
            return False
        folder = os.path.dirname(os.path.abspath(path))
        book, count = "", 0
        try:
            parsed = answer_bank_mod.parse_markdown(path)
            book = str(parsed.get("book") or "").strip()
            count = len(parsed.get("entries") or [])
        except Exception as exc:
            self._show_pick_status("题库解析失败：%s" % str(exc)[:80], "error")
            return False
        if not book:
            book = os.path.splitext(os.path.basename(path))[0]
        edit = self.fields.get(key)
        if edit is not None:
            edit.setText(folder)
        book_edit = self.fields.get("answer_bank_book")
        if book_edit is not None and book:
            # 选的是「这一本」，书名跟着填；想让整个目录都参与，把这一栏清空即可
            book_edit.setText(book)
        # 选完立刻刷新「当前题库」那一行，不然它要等下一次 reload 才更新
        self._refresh_bank_summary(self._bank_summary_values())
        if count:
            self._show_pick_status("已选择题库「%s」：%d 条答案" % (book, count), "success")
        else:
            self._show_pick_status(
                "已选文件「%s」，但没读出答案：检查这份 md 的标题层级"
                % os.path.basename(path), "warning")
        return True

    def _bank_summary_values(self) -> dict:
        """只取摘要要用到的三个键，不整体 collect（没保存的值不该被当成配置）。"""
        values = dict(getattr(self, "_config", {}) or {})
        for key in ("answer_bank_enabled", "answer_bank_dir", "answer_bank_book"):
            widget = self.fields.get(key)
            if widget is None:
                continue
            if config_store.SPEC_BY_KEY.get(key, {}).get("kind") == "bool":
                values[key] = bool(widget.isChecked())
            else:
                values[key] = widget.text().strip()
        return values

    def _on_pick_path(self, key: str):
        picker = getattr(self, "pickers", {}).get(key)
        if picker is None:
            return
        start = picker.line_edit.text().strip()
        path = self._ask_bank_file(start)
        if not path:
            return
        self._apply_bank_file(key, path)

    def _show_pick_status(self, text: str, kind: str = "muted"):
        """底部那行提示临时改成选题库的结果（下次 reload 会换回默认文案）。"""
        color = {
            "muted": theme.TEXT_MUTED,
            "success": theme.SUCCESS,
            "warning": theme.WARNING,
            "error": theme.DANGER,
        }.get(kind, theme.TEXT_MUTED)
        self.hint_label.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["caption"] * self._scale, 400, color))
        self.hint_label.setText(text)
        self.hint_label.setToolTip(text)

    # ------------------------------------------------------------ 高级项
    def _on_advanced_toggle(self, checked=None):
        self._show_advanced = bool(self.advanced_switch.isChecked() if checked is None else checked)
        self._refresh_visibility()

    def _refresh_visibility(self):
        show = bool(getattr(self, "_show_advanced", False))
        for row in self.rows:
            if row.spec.get("advanced"):
                row.setVisible(show)

    # ------------------------------------------------------------ 配置组（3.9.36）
    def _profile_mode(self) -> bool:
        """有没有绑定配置组。没绑定就退回 3.9.35 的单文件行为。"""
        return bool(self._group_id)

    def _profile_path(self) -> str:
        """当前组的配置文件绝对路径；没绑组就返回构造时给的路径。"""
        if self._profile_mode():
            paths = {g["id"]: g["path"] for g in self._profile_groups}
            if self._group_id in paths:
                return paths[self._group_id]
            try:
                return profiles.group_path(self._group_id, self._config_path)
            except Exception:
                pass
        return self._config_path or config_store.config_path()

    def _profile_name(self) -> str:
        for group in self._profile_groups:
            if group["id"] == self._group_id:
                return group.get("name", "")
        try:
            group = profiles.get_group(self._group_id)
        except Exception:
            group = None
        return (group or {}).get("name", "")

    def _set_profile_status(self, text: str, kind: str = "muted"):
        """配置组卡片右下角的一行状态文字（不弹 toast，免得一直挡住别的控件）。"""
        color = {
            "muted": theme.TEXT_MUTED,
            "success": theme.SUCCESS,
            "warning": theme.WARNING,
            "error": theme.DANGER,
        }.get(kind, theme.TEXT_MUTED)
        self.profile_card.status_label.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["caption"] * self._scale, 500, color))
        self.profile_card.status_label.setText(text)

    def reload_profiles(self, select: str = ""):
        """从索引重读组列表，重建下拉项。select 为空就用当前组。"""
        card = getattr(self, "profile_card", None)
        if card is None:
            return
        target_gid = str(select or self._group_id or "").strip()
        if not self._profile_mode():
            # 没绑组：卡片隐藏，下拉留空，任何组操作都不该走到这里
            self._profile_groups = []
            card.setVisible(False)
            return
        try:
            profiles.ensure_layout()
            self._profile_groups = profiles.list_groups()
        except Exception as exc:
            self._profile_groups = []
            self._set_profile_status("配置组索引读取失败：%s" % str(exc)[:60], "error")
            return
        if not self._profile_groups:
            card.setVisible(False)
            return
        card.setVisible(True)
        self._profile_loading = True
        try:
            card.group_box.clear()
            for group in self._profile_groups:
                label = group["name"]
                if group.get("is_default"):
                    label = "%s（默认）" % label
                if not group.get("exists"):
                    label = "%s（文件缺失）" % label
                card.group_box.addItem(label)
            index = 0
            for i, group in enumerate(self._profile_groups):
                if group["id"] == target_gid:
                    index = i
                    break
            else:
                index = 0
                target_gid = self._profile_groups[0]["id"]
            card.group_box.setCurrentIndex(index)
        finally:
            self._profile_loading = False
        self._group_id = target_gid
        card.name_edit.setText(self._profile_name())
        card.btn_delete.setEnabled(profiles.can_delete(target_gid))
        card.btn_delete.setText("删除组")
        self._pending_delete = ""
        self._set_profile_status(
            "当前组配置文件：%s" % os.path.basename(self._profile_path()))

    def _save_current_profile(self, quiet: bool = True) -> bool:
        """把界面上的值写回**当前组**的文件（不是死写 config_path）。"""
        if not self._profile_mode():
            return False
        try:
            written = profiles.save_group_config(self._group_id, self.collect())
        except Exception as exc:
            self._set_profile_status("保存到当前组失败：%s" % str(exc)[:80], "error")
            return False
        if written:
            self._config_path = written
        if not quiet:
            self._set_profile_status(
                "已保存到「%s」" % (self._profile_name() or self._group_id), "success")
        return bool(written)

    def _on_group_changed(self, index=None):
        """切组：先把当前组存盘，再把新组读进界面。"""
        if self._profile_loading or not self._profile_mode():
            return
        if not self._profile_groups:
            return
        index = self.profile_card.group_box.currentIndex() if index is None else index
        if not (0 <= index < len(self._profile_groups)):
            return
        target = self._profile_groups[index]["id"]
        if target == self._group_id:
            return
        # 换组前落盘：否则「改了没保存就切走」会丢
        self._save_current_profile(quiet=True)
        self._group_id = target
        self.reload()
        self.profile_card.name_edit.setText(self._profile_name())
        self.profile_card.btn_delete.setEnabled(profiles.can_delete(target))
        self._pending_delete = ""
        self.profile_card.btn_delete.setText("删除组")
        self._set_profile_status(
            "已切到「%s」，配置文件：%s"
            % (self._profile_name() or target, os.path.basename(self._profile_path())))
        # 告诉 shell：本进程从现在起按这一组走（重启要带 --profile 新组）
        self.profileChanged.emit(target, self._profile_path())

    def _on_new_group(self):
        if not self._profile_mode():
            return
        self._save_current_profile(quiet=True)
        try:
            gid = profiles.create_group()
        except Exception as exc:
            self._set_profile_status("新建配置组失败：%s" % str(exc)[:80], "error")
            return
        self.reload_profiles(select=gid)
        self.reload()
        self._set_profile_status(
            "已新建「%s」，填好账号点「保存配置」" % (self._profile_name() or gid), "success")
        self.profileChanged.emit(self._group_id, self._profile_path())

    def _on_copy_group(self):
        """复制当前组：账号密码一起带过来，改一两个字段就是第二套号。"""
        if not self._profile_mode():
            return
        self._save_current_profile(quiet=True)
        try:
            gid = profiles.create_group(from_gid=self._group_id)
        except Exception as exc:
            self._set_profile_status("复制配置组失败：%s" % str(exc)[:80], "error")
            return
        self.reload_profiles(select=gid)
        self.reload()
        self._set_profile_status(
            "已复制为「%s」，改完点「保存配置」" % (self._profile_name() or gid), "success")
        self.profileChanged.emit(self._group_id, self._profile_path())

    def _on_delete_group(self):
        if not self._profile_mode():
            return
        if not profiles.can_delete(self._group_id):
            self._set_profile_status(
                "「%s」不能删：第一组固定对应项目根目录的 config.json"
                % (self._profile_name() or self._group_id), "warning")
            return
        name = self._profile_name() or self._group_id
        # 删组不可逆：这里只做「二次点击」保护，不弹模态框
        if self._pending_delete != self._group_id:
            self._pending_delete = self._group_id
            self.profile_card.btn_delete.setText("再点一次确认")
            self._set_profile_status(
                "确认删除「%s」？再点一次「再点一次确认」就删掉" % name, "warning")
            return
        self._pending_delete = ""
        self.profile_card.btn_delete.setText("删除组")
        if not profiles.delete_group(self._group_id):
            self._set_profile_status("删除「%s」失败" % name, "error")
            return
        fallback = profiles.last_group_id()
        self.reload_profiles(select=fallback)
        self.reload()
        self._set_profile_status("已删除「%s」" % name, "success")
        self.profileChanged.emit(self._group_id, self._profile_path())

    def _on_rename_group(self):
        if self._profile_loading or not self._profile_mode():
            return
        text = self.profile_card.name_edit.text().strip()
        current = self._profile_name()
        if not text or text == current:
            return
        if not profiles.rename_group(self._group_id, text):
            self._set_profile_status("改名失败", "error")
            return
        gid = self._group_id
        self.reload_profiles(select=gid)
        self._set_profile_status(
            "已改名为「%s」" % self._profile_name(), "success")

    def _on_use_next_group(self):
        """把当前组记为「下次启动默认选中」。"""
        if not self._profile_mode():
            return
        if profiles.set_last_group(self._group_id):
            self._set_profile_status(
                "下次启动会默认选中「%s」" % (self._profile_name() or self._group_id),
                "success")
        else:
            self._set_profile_status("设置下次启动组失败", "error")

    # ------------------------------------------------------------ 读写
    def reload(self):
        """从当前组的 config 重新读一遍，覆盖界面上的所有字段。"""
        path = self._profile_path()
        if self._profile_mode():
            try:
                data = profiles.load_group_config(self._group_id)
            except Exception:
                data = config_store.load_config(path)
        else:
            data = config_store.load_config(path)
        self._config = data
        # 顶栏只显示文件名，完整路径放 tooltip：长路径会把顶部条撑到 1100+ 宽，窄窗口就挤了。
        # 后半句「保存后重启生效」底部提示里已经写过，这里去掉，避免窄窗被省略号截断。
        # 3.9.36：绑了配置组时标题带上组名，一眼能看出在改哪一组；
        # 文案长度仍在 200px 内，最小宽度（1000）下不会被省略号截。
        if self._profile_mode():
            self.path_label.setText("配置文件：%s" % os.path.basename(path))
        else:
            self.path_label.setText("配置文件：config.json")
        self.path_label.setToolTip(path)
        # 下限取实际文字宽度，保证任何缩放/字体下都是完整一行，不被省略号截。
        fm = QFontMetrics(self.path_label.font())
        self.path_label.setMinimumWidth(
            fm.horizontalAdvance(self.path_label.text()) + int(6 * self._scale))
        for key, widget in self.fields.items():
            value = data.get(key, config_store.DEFAULT_CONFIG.get(key))
            self._set_widget_value(key, widget, value)
        self._refresh_bank_summary(data)
        # 底部提示只留一句能一屏读完的；完整说明进 tooltip。
        # 原来四行长句在 1000 宽窗口里只分到 17px，被裁成半行。
        # 3.9.58：选题库会把这一行临时染成成功/警告色，重载时先染回中性色，
        # 否则切组或保存之后那句「已选择题库…」的颜色会一直留着。
        self.hint_label.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["caption"] * self._scale, 400, theme.TEXT_MUTED))
        if self._profile_mode():
            self.hint_label.setText("保存只写当前配置组；改完点「保存并重启」重新登录。")
            self.hint_label.setToolTip(
                "保存只写当前配置组这一份文件；正在运行的任务仍用启动时读到的配置。"
                "改完点「保存并重启」就会按当前组重新登录，不用手动关窗口。")
        else:
            self.hint_label.setText("保存写入同一个 config.json；改完点「保存并重启」自动重开。")
            self.hint_label.setToolTip(
                "保存写入的是同一个 config.json；正在运行的任务仍用启动时读到的配置。"
                "改完点「保存并重启」就会自动重开，不用手动关窗口。")

    def _refresh_bank_summary(self, data=None):
        """题库卡底部那行只读说明：用的哪份、有几本、认得出几本。

        用户 m00146：「题库内置，用户可以选择是否使用」——所以这一行要能一眼看出来
        「现在到底用没用上」，而不是只有个开关。载入是同步读 md（几十 KB），
        设置页只在 reload 时算一次，不跟输入框联动。
        """
        label = getattr(self, "bank_summary_label", None)
        if label is None:
            return
        data = data if isinstance(data, dict) else getattr(self, "_config", {}) or {}
        enabled = bool(data.get("answer_bank_enabled",
                                config_store.DEFAULT_CONFIG.get("answer_bank_enabled", True)))
        directory = answer_bank_mod.resolve_dir(
            config_store.BASE_DIR, str(data.get("answer_bank_dir") or ""))
        if not enabled:
            label.setText("题库已关闭，全部问 AI（上面的「使用内置题库」打开即恢复）")
            label.setToolTip("")
            return
        custom = bool(str(data.get("answer_bank_dir") or "").strip())
        source = "自定义目录" if custom else "内置题库"
        text = answer_bank_mod.summary(
            directory, str(data.get("answer_bank_book") or ""))
        line = "当前%s：%s" % (source, text)
        if custom:
            line += "\n想回到内置题库，把「题库目录」清空即可。"
        label.setText(line)
        label.setToolTip(directory)

    def _set_widget_value(self, key, widget, value):
        kind = config_store.SPEC_BY_KEY.get(key, {}).get("kind", "text")
        if kind == "choice":
            # 3.9.47：配置里写着本机没装的后端时，resolve_choice 会落到装了的
            # 那个（两个都没装才原样保留）。按解析后的值去选，选中项一定可用。
            wanted = browser_mod.resolve_choice(value)
            for index in range(widget.count()):
                if str(widget.itemData(index) or "") == wanted:
                    widget.setCurrentIndex(index)
                    return
            for index in range(widget.count()):
                if str(widget.itemData(index) or "") == "auto":
                    widget.setCurrentIndex(index)
                    return
            widget.setCurrentIndex(0)
            return
        if kind == "bool":
            widget.setChecked(bool(value))
        elif kind == "int":
            try:
                widget.setValue(int(float(value)))
            except Exception:
                widget.setValue(int(config_store.DEFAULT_CONFIG.get(key, 0)))
        elif kind == "float":
            try:
                widget.setValue(float(value))
            except Exception:
                widget.setValue(float(config_store.DEFAULT_CONFIG.get(key, 0.0)))
        elif kind == "multiline":
            widget.setPlainText("" if value is None else str(value))
        else:
            widget.setText("" if value is None else str(value))

    def collect(self) -> dict:
        """把界面上的值收敛成 config.json 该有的 dict。"""
        data = dict(getattr(self, "_config", {}))
        for key, widget in self.fields.items():
            kind = config_store.SPEC_BY_KEY.get(key, {}).get("kind", "text")
            if kind == "choice":
                data[key] = str(widget.currentData() or "")
            elif kind == "bool":
                data[key] = bool(widget.isChecked())
            elif kind == "int":
                data[key] = int(widget.value())
            elif kind == "float":
                data[key] = float(widget.value())
            elif kind == "multiline":
                data[key] = widget.toPlainText().strip()
            else:
                data[key] = widget.text().strip()
        return data

    def _on_save_clicked(self) -> bool:
        """保存到当前配置组的文件。返回 True 表示真的写盘成功。

        3.9.36：绑了配置组时写的是**当前组**的路径（多开时第二个实例不会把
        第一组的文件改掉）；没绑组时仍是原来的 config_path，行为不变。
        """
        path = self._profile_path()
        try:
            if self._profile_mode():
                written = profiles.save_group_config(self._group_id, self.collect())
            else:
                written = config_store.save_config(self.collect(), path)
        except Exception as exc:
            toast(self, "error", "保存失败", str(exc)[:120])
            return False
        self._config = config_store.load_config(written)
        self._config_path = written
        self.configSaved.emit(dict(self._config))
        if self._profile_mode():
            self._set_profile_status(
                "已保存到「%s」（%s）"
                % (self._profile_name() or self._group_id, os.path.basename(written)),
                "success")
        toast(self, "success", "保存成功",
              "已写入 %s，重启软件后生效" % os.path.basename(written))
        return True

    def _on_restart_clicked(self):
        """保存 + 重启：先把配置落盘，成功了才让 shell 去重启；存盘失败就别重启。"""
        if self._on_save_clicked():
            self.restartRequested.emit()

    def _on_reset_clicked(self):
        dlg = ConfirmDialog(
            self,
            "恢复默认配置",
            "会把界面上所有字段改回默认值。只有点「保存配置」才会真正写盘。",
            yes_text="恢复默认", skip_key="", danger=True)
        if not dlg.exec():
            return
        for key, widget in self.fields.items():
            self._set_widget_value(key, widget, config_store.DEFAULT_CONFIG.get(key))
        self._refresh_bank_summary(self._bank_summary_values())
        toast(self, "info", "已恢复默认值", "还没写盘，确认无误后点「保存配置」")

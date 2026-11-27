# -*- coding: utf-8 -*-
"""启动配置页（3.9.35，3.9.49 按效果图 L1 重排）。

用户原话是「脚本运行的时候，应该先跳出配置页让用户填写，不要跳浏览器，
然后再根据填写的配置进行登录」。所以这个窗口必须出现在 UCampusBot(...) 之前 ——
那时候 driver 还没建，Edge 一个进程都没起。

3.9.35 改成了**独立窗口**（用户验收反馈）：
- 不再用 MessageBoxBase 的「全屏遮罩 + 居中卡片」——那层全屏半透明垫层会让整个
  屏幕黑一下，而且 toast 提示会跑到屏幕右上角，离卡片很远，还点不到别处；
- 现在是一个自带标题栏的无边框窗口：能拖、圆角、窗口外面不做任何遮挡，提示也落在
  窗口自己内部。

3.9.49（第八部分批 2）：造型换成效果图 L1「左品牌 + 右表单」。
- 左 300px 品牌栏：琥珀 U 徽标、产品名、版本 + 许可证、三条能力说明、底部署名；
- 右侧按「要做什么」重新分组：配置组一行 → 登录账号卡（账号 / 密码，视觉主角）
  → AI 模型卡（默认折叠，90% 的人不改模型）→ 浏览器一行 → 底部「退出 / 用这组启动」；
- 关闭按钮从带底色的 PushButton 换成标题栏上的透明按钮。

三条行为约定（一直没变）：
1. **填完就存**：点「用这组启动」时先把界面上的值写进当前配置组，
   再放行去建浏览器。写盘走 ui.profiles / ui.config_store，格式与设置页一致。
2. **第一次就是第一组**：新用户没有 configs/profiles.json，第一组固定是项目根的
   config.json，所以老用户升级上来看到的就是自己原来的账号密码，不用重填。
3. **切组自动存**：在下拉里换组之前先把当前组的编辑落盘，避免「改了没保存就切走」。

这个文件只碰界面和配置读写，不 import selenium，也不认识 UCampusBot。
"""

from PyQt5.QtCore import QPoint, Qt, QTimer
from PyQt5.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from qfluentwidgets import (
    CaptionLabel,
    ComboBox,
    LineEdit,
    PasswordLineEdit,
    PrimaryPushButton,
    PushButton,
)

from core import browser as browser_mod
from ui import config_store, profiles, theme

# 启动页只放这五个字段：它们决定「能不能登录、能不能答题」。
# 其余（TTS / 刷课时 / 高级项）留给启动后的设置页，启动页保持一屏能看完。
QUICK_FIELDS = (
    ("username", "账号", "text"),
    ("password", "密码", "password"),
    ("api_key", "API Key", "text"),
    ("base_url", "API 地址", "text"),
    ("model", "模型名称", "text"),
)
# 3.9.44（P1-6）：浏览器后端单独一行，放在账号模型之后。
# 它的值不是自由文本而是三选一，所以不进 QUICK_FIELDS（那套按 kind 建输入框）。
BROWSER_KEY = "browser"
# 账号卡内标签列 / 其它行标签列（3.9.49：原来是固定 78，长标签右缘不齐）
LABEL_WIDTH = 78
ACCOUNT_LABEL_WIDTH = 56
# 3.9.49：效果图 L1 的窗口尺寸（scale 1.0）
LOGIN_WIDTH = 862
BRAND_WIDTH = 300


class _DragMixin:
    """无边框窗口的拖动：优先原生 startSystemMove()，拿不到就手动改 geometry。

    离线自检跑在 offscreen 平台上，没有真实窗口句柄，这条退路必须留着。
    """

    _press_global = None
    _press_origin = None

    def _drag_press(self, event):
        if event.button() != Qt.LeftButton:
            return False
        handle = self.window().windowHandle()
        if handle is not None and hasattr(handle, "startSystemMove"):
            try:
                if handle.startSystemMove():
                    return True
            except Exception:
                pass
        self._press_global = event.globalPos()
        self._press_origin = self.window().frameGeometry().topLeft()
        return False

    def _drag_move(self, event):
        if self._press_global is not None and event.buttons() & Qt.LeftButton:
            delta = event.globalPos() - self._press_global
            self.window().move(self._press_origin + delta)

    def _drag_release(self):
        self._press_global = None
        self._press_origin = None


class _QuickRow(QWidget):
    """启动页的一行：左标签 + 右输入框。label_width 可调，标签右缘才对得齐。"""

    def __init__(self, label: str, widget, scale: float = 1.0, parent=None,
                 label_width: float = None):
        super().__init__(parent)
        self.setStyleSheet("background: transparent;")
        row = QHBoxLayout(self)
        row.setContentsMargins(0, int(3 * scale), 0, int(3 * scale))
        row.setSpacing(int(10 * scale))
        name = QLabel(label, self)
        width = LABEL_WIDTH if label_width is None else label_width
        name.setFixedWidth(int(width * scale))
        name.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["body"] * scale, 400, theme.TEXT_MUTED))
        row.addWidget(name)
        widget.setParent(self)
        widget.setFixedHeight(int(40 * scale))
        row.addWidget(widget, 1)


class _DragTitleBar(_DragMixin, QWidget):
    """品牌栏顶部的拖动条：3.9.49 起标题移进品牌栏，这里只留一条能拖的透明区域。"""

    def __init__(self, dialog: "StartupConfigDialog", scale: float = 1.0):
        super().__init__(dialog)
        self.setObjectName("startupTitleBar")
        self.setFixedHeight(int(26 * scale))
        self.setCursor(Qt.ArrowCursor)

    def mousePressEvent(self, event):
        self._drag_press(event)
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        self._drag_move(event)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self._drag_release()
        super().mouseReleaseEvent(event)


class _BrandPanel(_DragMixin, QFrame):
    """左品牌栏：整块都能拖窗口（用户习惯抓空处拖）。"""

    def mousePressEvent(self, event):
        self._drag_press(event)
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        self._drag_move(event)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self._drag_release()
        super().mouseReleaseEvent(event)


class StartupConfigDialog(QDialog):
    """启动前的配置页。用法：

        dlg = StartupConfigDialog(scale=1.15, group_id=profiles.last_group_id())
        if dlg.exec():
            gid, path = dlg.chosen()
            bot = UCampusBot(path, skip_check=True, group_id=gid)
    """

    def __init__(self, parent=None, scale: float = 1.0, group_id: str = ""):
        super().__init__(parent)
        self._scale = max(0.8, float(scale or 1.0))
        self._groups = []
        self._gid = ""
        self._loading = False
        self._chosen = ("", "")
        self._pending_delete = ""
        self._centered = False
        self._model_open = False

        # 3.9.35：独立窗口 —— 无边框 + 透背景画圆角，窗口外面不做任何遮挡。
        # 用户 m02103：「不要锁死最大优先级，其他界面都被他覆盖在上面了，
        # 要可以和其他页面相互覆盖那种」——去掉 WindowStaysOnTopHint，
        # 这样它和普通窗口一样会被别的窗口压住、也能被 alt-tab 切走。
        self.setWindowTitle("选择配置组")
        self.setWindowFlags(Qt.Dialog | Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setModal(True)

        self._build()
        self._reload_groups(select=group_id or profiles.last_group_id())

    # ------------------------------------------------------------ 构建
    def _build(self):
        s = self._scale
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # 圆角卡片：真正的可见区域。窗口本身是透明的，只画这一块。
        self.card = QFrame(self)
        self.card.setObjectName("startupCard")
        self.card.setStyleSheet("""
            QFrame#startupCard {
                background: %s;
                border: 1px solid %s;
                border-radius: %dpx;
            }
        """ % (theme.PALETTE["bg"], theme.PALETTE["panel_border"], theme.RADIUS["lg"]))
        outer.addWidget(self.card)

        card_layout = QHBoxLayout(self.card)
        card_layout.setContentsMargins(0, 0, 0, 0)
        card_layout.setSpacing(0)

        card_layout.addWidget(self._build_brand())
        card_layout.addWidget(self._build_form(), 1)

        self.card.setMinimumWidth(int(LOGIN_WIDTH * s))

    def _build_brand(self) -> QWidget:
        """左 300px 品牌栏：徽标 / 产品名 / 版本 / 三条说明 / 署名。"""
        s = self._scale
        self.brand = _BrandPanel(self.card)
        self.brand.setObjectName("loginBrand")
        self.brand.setFixedWidth(int(BRAND_WIDTH * s))
        self.brand.setStyleSheet(
            "QFrame#loginBrand { background: qlineargradient(x1:0, y1:0, x2:0.35, y2:1,"
            " stop:0 #1d1b16, stop:1 #121110);"
            " border: none; border-right: 1px solid %s;"
            " border-top-left-radius: %dpx; border-bottom-left-radius: %dpx; }"
            % (theme.PALETTE["panel_border"], theme.RADIUS["lg"], theme.RADIUS["lg"]))

        lay = QVBoxLayout(self.brand)
        lay.setContentsMargins(int(30 * s), int(10 * s), int(30 * s), int(22 * s))
        lay.setSpacing(int(10 * s))

        # 顶部留一条可拖区域（无边框窗口只能靠自己实现拖动）
        self.title_bar = _DragTitleBar(self, s)
        lay.addWidget(self.title_bar)

        badge = QLabel("U", self.brand)
        badge.setAlignment(Qt.AlignCenter)
        badge.setFixedSize(int(58 * s), int(58 * s))
        badge.setStyleSheet(
            "background: qlineargradient(x1:0, y1:0, x2:1, y2:1,"
            " stop:0 #ffc75a, stop:1 #e0891a);"
            " color: #20160a; border-radius: %dpx; font-size: %dpx; font-weight: 800;"
            " font-family: %s;" % (int(17 * s), int(27 * s), theme.FONT_UI))
        lay.addWidget(badge, 0, Qt.AlignLeft)
        lay.addSpacing(int(4 * s))

        name = QLabel("UnipusAI Helper", self.brand)
        name.setStyleSheet(
            theme.label_qss(19 * s, 700, theme.TEXT_PRIMARY))
        lay.addWidget(name)

        version = QLabel("v%s  ·  AGPLv3" % self._app_version(), self.brand)
        version.setStyleSheet(
            "background: transparent; color: %s; font-size: %dpx;"
            " font-family: %s;" % (theme.TEXT_FAINT, int(11 * s), theme.FONT_MONO))
        lay.addWidget(version)

        lay.addSpacing(int(10 * s))
        divider = QFrame(self.brand)
        divider.setFixedHeight(1)
        divider.setStyleSheet(
            "background: %s; border: none;" % theme.PALETTE["panel_border"])
        lay.addWidget(divider)
        lay.addSpacing(int(8 * s))

        caption = QLabel("先选配置，再开浏览器", self.brand)
        caption.setStyleSheet(theme.label_qss(13 * s, 600, theme.TEXT_BODY))
        lay.addWidget(caption)

        for tip in ("只播放音视频，不解析题目",
                    "断点续跑，中断不用从头",
                    "多账号配置组，互不干扰"):
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(int(8 * s))
            tick = QLabel("✓", self.brand)
            tick.setFixedWidth(int(12 * s))
            tick.setStyleSheet(theme.label_qss(12 * s, 700, theme.ACCENT))
            row.addWidget(tick, 0, Qt.AlignTop)
            text = QLabel(tip, self.brand)
            text.setStyleSheet(theme.label_qss(12 * s, 400, theme.TEXT_MUTED))
            row.addWidget(text, 1)
            lay.addLayout(row)

        lay.addStretch(1)
        # 署名任何时候都保留（用户明确要求）
        self.author_label = QLabel("optimized by Moon", self.brand)
        self.author_label.setStyleSheet(theme.label_qss(11 * s, 500, theme.TEXT_FAINT))
        lay.addWidget(self.author_label)
        return self.brand

    def _build_form(self) -> QWidget:
        """右侧表单：标题 → 配置组 → 账号卡 → 模型卡 → 浏览器 → 底部按钮。"""
        s = self._scale
        body = QWidget(self.card)
        body.setStyleSheet("background: transparent;")
        view = QVBoxLayout(body)
        view.setContentsMargins(int(34 * s), int(16 * s), int(34 * s), int(18 * s))
        view.setSpacing(int(9 * s))

        # ---- 标题行（右端关闭按钮）
        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(int(8 * s))
        title = QLabel("开始使用", body)
        title.setStyleSheet(theme.label_qss(25 * s, 700, theme.TEXT_PRIMARY))
        head.addWidget(title)
        head.addStretch(1)
        self.btn_close = PushButton("✕", body)
        self.btn_close.setFixedSize(int(28 * s), int(28 * s))
        self.btn_close.setToolTip("退出（不会打开浏览器）")
        self.btn_close.setStyleSheet(
            "PushButton { background: transparent; border: none; color: %s;"
            " font-size: %dpx; }"
            "PushButton:hover { background: %s; border-radius: %dpx; }"
            % (theme.TEXT_MUTED, int(13 * s), theme.PALETTE["metric"], int(9 * s)))
        self.btn_close.clicked.connect(self.reject)
        head.addWidget(self.btn_close)
        view.addLayout(head)

        self.sub_label = CaptionLabel(
            "选一组配置就直接开浏览器；改了值会自动存回这一组。", body)
        self.sub_label.setWordWrap(True)
        view.addWidget(self.sub_label)

        # ---- 配置组：选组 + 新建 / 删除（第二级操作，做成文字按钮）
        group_row = QHBoxLayout()
        group_row.setContentsMargins(0, 0, 0, 0)
        group_row.setSpacing(int(8 * s))
        group_caption = QLabel("配置组", body)
        group_caption.setStyleSheet(theme.label_qss(12 * s, 600, theme.TEXT_MUTED))
        group_row.addWidget(group_caption)
        self.group_box = ComboBox(body)
        self.group_box.setMinimumWidth(int(190 * s))
        self.group_box.currentIndexChanged.connect(self._on_group_changed)
        group_row.addWidget(self.group_box, 1)
        self.btn_new_group = PushButton("新建组", body)
        self.btn_new_group.setToolTip("以当前组为模板复制出一份新配置")
        self.btn_new_group.clicked.connect(self._on_new_group)
        group_row.addWidget(self.btn_new_group)
        self.btn_del_group = PushButton("删除组", body)
        self.btn_del_group.setToolTip("删掉当前组和它的配置文件（第一组不能删）")
        self.btn_del_group.clicked.connect(self._on_delete_group)
        group_row.addWidget(self.btn_del_group)
        view.addLayout(group_row)

        self.name_edit = LineEdit(body)
        self.name_edit.setPlaceholderText("这个配置组的名字")
        self.name_edit.setClearButtonEnabled(True)
        self.name_edit.editingFinished.connect(self._on_rename)
        view.addWidget(_QuickRow("组名", self.name_edit, s, body, label_width=52))

        # ---- 登录账号卡：视觉主角，必填只有这两项
        account_card = self._card(body)
        acc = QVBoxLayout(account_card)
        acc.setContentsMargins(int(20 * s), int(12 * s), int(20 * s), int(12 * s))
        acc.setSpacing(int(4 * s))
        acc_head = QHBoxLayout()
        acc_head.setContentsMargins(0, 0, 0, 0)
        acc_head.setSpacing(int(8 * s))
        acc_title = QLabel("登录账号", account_card)
        acc_title.setStyleSheet(theme.label_qss(15 * s, 600, theme.TEXT_PRIMARY))
        acc_head.addWidget(acc_title)
        acc_head.addStretch(1)
        acc_tag = QLabel("U 校园 AI 版", account_card)
        acc_tag.setStyleSheet(theme.label_qss(11 * s, 400, theme.TEXT_FAINT))
        acc_head.addWidget(acc_tag)
        acc.addLayout(acc_head)
        self.fields = {}
        for key, label, kind in QUICK_FIELDS[:2]:
            widget = self._make_field(key, kind, account_card)
            acc.addWidget(_QuickRow(label, widget, s, account_card,
                                    label_width=ACCOUNT_LABEL_WIDTH))
        view.addWidget(account_card)

        # ---- AI 模型卡：默认折叠（90% 的用户不改模型），展开才长出三行
        model_card = self._card(body)
        mdl = QVBoxLayout(model_card)
        mdl.setContentsMargins(int(20 * s), int(11 * s), int(20 * s), int(11 * s))
        mdl.setSpacing(int(5 * s))
        mdl_head = QHBoxLayout()
        mdl_head.setContentsMargins(0, 0, 0, 0)
        mdl_head.setSpacing(int(8 * s))
        mdl_title = QLabel("AI 模型", model_card)
        mdl_title.setStyleSheet(theme.label_qss(15 * s, 600, theme.TEXT_PRIMARY))
        mdl_head.addWidget(mdl_title)
        self.model_summary = QLabel("", model_card)
        self.model_summary.setStyleSheet(
            "background: transparent; color: %s; font-size: %dpx; font-family: %s;"
            % (theme.TEXT_SECONDARY, int(12 * s), theme.FONT_MONO))
        self.model_summary.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        mdl_head.addWidget(self.model_summary, 1)
        self.btn_model_toggle = PushButton("展开", model_card)
        self.btn_model_toggle.setFixedHeight(int(28 * s))
        self.btn_model_toggle.setStyleSheet(
            "PushButton { background: transparent; border: none; color: %s;"
            " font-size: %dpx; padding: 0 6px; }"
            "PushButton:hover { color: %s; }"
            % (theme.ACCENT, int(12 * s), theme.TEXT_PRIMARY))
        self.btn_model_toggle.clicked.connect(self._on_toggle_model)
        mdl_head.addWidget(self.btn_model_toggle)
        mdl.addLayout(mdl_head)

        self.model_body = QWidget(model_card)
        self.model_body.setStyleSheet("background: transparent;")
        model_inner = QVBoxLayout(self.model_body)
        model_inner.setContentsMargins(0, int(4 * s), 0, 0)
        model_inner.setSpacing(0)
        for key, label, kind in QUICK_FIELDS[2:]:
            widget = self._make_field(key, kind, self.model_body)
            model_inner.addWidget(_QuickRow(label, widget, s, self.model_body,
                                            label_width=ACCOUNT_LABEL_WIDTH))
        self.model_body.setVisible(False)
        mdl.addWidget(self.model_body)
        view.addWidget(model_card)

        # ---- 浏览器：只列本机装了的那个
        self.browser_box = ComboBox(body)
        self.browser_box.setMinimumWidth(int(190 * s))
        for option in browser_mod.choice_options():
            self.browser_box.addItem(option["label"], userData=option["value"])
        self.browser_box.setEnabled(self.browser_box.count() > 1)
        self.browser_row = _QuickRow("浏览器", self.browser_box, s, body, label_width=52)
        view.addWidget(self.browser_row)

        self.hint_label = CaptionLabel(
            "模型跟账号存在同一组里；语音、刷课时、高级项在启动后的「设置」页。", body)
        self.hint_label.setWordWrap(True)
        self.hint_label.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["caption"] * s, 400, theme.TEXT_FAINT))
        view.addWidget(self.hint_label)

        # 提示条放在窗口**里面**（InfoBar 会飘到没有主窗口托着的屏幕角落）
        self.notice_label = QLabel("", body)
        self.notice_label.setWordWrap(True)
        self.notice_label.setVisible(False)
        view.addWidget(self.notice_label)
        self._notice_timer = QTimer(self)
        self._notice_timer.setSingleShot(True)
        self._notice_timer.timeout.connect(self._clear_notice)

        view.addStretch(1)

        # ---- 底部按钮
        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 0, 0, 0)
        btn_row.setSpacing(int(10 * s))
        foot = QLabel("退出后不会打开浏览器", body)
        foot.setStyleSheet(theme.label_qss(11 * s, 400, theme.TEXT_FAINT))
        btn_row.addWidget(foot)
        btn_row.addStretch(1)
        self.cancelButton = PushButton("退出", body)
        self.cancelButton.setFixedSize(int(96 * s), int(40 * s))
        self.cancelButton.clicked.connect(self.reject)
        btn_row.addWidget(self.cancelButton)
        self.yesButton = PrimaryPushButton("用这组启动", body)
        self.yesButton.setFixedSize(int(146 * s), int(40 * s))
        self.yesButton.clicked.connect(self._on_start)
        btn_row.addWidget(self.yesButton)
        view.addLayout(btn_row)
        return body

    # ------------------------------------------------------------ 小工厂
    def _card(self, parent) -> QFrame:
        """登录页内的分组卡：panel 底 + 1px 描边 + 18px 圆角。"""
        card = QFrame(parent)
        card.setObjectName("loginCard")
        card.setStyleSheet(
            "QFrame#loginCard { background: %s; border: 1px solid %s;"
            " border-radius: %dpx; }"
            % (theme.PALETTE["panel"], theme.PALETTE["panel_border"], theme.RADIUS["lg"]))
        return card

    def _make_field(self, key: str, kind: str, parent):
        """按 kind 建输入框，挂上 placeholder 与校验痕迹。"""
        if kind == "password":
            widget = PasswordLineEdit(parent)
        else:
            widget = LineEdit(parent)
            widget.setClearButtonEnabled(True)
        spec = config_store.SPEC_BY_KEY.get(key, {})
        widget.setPlaceholderText(spec.get("placeholder", ""))
        self.fields[key] = widget
        return widget

    def _app_version(self) -> str:
        """版本号从主程序里的 APP_VERSION 拿，拿不到就留空。"""
        try:
            import UnipusAI_Helper as _uh
            return str(getattr(_uh, "APP_VERSION", "") or "")
        except Exception:
            return ""

    # ------------------------------------------------------------ 折叠
    def _on_toggle_model(self):
        self._set_model_open(not self._model_open)

    def _set_model_open(self, expand: bool):
        """模型卡展开/收起：只动可见性，字段值与 collect() 输出都不变。"""
        self._model_open = bool(expand)
        self.model_body.setVisible(self._model_open)
        self.btn_model_toggle.setText("收起" if self._model_open else "展开")
        self._refresh_model_summary()

    def _refresh_model_summary(self):
        """折叠态只放模型名（端点太长会把「展开」挤掉），全文进 tooltip。"""
        model = (self.fields.get("model").text().strip()
                 if self.fields.get("model") is not None else "") or "未设置模型"
        base = (self.fields.get("base_url").text().strip()
                if self.fields.get("base_url") is not None else "")
        self.model_summary.setText(model)
        self.model_summary.setToolTip(
            "%s\n%s" % (model, base) if base else model)

    def showEvent(self, event):
        """第一次显示时把自己摆到屏幕正中。

        用户 m02103 要求它不再「永远压在最上层」。去掉 WindowStaysOnTopHint 之后，
        它和普通窗口一样按激活顺序排，所以每次显示都主动抢一次焦点——否则从别的
        窗口切回来时它可能还压在主窗口后面，看着像没弹出来。
        """
        super().showEvent(event)
        try:
            self.raise_()
            self.activateWindow()
        except Exception:
            pass
        if self._centered:
            return
        self._centered = True
        try:
            self.adjustSize()
            area = None
            screen = self.screen() or (
                QApplication.primaryScreen() if QApplication.instance() else None)
            if screen is not None:
                area = screen.availableGeometry()
            if area is not None:
                x = area.x() + (area.width() - self.width()) // 2
                y = area.y() + (area.height() - self.height()) // 2
                self.move(QPoint(max(area.x(), x), max(area.y(), y)))
        except Exception:
            pass

    # ------------------------------------------------------------ 窗口内提示
    _NOTICE_COLOR = {
        "info": theme.TEXT_SOFT,
        "success": theme.SUCCESS,
        "warning": theme.WARNING,
        "error": theme.DANGER,
    }

    def _notice(self, kind: str, title: str, content: str = ""):
        """卡片内的一行提示，替代会飘到屏幕外面的 InfoBar。"""
        text = "%s：%s" % (title, content) if content else title
        color = self._NOTICE_COLOR.get(kind, theme.TEXT_SOFT)
        self.notice_label.setText(text)
        self.notice_label.setStyleSheet(
            theme.label_qss(theme.FONT_SIZE["caption"] * self._scale, 500, color))
        self.notice_label.setVisible(True)
        self._notice_timer.start(2600)

    def _clear_notice(self):
        self.notice_label.setText("")
        self.notice_label.setVisible(False)

    # ------------------------------------------------------------ 组
    def _reload_groups(self, select: str = ""):
        """从索引重读组列表，重建下拉项。"""
        self._groups = profiles.list_groups()
        self._loading = True
        try:
            self.group_box.clear()
            for group in self._groups:
                label = group["name"]
                if group.get("is_default"):
                    label = "%s（默认）" % label
                self.group_box.addItem(label)
            target = 0
            for i, group in enumerate(self._groups):
                if group["id"] == select:
                    target = i
                    break
            self.group_box.setCurrentIndex(target)
        finally:
            self._loading = False
        gid = self._groups[self.group_box.currentIndex()]["id"] if self._groups else ""
        self._load_group(gid)

    def _load_group(self, gid: str):
        """把某一组的配置读进界面。"""
        if not gid:
            return
        self._gid = gid
        data = profiles.load_group_config(gid)
        self._loading = True
        try:
            for key, widget in self.fields.items():
                value = data.get(key, config_store.DEFAULT_CONFIG.get(key, ""))
                widget.setText("" if value is None else str(value))
            self._select_browser(
                data.get(BROWSER_KEY, config_store.DEFAULT_CONFIG.get(BROWSER_KEY, "auto")))
            group = profiles.get_group(gid) or {}
            self.name_edit.setText(group.get("name", ""))
        finally:
            self._loading = False
        self._refresh_model_summary()
        self.btn_del_group.setEnabled(profiles.can_delete(gid))
        self._pending_delete = ""
        self.btn_del_group.setText("删除组")

    def _select_browser(self, value):
        """把配置里的后端标识选进下拉；认不出就回「自动」。"""
        wanted = browser_mod.normalize_choice(value)
        for index in range(self.browser_box.count()):
            if str(self.browser_box.itemData(index) or "") == wanted:
                self.browser_box.setCurrentIndex(index)
                return
        self.browser_box.setCurrentIndex(0)

    def current_browser(self) -> str:
        """当前选中的后端标识（auto / edge / chrome）。

        3.9.47：下拉里只会出现本机装了的，所以这里返回的一定能用；
        配置里残留的「另一个浏览器」在下拉填充时就被收敛掉了。
        """
        return browser_mod.resolve_choice(self.browser_box.currentData())

    def _on_group_changed(self, index=None):
        if self._loading:
            return
        # 换组之前先把当前组的编辑落盘，否则用户改了没点保存就切走会丢
        self._save_current(quiet=True)
        if not self._groups:
            return
        index = self.group_box.currentIndex() if index is None else index
        if 0 <= index < len(self._groups):
            self._load_group(self._groups[index]["id"])

    def _on_new_group(self):
        self._save_current(quiet=True)
        try:
            gid = profiles.create_group(from_gid=self._gid or "")
        except Exception as exc:
            self._notice("error", "新建配置组失败", str(exc)[:120])
            return
        self._reload_groups(select=gid)
        self._notice("success", "已新建配置组", "改完点「用这组启动」就存下来")

    def _on_delete_group(self):
        if not profiles.can_delete(self._gid):
            self._notice("warning", "这组不能删", "第一组固定对应项目根目录的 config.json")
            return
        group = profiles.get_group(self._gid) or {}
        name = group.get("name", self._gid)
        # 启动阶段删组不可逆：这里只做「二次点击」保护
        if getattr(self, "_pending_delete", "") != self._gid:
            self._pending_delete = self._gid
            self.btn_del_group.setText("再点一次确认")
            self._notice("warning", "确认删除「%s」？" % name,
                         "再点一次「再点一次确认」就会删除这组配置")
            return
        self._pending_delete = ""
        self.btn_del_group.setText("删除组")
        if profiles.delete_group(self._gid):
            self._notice("info", "已删除配置组", name)
            self._reload_groups(select=profiles.last_group_id())

    def _on_rename(self):
        if self._loading or not self._gid:
            return
        text = self.name_edit.text().strip()
        group = profiles.get_group(self._gid) or {}
        if not text or text == group.get("name"):
            return
        if profiles.rename_group(self._gid, text):
            # 重命名后下拉里的文字要跟着变，但别触发一次「切组 → 重新载入」
            self._reload_groups(select=self._gid)

    # ------------------------------------------------------------ 存盘
    def collect(self) -> dict:
        """当前组的新配置：只覆盖启动页这几个字段，其它键原样保留。"""
        data = profiles.load_group_config(self._gid) if self._gid else dict(
            config_store.DEFAULT_CONFIG)
        for key, widget in self.fields.items():
            data[key] = widget.text().strip()
        data[BROWSER_KEY] = self.current_browser()
        return data

    def _save_current(self, quiet: bool = False) -> bool:
        if not self._gid:
            return False
        try:
            written = profiles.save_group_config(self._gid, self.collect())
        except Exception as exc:
            if not quiet:
                self._notice("error", "保存配置失败", str(exc)[:120])
            return False
        if not quiet:
            group = profiles.get_group(self._gid) or {}
            self._notice("success", "配置已保存", group.get("name", self._gid))
        return bool(written)

    def validate(self) -> bool:
        """点「用这组启动」时走这里：先存盘，再放行。"""
        if not self._gid:
            self._notice("warning", "还没有配置组", "点「新建组」先建一个")
            return False
        self._on_rename()
        if not self._save_current():
            return False
        profiles.set_last_group(self._gid)
        self._chosen = (self._gid, profiles.group_path(self._gid))
        return True

    def _on_start(self):
        """「用这组启动」：存盘成功才关窗。"""
        if self.validate():
            self.accept()

    def chosen(self):
        """确认后返回 (组 id, 配置文件绝对路径)。"""
        return self._chosen


def ask_startup_profile(scale: float = 1.0, group_id: str = ""):
    """弹一次启动配置页；用户点了「用这组启动」才返回 (gid, path)，否则 None。"""
    dlg = None
    try:
        dlg = StartupConfigDialog(scale=scale, group_id=group_id)
        if not dlg.exec_():
            return None
        return dlg.chosen()
    finally:
        if dlg is not None:
            try:
                dlg.hide()
                dlg.deleteLater()
            except Exception:
                pass

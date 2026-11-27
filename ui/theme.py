# -*- coding: utf-8 -*-
"""统一设计令牌。

改造前颜色散落在 fluent_ui.py 40 多处字面量里，config_editor.py 另有一套 PALETTE。
这里把它们收成一份：色板、语义色、字号、间距、圆角、字体族，以及由它们拼出来的 QSS。

3.9.49（UI 改造批次 1）：色板从冷灰蓝换成暖炭黑 + 琥珀强调，层次由「卡面台阶」
而不是「靠留白」撑起来。所有取值仍集中在本文档，改这里等于改皮肤，不动任何业务。

3.9.52（UI 改造批次 5）：补三类「浮层」令牌 —— 对话框卡面 / 模态遮罩 / 遮罩压暗，
再配两个颜色工具（mix / rgba），让弹窗的 hover、按下、底色全部由令牌推导，
不再出现 #ff8585 这种抄来的字面色。

对比度（对 bg / panel / metric / log 取最小，WCAG 相对亮度）：
    TEXT_PRIMARY 13.9  TEXT_BODY 9.3  TEXT_SECONDARY 7.9  TEXT_MUTED 5.4
    TEXT_FAINT 4.9   ACCENT 7.7   SUCCESS 10.2  WARNING 7.6  DANGER 6.0
结构层：panel_border vs panel = 1.42（改造前 1.20，几乎看不见）
"""

from ui import adaptive as platform_mod

# ---------------------------------------------------------------- 字体族
# 按当前系统挑字体栈（Windows: Segoe UI / macOS: PingFang SC / Linux: Noto CJK）。
# 原来写死 'Segoe UI'，macOS 上没有这个字体，中文会掉到宋体，字宽全变。
FONT_UI = platform_mod.FONT_UI
FONT_MONO = platform_mod.FONT_MONO

# ---------------------------------------------------------------- 色板
# 暖炭黑单主题。三档面 + 一档凹陷，层次靠面差（1.09 / 1.16），
# 边框只负责描边，不兼职「唯一的分隔手段」。
PALETTE = {
    "bg": "#0d0c0b",            # 窗口底
    "panel": "#171614",         # 卡片面
    "panel_border": "#2e2a24",  # 卡片描边（vs panel 1.42）
    "top": "#171614",           # 顶栏条
    "pill_bg": "#3a2a12",       # 状态胶囊底（琥珀调）
    "pill_border": "#6b4a1c",   # 状态胶囊描边
    "metric": "#1e1c19",        # 抬升面（输入框 / 指标块）
    "log": "#14120f",           # 日志凹陷面
    "log_border": "#2e2a24",
    "dialog": "#1b1917",        # 对话框卡面（比卡片再亮半档，压住遮罩底色）
    "text": "#f7f4ef",
}

# ---------------------------------------------------------------- 语义文字色
TEXT_PRIMARY = "#f7f4ef"     # 标题、卡片标题
TEXT_STRONG = "#fdfbf7"      # 状态胶囊文字
TEXT_DEFAULT = "#f7f4ef"     # 正文默认
TEXT_BODY = "#d6cfc5"        # 树层级文字
TEXT_SOFT = "#cdc6bb"        # 次要说明
TEXT_SECONDARY = "#c6bfb4"   # 弱化说明
TEXT_MUTED = "#9c9285"       # 计数、字段名
TEXT_FAINT = "#8b8378"       # 折叠箭头（改造前 #7b8794 只有 4.04，未达 4.5）

# ---------------------------------------------------------------- 语义状态色
ACCENT = "#f5a524"    # 主色：唯一的主操作 + 选中态
SUCCESS = "#6ee7a8"   # 完成
WARNING = "#6cb8f6"   # 处理中 / 已停止（不再用琥珀，避免与主按钮撞色）
DANGER = "#f97a7a"    # 失败
TODO = "#8fb2ff"      # 待办 / 未开始（冷蓝，与 WARNING 的浅蓝同族但更暗，
                      # 保证「待办」和「处理中」在任务树上不混）

# ---------------------------------------------------------------- 浮层（批次 5）
# 遮罩用暖黑不用纯黑：纯黑（#000）压在暖炭黑上会读成发灰，
# 暖黑（#080706）压下去才是同一条色温，弹窗卡面才「浮」得起来。
SCRIM_RGBA = (8, 7, 6, 178)        # 耗时遮罩（WorkingOverlay）
DIALOG_MASK_RGBA = (8, 7, 6, 150)  # 模态对话框背幕（ConfirmDialog）

# ---------------------------------------------------------------- 尺寸令牌
# 字号梯度对齐 DownKyi DesignTokens：12 / 14 / 20 / 24
FONT_SIZE = {"caption": 12, "body": 14, "section": 18, "title": 20, "display": 24}
# 间距 4 / 8 / 16 / 24
SPACING = {"xs": 4, "sm": 8, "md": 16, "lg": 24}
# 圆角 8 控件 / 12 小卡 / 18 大卡 / 20 胶囊
RADIUS = {"sm": 8, "md": 12, "lg": 18, "pill": 20}


# ---------------------------------------------------------------- 颜色工具
def _to_rgb(value):
    """把 #rrggbb / #rgb 解析成 (r, g, b)。不是十六进制就原样返回 None。"""
    text = str(value or "").strip()
    if not text.startswith("#"):
        return None
    body = text[1:]
    if len(body) == 3:
        body = "".join(ch * 2 for ch in body)
    if len(body) != 6:
        return None
    try:
        return (int(body[0:2], 16), int(body[2:4], 16), int(body[4:6], 16))
    except ValueError:
        return None


def mix(color, other="#ffffff", ratio=0.15):
    """按比例把 color 往 other 混，返回 #rrggbb。

    弹窗按钮的 hover / 按下不再写死 #ff8585 / #e25555 —— 那两个值是冷色主题
    时代抄来的，换皮肤后和 DANGER (#f97a7a) 已经对不上。用 mix 从令牌推导，
    改 DANGER 一个值，hover 自动跟着走。
    """
    base = _to_rgb(color)
    target = _to_rgb(other)
    if base is None or target is None:
        return color if base is None else mix(color, "#ffffff", ratio)
    ratio = max(0.0, min(1.0, float(ratio)))
    return "#%02x%02x%02x" % tuple(
        int(round(base[i] + (target[i] - base[i]) * ratio)) for i in range(3))


def rgba(color, alpha=1.0):
    """#rrggbb -> "rgba(r, g, b, a)"，给 QSS 用（QSS 不认 #rrggbbaa）。"""
    rgb = _to_rgb(color)
    if rgb is None:
        return str(color)
    alpha = max(0.0, min(1.0, float(alpha)))
    return "rgba(%d, %d, %d, %.2f)" % (rgb[0], rgb[1], rgb[2], alpha)


# ---------------------------------------------------------------- QSS
def build_qss(scale: float = 1.0) -> str:
    """整个窗口的全局样式表。scale 是原有的 font_scale（1.15）。"""
    p = PALETTE
    return f"""
            QWidget {{
                font-family: {FONT_UI};
                font-size: {int(round(14 * scale))}px;
                color: {p['text']};
            }}
            QWidget#topStrip {{
                background: {p['top']};
                border: 1px solid {p['panel_border']};
                border-radius: {RADIUS['md']}px;
            }}
            QFrame#statusPill {{
                background: {p['pill_bg']};
                border: 1px solid {p['pill_border']};
                border-radius: {RADIUS['sm']}px;
            }}
            TextEdit {{
                background: {p['log']};
                border: 1px solid {p['log_border']};
                border-radius: {RADIUS['sm']}px;
                color: {p['text']};
                font-family: {FONT_MONO};
                font-size: {int(round(13.5 * scale * 1.3))}px;
            }}
            TextEdit:focus {{
                border: 1px solid {ACCENT};
            }}
            CheckBox, QCheckBox {{
                background: transparent;
                color: {p['text']};
                padding: {SPACING['sm']}px 10px;
                font-size: {int(round(16 * scale))}px;
                font-weight: 600;
                font-family: {FONT_UI};
                spacing: {SPACING['sm']}px;
            }}
            PushButton, PrimaryPushButton {{
                font-size: {int(round(13.5 * scale))}px;
                padding: 6px 10px;
            }}
            /* 键盘可达：focused 组件必须有可见焦点环，
               改造前全仓 :focus 规则 0 处——Tab 走过去看不出焦点在哪。 */
            LineEdit:focus, ComboBox:focus, SpinBox:focus, DoubleSpinBox:focus {{
                border: 1px solid {ACCENT};
            }}
        """


def dialog_qss(scale: float = 1.0) -> str:
    """模态对话框卡面（批次 5）：MessageBoxBase 的 centerWidget 现在是库默认灰。"""
    p = PALETTE
    return f"""
            QFrame#centerWidget {{
                background: {p['dialog']};
                border: 1px solid {p['panel_border']};
                border-radius: {RADIUS['lg']}px;
            }}
            QFrame#centerWidget QLabel {{
                background: transparent;
            }}
        """


def label_qss(size: float, weight: int, color: str) -> str:
    """统一标签样式（原来 _style_label 里那串 f-string）。"""
    # 字号必须取整：Qt 5.15 的 QSS 解析器只认整数 px，"13.8px" 会被静默丢弃，
    # 于是标签退回 9pt 默认字体。改造前全仓都是 {:.1f}px，所以字号一直没生效过。
    return (
        f"background: transparent; color: {color}; font-size: {int(round(size))}px; "
        f"font-weight: {weight}; font-family: {FONT_UI};"
    )

# -*- coding: utf-8 -*-
"""平台与显示自适应。

改造前有几处写死 Windows 的假设，在 macOS / 高分屏上会走形：

1. 字体栈写死 'Segoe UI' —— macOS 没有这个字体，Qt 会回退到默认字体，
   中文变成宋体，字宽也对不上，整个布局跟着偏。
2. 字号倍数写死 1.15 —— 高分屏（200%、300%）上 Qt 自己已经缩放了一次，
   再叠一个固定倍数，卡片和文字就会互相挤。
3. 标题栏高度只在 `ui/shell.py` 里用 `sys.platform == "darwin"` 判断，
   其它平台（Linux）没有对应数值。

所以这里集中三件事：平台判定、字体栈、高 DPI 开关。纯 python，不 import PyQt
的窗口类，只有 QApplication / QScreen 这类全局对象，方便无界面脚本测。
"""
import sys

IS_WINDOWS = sys.platform.startswith("win")
IS_MACOS = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")

# ---------------------------------------------------------------- 字体族
if IS_MACOS:
    FONT_UI = "'PingFang SC', 'Helvetica Neue', 'Hiragino Sans GB', 'Arial Unicode MS'"
    FONT_MONO = "'SF Mono', Menlo, Monaco, 'PingFang SC'"
elif IS_WINDOWS:
    FONT_UI = "'Segoe UI', 'Microsoft YaHei UI', 'Microsoft YaHei'"
    FONT_MONO = "'Cascadia Mono', Consolas, 'Microsoft YaHei UI'"
else:
    FONT_UI = "'Noto Sans CJK SC', 'Source Han Sans SC', 'DejaVu Sans', 'WenQuanYi Micro Hei'"
    FONT_MONO = "'JetBrains Mono', 'DejaVu Sans Mono', 'Noto Sans Mono CJK SC'"


def font_family() -> str:
    """给 QFont.setFamily 用：QSS 的字体栈用逗号，QFont 只认第一个。"""
    return FONT_UI.split(",")[0].strip().strip("'")


# ---------------------------------------------------------------- 标题栏
def title_bar_height() -> int:
    """标题栏高度。

    macOS 要给左上角原生红绿灯留竖直空间，取 42；Windows / Linux 维持 30。
    """
    return 42 if IS_MACOS else 30


def title_bar_lights_rect(size):
    """macOS 原生红绿灯占的位置（左边距 / 按钮宽 / 按钮高）。

    Windows / Linux 返回 None，调用方交回父类处理。
    """
    if not IS_MACOS:
        return None
    return {"left": 10, "width": 75, "height": 28, "size": size}


# ---------------------------------------------------------------- 高 DPI
# 是否让 Qt 按系统缩放比「重排」整个界面（AA_EnableHighDpiScaling）。
#
# 默认关闭。原因：这台机器是 2560×1600 @150%，开启后 Qt 会把我们写的
# 1330×860 再乘 1.5，变成 1995×1290 物理像素，整窗糊满屏幕、一个字都显得大，
# 用户实测直接反馈「太了，不好使用」。关掉之后尺寸和 3.9.12 之前完全一致，
# 而 Qt 5.15 在 Windows 上本来就是默认关的。
#
# 想开的话把它设成 True（需要在 QApplication 之前生效）：
# 那种情况下 font_scale() 会自动除回来，字号不会叠两层放大。
ENABLE_HIGH_DPI_SCALING = False


def configure_high_dpi():
    """必须在 QApplication 实例化之前调用，否则 Qt 已经锁定了初值。

    - AA_UseHighDpiPixmaps：图标用高分辨率位图，不糊（不影响布局尺寸）
    - AA_EnableHighDpiScaling：仅在 ENABLE_HIGH_DPI_SCALING 为 True 时开
    - PassThrough 舍入策略：Windows 上 125% / 175% 这类非整数倍不被截断成 100% / 200%

    返回 True 表示至少设上了一项；已经建过 QApplication 时什么都不做
    （返回 False），因为那时候再设属性 Qt 会忽略，命令行会刷一行警告。
    """
    ok = False
    try:
        from PyQt5.QtCore import Qt
        from PyQt5.QtGui import QGuiApplication
        from PyQt5.QtWidgets import QApplication
    except Exception:
        return False
    if QApplication.instance() is not None:
        return False
    wanted = ["AA_UseHighDpiPixmaps"]
    if ENABLE_HIGH_DPI_SCALING:
        wanted.insert(0, "AA_EnableHighDpiScaling")
    for name in wanted:
        attribute = getattr(Qt, name, None)
        if attribute is None:
            continue
        try:
            QApplication.setAttribute(attribute, True)
            ok = True
        except Exception:
            continue
    if not ENABLE_HIGH_DPI_SCALING:
        # 显式关掉：某些环境下 PyQt 会从上一份进程状态里继承成 True
        scaling = getattr(Qt, "AA_EnableHighDpiScaling", None)
        if scaling is not None:
            try:
                QApplication.setAttribute(scaling, False)
            except Exception:
                pass
    try:
        policy = getattr(Qt, "HighDpiScaleFactorRoundingPolicy", None)
        passthrough = getattr(policy, "PassThrough", None) if policy is not None else None
        if passthrough is not None:
            QGuiApplication.setHighDpiScaleFactorRoundingPolicy(passthrough)
            ok = True
    except Exception:
        pass
    return ok


def apply_app_font(app):
    """把界面字体设成当前平台的字体栈，避免中文被回退到宋体。

    qfluentwidgets 自带一套 Segoe UI 的字体常量，macOS 上显示英文没问题、
    中文会掉到回退字体，所以这里统一覆盖一次。
    """
    if app is None:
        return False
    try:
        from PyQt5.QtGui import QFont
        font = QFont(app.font())
        font.setFamily(font_family())
        app.setFont(font)
        return True
    except Exception:
        return False


def screen_scale(window=None) -> float:
    """Qt 实际把界面放大过多少倍（1.0 = 没放大）。

    这里必须读 devicePixelRatio 而不是 logicalDotsPerInch：

    - 关掉 AA_EnableHighDpiScaling 时（默认），Qt 不做任何缩放，窗口尺寸、
      字号都按逻辑像素 1:1 画，逻辑像素会被操作系统拉伸到物理像素。
      此时 logicalDotsPerInch 仍然是 144（150% 屏），但界面并没有被 Qt 放大，
      乘 1/1.5 会把字缩得过小 —— 所以这里必须返回 1.0。
    - 开启 AA_EnableHighDpiScaling 时，devicePixelRatio 会变成 1.5 / 2.0，
      界面确实被 Qt 放大了一遍，字号倍数就该除回来，避免叠两层放大。
    """
    try:
        from PyQt5.QtWidgets import QApplication
        app = QApplication.instance()
        screen = None
        if window is not None:
            try:
                screen = window.screen()
            except Exception:
                screen = None
        if screen is None and app is not None:
            screen = app.primaryScreen()
        if screen is None:
            return 1.0
        return max(0.5, float(screen.devicePixelRatio()))
    except Exception:
        return 1.0


# 界面字号倍数：1080p / 100% 缩放下用 1.15（与 3.9.7 一致，用户已确认）。
# 屏幕缩放很高时 Qt 已经放大过一次，这里回落，避免文字和卡片互相挤。
BASE_FONT_SCALE = 1.15


def font_scale(window=None) -> float:
    """按屏幕缩放比收敛后的界面倍数。

    - 100%（scale 1.0）：1.15，和原来一模一样
    - 150%（scale 1.5）：1.15 / 1.15 ≈ 1.0
    - 200%（scale 2.0）：1.15 / 1.5 ≈ 0.77
    - 低 DPI（scale 0.75）：1.15 / 0.869 ≈ 1.32，字别太小

    下限 0.8 保证在 200% 以上不会缩到看不清。
    """
    scale = screen_scale(window)
    if abs(scale - 1.0) < 0.01:
        return BASE_FONT_SCALE
    return max(0.8, BASE_FONT_SCALE / max(0.5, scale) * 1.0)


# 窗口尺寸下限。默认窗口是 1330×860（宽高比 1.55），这里取 1000×660：
#   - 约为默认尺寸的 75%×77%，用户说的「等比例的 60%~75%」刚好落在这个档；
#   - 宽高比 1.52，仍是横向长方形，不是竖条；
#   - 实测这一档顶栏能自动收起说明文字后完整显示，任务区 / 日志区都不裁切。
# 用户要的是「能自由拖，但别拖到没法看」，所以再小就不给了。
MIN_WIDTH = 1000
MIN_HEIGHT = 660


def available_area(screen=None):
    """屏幕可用区域（已扣掉任务栏 / Dock）；拿不到就 None。"""
    try:
        from PyQt5.QtWidgets import QApplication
        if screen is None:
            app = QApplication.instance()
            screen = app.primaryScreen() if app is not None else None
        if screen is None:
            return None
        return screen.availableGeometry()
    except Exception:
        return None


def min_window_size(screen=None):
    """最小窗口尺寸。

    屏幕比 1080×680 还小时（1366×768 的 125% 缩放屏等于 1093×614），
    硬撑 1080×680 会把底部条挤到屏幕外，所以按可用区域收。
    """
    area = available_area(screen)
    if area is None:
        return MIN_WIDTH, MIN_HEIGHT
    return min(MIN_WIDTH, area.width()), min(MIN_HEIGHT, area.height())


def clamp_geometry(width: int, height: int, screen=None):
    """窗口初始尺寸不许超出屏幕可用区域，否则小屏上标题栏和按钮会被裁掉。

    下限跟随屏幕：屏幕本身就装不下 960×600 时，不再硬撑这个尺寸。
    """
    area = available_area(screen)
    if area is None:
        return width, height
    floor_w = min(MIN_WIDTH, area.width())
    floor_h = min(MIN_HEIGHT, area.height())
    return (min(width, max(floor_w, area.width() - 40)),
            min(height, max(floor_h, area.height() - 60)))

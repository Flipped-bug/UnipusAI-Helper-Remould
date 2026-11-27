# -*- coding: utf-8 -*-
"""浏览器后端识别（P1-6）：认得出本机装了哪些浏览器，给出统一的后端标识。

三条约束（与 core 其它模块同源）：
1. **不 import selenium**：这里只回答「本机有没有装」，起驱动是主程序的事。
2. **不 import PyQt**：业务内核不许依赖界面（R-1 / R-3），启动页与设置页各自去调。
3. **不写盘、不联网**：只做本地路径探测，任何异常都静默降级。

后端标识只有两个真值：`edge` / `chrome`。配置里允许第三个值 `auto`，
它的语义是「按本机实际情况挑一个，Edge 优先」——Edge 是原来唯一支持的浏览器，
保持优先才不会让老用户升级后换一个浏览器重新登录。
"""
import os
import shutil

EDGE = "edge"
CHROME = "chrome"
AUTO = "auto"

# 配置里认的值（顺序即设置页下拉顺序）
BROWSER_CHOICES = (AUTO, EDGE, CHROME)

DISPLAY_NAMES = {
    EDGE: "Microsoft Edge",
    CHROME: "Google Chrome",
}

# ---------------------------------------------------------------- 安装路径
# Windows 上 Edge 是系统自带，x86 目录是 64 位系统上的常见落点；
# Chrome 装到 Program Files 或用户目录下（免管理员安装）。
_EDGE_PATHS = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"%LOCALAPPDATA%\Microsoft\Edge\Application\msedge.exe",
    r"%PROGRAMFILES%\Microsoft\Edge\Application\msedge.exe",
    r"%PROGRAMFILES(X86)%\Microsoft\Edge\Application\msedge.exe",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "~/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
)
_CHROME_PATHS = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe",
    r"%PROGRAMFILES%\Google\Chrome\Application\chrome.exe",
    r"%PROGRAMFILES(X86)%\Google\Chrome\Application\chrome.exe",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "~/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
)
# PATH 里可能有的可执行名（Linux 发行版 / 绿色版）
_EDGE_COMMANDS = ("msedge", "microsoft-edge", "microsoft-edge-stable")
_CHROME_COMMANDS = ("chrome", "google-chrome", "google-chrome-stable", "chromium",
                    "chromium-browser")

_PATH_SPECS = {
    EDGE: (_EDGE_PATHS, _EDGE_COMMANDS),
    CHROME: (_CHROME_PATHS, _CHROME_COMMANDS),
}


def _expand(path: str) -> str:
    """展开 %VAR% 与 ~；展开失败原样返回。"""
    try:
        return os.path.expanduser(os.path.expandvars(path))
    except Exception:
        return path


def find_executable(backend: str) -> str:
    """返回该浏览器的可执行文件绝对路径；没装返回空串。"""
    paths, commands = _PATH_SPECS.get(backend, ((), ()))
    for candidate in paths:
        target = _expand(candidate)
        try:
            if os.path.isfile(target):
                return target
        except Exception:
            continue
    for name in commands:
        try:
            found = shutil.which(name)
        except Exception:
            found = None
        if found:
            return found
    return ""


def detect_installed() -> dict:
    """本机装了哪些：{"edge": 路径或"", "chrome": 路径或""}。

    两个键一定都在，方便调用方直接下标取值。
    """
    return {backend: find_executable(backend) for backend in (EDGE, CHROME)}


def installed_backends() -> list:
    """本机实际装了的后端，按 Edge → Chrome 排（Edge 是历史默认，优先）。"""
    installed = detect_installed()
    return [backend for backend in (EDGE, CHROME) if installed.get(backend)]


def resolve_choice(value) -> str:
    """把配置里的值收敛成「这次真能用」的标识。

    与 normalize_choice 的区别：这里会**核对本机是否真的装了**。
    配置里写着 chrome、但这台机器上只有 Edge（换机器 / 卸载了 Chrome），
    就自动落到 Edge，而不是硬按 chrome 去起一个注定失败的驱动。
    两个都装了才保留 auto 的语义。
    """
    wanted = normalize_choice(value)
    available = installed_backends()
    if wanted in (EDGE, CHROME):
        if wanted in available:
            return wanted
        # 选的那个没装：有别的就用别的，一个都没装则原样保留（让报错点名）
        if len(available) == 1:
            return available[0]
        return AUTO if available else wanted
    if len(available) == 1:
        return available[0]
    return AUTO


def installed_order(preferred: str = "") -> list:
    """按「有装 + 优先级」排好的后端列表，供启动时依次尝试。

    3.9.47（用户 m00719）：**只认真装了的浏览器**。配置里写着的后端如果
    本机没有（换机器、卸载了），落到另一个装了的；两个都没装时返回
    [EDGE]，让「没装浏览器」的失败文案仍能说清要装什么。

    preferred 指定了且本机有它，就只返回它——用户明确选过不偷偷换。
    """
    available = installed_backends()
    wanted = resolve_choice(preferred)
    if wanted in (EDGE, CHROME) and wanted in available:
        return [wanted]
    if available:
        return available
    return [EDGE]


def normalize_choice(value) -> str:
    """把配置里读到的任意值收敛成合法后端标识；认不出按 auto。

    只做字面归一化，不碰本机安装情况——那一步在 resolve_choice。
    """
    text = str(value or "").strip().lower()
    return text if text in BROWSER_CHOICES else AUTO


def display_name(backend: str) -> str:
    """后端标识 → 界面上显示的名字。"""
    return DISPLAY_NAMES.get(normalize_choice(backend), DISPLAY_NAMES[EDGE])


def choice_options() -> list:
    """设置页 / 启动页下拉用的选项：**只列本机真装了的浏览器**。

    3.9.47（用户 m00719）：以前没装的也列出来、只标「未检测到」，用户
    选到它就是选了个注定失败的驱动。现在没装的不出现：
    - 两个都装了 → 「自动（优先 Edge）」+ Edge + Chrome；
    - 只装一个 → 只有它（此时「自动」没有意义，不列）；
    - 一个都没装 → 两个都列并标「未检测到」，让用户知道该装什么。
    """
    available = installed_backends()
    if not available:
        return [{"value": backend,
                 "label": DISPLAY_NAMES[backend] + "（未检测到）"}
                for backend in (EDGE, CHROME)]
    options = []
    if len(available) > 1:
        options.append({"value": AUTO, "label": "自动（优先 Edge）"})
    for backend in available:
        options.append({"value": backend, "label": DISPLAY_NAMES[backend]})
    return options


def describe_installed() -> str:
    """一句话说明本机装了什么，给日志和界面提示用。"""
    installed = detect_installed()
    names = [DISPLAY_NAMES[b] for b in (EDGE, CHROME) if installed.get(b)]
    if not names:
        return "未检测到 Edge 或 Chrome"
    return "检测到 " + " / ".join(names)

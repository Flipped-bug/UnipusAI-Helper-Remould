import hashlib, json, logging, os, sys, random, re, tempfile, threading, time, base64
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
import shutil
import subprocess
import urllib.request
import queue
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum, auto
from glob import glob
from typing import List, Optional, Dict, Any, Tuple, Callable
from urllib.parse import parse_qs, unquote, urlsplit

if getattr(sys, 'frozen', False):
    BASE_DIR = os.path.dirname(sys.executable)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))



# ---------------------------------------------------------------- 打包适配
# 打成无控制台的 exe 之后，PyInstaller 会把 sys.stdout / sys.stderr / sys.stdin
# 置成 None，于是任何一句 print() 都会抛 AttributeError，input() 直接报错。
# 这里先装一套安全替身：输出照旧进日志（setup_logging 里还会再接管一次），
# 输入永远返回空串，绝不阻塞——GUI 程序没有终端可以等。
class _NullStream:
    """吞掉写入的假 stdout / stderr。"""

    encoding = 'utf-8'
    errors = 'replace'

    def write(self, text):
        return len(text) if isinstance(text, str) else 0

    def writelines(self, lines):
        for _line in lines:
            pass

    def flush(self):
        pass

    def isatty(self):
        return False

    def fileno(self):
        raise io.UnsupportedOperation('no fileno')

    def close(self):
        pass


def _install_frozen_console() -> None:
    """无控制台运行时给 stdout / stderr / stdin 装安全替身。"""
    if not getattr(sys, 'frozen', False):
        return
    import io as _io
    if sys.stdout is None:
        sys.stdout = _NullStream()
    if sys.stderr is None:
        sys.stderr = _NullStream()
    if sys.stdin is None:
        sys.stdin = _io.StringIO('')


_install_frozen_console()


def pause_before_exit(message: str = "\n按任意键退出...") -> None:
    """「按任意键退出」的安全版：打包后没有终端就直接返回。"""
    try:
        if sys.stdin is None or not getattr(sys.stdin, 'isatty', lambda: False)():
            return
        input(message)
    except Exception:
        pass



def ensure_writable_temp_dir() -> str:
    """确保 TEMP/TMP 指向可写目录。

    Windows 上系统临时目录可能不可写（受限用户、策略重定向、沙箱环境等），
    此时 Chromium/Edge 启动会报
    "cannot create temp dir for unpacking extensions"。
    这里按「系统 TEMP/TMP → tempfile 默认 → 程序目录 logs/tmp」顺序挑第一个可写的，
    并同步写回 os.environ，供后续启动的浏览器进程继承。
    """
    candidates = []
    for name in ('TEMP', 'TMP'):
        value = os.environ.get(name)
        if value and value not in candidates:
            candidates.append(value)
    local_appdata = os.environ.get('LOCALAPPDATA')
    if local_appdata:
        app_temp = os.path.join(local_appdata, 'UnipusAI-Helper', 'tmp')
        if app_temp not in candidates:
            candidates.append(app_temp)
    program_temp = os.path.join(BASE_DIR, 'logs', 'tmp')
    if program_temp not in candidates:
        candidates.append(program_temp)
    workspace_temp = os.path.join(BASE_DIR, '.tmp')
    if workspace_temp not in candidates:
        candidates.append(workspace_temp)

    original_temp = os.environ.get('TEMP', '')
    for candidate in candidates:
        try:
            os.makedirs(candidate, exist_ok=True)
            probe = os.path.join(candidate, f'.ucampus_write_probe_{os.getpid()}')
            with open(probe, 'w', encoding='utf-8') as handle:
                handle.write('ok')
            os.remove(probe)
        except Exception:
            continue
        os.environ['TEMP'] = candidate
        os.environ['TMP'] = candidate
        try:
            tempfile.tempdir = candidate
        except Exception:
            pass
        if original_temp and os.path.abspath(original_temp) != os.path.abspath(candidate):
            print(f" 系统临时目录不可写，已切换到: {candidate}")
        return candidate
    return ''


# 必须先确保临时目录可写，再导入 whisper/torch：
# 系统 temp 不可写时 torch 的 DLL 初始化会直接抛出 WinError 1114。
ensure_writable_temp_dir()

from AudioRecognizer import AudioTranscriber
from EnvironmentChecker import EnvironmentChecker
from openai import OpenAI
from selenium import webdriver
from selenium.common.exceptions import (NoSuchElementException, TimeoutException,
                                        StaleElementReferenceException,
                                        SessionNotCreatedException, WebDriverException,
                                        NoSuchDriverException)
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.chrome.service import Service as ChromeService
from selenium.webdriver.edge.service import Service
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait
from fluent_ui import FluentModernGUI
# 收尾逻辑（关浏览器 / 收驱动 / 删临时 profile）在 core/shutdown.py，
# 纯 python 不依赖 Qt，主程序与界面共用同一份（P1-5 重启浏览器要用）。
from core import shutdown as shutdown_mod
# 排序题转录校正（P1-8）：纯函数，拿材料原文纠正模型给的排序，失败即原样返回
from core import sorting_correction
# 纯音频页判定与播放预算（P1-3）：纯函数，不碰 Qt / selenium
from core import audio_page
from core import browser as browser_mod
from core import driver_setup as driver_setup_mod
# 题库（用户 m01594）：先按整理好的答案作答，题库里没有这道题才问模型
from core import answer_bank as answer_bank_mod
# 同题答案落盘缓存（步骤 4）：跨进程 / 跨配置组共用，不碰题库内容
from core import answer_cache as answer_cache_mod
# 认教材（用户 m00166）：课程名要从目录页 / 面包屑读，JS 常量与扫描器共用一份
from core import scanner as scanner_mod

gui_log_queue = queue.Queue()

DEBUG_MODE = False

# 版本号合并（用户 m00572 / m00609）：不再「一个小改动一个号」，改为按改动类别分组，
# 每组一个号，从原版 3.9.3 之后接续编号。旧号 3.9.8~3.9.64 的逐个提交记录仍留在 git
# 与交接文档里作历史；源码注释里的旧号一律保持原样（那是「这一行为哪一轮加进来的」溯源标记）。
#   3.9.4  功能修复 · 答题引擎（P0-1 翻页签名 / P0-2 填空编号 / P0-4 分数读取 /
#          P0-5 JS raw / 假完成 / 配音题一句不做就完成）
#   3.9.5  功能修复 · 登录、启动、浏览器与退出（登录链 / 卡加载中 / 驱动容错 /
#          Chrome 卡死 / 换组回旧组 / 中止崩窗口 / 安全退出）
#   3.9.6  功能新增 · 题型能力（段落信息匹配 / 词汇跟读卡 / 纯音频页 / 排序题校正 /
#          单元自评五星 / course-v2 下拉选词）
#   3.9.7  功能新增 · 题库与计分（题库优先作答 / 路径段对齐 / 选题库文件 / 只看计分）
#   3.9.8  功能新增 · 刷课时（播完即跳 / 保活 90 秒 / 懒加载唤醒 / 每段 2 轮 /
#          按单元多选 / 两档倍速 / 逐个落状态续跑）
#   3.9.9  功能新增 · 启动配置组、多开、浏览器后端与重启
#   3.9.10 UI 换肤（暖炭黑 + 琥珀，对比度加固，浮层令牌）
#   3.9.11 UI 重构（86px 图标轨 / 工作台三列 Bento / 刷课时三列 / 设置页锚点 / 窗口下限）
#   3.9.12 UI 组件与页面（登录页 L1 / 启动配置小窗 / 弹窗 / 遮罩 / 空态 / 日志视图）
#   3.9.13 UI 根因与整洁（Qt QSS 只认整数 px / 三档尺寸复查 / 冗余清理）
# 当前版本 = 4.0.0（用户 m00715 定：第二阶段收官号）。
# 3.9.4~3.9.13 是分组号；4.0.0 表示「第二阶段八部分改造全部收官」。
# 之后再有小改动从 4.0.1 起继续按分组编号。
APP_VERSION = "4.0.0"

DEFAULT_LOGIN_URL = "https://uai.unipus.cn/sso/index.html?service=https%3A%2F%2Fucloud.unipus.cn%2Fhome"
UCLOUD_HOME_URL = "https://ucloud.unipus.cn/home"

# setup_logging() 之前就要有可用的 logger（测试、模块被 import 时都会走到）
logger = logging.getLogger('UCampusBot')


def detect_login_required(driver=None, check_credentials: bool = True) -> bool:
    """页面是否已经退回登录流程——即「登录态失效」的判定（P1-10 / B-7 / 3.9.20）。

    三类信号任一命中即算失效：
    1. 地址回到 SSO 登录域（uai.unipus.cn）或带 /sso/ 的登录入口；
    2. 页面上重新出现账号表单（#username 或 usso 登录框）；
    3. 读不到任何实时凭据（cookie jwt / localStorage token）——用户点
       「退出登录」时站点清掉的正是这些凭据，而地址往往还停在 ucloud 首页，
       只看地址会漏判，所以这一条对任何域名都要查。

    check_credentials=False 时跳过第 3 条（只要地址与表单都正常就算没失效）。
    任何异常都当「判不出来」，返回 False，不影响原有控制流。
    """
    if driver is None:
        return False
    try:
        url = (driver.current_url or '').lower()
    except Exception:
        return False
    if 'uai.unipus.cn' in url or '/sso/' in url:
        return True
    try:
        if driver.find_elements(By.ID, 'username'):
            return True
        if driver.find_elements(By.CSS_SELECTOR, '.usso-form, .usso-agreements-checkbox'):
            return True
    except Exception:
        return False
    # 第 ③ 类信号对所有域名都查：用户点「退出登录」后地址常常还停在
    # ucloud 首页（只是 cookie / localStorage 里的凭据被清掉），只看域名会漏判。
    # 只在真实 http(s) 页面上查——about:blank、导航中途的空地址读不到凭据，
    # 那不是「失效」，交给调用方的复核流程。
    if check_credentials and url.startswith('http'):
        try:
            return not has_live_auth(driver)
        except Exception:
            return False
    return False


# 登录轮询的节拍（3.9.21）：0.2 秒一次。原来用 WebDriverWait 的默认 0.5 秒，
# 而且只有「地址变了」才算成功——密码填错时地址永远不会变，只能干等满 120 秒，
# 用户看到的就是「检测登录态花时间太久」。现在每拍顺带看一眼页面上的失败提示，
# 一出现就立刻收手。
LOGIN_POLL_INTERVAL = 0.2
# 3.9.32：登录链里两处原本硬等 45 秒的等待，改成「命中即走」的轮询上限。
# 正常情况（本机实测）凭据 1 秒内到位、首页 2 秒内渲染完，这两个上限只在
# 网络真的慢时才起作用。
WAIT_AUTH_SECONDS = 20.0
WAIT_HOME_SECONDS = 25.0
# 单次页面加载的硬上限（秒）。默认 300 秒太久，网络卡住时界面一直转圈。
PAGE_LOAD_TIMEOUT = 30.0
# 登录轮询里「读页面上红字」的最小间隔（秒）。这个 JS 要扫十多个选择器，
# 网络慢时单次往返要几百毫秒，每 0.2 秒发一次会把 WebDriver 的请求队列塞满。
ERROR_CHECK_INTERVAL = 0.6

# 页面上出现这些字样就说明这次登录已经被平台拒了，不必再等跳转
_LOGIN_ERROR_TEXTS = (
    '账号或密码错误', '用户名或密码错误', '账号或密码不正确', '账号密码错误',
    '密码错误', '密码不正确', '账号不存在', '账号已被锁定', '账号被锁定',
    '验证码错误', '验证码不正确', '验证码已失效', '验证码过期',
)


# 3.9.32：连接层面的失败（不是「页面上找不到元素」）。WebDriver 是 HTTP 服务，
# 浏览器一关端口就拒连，这类异常每拍都会重复出现，不该当程序错误刷堆栈。
_DRIVER_GONE_HINTS = (
    'HTTPConnectionPool', 'Max retries exceeded', 'Connection refused',
    'WinError 10061', 'WinError 10054', 'NewConnectionError',
    'no such session', 'invalid session id', 'SessionNotCreatedException',
    'Connection aborted', 'RemoteDisconnected',
)


def _is_driver_gone(error_text) -> bool:
    """这条异常是不是「浏览器/驱动已经不在了」这类连接问题（3.9.32）。"""
    text = str(error_text or '')
    return any(hint in text for hint in _DRIVER_GONE_HINTS)


def has_live_auth(driver) -> bool:
    """页面上是否已有可用的登录凭据（cookie jwt 或 localStorage 里的 token）。"""
    try:
        cookie = driver.get_cookie("jwt") or {}
    except Exception:
        cookie = {}
    if cookie.get("value"):
        return True
    try:
        return bool(driver.execute_script("""
            let legacy = null;
            let portal = null;
            try { legacy = JSON.parse(localStorage.getItem('__token') || 'null'); } catch (_) {}
            try { portal = JSON.parse(localStorage.getItem('PORTAL_STATE_PERSISTENT') || 'null'); } catch (_) {}
            return !!((legacy && legacy.jwt) ||
                (portal && (portal.Authorization || (portal.tokenInfo && portal.tokenInfo.jwt))));
        """))
    except Exception:
        return False


def read_login_error(driver) -> str:
    """读页面上的登录失败提示，没有就返回空串（3.9.21）。

    密码填错时平台不会跳转，只在表单下面挂一句红字。以前我们只等地址变化，
    于是只能干等满 120 秒才判定失败；现在把这句话读出来，一出现就收手。
    """
    if driver is None:
        return ''
    try:
        text = driver.execute_script("""
            const sels = ['.usso-error', '.usso-form-item-explain-error',
                          '.ant-form-item-explain-error', '.usso-message',
                          '.usso-message-error', '.ant-message-notice-content',
                          '[class*="error-tip"]', '[class*="login-error"]',
                          '[class*="form-item-explain"]'];
            const out = [];
            for (const s of sels) {
                document.querySelectorAll(s).forEach(function (n) {
                    const t = (n.innerText || n.textContent || '').trim();
                    if (t) out.push(t);
                });
            }
            // 兜底：平台换样式时上面的选择器可能全部落空，这里退一步读登录
            // 表单容器（含 toast 层）的可见文本，交给下面的关键词过滤。
            if (!out.length) {
                const boxes = ['.usso-form', 'form', '.ant-form', '.usso-modal',
                               '[class*="message"]', '[class*="toast"]'];
                for (const s of boxes) {
                    document.querySelectorAll(s).forEach(function (n) {
                        if (n.offsetParent === null && !n.getClientRects().length) return;
                        const t = (n.innerText || '').trim();
                        if (t && t.length <= 300) out.push(t);
                    });
                }
            }
            return out.join(' | ').slice(0, 200);
        """) or ''
    except Exception:
        return ''
    text = str(text)
    for keyword in _LOGIN_ERROR_TEXTS:
        if keyword in text:
            return text
    return ''


def wait_login_result(driver, timeout: float = 120.0, on_tick=None, baseline: str = ''):
    """轮询登录结果，返回 (成功与否, 失败原因)（3.9.21）。

    每 LOGIN_POLL_INTERVAL 秒看一眼：
    - 地址已经跳到 ucloud 且不再是账号表单 -> 成功；
    - 页面上冒出「密码错误」「验证码错误」这类提示 -> 明确失败，**立刻返回**，
      不再陪跑到 120 秒超时。
    on_tick(已等秒数) 用来让调用方每隔几秒报一下进度。

    超时或读不到页面时返回 (False, '等待登录超时')。
    """
    interval = LOGIN_POLL_INTERVAL
    deadline = time.time() + max(1.0, float(timeout))
    started = time.time()
    last_report = 0.0
    last_error_check = 0.0
    while True:
        try:
            url = driver.current_url or ''
        except Exception:
            url = ''
        if url.startswith('https://ucloud.unipus.cn/'):
            try:
                on_login_page = bool(driver.find_elements(By.ID, 'username'))
            except Exception:
                on_login_page = False
            if not on_login_page:
                return True, ''
        # 3.9.32：红字检查从每拍（0.2 秒）放宽到每 0.6 秒一次。那个 JS 要扫
        # 十多个选择器，网络慢时单次往返本身就要几百毫秒，每拍都发等于把等待
        # 队列塞满 —— 判失败最多晚 0.6 秒，体验没差别。
        now = time.time()
        if now - last_error_check >= ERROR_CHECK_INTERVAL:
            last_error_check = now
            reason = read_login_error(driver)
        else:
            reason = ''
        # baseline 是点「登录」之前页面上已有的红字（上一次失败的残留）。
        # 只有冒出「新的」失败提示才算这次失败，否则残留会把重试直接判死。
        if reason and reason != baseline:
            return False, reason
        elapsed = time.time() - started
        if elapsed >= deadline - started:
            return False, '等待登录超时'
        if on_tick is not None and elapsed - last_report >= 5.0:
            last_report = elapsed
            try:
                on_tick(elapsed)
            except Exception:
                pass
        time.sleep(interval)


def setup_logging(group_id: str = '', group_name: str = ''):
    """配置日志系统：控制台简洁输出 + 文件详细记录 + UI队列同步。

    3.9.33（Moon）多开适配：日志文件名里带上配置组和进程号，
    否则同一秒启动的两个实例会写进同一个文件；清理旧日志时也只会删掉
    已经没人写的文件（Windows 上别的进程正打开着的文件删不掉，天然避开）。
    """

    def clean_all_logs(log_dir):
        """清空所有旧日志；正在被其它实例写着的文件会被系统拒绝删除，直接跳过"""
        try:
            log_pattern = os.path.join(log_dir, 'ucampus_*.log')
            log_files = glob(log_pattern)
            for old_file in log_files:
                try:
                    os.remove(old_file)
                except:
                    pass
        except Exception:
            pass

    logger = logging.getLogger('UCampusBot')
    if logger.handlers:
        # 已经初始化过：重复调用会把 sys.stdout（此时已被 PrintRedirector 接管）
        # 再包一层 StreamHandler，日志会自我递归直到 RecursionError
        return logger
    logger.setLevel(logging.DEBUG)
    logger.handlers = []
    log_dir = os.path.join(BASE_DIR, 'logs')
    os.makedirs(log_dir, exist_ok=True)
    clean_all_logs(log_dir)
    # 文件名：ucampus_日期_时间_{组id}_{pid}.log。组 id 让用户一眼看出
    # 「这个日志是哪个配置组跑出来的」，pid 保证同秒启动的两个实例不会撞车。
    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    suffix = (group_id or 'nogroup').strip() or 'nogroup'
    log_file = os.path.join(log_dir, f'ucampus_{stamp}_{suffix}_{os.getpid()}.log')

    file_handler = logging.FileHandler(log_file, encoding='utf-8')
    file_handler.setLevel(logging.DEBUG)
    file_formatter = logging.Formatter(
        '[%(asctime)s] [%(levelname)s] [%(funcName)s:%(lineno)d]\n%(message)s\n',
        datefmt='%H:%M:%S'
    )
    file_handler.setFormatter(file_formatter)
    logger.addHandler(file_handler)

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(logging.INFO)

    class ConsoleFilter(logging.Filter):
        def filter(self, record):
            if record.levelno >= logging.ERROR:
                record.msg = f" {record.msg}"
            return True

    console_handler.addFilter(ConsoleFilter())
    console_formatter = logging.Formatter('%(message)s')
    console_handler.setFormatter(console_formatter)
    logger.addHandler(console_handler)

    class PrintRedirector:
        def __init__(self, logger):
            self.logger = logger

        def write(self, text):
            if text.strip():
                if any(x in text for x in ['Error', 'Exception', 'Traceback']):
                    self.logger.error(text.strip())
                elif 'Warning' in text:
                    self.logger.warning(text.strip())
                else:
                    self.logger.info(text.strip())
                gui_log_queue.put(text.strip())

        def flush(self):
            pass

    sys.stdout = PrintRedirector(logger)
    # 界面 / 排错都要知道这次到底写进了哪个文件
    logger.log_file = log_file
    logger.group_id = group_id or ''
    logger.group_name = group_name or ''
    return logger


# ---------------------------------------------------------------- 复用 JS 片段
# 同一段 JS 在多个方法里逐字重复过；抽成常量，改一处即全改。
# 取值与抽取前逐字节一致，只做去重，不动任何行为。

# 滚动到可视区：block 对齐方式 + 是否平滑滚动
SCROLL_CENTER_SMOOTH_JS = "arguments[0].scrollIntoView({block: 'center', behavior: 'smooth'});"
SCROLL_CENTER_JS = "arguments[0].scrollIntoView({block: 'center'});"
SCROLL_CENTER_NEAREST_JS = "arguments[0].scrollIntoView({block: 'center', inline: 'nearest'});"
SCROLL_END_NEAREST_JS = "arguments[0].scrollIntoView({block: 'end', inline: 'nearest'});"

# 读正文快照：压平空白，切掉「目录笔记」之后的推荐区，只留前 7000 字
PAGE_TEXT_SNAPSHOT_JS = """
                const clean = t => (t || '').replace(/\\s+/g, ' ').trim();
                let text = clean(document.body.innerText);
                const cut = text.indexOf('目录笔记');
                if (cut > 200) text = text.slice(0, cut);
                return text.slice(0, 7000);
            """

# 填完输入框后补发三个事件，让框架的受控组件认账
SET_INPUT_EVENTS_JS = """
            arguments[0].dispatchEvent(new Event('input', {bubbles: true}));
            arguments[0].dispatchEvent(new Event('change', {bubbles: true}));
            arguments[0].dispatchEvent(new Event('blur', {bubbles: true}));
        """

# 起播：设倍速 + 静音 + play；{rate} 由调用方 format
PLAY_MEDIA_JS = """
                    arguments[0].playbackRate = {rate};
                    arguments[0].muted = true;
                    arguments[0].play();
                """


# 播放中改倍速单独一条：起播用 PLAY_MEDIA_JS，中途升级只动 playbackRate，
# 不再 play() 一次（重复 play 会让某些播放器把进度推回 0）。
SET_RATE_JS = "arguments[0].playbackRate = {rate};"


def _as_float(value: Any, default: float) -> float:
    """配置里手写进来的数字容错：空串、None、无法解析都回落到默认值。"""
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return default


def _clamp_rate(value: Any, default: float) -> float:
    """播放倍速定档：解析失败用 default，再把值夹进 HTMLMediaElement 认的区间。

    超出 0.0625~16 会被浏览器静默忽略，playbackRate 停在旧值上 —— 界面上
    看着"设了 3 倍"其实还在 1 倍。上限取 4.0（再快视频解码跟不上，进度条
    反而卡），下限 0.25（0 会让画布停住，负数是倒放）。
    """
    rate = _as_float(value, default)
    if not rate or rate <= 0:
        rate = default
    return max(0.25, min(4.0, rate))


@dataclass(frozen=True)
class Config:
    """不可变配置类"""
    url: str
    username: str
    password: str
    api_key: str
    token_full: str
    base_url: str
    model: str
    temperature: float
    max_tokens: int
    # 录音题（Exercise 2 这类没有原声的自由作答）用 TTS 合成语音
    tts_engine: str = "auto"  # auto / edge / sapi / off
    tts_voice: str = ""       # 留空按引擎给默认英语音色
    tts_proxy: str = ""       # edge-tts 走代理时填，如 http://127.0.0.1:7890
    # ---- 自动刷时长（默认关闭；只累积学习时间，不碰作答与提交）----
    enable_duration_boost: bool = False  # 开关
    boost_speed: float = 1.0             # 播放倍速，平台口径未定时先 1.0
    boost_target_minutes: float = 0.0    # 目标分钟数，0 = 用页面时长兜底
    boost_max_rounds: int = 2            # 每个媒体最多播几轮，防死循环（默认 2 轮：1 轮记的时长偏短，用户 m02273 定 2）
    # ---- 做题时的视频倍速（P2，由 VideoHandler 读取）----
    # 纯视频页（整页只有播放器、没有题）用慢速，平台按真实时长记学习时间；
    # 带题视频页有弹窗题要抢时间转写，用快速。两个值都能在设置页改。
    answer_video_rate: float = 1.0              # 纯视频页默认 1.0（真实耗时）
    answer_video_rate_with_question: float = 2.0  # 带题视频页默认 2.0
    # ---- 浏览器后端（P1-6）：auto / edge / chrome ----
    # auto 交给 core.browser 按本机实情挑，Edge 优先；这里只存用户的显式选择。
    browser: str = "auto"
    # ---- 题库（用户 m01594 / m00146）：先用整理好的答案，题库没有才问模型 ----
    # 目录留空 = 用程序自带的 题库/（内置）；填了 = 用用户指定的那份。
    # 要不要用题库由 answer_bank_enabled 决定，不再靠「目录空不空」表达。
    answer_bank_dir: str = ""
    answer_bank_book: str = ""            # 只认这本书（书名包含即可），留空 = 全部
    answer_bank_enabled: bool = True       # 关掉 = 全部问 AI，行为与没有题库时一致
    # 用户 m00162：连续几组（默认 3）低于 70 分就整体退回 AI；0 = 不降级
    answer_bank_low_score_limit: int = 3

    @classmethod
    def from_json(cls, path: str = "config.json") -> "Config":
        with open(path, "r", encoding="UTF-8") as f:
            data = json.load(f)
        global DEBUG_MODE
        DEBUG_MODE = data.get("debug_mode", False)
        return cls(
            url=data.get("url") or DEFAULT_LOGIN_URL,
            username=data.get("username"),
            password=data.get("password"),
            token_full=data.get("token_full") or "",
            api_key=data.get("api_key"),
            # 用 or：键在但值是空串时 .get 的第二参数不生效，这里补一道
            base_url=data.get("base_url") or "https://api.moonshot.cn/v1",
            model=data.get("model") or "kimi-k2-turbo-preview",
            temperature=data.get("temperature", 0.3),
            max_tokens=data.get("max_tokens", 32768),
            tts_engine=(data.get("tts_engine") or "auto").strip(),
            tts_voice=(data.get("tts_voice") or "").strip(),
            tts_proxy=(data.get("tts_proxy") or "").strip(),
            enable_duration_boost=bool(data.get("enable_duration_boost", False)),
            boost_speed=_as_float(data.get("boost_speed"), 1.0),
            boost_target_minutes=_as_float(data.get("boost_target_minutes"), 0.0),
            boost_max_rounds=int(_as_float(data.get("boost_max_rounds"), 2)),
            answer_video_rate=_as_float(data.get("answer_video_rate"), 1.0),
            answer_video_rate_with_question=_as_float(
                data.get("answer_video_rate_with_question"), 2.0),
            browser=(data.get("browser") or "auto").strip().lower(),
            answer_bank_dir=(data.get("answer_bank_dir") or "").strip(),
            answer_bank_book=(data.get("answer_bank_book") or "").strip(),
            answer_bank_enabled=bool(data.get("answer_bank_enabled", True)),
            answer_bank_low_score_limit=int(_as_float(
                data.get("answer_bank_low_score_limit"), 3)),
        )


def _parse_auth_token(raw: Any) -> Tuple[Optional[str], Optional[str]]:
    """Return (legacy __token JSON, JWT) for either supported config format."""
    parsed = raw if isinstance(raw, dict) else None
    token = "" if parsed is not None else str(raw or "").strip()

    for _ in range(2):
        if parsed is not None or not token:
            break
        try:
            decoded = json.loads(token)
        except (TypeError, ValueError):
            if len(token) >= 2 and token[0] == token[-1] and token[0] in "'\"":
                token = token[1:-1].strip()
                continue
            break
        if isinstance(decoded, str):
            token = decoded.strip()
        else:
            parsed = decoded

    if isinstance(parsed, dict):
        token_info = parsed.get("tokenInfo")
        jwt = parsed.get("jwt") or parsed.get("Authorization")
        if not jwt and isinstance(token_info, dict):
            jwt = token_info.get("jwt")
        if isinstance(jwt, str) and jwt.lower().startswith("bearer "):
            jwt = jwt[7:].strip()
        if not isinstance(jwt, str) or jwt.count(".") != 2:
            return None, None

        legacy_keys = {"rt", "jwt", "rtExpire", "jwtExpire"}
        legacy = json.dumps(parsed, ensure_ascii=False, separators=(",", ":")) \
            if legacy_keys.issubset(parsed) else None
        return legacy, jwt

    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    if token.count(".") == 2 and all(token.split(".")):
        return None, token
    return None, None


class QuestionType(Enum):
    """题目类型"""
    SINGLE_CHOICE = auto()
    MULTIPLE_CHOICE = auto()
    FILL_IN = auto()
    TEXT = auto()
    SORTING = auto()
    VOCABULARY_FLASHCARD = auto()
    BANKED_CLOZE = auto()
    VOCABULARY_TEST = auto()  # 词汇测试（英汉互译）
    VIDEO = auto()  # 纯视频页面
    DISCUSSION_BOARD = auto()
    SELF_CHECK = auto()
    MY_VOICE_TEXT = auto()
    DROPDOWN_SELECT = auto()
    LISTENING_FILL_IN = auto()
    LISTENING_CHOICE = auto()
    VIDEO_CHOICE = auto()
    TRUE_FALSE = auto()  # 判断题（course-v3 播放器 T/F）
    MATCHING = auto()  # 人物 A-F ↔ 陈述 的匹配题（空里只填字母）
    RECORD = auto()  # 跟读/朗读录音题（course-v2 播放器 oral-study 题型）
    LINK_MATCH = auto()  # 连线匹配（course-v3 播放器 React Flow 拖拽连线，text_match_group）
    PARAGRAPH_MATCH = auto()  # 段落信息匹配（Skimming and scanning，空里只填段落字母 A-O）
    EVALUATION = auto()  # 单元自评（Wrapping up）：antd 五星自评，按满星作答


@dataclass
class Option:
    """选项"""
    letter: str
    text: str
    element: Any
    is_selected: bool = False
    # 图片选项（真机 2026-11-27：Unit 2 Opening up Exercise 1 的 emoji 配图题，
    # 五个选项只有 <img>，文本全空）。有它就能把图直接交给模型看图配对。
    image_url: str = ''


@dataclass
class Question:
    """题目"""
    number: int
    text: str
    q_type: QuestionType
    element: Any
    options: List[Option] = field(default_factory=list)
    inputs: List[Any] = field(default_factory=list)
    banked_options: List[str] = field(default_factory=list)
    banked_blanks: List[Dict] = field(default_factory=list)
    directions: str = ""
    group: Any = None  # course-v3 题目组容器（提交单位）
    needs_upload: bool = False  # course-v3 需要上传附件的题型
    blank_count: int = 0  # course-v3 下拉空位可能没有 input
    record_items: List[Dict] = field(default_factory=list)  # 录音题：逐条 {index,url,name,duration,text,element}
    link_items: List[Dict] = field(default_factory=list)  # 连线匹配：逐节点 {i,id,side,text}，right=提示，left=选项
    # 拖拽排序 / 配图配对题左侧的陈述（按页面顺序，第 i 条对应空 i+1）。
    # 纯文本排序题没有陈述，它是空的；emoji 配图题必须靠它才能把图配上。
    sorting_statements: List[str] = field(default_factory=list)

    @property
    def answer_count(self) -> int:
        return self.blank_count or len(self.inputs)

    def is_interactive(self) -> bool:
        """是否有交互元素"""
        if self.q_type in [QuestionType.VIDEO,
                           QuestionType.VOCABULARY_FLASHCARD,  # 闪卡需要交互
                           QuestionType.DISCUSSION_BOARD,
                           QuestionType.RECORD,
                           QuestionType.SELF_CHECK]:
            return True
        return bool(self.options or self.inputs or self.banked_blanks)

    @property
    def is_phrase_mode(self) -> bool:
        """检测是短语填空还是单词填空"""
        if not self.banked_options:
            return False
        phrase_count = sum(1 for opt in self.banked_options if ' ' in opt.strip() or len(opt) > 15)
        return phrase_count / len(self.banked_options) > 0.3

    @property
    def needs_speech_script(self) -> bool:
        """录音题里有没有「既没原声、也没给要读的原文」的条目。

        Vocabulary / Exercise 1 的跟读题自带参考音频，直接把原声喂进麦克风即可；
        After you view 的配音题没有独立音频（原声在视频里），但每行都写了要读的
        英文，直接把这句 TTS 出来就行，不必再让模型写稿；只有 Exercise 2 这类
        纯计时自由作答，才需要模型先写口语稿。
        """
        items = self.record_items or []
        if not items:
            return False
        for item in items:
            if (item.get('url') or '').strip():
                continue
            if (item.get('text') or '').strip():
                continue
            return True
        return False


CJK_HINT_PATTERN = re.compile(r'[（(]\s*([\u4e00-\u9fa5][^（）()]{0,40}?)\s*[）)]')
CJK_CHAR_PATTERN = re.compile(r'[\u4e00-\u9fa5]')

# 「已给出的首字母」只可能是短短的字母串；这些常用词是句子里正常出现的词，不是提示
PREFIX_STOPWORDS = {
    'a', 'an', 'the', 'and', 'or', 'of', 'to', 'in', 'on', 'at', 'for', 'with', 'by',
    'as', 'is', 'are', 'was', 'were', 'be', 'been', 'being', 'that', 'this', 'these',
    'those', 'it', 'its', 'their', 'his', 'her', 'our', 'your', 'my', 'from', 'into',
    'about', 'than', 'then', 'so', 'but', 'if', 'when', 'while', 'can', 'will',
    'would', 'should', 'could', 'may', 'might', 'must', 'have', 'has', 'had', 'do',
    'does', 'did', 'not', 'no', 'more', 'most', 'very', 'also', 'such', 'which',
    'who', 'whom', 'whose', 'there', 'here', 'we', 'you', 'they', 'he', 'she', 'i',
    'per', 'all', 'any', 'some', 'each', 'every', 'both', 'other', 'same', 'own',
}


def looks_like_given_prefix(hint: str) -> bool:
    """判断「空位前的字母」到底是教材印出的首字母，还是句子里普通的单词。"""
    text = (hint or '').strip()
    if not text or len(text) > 5:
        return False
    if text.lower() in PREFIX_STOPWORDS:
        return False
    return bool(re.fullmatch(r"[A-Za-z][A-Za-z'\-]*", text))


def extract_cjk_hints(text: str) -> List[str]:
    """取出题干括号里的中文提示，例如 `____ (老年大学)` → ['老年大学']。"""
    return [hint.strip() for hint in CJK_HINT_PATTERN.findall(text or '') if hint.strip()]


def blank_cjk_hints(q: "Question") -> List[str]:
    """按空位对齐的中文括注；对不齐（空数与括注数不一致）时返回空列表。"""
    inputs = getattr(q, 'inputs', None) or []
    count = len(inputs)
    if count <= 0:
        return []

    aligned = []
    for blank in (getattr(q, 'banked_blanks', None) or [])[:count]:
        around = f"{blank.get('right_context') or ''} {blank.get('context') or ''}"
        found = extract_cjk_hints(around)
        aligned.append(found[0] if found else '')
    if len(aligned) == count and all(aligned):
        return aligned

    hints = extract_cjk_hints(getattr(q, 'text', '') or '')
    return hints if len(hints) == count else []


def _normalize_vocab_key(text: str) -> str:
    """中文释义归一化：去括注、去标点、去空格，降低对照表命中难度。"""
    value = (text or '').strip()
    value = re.sub(r'[（(].*?[)）]', '', value)
    value = re.sub(r'[\s，,。.；;、:：!！?？\'"“”‘’…—-]+', '', value)
    return value.lower()


class VocabularyStore:
    """Vocabulary 页的中英对照缓存。

    Exercise 1 的填空题就是把 Vocabulary 里的词按中文提示还原成英文，让模型
    自由发挥时经常写错搭配（例如把「老年大学」译成 the elderly university）。
    这里把页面上的对照表收下来：能直接命中的空完全不问模型，命不中的则把整张
    对照表塞进提示词，要求模型优先使用已有译法。
    """

    MAX_PAIRS = 80

    def __init__(self):
        self.pairs: Dict[str, str] = {}       # 归一化中文 → 英文
        self.rows: List[Tuple[str, str]] = []  # (英文, 中文) 按页面出现顺序

    def __len__(self) -> int:
        return len(self.rows)

    def add_rows(self, rows) -> int:
        """批量写入 [(en, zh)] 或 [{'en':..,'zh':..}]，返回新增条数。"""
        added = 0
        for row in rows or []:
            if isinstance(row, dict):
                en, zh = row.get('en') or row.get('english'), row.get('zh') or row.get('chinese')
            elif isinstance(row, (list, tuple)) and len(row) >= 2:
                en, zh = row[0], row[1]
            else:
                continue
            if self.add(en, zh):
                added += 1
        return added

    def add(self, en: str, zh: str) -> bool:
        en = re.sub(r'\s+', ' ', (en or '')).strip(' .;:-')
        # 原声 <audio> 的 name 参数常带 .wav/.mp3 后缀，不是词本身
        en = re.sub(r'\.(wav|mp3|m4a|ogg|flac)$', '', en, flags=re.I).strip()
        zh = re.sub(r'\s+', ' ', (zh or '')).strip(' .;:-')
        if not en or not zh:
            return False
        if not re.search(r'[A-Za-z]{2}', en) or not CJK_CHAR_PATTERN.search(zh):
            return False
        if len(en) > 80 or len(zh) > 40:
            return False
        key = _normalize_vocab_key(zh)
        if not key:
            return False
        if self.pairs.get(key, '').lower() == en.lower():
            return False
        if key not in self.pairs and len(self.rows) >= self.MAX_PAIRS:
            return False
        self.pairs[key] = en
        self.rows = [row for row in self.rows if _normalize_vocab_key(row[1]) != key]
        self.rows.append((en, zh))
        return True

    def lookup(self, hint: str) -> Optional[str]:
        """按中文提示找英文原词：先精确、再包含、最后模糊匹配。"""
        key = _normalize_vocab_key(hint)
        if not key:
            return None
        if key in self.pairs:
            return self.pairs[key]

        for candidate, en in self.pairs.items():
            if not candidate:
                continue
            if len(key) >= 2 and (key in candidate or candidate in key):
                return en

        best, best_score = None, 0.0
        for candidate, en in self.pairs.items():
            score = _similarity(key, candidate)
            if score > best_score:
                best, best_score = en, score
        return best if best_score >= 0.84 else None

    def prompt_lines(self, limit: int = 40) -> List[str]:
        lines = []
        for en, zh in self.rows[:limit]:
            lines.append(f"     {zh} = {en}")
        return lines

    def clear(self):
        self.pairs.clear()
        self.rows.clear()


def _similarity(left: str, right: str) -> float:
    """两个归一化中文串的相似度（0-1），用于兜住「老年大学/老年大学校」这类变体。"""
    if not left or not right:
        return 0.0
    if left == right:
        return 1.0
    common = len(set(left) & set(right))
    base = max(len(set(left)), len(set(right))) or 1
    return common / base * 0.9


class Selectors:
    """CSS选择器仓库"""
    CHOICE_OPTIONS = [
        '.option.isNotReview',
        'div.option',
        '.MultipleChoice--checkbox-item-34A_-',
        'ul[class*="single-choice"] li label',
        '.option-wrap',
    ]
    OPTION_CAPTION = ['.caption', 'span[class*="index"]', '.MultipleChoice--checkbox-opt-2F4xY']
    OPTION_CONTENT = ['.component-htmlview.content', 'div.html-view[class*="content"]', '.html-view', '.content', 'p']
    QUESTION_TITLE = [
        '.ques-title',
        '.component-htmlview.ques-title',
        '.question-inputbox-header',
        '.component-htmlview',
        '.title',
        'p',
        '.question-stem',
    ]
    SUBMIT_BUTTON = [
        'button[type="submit"]',
        'button[class*="submit"]',
        'button[class*="confirm"]',
        '.submit-bar-pc--btn-1_Xvo',
        '.btns-submit button.submit-btn',
        'button.submit-btn',
        '.btn',
    ]
    LEVEL1_TABS = [
        '.pc-header-tabs-container .pc-tab-row > .tab',
        '.pc-header-tabs-container .ant-col.tab',
        '.pc-tab-row > [class*="pc-header-tab"]',
    ]
    LEVEL2_TABS = [
        '.pc-header-tasks-row > .pc-task',
        ':scope > div > div > .pc-header-tasks-row > .pc-task',
    ]


class WebDriverHelper:
    """WebDriver辅助工具类（静态方法）"""

    @staticmethod
    def safe_find_element(driver, selectors: List[str], parent=None) -> Optional[Any]:
        """安全查找单个元素"""
        search_context = parent if parent else driver
        wait = WebDriverWait(search_context, 5)
        for selector in selectors:
            try:
                element = wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, selector)))
                if element.is_displayed():
                    return element
            except (TimeoutException, NoSuchElementException):
                continue
        return None

    @staticmethod
    def safe_find_elements(driver, selectors: List[str], parent=None) -> List[Any]:
        """安全查找多个元素"""
        search_context = parent if parent else driver
        for selector in selectors:
            try:
                elements = [
                    e for e in search_context.find_elements(By.CSS_SELECTOR, selector)
                    if e.is_displayed()
                ]
                if elements:
                    return elements
            except Exception as e:
                error_msg = str(e)
                print(f"操作失败: {error_msg[:50]}")  # 控制台只显示简短信息
                logger.error(f"详细错误: {error_msg}", exc_info=True)  # 详细堆栈保存到文件
                continue
        return []

    @staticmethod
    def human_like_delay(base_delay: float = 0.1) -> None:
        """随机延迟"""
        delay = base_delay * (0.8 + random.random() * 0.4)
        time.sleep(delay)

    @staticmethod
    def simulate_typing(driver, element, text: str) -> None:
        """模拟人类打字"""
        actions = ActionChains(driver)
        actions.move_to_element(element).click().perform()
        WebDriverHelper.human_like_delay(0.1)
        element.clear()
        WebDriverHelper.human_like_delay(0.1)
        for char in text:
            element.send_keys(char)
            time.sleep(random.uniform(0.01, 0.05))
        driver.execute_script(SET_INPUT_EVENTS_JS, element)
        WebDriverHelper.human_like_delay(0.1)

    @staticmethod
    def safe_click(driver, element, retries: int = 3) -> bool:
        """安全点击元素"""
        for i in range(retries):
            try:
                driver.execute_script(
                    SCROLL_CENTER_SMOOTH_JS,
                    element
                )
                time.sleep(0.3)

                try:
                    element.click()
                except:
                    driver.execute_script("arguments[0].click();", element)
                return True

            except StaleElementReferenceException:
                if i < retries - 1:
                    time.sleep(1)
                    continue
            except Exception as e:
                if i < retries - 1:
                    time.sleep(0.5)
                    continue
                error_msg = str(e)
                print(f"操作失败: {error_msg[:50]}")  # 控制台只显示简短信息
                logger.error(f"详细错误: {error_msg}", exc_info=True)  # 详细堆栈保存到文件
        return False


class OpenAICompatibleClient:
    """OpenAI兼容 API客户端 - 职责：仅处理API通信"""

    SYSTEM_PROMPT = """你是一个专业的英语教学助手，擅长分析英语题目。
请根据题目要求给出准确答案，注意区分不同题型：
- 词汇匹配题：根据英文选中文，或根据中文选英文
- 选词填空：选择最合适的单词填入
- 阅读理解：基于文章内容作答
- 听力选择题：基于音频转写内容作答
- 视频选择题：基于视频转写内容作答
- 排序题：根据材料出现顺序返回选项字母序列"""

    def __init__(self, config: Config):
        self.config = config
        self.client = OpenAI(api_key=config.api_key, base_url=config.base_url)
        self.conversation_history: List[Dict] = []
        self.material_messages: List[Dict] = []  # 材料独立保留，不随问答窗口裁剪
        self.current_chapter_id: Optional[str] = None
        self.accumulated_passages: set = set()  # 已累积的原文哈希，防重复
        # ---- 同题缓存：同一份 prompt 只问一次 ----
        # 题目组重试时会拿完全相同的 prompt 再问一遍，答案不会变，纯属烧 token。
        # 缓存以 prompt 文本为准（不含对话历史），命中就直接复用上次答案。
        # 步骤 4（用户 m00149「缓存共享」）：这份缓存落盘，跨进程 / 跨配置组共用。
        # 键与题库无关，值只是模型答案，所以不会把某本教材的答案串到别的课上。
        self.ANSWER_CACHE_LIMIT = 4000
        self._answer_cache = answer_cache_mod.load_cache(
            BASE_DIR, limit=self.ANSWER_CACHE_LIMIT)
        self._answer_cache_hits = 0
        self._answer_cache_misses = 0
        if len(self._answer_cache):
            print(f"同题缓存：已从磁盘载入 {len(self._answer_cache)} 条历史答案")

    def start_new_chapter(self, chapter_id: str):
        """开始新章节，记录章节ID（不自动清空历史）"""
        self.current_chapter_id = chapter_id
        print(f" 记录章节: {chapter_id[:50]}")

    def force_reset(self, chapter_id: str):
        """强制清空所有历史，无论章节是否相同"""
        self.conversation_history = []
        self.material_messages = []
        self.current_chapter_id = chapter_id
        self.accumulated_passages = set()
        # 注意：答案缓存不在这里清。缓存键里已经包含 prompt 全文和材料摘要，
        # 不同题目天然是不同的键；同一道题（尤其是口语题那种完全一样的问法）
        # 跨任务再遇到时能直接复用，没必要重花一次钱。
        print(f" 强制重置章节: {chapter_id[:50]}")

    def _answer_cache_key(self, prompt: str, images=None) -> str:
        """同一份 prompt（含相同的材料上下文与同一组配图）算同一道题。"""
        material_digest = hashlib.md5(
            "\u0000".join(msg.get('content', '') for msg in self.material_messages).encode()
        ).hexdigest()[:16]
        image_digest = hashlib.md5(
            "\u0000".join(url for url in (images or []) if url).encode()
        ).hexdigest()[:16]
        return hashlib.md5(f'{material_digest}\u0000{image_digest}\u0000{prompt}'.encode()).hexdigest()

    def cache_stats(self) -> str:
        """缓存命中统计，用于结尾汇报省了多少次请求。"""
        total = self._answer_cache_hits + self._answer_cache_misses
        if not total:
            return '同题缓存：本次未启用（没有重复提问）'
        rate = self._answer_cache_hits * 100.0 / total
        return (f'同题缓存：命中 {self._answer_cache_hits} 次 / 请求 {total} 次'
                f'（{rate:.0f}% 的提问直接复用，未消耗 token）')

    def add_passage_if_new(self, passage: str) -> bool:
        """添加原文（如果是新的），返回是否添加成功"""
        return self._add_context_if_new(passage, "阅读材料", "材料")

    def add_audio_transcript_if_new(self, transcript: str) -> bool:
        """添加音频转写（如果是新的），返回是否添加成功"""
        return self._add_context_if_new(transcript, "听力音频转写", "音频转写")

    def add_video_transcript_if_new(self, transcript: str) -> bool:
        """添加视频转写（如果是新的），返回是否添加成功"""
        return self._add_context_if_new(transcript, "视频转写", "视频转写")

    def _add_context_if_new(self, content: str, label: str, ack_label: str) -> bool:
        """添加可复用上下文，按内容哈希去重"""
        if not content or not content.strip() or (label == '阅读材料' and len(content) < 50):
            return False

        passage_hash = hashlib.md5(content.encode()).hexdigest()[:16]

        if passage_hash in self.accumulated_passages:
            print(f"    {ack_label}已存在，跳过")
            return False

        self.accumulated_passages.add(passage_hash)
        material_index = len(self.accumulated_passages)

        passage_msg = {
            "role": "user",
            "content": f"【{label} {material_index}】\n\n{content}\n\n请理解以上内容，等待后续问题。"
        }
        self.material_messages.append(passage_msg)
        self.material_messages.append({
            "role": "assistant",
            "content": f"我已理解{ack_label} {material_index}。请提出问题。"
        })

        print(f"    新增{ack_label}（{len(content)}字符），当前共{len(self.accumulated_passages)}份上下文")
        return True

    def ask(self, prompt: str, retry_count: int = 3, stop_requested: Optional[threading.Event] = None,
            remember: bool = True, images=None) -> Optional[str]:
        """发送问题并获取回答

        推理型模型（如 deepseek-flash）可能把 max_tokens 全部消耗在 reasoning 上，
        导致 content 为空且 finish_reason=length；这里自动放宽预算重试一次。

        同一份 prompt 在同一个任务内只会真正请求一次：题目组重试时复用的是
        上一次的答案。连线这类「答案对、DOM 操作失败」的场景，重试不再烧 token。

        images 是配图选项的图片地址（emoji 配图题，真机 2026-11-27 实测可用）：
        直接以 image_url 形式随提问发出去，模型能看图作答；不必先下载再转 base64。

        remember=False 供后台预取（P1-9）使用：预取问的是「还没轮到作答」的题，
        它的问答不该混进对话历史影响后续题目的上下文；但答案仍然写进同题缓存，
        主线程随后用同一份 prompt 提问时直接命中，那次请求的钱不白花。
        """
        images = [url for url in (images or []) if url]
        cache_key = self._answer_cache_key(prompt, images)
        cached = self._answer_cache.get(cache_key)
        if cached:
            self._answer_cache_hits += 1
            print(f"【缓存】同一道题已问过，直接复用上次答案（{len(cached)} 字），不再请求 API")
            return cached
        self._answer_cache_misses += 1

        print(f"当前ai对话历史共{len(self.conversation_history)}条")
        # 推理型模型会把预算全烧在 reasoning 上，配置值太小时必然拿不到正文；
        # 这里设一个下限，配置里写得更小也按 32768 走。
        max_tokens = max(self.config.max_tokens, 32768)
        for attempt in range(retry_count):
            if stop_requested is not None and stop_requested.is_set():
                return None
            try:
                ask_prompt = prompt
                if attempt > 0:
                    # 上一轮被推理吃光了预算，第二次直接要求给结论，别绕弯
                    ask_prompt = prompt + "\n\n【重要】请直接给出最终答案，不要输出推理过程，不要解释。"
                user_content = ask_prompt
                if images:
                    user_content = [{"type": "text", "text": ask_prompt}]
                    for url in images:
                        user_content.append({"type": "image_url",
                                             "image_url": {"url": url}})
                messages = [
                    {"role": "system", "content": self.SYSTEM_PROMPT},
                    *getattr(self, 'material_messages', []),
                    *self.conversation_history,
                    {"role": "user", "content": user_content}
                ]

                if DEBUG_MODE:
                    print("\n" + "=" * 60)
                    print(" [DEBUG] API 请求详情")
                    print(f"   base_url: {self.config.base_url}")
                    print(f"   model:    {self.config.model}")
                    print(f"   temperature: {self.config.temperature}")
                    print(f"   max_tokens:  {max_tokens}")
                    print(f"   消息条数: {len(messages)}")
                    for i, msg in enumerate(messages):
                        role = msg["role"]
                        content = msg["content"]
                        if isinstance(content, list):
                            # 配图题的消息体是多模态数组，逐段打印（图片只报地址）
                            preview = " | ".join(
                                part.get("text", part.get("image_url", {}).get("url", ""))
                                for part in content)
                        else:
                            preview = content
                        preview = preview[:300] + "..." if len(preview) > 300 else preview
                        print(f"   [{i}] {role}: {preview}")
                    print("=" * 60 + "\n")

                # 推理型模型思考时可能几十秒没有输出，先明确告诉用户「已经发出去了」，
                # 否则界面空白会让人以为脚本卡死。
                print(f"【请求】已向 AI 发送请求（{len(ask_prompt)} 字，max_tokens={max_tokens}，"
                      f"第 {attempt + 1}/{retry_count} 次），等待 {self.config.model} 返回...")
                request_started = time.time()

                # 有的模型/网关不接受超大 max_tokens，报错就减半重试，别整题失败
                request_tokens = max_tokens
                while True:
                    try:
                        response = self.client.chat.completions.create(
                            model=self.config.model,
                            messages=messages,
                            temperature=self.config.temperature,
                            max_tokens=request_tokens
                        )
                        break
                    except Exception as exc:
                        message = str(exc).lower()
                        rejects_budget = ('max_tokens' in message or 'max output' in message
                                          or 'too large' in message or 'maximum context' in message)
                        if rejects_budget and request_tokens > 4096:
                            print(f"    模型不接受 max_tokens={request_tokens}，减半到 {request_tokens // 2} 重试")
                            request_tokens //= 2
                            continue
                        raise
                max_tokens = request_tokens

                elapsed = time.time() - request_started
                finish_reason = response.choices[0].finish_reason
                answer = (response.choices[0].message.content or "").strip()
                print(f"【返回】AI 已返回（耗时 {elapsed:.1f}s，finish_reason={finish_reason}，"
                      f"{len(answer)} 字）")

                if DEBUG_MODE:
                    print("\n" + "=" * 60)
                    print(" [DEBUG] API 响应详情")
                    print(f"   model:        {response.model}")
                    print(f"   finish_reason:{finish_reason}")
                    print(f"   usage:        {response.usage}")
                    print(f"   answer:       {answer[:500]}{'...' if len(answer) > 500 else ''}")
                    print("=" * 60 + "\n")

                if not answer:
                    if finish_reason == 'length' and max_tokens < 32768:
                        max_tokens = min(max_tokens * 2, 32768)
                        print(f"推理耗尽 token（finish_reason=length），放宽 max_tokens 到 "
                              f"{max_tokens} 重试")
                        continue
                    print(f"模型返回空内容（finish_reason={finish_reason}）")
                    return None

                if remember:
                    self.conversation_history.append({"role": "user", "content": prompt})
                    self.conversation_history.append({"role": "assistant", "content": answer})

                    self.conversation_history = self.conversation_history[-20:]

                # 存下这次答案，后面的重试直接复用，不再花钱。
                # 步骤 4：超上限不再整表 clear()（那样等于把攒了一学期的答案全扔了），
                # 改成 LRU —— AnswerCache.put 会挤掉最久没用过的一条。
                self._answer_cache[cache_key] = answer

                print(f"AI回答: {answer}")
                return answer

            except Exception as e:
                if DEBUG_MODE:
                    import traceback
                    print("\n" + "=" * 60)
                    print(" [DEBUG] API 调用异常详情")
                    print(f"   异常类型: {type(e).__name__}")
                    print(f"   异常信息: {e}")
                    if hasattr(e, 'response'):
                        try:
                            print(f"   HTTP 状态码: {e.response.status_code}")
                            print(f"   响应头: {dict(e.response.headers)}")
                            print(f"   响应体: {e.response.text[:1000]}")
                        except:
                            pass
                    if hasattr(e, 'body'):
                        try:
                            print(f"   错误body: {e.body}")
                        except:
                            pass
                    if hasattr(e, 'status_code'):
                        print(f"   status_code: {e.status_code}")
                    print(f"   完整堆栈:")
                    traceback.print_exc()
                    print("=" * 60 + "\n")

                if attempt < retry_count - 1:
                    delay = (2 ** attempt) + random.random()
                    if stop_requested is not None:
                        if stop_requested.wait(delay):
                            return None
                    else:
                        time.sleep(delay)
                error_msg = str(e)
                print(f"AI调用失败: {error_msg[:50]}")  # 控制台只显示简短信息
                logger.error(f"详细错误: {error_msg}", exc_info=True)  # 详细堆栈保存到文件

        return None


def _material_signature(messages) -> Tuple[Tuple[str, str], ...]:
    """材料上下文的快照指纹（P1-9）。

    预取是提前问的，等主线程真要答案时上下文可能已经变了（又加进来一份原文、
    又灌进来一段转写）。上游用「role+content 元组逐个相等」来判定，这里照抄：
    完全相等才认这份预取，任何一处不同都当过期结果丢掉。
    """
    snapshot = []
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        snapshot.append((str(msg.get('role', '')), str(msg.get('content', ''))))
    return tuple(snapshot)


class AnswerPrefetch:
    """后台预取 AI 答案（P1-9）：只做网络请求，绝不碰 Selenium / Qt。

    视频/音频页原本是「先转写、再串行问 AI」，两道等待前后排着，一页白等
    十几到几十秒。转写一结束题目其实就解析得出来了，于是让后台线程先把这批
    题的答案问回来，主线程继续播放/滚动，轮到作答时直接取现成结果。

    三条安全线：
    1. 只在「材料上下文一字未变 + 题目签名一致 + 仍是第一页」时才采用，
       任何一项不满足就整份丢弃，主线程照旧同步问一次，正确性不受影响；
    2. remember=False：预取的问答不进对话历史（它问的是还没轮到作答的题，
       混进去会把后续题目的上下文带偏），但答案照常写进同题缓存，
       主线程用同一份 prompt 提问时直接命中，那次请求的钱不白花；
    3. stop_requested 一置位就退出，不在停止后继续跑重试。
    """

    def __init__(self, client, prompt: str, stop_requested: Optional[threading.Event],
                 materials=None, signature: str = '', label: str = '',
                 images=None):
        self.client = client
        self.prompt = prompt or ''
        # 配图选项的图片地址（emoji 配图题）：要和提问一起发出去，否则模型
        # 看到的只是一堆空文本选项。缓存键里也含图，同一份图只问一次。
        self.images = [url for url in (images or []) if url]
        self.stop_requested = stop_requested
        # 上下文快照：主线程到时候拿当下的材料列表来比对，不等就丢弃
        self.materials = _material_signature(
            client.material_messages if materials is None else materials)
        self.signature = signature or ''
        self.label = label or ''
        self.answer: Optional[str] = None
        self.error: Optional[Exception] = None
        # 被主线程作废（题库已命中 / 翻页了）：线程还在跑，但结果一律不认。
        self.cancelled = False
        self.started = time.monotonic()
        self.finished_at: Optional[float] = None
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    # ---- 后台线程 ------------------------------------------------------
    def _run(self):
        try:
            if not self.prompt:
                return
            answer = self.client.ask(
                self.prompt, stop_requested=self.stop_requested, remember=False,
                images=self.images)
            # 主线程已经改用题库答案了（cancel() 已调用）：这份答案不能落到
            # self.answer 上，否则主线程后面的二次修正会把题库答案改掉。
            if not self.cancelled:
                self.answer = answer
        except Exception as exc:  # 预取失败不该影响主流程，只记录下来
            self.error = exc
            logger.debug('后台预取异常: %s', str(exc)[:120])
        finally:
            self.finished_at = time.monotonic()
            self._done.set()

    # ---- 给主线程看的接口 ----------------------------------------------
    def cancel(self) -> None:
        """作废这份预取：线程不停（请求已经发出去了，停也省不下 token），
        但结果既不交给主线程、也不进同题缓存的下游判定。"""
        self.cancelled = True

    @property
    def done(self) -> bool:
        return self._done.is_set()

    @property
    def elapsed(self) -> float:
        return (self.finished_at or time.monotonic()) - self.started

    def matches(self, signature: str, materials=None) -> bool:
        """这份预取结果还算不算数：题目签名与材料上下文都要一字未变。"""
        if self.signature and signature and self.signature != signature:
            return False
        if materials is not None and self.materials != _material_signature(materials):
            return False
        return True

    def wait(self, timeout: Optional[float] = None) -> Optional[str]:
        """等结果，最多 timeout 秒；超时返回 None，主线程自己补一次同步请求。"""
        if timeout is not None and timeout <= 0:
            return self.answer if self.done else None
        deadline = None if timeout is None else time.monotonic() + float(timeout)
        while True:
            if deadline is None:
                self._done.wait()
                break
            remain = deadline - time.monotonic()
            if remain <= 0:
                return None
            if self._done.wait(min(remain, 0.5)):
                break
            if self.stop_requested is not None and self.stop_requested.is_set():
                return None
        return self.answer


class BackgroundTranscribe:
    """把「下载 + whisper 转写」挪到后台线程，让主线程先去播材料（P1-9）。

    新版 ipublish 播放器的题组媒体是「先播三秒、再转写」串行的：转写要
    5~20 秒，播放又要等满 3 秒，两段白等叠在一起。转写只走网络和本地
    CPU，不碰 Selenium，所以可以先起线程、主线程去播，播完再来取结果。

    同一时刻只会有一个转写线程在跑（调用方取完结果才继续），不会出现
    两个线程同时用 whisper 模型的情况。
    """

    def __init__(self, transcriber, audio_url: str, language: str = 'en'):
        self.transcriber = transcriber
        self.audio_url = audio_url or ''
        self.language = language or 'en'
        self.transcript = ''
        self.error: Optional[Exception] = None
        self._done = threading.Event()
        if self.audio_url and transcriber is not None:
            threading.Thread(target=self._run, daemon=True).start()
        else:
            self._done.set()

    def _run(self):
        try:
            self.transcript = self.transcriber.transcribe(self.audio_url,
                                                          language=self.language) or ''
        except Exception as exc:
            self.error = exc
            logger.debug('后台转写异常: %s', str(exc)[:120])
        finally:
            self._done.set()

    def wait(self, timeout: Optional[float] = None) -> str:
        if timeout is None:
            self._done.wait()
        else:
            self._done.wait(max(0.0, float(timeout)))
        return self.transcript


class QuestionParserStrategy(ABC):
    """题目解析策略基类"""

    @staticmethod
    def _is_multiple_choice(container, directions: str = "") -> bool:
        class_name = (container.get_attribute('class') or '').lower()
        if 'multiplechoice' in class_name or 'multiple-choice' in class_name:
            return True
        if container.find_elements(By.CSS_SELECTOR,
                                   'input[type="checkbox"], [role="checkbox"], .multipleChoice, '
                                   '[class*="MultipleChoice"], [class*="multiple-choice"]'):
            return True
        instructions = ' '.join([directions, *[e.text for e in container.find_elements(By.CSS_SELECTOR, '.ques-title')]])
        return bool(re.search(
            r'多选|\b(?:choose|select|check|tick|mark)\s+(?:all|two|three|four|five|six|seven|eight|nine|ten|[2-9]|multiple|more than one)\b',
            instructions, re.IGNORECASE))

    @abstractmethod
    def can_parse(self, container, driver) -> bool:
        """是否能解析该容器"""
        pass

    @abstractmethod
    def parse(self, container, driver, question_number: int, directions: str = "") -> Optional[Question]:
        """解析题目"""
        pass


class QuestionParser:
    """题目解析器 - 使用策略模式"""

    def __init__(self, driver):
        self.driver = driver
        self.strategies: List[QuestionParserStrategy] = [
            ParagraphMatchingStrategy(),  # 段落信息匹配：条件最独特，放最前避免被通用策略抢走
            VocabularyReadAloudStrategy(),  # 词汇卡逐张录音：必须先于 RecordStrategy 认领
            RecordStrategy(),  # 跟读/配音录音题：页面上有麦克风按钮时优先于视频页
            VideoStrategy(),
            DiscussionBoardStrategy(),
            ChecklistStrategy(),
            SelfCheckStrategy(),
            SortingStrategy(),
            VocabularyFlashcardStrategy(),
            VocabularyTestStrategy(),
            DropdownSelectStrategy(),
            BankedClozeStrategy(),
            MatchingStrategy(),  # 人物 A-F 匹配题必须在听力填空之前，否则会被当成写单词
            ListeningFillInStrategy(),  # 听力填空（转录由AISolver预处理完成）
            StandardChoiceStrategy(),
            MyVoiceTextStrategy(),
            TextInputStrategy(),
            FillInStrategy(),
            GenericReplyStrategy(),  # 兜底：翻译/总结/首字母搭配等结构不固定的页面
        ]

    def _find_reading_question_containers(self) -> List[Any]:
        """
        查找需要拆分的问答题容器（阅读问答题、翻译题）
        关键：多个reply，每个包含.question-inputbox，且direction表明是多题作答
        """
        try:
            direction_text = ""
            try:
                direction_elem = self.driver.find_element(
                    By.CSS_SELECTOR,
                    ".layout-direction-container .component-htmlview"
                )
                direction_text = direction_elem.text.lower()
            except:
                pass

            is_multi_question_type = any(kw in direction_text for kw in [
                'answer', 'question', 'according to',  # 阅读问答题
                'translate',  # 翻译题
            ])

            if not is_multi_question_type:
                return []

            body_selectors = [
                '.layoutBody-container.has-material.has-reply',
                '.layoutBody-container.has-reply',  # 翻译题
            ]

            for selector in body_selectors:
                body_containers = self.driver.find_elements(By.CSS_SELECTOR, selector)

                for body in body_containers:
                    has_scoop = body.find_elements(By.CSS_SELECTOR, '.fe-scoop')
                    if has_scoop:
                        continue

                    has_options = body.find_elements(By.CSS_SELECTOR, '.option-wrapper, .banked-options')
                    if has_options:
                        continue

                    reply_containers = body.find_elements(By.CSS_SELECTOR, '.question-common-abs-reply')

                    valid_replies = []
                    for reply in reply_containers:
                        try:
                            if reply.is_displayed() and reply.find_elements(By.CSS_SELECTOR, '.question-inputbox'):
                                valid_replies.append(reply)
                        except:
                            continue

                    if len(valid_replies) >= 2:
                        return valid_replies

            return []

        except Exception as e:
            logger.debug(f"查找问答题失败: {e}")
            return []

    def _extract_directions_from_page(self) -> str:
        """从页面统一提取 direction"""
        try:
            direction_elem = self.driver.find_element(
                By.CSS_SELECTOR,
                ".layout-direction-container .component-htmlview"
            )
            return direction_elem.text.strip()
        except:
            pass

        try:
            direction_elem = self.driver.find_element(
                By.CSS_SELECTOR,
                ".abs-direction .content"
            )
            return direction_elem.text.strip()
        except:
            pass

        try:
            direction_elem = self.driver.find_element(
                By.CSS_SELECTOR,
                ".direction-container"
            )
            return direction_elem.text.strip()
        except:
            pass

        return ""

    def parse_all(self) -> Tuple[List[Question], str]:
        """解析所有可见题目"""
        if self._is_discussion_board_page():
            print("     检测到讨论板页面，交给发帖处理器")
            try:
                element = self.driver.find_element(By.TAG_NAME, 'body')
            except Exception:
                element = None
            topic = ""
            for selector in ('.ds-discussion-title', '.discussion-title'):
                try:
                    topic = (self.driver.find_element(By.CSS_SELECTOR, selector).text or '').strip()
                    if topic:
                        break
                except Exception:
                    continue
            return [Question(number=1, text=topic or "讨论区发帖",
                             q_type=QuestionType.DISCUSSION_BOARD, element=element)], ""

        containers = self._find_containers()
        questions = []
        directions = self._extract_directions_from_page()

        print(f"     找到 {len(containers)} 个题目容器")

        for idx, container in enumerate(containers, 1):
            try:
                if not self._is_really_visible(container):
                    print(f"      容器 {idx} 不可见，跳过")
                    continue

                question = self._parse_single(container, idx, directions)
                if question:
                    if question.is_interactive():
                        questions.append(question)
                        print(f"      题目 {idx}: {question.q_type.name} - {question.text[:50]}...")
                    else:
                        print(f"      题目 {idx} 非交互类型: {question.q_type.name}")
                else:
                    print(f"      容器 {idx} 解析为None")

            except Exception as e:
                error_msg = str(e)
                print(f"       解析容器 {idx} 失败:{error_msg[:50]}")
                logger.error(f"详细错误: {error_msg}", exc_info=True)
                continue

        return questions, directions

    def _is_discussion_board_page(self) -> bool:
        """检查当前页面是否是讨论板"""
        try:
            strong_indicators = [
                '.discussion-course-page-sdk',
                '.discussion-title',
                '.ds-discussion-bottom-textArea-container',
                '.discussion-cloud-recordList'
            ]

            score = 0
            for indicator in strong_indicators:
                if self.driver.find_elements(By.CSS_SELECTOR, indicator):
                    score += 1

            if score >= 2:
                print(f"     讨论板检测得分: {score}/{len(strong_indicators)}")
                return True
            return False
        except Exception as e:
            error_msg = str(e)
            print(f"操作失败: {error_msg[:50]}")
            logger.error(f"详细错误: {error_msg}", exc_info=True)
            return False

    def _find_containers(self) -> List[Any]:
        """查找题目容器"""
        if self._is_discussion_board_page():
            print("     检测到讨论板页面，跳过")
            return []

        # 词汇跟读卡（Vocabulary / New words）：整页一个 swiper，一张卡一个单词一个麦克风。
        # 这一页没有 .layout-container，落到通用判定里会整页解析失败；就算拿到了容器，
        # RecordStrategy 也会把它当「逐句跟读」抢走，只录第一张。必须先在这里认领。
        vocab_containers = []
        for wrapper in WebDriverHelper.safe_find_elements(
                self.driver, [VOCAB_READ_ALOUD_SELECTOR]):
            try:
                if wrapper.is_displayed():
                    vocab_containers.append(wrapper)
            except Exception:
                continue
        if vocab_containers:
            print(f"     找到 {len(vocab_containers)} 个词汇跟读页")
            return vocab_containers

        # 跟读/朗读录音题：每句右侧是麦克风按钮，先按行收容器，避免落到通用判定里
        record_containers = self._find_record_containers()
        if record_containers:
            print(f"     找到 {len(record_containers)} 个跟读录音题容器")
            return record_containers

        # 自评清单（Wrapping up）优先于选择题判定，否则表格里的图标会被误判成选项
        checklist_containers = []
        for container in self.driver.find_elements(By.CSS_SELECTOR, '.layoutBody-container'):
            try:
                text = (container.text or '').lower()
                if 'got it' not in text:
                    continue
                has_table = container.find_elements(By.CSS_SELECTOR, 'table, .ant-table-tbody')
                has_icon = container.find_elements(By.CSS_SELECTOR, '.anticon-border, [aria-label="border"]')
                if has_table and has_icon and container.is_displayed():
                    checklist_containers.append(container)
            except Exception:
                continue
        if checklist_containers:
            print(f"     找到 {len(checklist_containers)} 个自评清单容器")
            return checklist_containers

        # 段落信息匹配（Skimming and scanning）：必须收到「材料 + 全部字母空」的整块，
        # 否则 .layout-container 会把 10 个空拆成多个容器，段落正文也取不到。
        # 条件极窄（同时有 .layout-material-container 与 >=2 个 textmatch 字母输入框），
        # 不会命中其它题型。
        paragraph_containers = []
        for body in self.driver.find_elements(By.CSS_SELECTOR, '.layoutBody-container'):
            try:
                if not body.is_displayed():
                    continue
                if not body.find_elements(By.CSS_SELECTOR, '.layout-material-container'):
                    continue
                boxes = body.find_elements(
                    By.CSS_SELECTOR,
                    '.question-common-abs-textmatch .input-wrapper input.textbox')
                if len(boxes) >= 2:
                    paragraph_containers.append(body)
            except Exception:
                continue
        if paragraph_containers:
            print(f"     找到 {len(paragraph_containers)} 个段落信息匹配容器")
            return paragraph_containers

        reading_containers = self._find_reading_question_containers()
        if reading_containers:
            print(f"     找到 {len(reading_containers)} 道阅读问答题（共享材料）")
            return reading_containers

        sequence_containers = []
        for reply in self.driver.find_elements(By.CSS_SELECTOR, '.question-common-abs-reply'):
            try:
                if reply.is_displayed() and reply.find_elements(By.CSS_SELECTOR, '.sequence-view, .sortable-list-wrapper'):
                    sequence_containers.append(reply)
            except:
                continue
        if not sequence_containers:
            # 真机 2026-11-27：emoji 配对题的组件不一定包在 .question-common-abs-reply
            # 里（页面上直接是 div.sequence-view#pc-sequence-view）。这里补一层直连
            # 兜底，否则整道题谁都发现不了，答案写得再对也落不到页面上。
            for node in self.driver.find_elements(By.CSS_SELECTOR, '.sequence-view'):
                try:
                    if node.is_displayed():
                        sequence_containers.append(node)
                except Exception:
                    continue
        if sequence_containers:
            print(f"     找到 {len(sequence_containers)} 道排序题")
            return sequence_containers

        choice_containers = self.driver.find_elements(
            By.CSS_SELECTOR,
            '.question-common-abs-reply > .question-common-abs-choice'
        )

        if len(choice_containers) >= 2:
            reply_containers = []
            for choice in choice_containers:
                try:
                    reply = choice.find_element(By.XPATH,
                                                './parent::div[contains(@class, "question-common-abs-reply")]')
                    if reply not in reply_containers:
                        reply_containers.append(reply)
                except:
                    pass

            if reply_containers:
                print(f"     找到 {len(reply_containers)} 道独立选择题")
                return reply_containers

        banked_containers = WebDriverHelper.safe_find_elements(
            self.driver,
            ['.layoutBody-container.has-material.has-reply']
        )
        valid_banked = []
        for container in banked_containers:
            has_options = container.find_elements(By.CSS_SELECTOR, '.option-wrapper .option')
            has_blanks = container.find_elements(By.CSS_SELECTOR, '.fe-scoop, .comp-abs-input input')
            if has_options and has_blanks:
                valid_banked.append(container)

        if valid_banked:
            print(f"     找到 {len(valid_banked)} 个选词填空容器")
            return valid_banked

        self_check_containers = []
        for container in self.driver.find_elements(By.CSS_SELECTOR, '.layoutBody-container'):
            try:
                has_table = container.find_elements(By.CSS_SELECTOR, '.ticket-view table, .ant-table-tbody')
                has_got_it = 'got it' in container.text.lower()
                if has_table and has_got_it and container.is_displayed():
                    self_check_containers.append(container)
            except:
                continue

        if self_check_containers:
            print(f"     找到 {len(self_check_containers)} 个Self-check词汇勾选容器")
            return self_check_containers

        video_containers = WebDriverHelper.safe_find_elements(
            self.driver,
            ['.layoutBody-container:has(video)', '.question-video-point-read', '.video-box']
        )
        if video_containers:
            for container in video_containers:
                has_questions = container.find_elements(By.CSS_SELECTOR,
                                                        '.question-common-abs-choice, .question-inputbox, .option, .fe-scoop')
                if not has_questions:
                    print(f"     找到纯视频容器")
                    return [container]

        containers = self.driver.find_elements(By.CSS_SELECTOR, '.layout-container')
        valid_containers = []
        for c in containers:
            try:
                has_content = (
                        c.find_elements(By.CSS_SELECTOR, '.question-inputbox, .option, .fe-scoop, textarea') or
                        c.find_elements(By.CSS_SELECTOR, 'input[type="text"]')
                )
                if has_content and c.is_displayed():
                    valid_containers.append(c)
            except:
                continue

        if valid_containers:
            print(f"     找到 {len(valid_containers)} 个有效题目容器（layout-container）")
            return valid_containers

        fallback = WebDriverHelper.safe_find_elements(
            self.driver,
            ['.layoutBody-container', '.layout-reply-container', '.reply-wrap']
        )
        if fallback:
            print(f"     备用方案找到 {len(fallback)} 个容器")
            return fallback

        # 最后兜底：页面上只有一个可见的作答区（textarea / 空位）时直接拿它，
        # 避免「总结/翻译」这类没有标准 layout-container 的页面整页放弃
        reply_fallback = []
        for reply in self.driver.find_elements(By.CSS_SELECTOR, '.question-common-abs-reply'):
            try:
                if not reply.is_displayed():
                    continue
                if reply.find_elements(By.CSS_SELECTOR, 'textarea, .fe-scoop input'):
                    reply_fallback.append(reply)
            except Exception:
                continue
        if reply_fallback:
            print(f"     兜底找到 {len(reply_fallback)} 个作答容器")
            return reply_fallback

        return []

    def _find_record_containers(self) -> List[Any]:
        """跟读/朗读录音题：按每个麦克风按钮所属的句子行收容器。"""
        buttons = find_record_buttons(self.driver)
        if not buttons:
            return []

        rows = []
        for button in buttons:
            row = None
            for xpath in (
                "ancestor::*[contains(@class,'oral-study-sentence')][1]",
                "ancestor::div[contains(@class,'record-button-group')][1]",
                "ancestor::div[contains(@class,'layoutBody-container')][1]",
            ):
                try:
                    row = button.find_element(By.XPATH, xpath)
                    break
                except Exception:
                    continue
            if row is None:
                # Exercise 2 的自由作答区没有 oral-study 结构，退一层到题块
                try:
                    row = button.find_element(
                        By.XPATH, "ancestor::div[contains(@class,'question-')][1]")
                except Exception:
                    row = None
            if row is None:
                continue
            if row not in rows:
                rows.append(row)
        return rows

    def _is_really_visible(self, element) -> bool:
        """检查元素真正可见"""
        try:
            if not element.is_displayed():
                return False

            parent = element
            for _ in range(3):
                try:
                    parent = parent.find_element(By.XPATH, '..')
                    parent_display = self.driver.execute_script(
                        "return window.getComputedStyle(arguments[0]).display",
                        parent
                    )
                    if parent_display == 'none':
                        return False
                except:
                    break

            return True
        except:
            return False

    def _parse_single(self, container, number: int, directions: str = "") -> Optional[Question]:
        """使用策略解析单个容器"""
        for strategy in self.strategies:
            try:
                if strategy.can_parse(container, self.driver):
                    print(f"      使用策略: {strategy.__class__.__name__}")
                    question = strategy.parse(container, self.driver, number, directions)
                    if question:
                        if question.number is None:
                            question.number = number
                        print(f"      解析成功: {question.q_type.name}")
                        return question
                    else:
                        print(f"      策略返回None")
            except Exception as e:
                error_msg = str(e)
                print(f"      策略 {strategy.__class__.__name__} 失败: {error_msg[:50]} ")
                logger.error(f"详细错误: {error_msg}", exc_info=True)
                continue
        print(f"      没有匹配的策略")
        return None


class DiscussionBoardStrategy(QuestionParserStrategy):
    """讨论板策略"""

    def can_parse(self, container, driver) -> bool:
        discussion_features = [
            '.discussion-course-page-sdk',
            '.ds-discussion-reply',
            '.discussion-cloud-recordList-title',
        ]

        has_discussion_feature = any(
            container.find_elements(By.CSS_SELECTOR, feature)
            for feature in discussion_features
        )

        if not has_discussion_feature:
            return False

        banked_features = [
            '.question-material-banked-cloze-reply',
            '.banked-options',
            '.fe-scoop[data-scoop-index]',
        ]

        has_banked_feature = any(
            container.find_elements(By.CSS_SELECTOR, feature)
            for feature in banked_features
        )
        if has_banked_feature:
            return False

        return True

    def parse(self, container, driver, question_number: int, directions: str = "") -> Optional[Question]:
        return Question(
            number=question_number,
            text="讨论板页面（无需作答）",
            q_type=QuestionType.DISCUSSION_BOARD,
            element=container
        )


class SelfCheckStrategy(QuestionParserStrategy):
    """Self-check 词汇勾选表解析策略"""

    def can_parse(self, container, driver) -> bool:
        direction_text = ""
        try:
            direction_elem = driver.find_element(By.CSS_SELECTOR, '.layout-direction-container, .abs-direction')
            direction_text = direction_elem.text.lower()
        except:
            pass

        has_table = bool(container.find_elements(By.CSS_SELECTOR, '.ticket-view table, .ant-table-tbody'))
        has_got_it = 'got it' in container.text.lower()
        has_check_instruction = any(kw in direction_text for kw in (
            'check in the box', "you've learned", 'you have learned', 'self-assessment', 'checklist'))
        return has_table and has_got_it and has_check_instruction

    def parse(self, container, driver, question_number: int, directions: str = "") -> Optional[Question]:
        rows = []
        for row in container.find_elements(By.CSS_SELECTOR, 'tbody tr.ant-table-row:not(.category-name)'):
            try:
                word_elem = row.find_element(By.CSS_SELECTOR, '.content-text')
                word = word_elem.text.strip()
                got_it_icon = row.find_element(By.CSS_SELECTOR, 'td:nth-child(2) .anticon')
                if word and got_it_icon:
                    rows.append({'word': word, 'element': got_it_icon})
            except:
                continue

        return Question(
            number=question_number,
            text=f"Self-check 词汇勾选（共{len(rows)}项）",
            q_type=QuestionType.SELF_CHECK,
            element=container,
            banked_blanks=rows,
            directions=directions,
        )


class SortingStrategy(QuestionParserStrategy):
    """拖拽排序题解析策略"""

    def can_parse(self, container, driver) -> bool:
        return bool(container.find_elements(By.CSS_SELECTOR, '.sequence-view, .sortable-list-wrapper'))

    def parse(self, container, driver, question_number: int, directions: str = "") -> Optional[Question]:
        option_elements = container.find_elements(By.CSS_SELECTOR, '.sequence-reply-view-item-text')
        options = []

        for idx, elem in enumerate(option_elements):
            full_text = elem.text.strip()
            letter = ""
            text = full_text
            try:
                spans = elem.find_elements(By.TAG_NAME, 'span')
                if spans:
                    letter = spans[0].text.strip().replace('.', '').replace(')', '').upper()
                    if len(spans) > 1:
                        text = spans[1].text.strip()
            except:
                pass

            if not letter:
                match = re.match(r'^([A-Z])[\s.、)]*(.+)$', full_text, re.DOTALL)
                if match:
                    letter = match.group(1).upper()
                    text = match.group(2).strip()
                else:
                    letter = chr(65 + idx)

            # 选项可能只有一张图：真机 2026-11-27 的 emoji 配图题，五个选项文本全空，
            # 只有一个 <img>。旧代码在这里 continue 把它们整组丢掉，题目解析成空
            # 而完全不答。现在把图片地址收下来，交给模型看图配对。
            image_url = ""
            try:
                img = elem.find_element(By.TAG_NAME, 'img')
                image_url = (img.get_attribute('src') or '').strip()
            except:
                image_url = ""
            if not text.strip() and not image_url:
                continue

            # 选项只有一张图时，elem.text 往往只剩一个 'A.'：把这种「只有字母」的
            # 文本归一化成空，提示词那边才会写成「（见图）」而不是再排一遍字母。
            if not re.sub(r'[A-Za-z.、)（(\s]', '', text or ''):
                text = ''
            options.append(Option(letter=letter, text=text, element=elem, image_url=image_url))

        if len(options) < 2:
            return None

        # 左侧陈述（'1. Often feeling like a burning fire within…'）。emoji 配图题
        # 必须靠它才知道「每条陈述配哪个表情」。
        statements = []
        try:
            for node in container.find_elements(By.CSS_SELECTOR, '.sortable-list-question-no'):
                value = (node.text or '').strip()
                if value:
                    statements.append(re.sub(r'^\s*\d+\s*[.、)]\s*', '', value).strip())
        except:
            statements = []

        if statements and any(opt.image_url for opt in options):
            question_text = "配对题：把每条陈述配到对应的图片选项上"
        else:
            question_text = "排序题：请根据材料出现顺序重新排列选项"
        if directions:
            question_text = f"{directions}\n{question_text}"

        return Question(
            number=question_number,
            text=question_text,
            q_type=QuestionType.SORTING,
            element=container,
            options=options,
            directions=directions,
            sorting_statements=statements,
        )


class VocabularyTestStrategy(QuestionParserStrategy):
    """词汇测试题解析策略"""

    def can_parse(self, container, driver) -> bool:
        if self._is_multiple_choice(container):
            return False
        options = self._extract_options(container, driver)
        if len(options) < 2:
            return False

        title_elem = WebDriverHelper.safe_find_element(driver, Selectors.QUESTION_TITLE, container)
        if not title_elem:
            return False

        text = title_elem.text.strip()
        text = re.sub(r"^\d+[.、)\]]\s*", "", text)

        is_eng_word = bool(re.match(r"^[a-zA-Z\-]+$", text)) and 1 < len(text) <= 20
        has_chinese = bool(re.search(r"[\u4e00-\u9fff]", text))

        option_texts = [opt.text for opt in options]
        has_eng_opts = any(re.search(r"[a-zA-Z]{3,}", t) for t in option_texts)
        has_chi_opts = any(re.search(r"[\u4e00-\u9fff]", t) for t in option_texts)

        return (is_eng_word and has_chi_opts) or (has_chinese and has_eng_opts)

    def parse(self, container, driver, question_number: int, directions: str = "") -> Optional[Question]:
        title_elem = WebDriverHelper.safe_find_element(driver, Selectors.QUESTION_TITLE, container)
        text = title_elem.text.strip() if title_elem else ""

        options = self._extract_options(container, driver)

        return Question(
            number=question_number,
            text=text,
            q_type=QuestionType.VOCABULARY_TEST,
            element=container,
            options=options,
            directions=directions
        )

    def _extract_options(self, container, driver) -> List[Option]:
        """提取选项"""
        options = []
        option_elements = WebDriverHelper.safe_find_elements(driver, Selectors.CHOICE_OPTIONS, container)

        for opt_elem in option_elements:
            letter = ""
            text = ""

            caption_elem = WebDriverHelper.safe_find_element(driver, Selectors.OPTION_CAPTION, opt_elem)
            if caption_elem:
                letter = caption_elem.text.strip().replace('.', '').replace(')', '').replace('、', '')

            content_elem = WebDriverHelper.safe_find_element(driver, Selectors.OPTION_CONTENT, opt_elem)
            if content_elem:
                text = content_elem.text.strip()
            else:
                full_text = opt_elem.text.strip()
                text = re.sub(rf"^{re.escape(letter)}[.)、\\s]*", "", full_text)

            # 按整词判定，别再用 'selected' in class 的子串匹配：
            # answer-row-select-wrap 这种类名会让所有选项都被当成已选。
            is_selected = AnswerExecutor._class_has_selected_mark(
                opt_elem.get_attribute('class') or '')

            if letter or text:
                options.append(Option(letter=letter, text=text, element=opt_elem, is_selected=is_selected))

        return options


class BankedClozeStrategy(QuestionParserStrategy):
    """选词填空解析策略"""

    def can_parse(self, container, driver) -> bool:
        has_options = bool(
            container.find_elements(By.CSS_SELECTOR, '.option-wrapper .option, .option-wrapper .option-placeholder') or
            container.find_elements(By.CSS_SELECTOR, '.banked-options .option')
        )
        has_blanks = bool(container.find_elements(By.CSS_SELECTOR, '.fe-scoop, .comp-abs-input input'))
        return has_options and has_blanks

    def parse(self, container, driver, question_number: int, directions: str = "") -> Optional[Question]:
        banked_options = []

        placeholder_elements = container.find_elements(By.CSS_SELECTOR, '.option-wrapper .option-placeholder')
        for elem in placeholder_elements:
            text = elem.text.strip()
            if text and text not in banked_options:
                banked_options.append(text)

        if not banked_options:
            option_elements = container.find_elements(By.CSS_SELECTOR, '.option-wrapper .option')
            for elem in option_elements:
                text = elem.text.strip()
                if text and text not in banked_options:
                    banked_options.append(text)

        if not banked_options:
            option_elements = container.find_elements(By.CSS_SELECTOR,
                                                      '.banked-options .option, [data-rbd-draggable-id^="options-"]')
            for elem in option_elements:
                text = elem.text.strip()
                if text and text not in banked_options:
                    banked_options.append(text)

        print(f"      选项池（短语）: {banked_options}")

        inputs = []
        banked_blanks = []

        scoops = container.find_elements(By.CSS_SELECTOR, '.fe-scoop')

        for i, scoop in enumerate(scoops):
            context = ""
            try:
                context_elem = scoop.find_element(By.XPATH, './ancestor::p')
                context = context_elem.text.strip()
            except:
                try:
                    context = scoop.text.strip()
                except:
                    context = ""

            input_box = None
            try:
                input_box = scoop.find_element(By.CSS_SELECTOR, 'input')
                inputs.append(input_box)
            except:
                pass

            banked_blanks.append({
                'index': i,
                'context': context,
                'input': input_box,
                'element': scoop
            })

        print(f"      找到 {len(banked_blanks)} 个填空位置")

        # 只给每个空 180 字的尾巴，模型猜不出该填哪个搭配；把整段题面（含词库）一起给它
        material = FillInStrategy._page_material(container, limit=2000)
        question_text = f"选词填空（{len(banked_blanks)}个空）"
        if material:
            question_text += f"\n【全文】{material}"
        if banked_options:
            question_text += f"\n可选选项: {', '.join(banked_options[:8])}"
            if len(banked_options) > 8:
                question_text += f" 等共{len(banked_options)}个"


        return Question(
            number=question_number,
            text=question_text,
            q_type=QuestionType.BANKED_CLOZE,
            element=container,
            inputs=inputs,
            banked_options=banked_options,
            banked_blanks=banked_blanks,
            directions=directions,
        )


class StandardChoiceStrategy(QuestionParserStrategy):
    @staticmethod
    def _direction_text(driver, directions: str = "") -> str:
        """题目要求文字：传进来优先，没有就去页面上读一次（读不到给空串）。"""
        text = (directions or "").lower()
        if text:
            return text
        try:
            direction_elem = driver.find_element(By.CSS_SELECTOR, '.layout-direction-container, .abs-direction')
            return direction_elem.text.lower()
        except Exception:
            return ""

    def _is_listening_choice_page(self, driver, directions: str = "") -> bool:
        direction_text = self._direction_text(driver, directions)

        has_listening_hint = any(kw in direction_text for kw in ['listen', 'audio', 'hear', 'conversation', 'passage', 'news'])
        has_choice_hint = any(kw in direction_text for kw in ['choose', 'answer', 'best answer'])
        return has_listening_hint and has_choice_hint

    def _is_video_choice_page(self, driver, directions: str = "") -> bool:
        direction_text = self._direction_text(driver, directions)

        has_video_hint = any(kw in direction_text for kw in ['watch', 'video', 'clip'])
        has_choice_hint = any(kw in direction_text for kw in ['choose', 'answer', 'decide', 'true or false', 'statements'])
        return has_video_hint and has_choice_hint

    def can_parse(self, container, driver) -> bool:
        if container.tag_name == 'div' and 'question-common-abs-choice' in (container.get_attribute('class') or ''):
            options = container.find_elements(By.CSS_SELECTOR, '.option-wrap .option, .option.isNotReview')
        else:
            choices = container.find_elements(By.CSS_SELECTOR, '.question-common-abs-choice')
            if choices:
                if len(choices) > 1:
                    return False
                options = choices[0].find_elements(By.CSS_SELECTOR, '.option-wrap .option, .option.isNotReview')
            else:
                options = container.find_elements(By.CSS_SELECTOR, '.option-wrap .option, .option.isNotReview')

        return len(options) >= 2

    def parse(self, container, driver, question_number: int, directions: str = "") -> Optional[Question]:
        if 'question-common-abs-choice' in (container.get_attribute('class') or ''):
            choice_container = container
        else:
            choices = container.find_elements(By.CSS_SELECTOR, '.question-common-abs-choice')
            choice_container = choices[0] if choices else container

        title_elem = choice_container.find_element(By.CSS_SELECTOR, '.ques-title')
        text = title_elem.text.strip() if title_elem else ""

        vocab_strategy = VocabularyTestStrategy()
        options = vocab_strategy._extract_options(container, driver)

        is_listening_choice = self._is_listening_choice_page(driver, directions)
        is_video_choice = self._is_video_choice_page(driver, directions)
        is_multi = self._is_multiple_choice(container, directions)
        if is_video_choice and not is_multi:
            q_type = QuestionType.VIDEO_CHOICE
        elif is_listening_choice and not is_multi:
            q_type = QuestionType.LISTENING_CHOICE
        else:
            q_type = QuestionType.MULTIPLE_CHOICE if is_multi else QuestionType.SINGLE_CHOICE

        return Question(
            number=question_number,
            text=text,
            q_type=q_type,
            element=container,
            options=options,
            directions=directions
        )


class MyVoiceTextStrategy(QuestionParserStrategy):
    """My voice 上传页的文字作答策略"""

    TEXTAREA_SELECTORS = [
        '.question-multi-file-upload textarea.ant-input',
        '.question-multi-file-upload textarea',
        'textarea[placeholder*="输入文字作答"]',
    ]

    def can_parse(self, container, driver) -> bool:
        textarea = self._find_textarea(container)
        if not textarea:
            return False

        has_upload = bool(container.find_elements(By.CSS_SELECTOR, '.question-multi-file-upload, .unipus-upload'))
        if not has_upload:
            return False

        page_text = self._collect_page_text(container, driver).lower()
        return any(kw in page_text for kw in ['record', 'upload', 'introduction', 'my voice', '输入文字作答'])

    def parse(self, container, driver, question_number: int, directions: str = "") -> Optional[Question]:
        textarea = self._find_textarea(container)
        if not textarea:
            return None

        material_text = self._extract_material_text(container, driver)
        full_text = ""
        if directions:
            full_text += f"【题目要求】{directions}\n\n"
        if material_text:
            full_text += f"【任务材料】\n{material_text}\n\n"
        full_text += "请根据以上要求，直接写一段可粘贴到输入框的英文介绍，控制在500字符以内。"

        return Question(
            number=question_number,
            text=full_text,
            q_type=QuestionType.MY_VOICE_TEXT,
            element=container,
            inputs=[textarea],
            directions=directions,
        )

    def _find_textarea(self, container):
        for selector in self.TEXTAREA_SELECTORS:
            try:
                for elem in container.find_elements(By.CSS_SELECTOR, selector):
                    if elem.is_displayed():
                        return elem
            except:
                continue
        return None

    def _collect_page_text(self, container, driver) -> str:
        parts = []
        for source in [container, driver]:
            try:
                text = source.text.strip()
                if text:
                    parts.append(text)
            except:
                pass
        return "\n".join(parts)

    def _extract_material_text(self, container, driver) -> str:
        selectors = [
            '.layout-material-container',
            '.question-common-abs-material',
            '.text-material-wrapper',
        ]
        for selector in selectors:
            try:
                elem = container.find_element(By.CSS_SELECTOR, selector)
                text = elem.text.strip()
                if text:
                    return text
            except:
                continue

        for selector in selectors:
            try:
                elem = driver.find_element(By.CSS_SELECTOR, selector)
                text = elem.text.strip()
                if text:
                    return text
            except:
                continue
        return ""


RECORD_BUTTON_SELECTOR = '.record-icon.button-record'

# 兜底选择器：Exercise 2 那种「限时自由作答」的录音按钮不一定带 button-record，
# 主选择器找不到时依次尝试，避免整题被当成「没有输入框」跳过。
RECORD_BUTTON_FALLBACKS = (
    '.button-record',
    '.oral-record-btn',
    '.record-btn',
    '.record-button',
    '[class*="record"][class*="btn"]',
)


def record_button_selectors() -> Tuple[str, ...]:
    return (RECORD_BUTTON_SELECTOR,) + RECORD_BUTTON_FALLBACKS


def find_record_buttons(driver, scope=None) -> List[Any]:
    """按「主 → 兜底」顺序找录音按钮，返回第一组有结果的可见按钮。"""
    root = driver if scope is None else scope
    for selector in record_button_selectors():
        try:
            buttons = root.find_elements(By.CSS_SELECTOR, selector)
        except Exception:
            continue
        if not isinstance(buttons, (list, tuple)):
            continue
        usable = []
        for button in buttons:
            try:
                if not button.is_displayed():
                    continue
                size = button.size or {}
                # 录音列表容器之类的超大元素不是按钮
                if (size.get('width') or 0) > 180 or (size.get('height') or 0) > 180:
                    continue
            except Exception:
                continue
            usable.append(button)
        if usable:
            return usable
    return []


# 从 Vocabulary 页抓中英对照。跟读行本身就是「英文 + 中文释义」两行，
# 原声 <audio> 的 src 里还带 #name=英文，两条路都收一遍。
VOCAB_PAIRS_JS = r"""
return (function () {
  const out = [];
  const seen = new Set();
  const CJK = /[\u4e00-\u9fa5]/;
  const push = function (en, zh) {
    en = (en || '').replace(/\s+/g, ' ').trim().replace(/^[\s"'“”]+|[\s"'“”]+$/g, '');
    zh = (zh || '').replace(/\s+/g, ' ').trim();
    if (!en || !zh) { return; }
    if (!/[A-Za-z]{2}/.test(en) || CJK.test(en)) { return; }
    if (!CJK.test(zh)) { return; }
    if (en.length > 80 || zh.length > 40) { return; }
    const key = en.toLowerCase() + '|' + zh;
    if (seen.has(key)) { return; }
    seen.add(key);
    out.push({ en: en, zh: zh });
  };
  const decodeName = function (raw) {
    const match = raw.match(/name=([^&]*)/);
    if (!match) { return ''; }
    try { return decodeURIComponent(match[1]); } catch (e) { return match[1]; }
  };
  const rowText = function (row) {
    const lines = (row.innerText || '').split('\n').map(function (s) { return s.trim(); })
      .filter(function (s) { return s.length > 0; });
    let en = '', zh = '';
    for (const line of lines) {
      if (!zh && CJK.test(line)) { zh = line; continue; }
      if (!en && /[A-Za-z]{2}/.test(line) && !CJK.test(line) && line.length <= 80) { en = line; }
    }
    return { en: en, zh: zh };
  };
  const wrapRows = Array.from(document.querySelectorAll('.record-button-wrap'));
  for (const wrap of wrapRows) {
    const row = wrap.closest('.oral-study-sentence') || wrap.closest('.record-button-group') ||
      wrap.parentElement;
    if (!row) { continue; }
    const text = rowText(row);
    const audio = wrap.querySelector('audio');
    const fromAudio = audio ? decodeName(audio.getAttribute('src') || '') : '';
    push(fromAudio || text.en, text.zh);
  }
  // 词汇表/单词列表这类不走录音组件的结构
  const listRows = Array.from(document.querySelectorAll(
    '.vocabulary-list li, .word-list li, .vocab-list li, .vocabulary-item, .word-item'));
  for (const row of listRows) {
    const text = rowText(row);
    push(text.en, text.zh);
  }
  return out;
})();
"""

# 词汇跟读卡（New words / Vocabulary 页）：整页是一个 swiper，一张卡一个单词 + 一个
# 麦克风。平台要求「每张卡都录一遍」，只翻卡不录音会被判未作答。
# 3.9.64（第二阶段第 3 部分 P1-2，对应 REA A-04）新增。卡片 DOM：
#   .vocabulary-wrapper
#     .swiper-container > .swiper-slide          每张卡
#       .vocWord .component-htmlview             单词
#       .explanations                            释义
#       .soundWrap .question-audio audio         参考原声（src 带 #duration=&name=）
#       .ucomp-recorder .button-record           麦克风
#       .practice-recorder audio                 自己录完的回放（出现 http src 即上传成功）
#     .progressBar .ratio span                   当前张 / 总张数
#
# 这一页也有麦克风按钮，RecordStrategy 见到就会把整页当成「一列句子逐句跟读」抢走，
# 所以必须由 VocabularyReadAloudStrategy 先认下来（见 QuestionParser 策略表顺序）。
VOCAB_READ_ALOUD_SELECTOR = '.vocabulary-wrapper'

VOCAB_CARD_JS = r"""
return (function (root) {
  const empty = { found: false, word: '', definition: '', audio: '', duration: 0,
                  name: '', index: 0, total: 0, hasButton: false, recording: false,
                  recordings: [], slideCount: 0, recordedSlides: 0 };
  const doc = (root && root.ownerDocument) || document;
  let wrapper = null;
  try {
    if (root && root.matches && root.matches('.vocabulary-wrapper')) { wrapper = root; }
    else if (root && root.querySelector) { wrapper = root.querySelector('.vocabulary-wrapper'); }
  } catch (e) { wrapper = null; }
  if (!wrapper) {
    try { wrapper = doc.querySelector('.vocabulary-wrapper'); } catch (e) { wrapper = null; }
  }
  if (!wrapper) { return empty; }

  const norm = t => (t || '').replace(/\s+/g, ' ').trim();
  const slides = Array.from(wrapper.querySelectorAll('.swiper-slide'));
  const active = wrapper.querySelector('.swiper-slide-active') || slides[0] || wrapper;
  const txt = sel => {
    const n = active.querySelector(sel);
    return n ? norm(n.innerText || n.textContent) : '';
  };

  const audioEl = active.querySelector(
    '.soundWrap .question-audio audio, .soundWrap audio');
  const raw = audioEl
    ? (audioEl.getAttribute('src') || audioEl.getAttribute('title') || '')
    : '';
  let duration = 0;
  const dm = raw.match(/duration=([0-9.]+)/);
  if (dm) { duration = parseFloat(dm[1]) || 0; }
  let name = '';
  const nm = raw.match(/name=([^&]*)/);
  if (nm) { try { name = decodeURIComponent(nm[1]); } catch (e) { name = nm[1]; } }

  let index = 0, total = 0;
  const nums = [];
  wrapper.querySelectorAll('.progressBar .ratio span, .progressBar .ratio *').forEach(el => {
    const t = norm(el.innerText || el.textContent);
    const m = t.match(/(\d+)/);
    if (m) { nums.push(parseInt(m[1], 10)); }
  });
  if (nums.length >= 2) { index = nums[0]; total = nums[1]; }
  else if (nums.length === 1) { total = nums[0]; }

  let inst = null;
  try {
    const cont = wrapper.querySelector('.swiper-container') ||
                 wrapper.querySelector('[class*="swiper-container"]');
    inst = (cont && cont.swiper) || window.vocSwiper || null;
  } catch (e) { inst = null; }
  if (inst && typeof inst.activeIndex === 'number' && !index) { index = inst.activeIndex + 1; }
  if (!total && slides.length) { total = slides.length; }

  const button = active.querySelector(
    '.ucomp-recorder .button-record, .ucomp-recorder .record-icon, .button-record');
  const recording = !!(button && button.querySelector('rect[fill="currentColor"]'));

  const recordings = Array.from(active.querySelectorAll('.practice-recorder audio, .question-audio audio'))
    .filter(a => !(a.closest && a.closest('.soundWrap')))
    .map(a => a.getAttribute('src') || '')
    .filter(s => /^https?:/i.test(s));

  // 整页已经录好的张数：重试 / 断点续跑时先看这个，全录好就别再录一遍
  // （平台的评分按最后一次上传算，重复录会把已经拿到的分冲掉）。
  const recordedSlides = slides.filter(slide => Array.from(
      slide.querySelectorAll('.practice-recorder audio, .question-audio audio'))
    .some(a => !(a.closest && a.closest('.soundWrap')) &&
               /^https?:/i.test(a.getAttribute('src') || ''))).length;

  return {
    found: true,
    word: txt('.vocWord .component-htmlview') || txt('.vocWord'),
    definition: txt('.explanations'),
    audio: raw,
    duration: duration,
    name: name,
    index: index,
    total: total,
    hasButton: !!button,
    recording: recording,
    recordings: recordings,
    slideCount: slides.length,
    recordedSlides: recordedSlides
  };
})(arguments[0]);
"""

# 翻到下一张 / 回到第一张。swiper 实例挂在容器元素上（cont.swiper），拿不到就退
# 按钮点击，再拿不到就试 window 上的几个常见全局名。返回非空字符串表示切换成功。
VOCAB_NEXT_JS = r"""
return (function (root, reset) {
  const doc = (root && root.ownerDocument) || document;
  let wrapper = null;
  try {
    if (root && root.matches && root.matches('.vocabulary-wrapper')) { wrapper = root; }
    else if (root && root.querySelector) { wrapper = root.querySelector('.vocabulary-wrapper'); }
  } catch (e) { wrapper = null; }
  if (!wrapper) {
    try { wrapper = doc.querySelector('.vocabulary-wrapper'); } catch (e) { wrapper = null; }
  }
  if (!wrapper) { return ''; }

  const cont = wrapper.querySelector('.swiper-container') ||
               wrapper.querySelector('[class*="swiper-container"]');
  const inst = (cont && cont.swiper) || window.vocSwiper || window.swiper || null;
  if (inst && typeof inst.slideTo === 'function') {
    if (reset) { inst.slideTo(0); } else if (typeof inst.slideNext === 'function') { inst.slideNext(); }
    else { inst.slideTo((inst.activeIndex || 0) + 1); }
    return 'swiper';
  }
  if (reset) {
    const prev = wrapper.querySelector('.swiper-button-prev, [class*="vocPrev"]');
    if (prev) {
      for (let i = 0; i < 40; i++) { prev.click(); }
      return 'prev-button';
    }
    return '';
  }
  const next = wrapper.querySelector(
    '.swiper-button-next, [class*="vocNext"], [class*="next-btn"], [class*="nextBtn"]');
  if (next) { next.click(); return 'button'; }
  return '';
})(arguments[0], arguments[1]);
"""

# 录音题的浏览器侧支撑库：把一段音频喂给 navigator.mediaDevices.getUserMedia，
# 页面上的录音器（chivox）拿到的就是这段音频，而不是真的麦克风。
#
# 关键细节：录音器开始拉流后的前 ~0.6 秒必丢块并把丢失部分补成静音，
# 所以参考音频前面要垫 LEAD_PAD 秒静音（实测 0.8s 时逐词满分）。
RECORD_MIC_BOOTSTRAP_JS = r"""
(function () {
  if (window.__ucRec) { return; }
  const md = navigator.mediaDevices || (navigator.mediaDevices = {});
  const api = { buf: null, ctx: null, pad: 0.8, calls: 0, dur: 0, srcDur: 0, maxDur: 0 };
  api.ctxOf = function () {
    const ctx = api.ctx || (api.ctx = new AudioContext());
    try { ctx.resume(); } catch (e) {}
    return ctx;
  };
  api.silent = function () {
    return api.ctxOf().createMediaStreamDestination().stream;
  };
  api.stream = function () {
    const ctx = api.ctxOf();
    if (!api.buf) { return ctx.createMediaStreamDestination().stream; }
    const padSec = api.pad || 0;
    const sr = api.buf.sampleRate;
    // 限时题（如 2 分钟自由作答）要把音频裁到时长以内，末尾做个短淡出防爆音
    let srcFrames = api.buf.length;
    if (api.maxDur > 0 && srcFrames > Math.round(api.maxDur * sr)) {
      srcFrames = Math.round(api.maxDur * sr);
    }
    const frames = srcFrames + Math.round(padSec * sr);
    const buf = ctx.createBuffer(api.buf.numberOfChannels, frames, sr);
    const fade = Math.min(Math.round(0.25 * sr), Math.floor(srcFrames / 4));
    for (let c = 0; c < api.buf.numberOfChannels; c++) {
      const src = api.buf.getChannelData(c);
      const dst = buf.getChannelData(c);
      dst.set(src.subarray(0, srcFrames), Math.round(padSec * sr));
      for (let i = 0; i < fade; i++) {
        dst[frames - 1 - i] *= i / fade;
      }
    }
    const src = ctx.createBufferSource();
    src.buffer = buf;
    const dest = ctx.createMediaStreamDestination();
    src.connect(dest);
    src.start();
    api.calls += 1;
    api.dur = buf.duration;
    return dest.stream;
  };
  md.getUserMedia = function () { return Promise.resolve(api.stream()); };
  md.getDisplayMedia = md.getDisplayMedia || function () { return Promise.resolve(api.silent()); };
  window.__ucRec = api;
})();
"""

RECORD_MIC_JS = r"""
const done = arguments[arguments.length - 1];
const b64 = arguments[0] || '';
const pad = (typeof arguments[1] === 'number') ? arguments[1] : 0.8;
const maxDur = (typeof arguments[2] === 'number') ? arguments[2] : 0;
(async () => {
  const api = window.__ucRec;
  if (!api) { done({ ok: false, err: 'bootstrap missing' }); return; }
  api.pad = pad;
  api.maxDur = maxDur;
  if (!b64) { done({ ok: true, dur: api.dur, srcDur: api.srcDur, pad: pad, reused: true }); return; }
  const ctx = api.ctxOf();
  const raw = atob(b64);
  const u8 = new Uint8Array(raw.length);
  for (let i = 0; i < raw.length; i++) u8[i] = raw.charCodeAt(i);
  const buf = await ctx.decodeAudioData(u8.buffer);
  api.buf = buf;
  api.srcDur = buf.duration;
  const usable = maxDur > 0 ? Math.min(buf.duration, maxDur) : buf.duration;
  api.dur = usable + pad;
  done({ ok: true, dur: api.dur, srcDur: api.srcDur, sr: buf.sampleRate, pad: pad, maxDur: maxDur });
})().catch((e) => done({ ok: false, err: String(e) }));
"""

RECORD_ITEMS_JS = r"""
const oneLine = function (value) {
  return (value || '').split('\n').map(function (s) { return s.trim(); })
    .filter(function (s) { return s.length > 0; }).join(' ');
};
return (function (root) {
  root = root || document;
  const wraps = Array.from(root.querySelectorAll('.record-button-wrap'));
  if (wraps.length) {
    return wraps.map(function (wrap) {
      const audio = wrap.querySelector('audio');
      const raw = audio ? (audio.getAttribute('src') || audio.getAttribute('title') || '') : '';
      const song = wrap.querySelector('.question-audio.audio-origin');
      const row = wrap.closest('.oral-study-sentence') || wrap.parentElement;
      const lines = row ? ((row.innerText || '').split('\n').map(function (s) { return s.trim(); })
        .filter(function (s) { return s.length > 0; })) : [];
      // 单独取一份「题目原文」给翻页签名用：name 会被倒计时和录音提示污染，
      // 相邻两题若共用同一段前缀，签名就撞了，翻页会被误判成末页。
      const oralBox = wrap.closest('.oral-personal-state-wrapper') ||
        wrap.closest('.p-oral-personal-state');
      const promptBox = oralBox ? oralBox.querySelector('.oral-personal-state-oral-container') : null;
      const passage = row ? (row.querySelector('.oral-personal-state-sentence-container') ||
        row.querySelector('.sentence-html-container')) : null;
      const promptText = oneLine(promptBox ? (promptBox.innerText || promptBox.textContent) : '');
      const passageText = oneLine(passage ? (passage.innerText || passage.textContent) : '');
      return {
        raw: raw,
        name: lines.length ? lines[0] : '',
        prompt: promptText || passageText,
        lines: lines.slice(0, 4),
        src: song ? (song.getAttribute('title') || '') : ''
      };
    });
  }
  // After you view 的配音/跟读：.question-common-abs-reply > .item，每行一句英文 +
  // 一个麦克风按钮，参考音频混在视频里（<audio src> 恒为空），所以 text 就是稿件。
  const items = Array.from(root.querySelectorAll('.question-common-abs-reply > .item'))
    .filter(function (it) {
      return !!(it.querySelector('.record-icon, .ucomp-recorder, .record-button-group'));
    });
  // 这一格的 .question-audio 是「自己的录音」回放位，录过之后才有 src；
  // 参考音频在视频里，不能当原声下载，所以 raw 恒为空、稿件用行内英文。
  return items.map(function (it) {
    const box = it.querySelector('.component-htmlview');
    const sentence = oneLine(box ? (box.innerText || box.textContent) : '');
    return {
      raw: '',
      name: sentence,
      prompt: sentence,
      text: sentence,
      lines: sentence ? [sentence] : [],
      src: ''
    };
  });
})(arguments[0]);
"""

RECORD_ROW_STATE_JS = r"""
return (function (root, idx, selectors) {
  const blank = { text: '', score: null, stop: false, wave: '', recorded: false,
                  htmlLen: 0, blob: 0, uploaded: 0 };
  if (!root) { return blank; }
  const sel = (selectors && selectors.length) ? selectors.join(',') : '.record-icon.button-record';
  // 配音/跟读新结构：一行一句，分数、回放音频、麦克风都在这一行里
  let items = [];
  try { items = Array.from(root.querySelectorAll('.question-common-abs-reply > .item')); } catch (e) { items = []; }
  items = items.filter(function (it) {
    return !!(it.querySelector('.record-icon, .ucomp-recorder, .record-button-group'));
  });
  if (items.length) {
    const it = items[idx] || items[0];
    if (!it) { return blank; }
    const scoreNode = it.querySelector('.score');
    const stext = scoreNode ? ((scoreNode.innerText || scoreNode.textContent || '').trim()) : '';
    const match = stext.match(/(\d{1,3})/);
    const audio = it.querySelector('.question-audio audio');
    const src = audio ? (audio.getAttribute('src') || '') : '';
    const icon = it.querySelector(sel);
    // 录音中图标外面那圈进度环在走：stroke-dashoffset 从 0 递增；空闲时是 0。
    let recording = false;
    const ring = icon ? icon.querySelector('svg circle[stroke="currentColor"]') : null;
    if (ring) {
      const total = parseFloat((ring.getAttribute('stroke-dasharray') || '0').split(',')[0]) || 0;
      const off = parseFloat(ring.getAttribute('stroke-dashoffset') || '0') || 0;
      recording = total > 0 && off > 1 && off < total - 1;
    }
    return {
      text: stext,
      score: match ? parseInt(match[1], 10) : null,
      stop: recording,
      wave: '',
      recorded: src.length > 0,
      htmlLen: (it.innerHTML || '').length,
      blob: 0,
      uploaded: src.length > 0 ? 1 : 0
    };
  }
  let rows;
  try {
    rows = (root.matches && root.matches('.oral-study-sentence'))
      ? [root]
      : Array.from(root.querySelectorAll('.oral-study-sentence'));
  } catch (e) { rows = []; }
  if (!rows.length) {
    try { rows = Array.from(root.querySelectorAll('.record-button-group')); } catch (e) { rows = []; }
  }
  if (!rows.length) { rows = [root]; }
  const row = rows[idx] || rows[0];
  if (!row) { return blank; }
  // Exercise 2 这类自由作答的分数与回放挂在再上一层 .p-oral-personal-state 上，
  // 麦克风按钮所在的 .record-button-group 里什么都没有，所以要看更大的作用域。
  // 但只有「整块里就一个录音按钮」时才上扩，避免跟读题多行共用外层时串分。
  let scope = row;
  const outer = row.closest('.p-oral-personal-state');
  if (outer && !row.querySelector('.score_layout') &&
      outer.querySelectorAll(sel).length === 1) {
    scope = outer;
  }
  const node = row.querySelector('.score_layout') || scope.querySelector('.score_layout');
  const text = node ? ((node.innerText || node.textContent || '').trim()) : '';
  const match = text.match(/(\d{1,3})/);
  const icon = row.querySelector(sel);
  // 录音中图标会换成实心方块，空闲时 svg 里只有一个 opacity=0 的 rect
  const stop = !!(icon && icon.querySelector('svg rect[fill="currentColor"]'));
  const waveNode = scope.querySelector('.audio-control-box.audio-control-wave');
  // 录完之后平台会上传音频并给一个可回放的 <audio src="http://...mp3">；
  // 题目自带原声放在 .record-button-wrap 里，不能算作答结果。
  const audios = Array.from(scope.querySelectorAll('audio')).filter(function (a) {
    if (a.closest('.record-button-wrap')) { return false; }
    return ((a.getAttribute('src') || '').length > 0);
  });
  const blob = audios.filter(function (a) {
    const src = a.getAttribute('src') || '';
    return src.indexOf('blob:') === 0 || src.indexOf('data:') === 0;
  }).length;
  const uploaded = audios.length - blob;
  return {
    text: text,
    score: match ? parseInt(match[1], 10) : null,
    stop: stop,
    wave: waveNode ? waveNode.className : '',
    recorded: (blob + uploaded) > 0,
    htmlLen: (scope.innerHTML || '').length,
    blob: blob,
    uploaded: uploaded
  };
})(arguments[0], arguments[1], arguments[2]);
"""


class TTSEngine:
    """录音题的语音合成：把文字变成可以冒充麦克风的音频。

    Vocabulary / Exercise 1 的跟读题页面自带原声，直接借原声即可；Exercise 2 这类
    主观题只有一个计时录音按钮，没有原声可用，只能先让模型写一段口语稿，再合成成
    语音喂进麦克风轨道。这里做两套后端：

    - edge：微软在线朗读（自然度最高，需要联网，可走代理）；
    - sapi：Windows 自带 System.Speech（离线，机器味重但永远可用）。

    两者产出的格式（mp3 / wav）浏览器 decodeAudioData 都能直接解。
    """

    EDGE_VOICE = "en-US-AriaNeural"
    EDGE_FAILURE_LIMIT = 2
    CACHE_LIMIT = 16
    WORDS_PER_SECOND = 2.4  # 正常语速，用来估算「这段话要不要裁」
    SAPI_RATE = 0

    def __init__(self, engine: str = "auto", voice: str = "", proxy: str = "", rate: str = "+0%"):
        self.engine = (engine or "auto").strip().lower()
        self.voice = (voice or "").strip()
        self.proxy = (proxy or os.environ.get("UNIPUS_TTS_PROXY", "") or "").strip()
        self.rate = rate or "+0%"
        self.last_error = ""
        self._edge_failures = 0
        self._cache: Dict[str, Tuple[str, bytes]] = {}

    @property
    def enabled(self) -> bool:
        return self.engine not in ("off", "none", "disable", "disabled")

    def synthesize(self, text: str, max_seconds: float = 110.0) -> Tuple[str, bytes]:
        """合成音频，返回 (格式, 字节)；失败返回 ("", b"")，原因写在 last_error。"""
        if not self.enabled:
            self.last_error = "TTS 已在配置里关闭"
            return "", b""

        spoken = self.prepare_text(text, max_seconds)
        if not spoken:
            self.last_error = "没有可朗读的英文文本"
            return "", b""

        key = hashlib.md5(f"{spoken}|{self.voice}|{self.rate}".encode()).hexdigest()
        cached = self._cache.get(key)
        if cached:
            print(f"    TTS 复用缓存（{len(spoken.split())} 词）")
            return cached

        errors = []
        for name in self._engine_order():
            fmt, data = self._run_engine(name, spoken)
            if data:
                if len(self._cache) >= self.CACHE_LIMIT:
                    self._cache.clear()
                self._cache[key] = (fmt, data)
                print(f"    TTS({name}) 合成 {len(spoken.split())} 词 / {len(data)} 字节")
                return fmt, data
            errors.append(f"{name}: {self.last_error}")
        self.last_error = "; ".join(e for e in errors if e)
        return "", b""

    def _engine_order(self) -> Tuple[str, ...]:
        if self.engine in ("sapi", "system", "windows"):
            return ("sapi",)
        if self.engine == "edge":
            return ("edge",)
        return ("edge", "sapi")

    def _run_engine(self, name: str, text: str) -> Tuple[str, bytes]:
        try:
            if name == "edge":
                return self._synth_edge(text)
            return self._synth_sapi(text)
        except Exception as exc:
            self.last_error = f"{name} 合成异常: {str(exc)[:120]}"
            logger.error("TTS 合成失败", exc_info=True)
            return "", b""

    # ---- 文本预处理 ------------------------------------------------------
    def prepare_text(self, text: str, max_seconds: float = 110.0) -> str:
        """清掉 markdown / 中文说明，并按语速把过长稿子裁到时长以内。"""
        raw = (text or '').replace('\r', '\n')
        # 只摘掉围栏本身，保留里面的正文：模型常把整篇口语稿包在 ``` 里
        raw = re.sub(r'^[ \t]*```[a-zA-Z]*[ \t]*$', '', raw, flags=re.M)
        raw = re.sub(r'```', ' ', raw)
        raw = re.sub(r'[*_`#>]+', ' ', raw)

        kept = []
        for line in raw.split('\n'):
            line = line.strip()
            if not line:
                continue
            # 纯中文行（模型的解释、译文）不朗读
            if not re.search(r'[A-Za-z]{2}', line):
                continue
            line = re.sub(r'^[\s\-–—•\d]+[.、)）:：]\s*', '', line)
            kept.append(line)
        spoken = ' '.join(kept)
        spoken = re.sub(r'[（(][^）)]*[\u4e00-\u9fa5][^）)]*[）)]', ' ', spoken)
        spoken = re.sub(r'\s+', ' ', spoken).strip()
        if not spoken:
            return ""
        return self._trim_to_seconds(spoken, max_seconds)

    def _trim_to_seconds(self, text: str, max_seconds: float) -> str:
        budget = int(max(15.0, float(max_seconds or 0)) * self.WORDS_PER_SECOND)
        words = text.split()
        if len(words) <= budget:
            return text

        clipped = ' '.join(words[:budget])
        # 尽量在句末切开，免得半句话被截断
        end = max(clipped.rfind('. '), clipped.rfind('! '), clipped.rfind('? '))
        if end >= len(clipped) * 0.6:
            clipped = clipped[:end + 1]
        return clipped.strip()

    # ---- edge-tts --------------------------------------------------------
    def _synth_edge(self, text: str) -> Tuple[str, bytes]:
        if self._edge_failures >= self.EDGE_FAILURE_LIMIT:
            self.last_error = "edge-tts 连续失败，本轮改用离线引擎"
            return "", b""
        try:
            import edge_tts  # 可选依赖：pip install edge-tts
        except Exception:
            self._edge_failures = self.EDGE_FAILURE_LIMIT
            self.last_error = "未安装 edge-tts（pip install edge-tts 后自动启用）"
            return "", b""

        voice = self.voice or self.EDGE_VOICE
        path = os.path.join(tempfile.gettempdir(),
                            f"unipus_tts_{int(time.time() * 1000)}_{random.randint(100, 999)}.mp3")
        kwargs = {"rate": self.rate}
        if self.proxy:
            kwargs["proxy"] = self.proxy
        try:
            try:
                self._edge_save(edge_tts, text, voice, path, kwargs)
            except TypeError:
                # 老版本 Communicate 不收 proxy/rate，退一步只传文本和音色
                self._edge_save(edge_tts, text, voice, path, {})
            with open(path, 'rb') as handle:
                data = handle.read()
            if not data:
                raise RuntimeError("edge-tts 返回空音频")
            self._edge_failures = 0
            return "mp3", data
        except Exception as exc:
            self._edge_failures += 1
            self.last_error = f"edge-tts 合成失败: {str(exc)[:120]}"
            return "", b""
        finally:
            try:
                if os.path.exists(path):
                    os.remove(path)
            except OSError:
                pass

    @staticmethod
    def _edge_save(edge_tts, text: str, voice: str, path: str, kwargs: Dict[str, Any]):
        import asyncio

        async def run():
            communicate = edge_tts.Communicate(text, voice, **kwargs)
            await communicate.save(path)

        asyncio.run(run())

    @staticmethod
    def _decode_console(raw: bytes) -> str:
        """控制台输出可能是 UTF-8，也可能是 GBK/系统代码页，逐个试。"""
        for encoding in ('utf-8', 'mbcs', 'gbk'):
            try:
                return raw.decode(encoding)
            except Exception:
                continue
        return raw.decode('utf-8', 'ignore')

    # ---- Windows SAPI ----------------------------------------------------
    def _synth_sapi(self, text: str) -> Tuple[str, bytes]:
        powershell = shutil.which("powershell") or shutil.which("pwsh")
        if not powershell:
            self.last_error = "未找到 powershell，无法使用 Windows 语音合成"
            return "", b""

        stamp = f"{int(time.time() * 1000)}_{random.randint(100, 999)}"
        txt_path = os.path.join(tempfile.gettempdir(), f"unipus_tts_{stamp}.txt")
        wav_path = os.path.join(tempfile.gettempdir(), f"unipus_tts_{stamp}.wav")
        with open(txt_path, 'w', encoding='utf-8') as handle:
            handle.write(text)

        script = SAPI_TTS_SCRIPT.replace('__RATE__', str(int(self.SAPI_RATE)))
        env = dict(os.environ)
        env['UNIPUS_TTS_TEXT'] = txt_path
        env['UNIPUS_TTS_OUT'] = wav_path
        env['UNIPUS_TTS_VOICE'] = self.voice

        creation_flags = 0x08000000 if os.name == 'nt' else 0
        try:
            completed = subprocess.run(
                [powershell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                 "-Command", script],
                capture_output=True, timeout=180, env=env,
                creationflags=creation_flags,
            )
            if completed.returncode != 0:
                detail = self._decode_console(completed.stderr or completed.stdout or b'')
                self.last_error = f"SAPI 失败: {detail.strip()[:160]}"
                return "", b""
            with open(wav_path, 'rb') as handle:
                data = handle.read()
            if not data:
                self.last_error = "SAPI 返回空音频"
                return "", b""
            return "wav", data
        except Exception as exc:
            self.last_error = f"SAPI 异常: {str(exc)[:120]}"
            return "", b""
        finally:
            for path in (txt_path, wav_path):
                try:
                    if os.path.exists(path):
                        os.remove(path)
                except OSError:
                    pass


SAPI_TTS_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer
try { $synth.Rate = __RATE__ } catch { }
$installed = @($synth.GetInstalledVoices())

$candidates = New-Object System.Collections.ArrayList
if ($env:UNIPUS_TTS_VOICE) { [void]$candidates.Add($env:UNIPUS_TTS_VOICE) }
foreach ($item in $installed) {
  if ($item.Enabled -and $item.VoiceInfo.Culture.Name -like 'en*') {
    [void]$candidates.Add($item.VoiceInfo.Name)
  }
}
foreach ($item in $installed) {
  if ($item.Enabled) { [void]$candidates.Add($item.VoiceInfo.Name) }
}

foreach ($name in $candidates) {
  if (-not $name) { continue }
  try { $synth.SelectVoice($name); break } catch { }
}

$text = [System.IO.File]::ReadAllText($env:UNIPUS_TTS_TEXT, [System.Text.Encoding]::UTF8)
$synth.SetOutputToWaveFile($env:UNIPUS_TTS_OUT)
$synth.Speak($text)
$synth.Dispose()
"""


class VocabularyReadAloudStrategy(QuestionParserStrategy):
    """词汇跟读卡（Vocabulary / New words 页）：一张卡一个单词，逐个录音。

    DOM（平台 swiper 实现）：
      .vocabulary-wrapper
        .swiper-container > .swiper-slide          每张卡
          .vocWord .component-htmlview             单词
          .explanations                            释义
          .soundWrap .question-audio audio         参考原声（src 带 #duration=&name=）
          .ucomp-recorder .button-record           麦克风
          .practice-recorder audio                 自己的回放（出现 http src 即上传成功）
        .progressBar .ratio span                   当前张 / 总张数

    这一页也有麦克风按钮，RecordStrategy 见到就会把整页当成「一列句子逐句跟读」
    抢走：翻一张卡录一次是错的，卡片还停在第一张，后面的单词全没录，平台判未作答。
    所以本策略必须排在 RecordStrategy 之前（见 QuestionParser 策略表）。
    与 VocabularyFlashcardStrategy（.vocContainer，只翻卡不录音）互斥，不会互相抢。
    """

    def can_parse(self, container, driver) -> bool:
        try:
            if container.find_elements(By.CSS_SELECTOR, VOCAB_READ_ALOUD_SELECTOR):
                return True
            # _find_containers 直接返回的就是 wrapper 本身，descendant 查不到自己
            classes = (container.get_attribute('class') or '').split()
            return VOCAB_READ_ALOUD_SELECTOR.strip('.') in classes
        except Exception:
            return False

    def parse(self, container, driver, question_number: int,
              directions: str = "") -> Optional[Question]:
        try:
            info = driver.execute_script(VOCAB_CARD_JS, container) or {}
        except Exception:
            info = {}
        word = str(info.get('word') or '').strip()
        raw = str(info.get('audio') or '')
        url = raw.split('#')[0].strip()
        item = {
            'index': 0,
            'url': url,
            'name': word or str(info.get('name') or ''),
            'duration': float(info.get('duration') or 0),
            # 页面给了单词，没有原声也不需要模型写稿：直接 TTS 读这个词
            'text': word,
            'lines': [],
            'element': None,
            'needs_tts': not url,
            'vocab': True,
            'vocab_total': int(info.get('total') or 0),
            'vocab_index': int(info.get('index') or 0),
        }
        text = word or '词汇跟读'
        definition = str(info.get('definition') or '').strip()
        if definition:
            text += "\n" + definition[:200]
        if directions:
            text = directions.strip() + "\n" + text
        print(f"    词汇跟读卡片: {word or '(未读到)'} | "
              f"原声 {'有' if url else '无'} | "
              f"进度 {item['vocab_index']}/{item['vocab_total']}")
        return Question(
            number=question_number,
            text=text[:1200],
            q_type=QuestionType.RECORD,
            element=container,
            directions=directions,
            record_items=[item],
        )


class RecordStrategy(QuestionParserStrategy):
    """跟读/朗读录音题（course-v2 播放器 .oral-study-sentence）

    新版视听说教材的 Vocabulary、Exercise 里有一类题型：页面上给一句英文和它的
    原声，要求"听并跟读"，每条右侧是一个麦克风按钮。做题方式不是填输入框，而是
    让浏览器录一段音交给腾讯智聆（SOE）打分——所以只能走「把参考音频冒充成麦克风
    输入」这条路，不需要 TTS、也不需要真的说话。
    """

    def can_parse(self, container, driver) -> bool:
        try:
            if container.find_elements(By.CSS_SELECTOR, RECORD_BUTTON_SELECTOR):
                return True
        except Exception:
            pass
        return bool(find_record_buttons(driver, container))

    def parse(self, container, driver, question_number: int, directions: str = "") -> Optional[Question]:
        buttons = find_record_buttons(driver, container)
        if not buttons:
            return None

        # 参考音频挂在 .record-button-wrap 里的 <audio>，src 后面带
        # #duration=..&name=..，这里一次性用 JS 读出来，比多层 XPath 稳。
        try:
            metas = driver.execute_script(RECORD_ITEMS_JS, container) or []
        except Exception:
            metas = []

        items = []
        for idx, button in enumerate(buttons):
            meta = {'index': idx, 'url': '', 'name': '', 'duration': 0.0,
                    'lines': [], 'prompt': '', 'text': '', 'element': button}
            if idx < len(metas):
                info = metas[idx] or {}
                raw = (info.get('raw') or '') or (info.get('src') or '')
                meta['url'] = raw.split('#')[0].strip()
                match = re.search(r'name=([^&]*)', raw)
                if match:
                    meta['name'] = self._decode_audio_name(match.group(1))
                match = re.search(r'duration=([0-9.]+)', raw)
                if match:
                    meta['duration'] = float(match.group(1))
                lines = [str(line).strip() for line in (info.get('lines') or []) if str(line).strip()]
                meta['lines'] = lines
                meta['prompt'] = str(info.get('prompt') or '').strip()
                # 配音/跟读行自带要读的原文，没有原声时直接读它，不必让模型写稿
                meta['text'] = str(info.get('text') or '').strip()
                if not meta['name']:
                    meta['name'] = (info.get('name') or '').strip()
            if not meta['name']:
                meta['name'] = (button.get_attribute('title') or '').strip()
            # 没有原声 = 主观计时录音题，只能靠模型写稿 + TTS
            meta['needs_tts'] = not meta['url']
            items.append(meta)

        if not items:
            return None

        text = self._question_text(container, items, directions)

        return Question(
            number=question_number,
            text=text,
            q_type=QuestionType.RECORD,
            element=container,
            directions=directions,
            record_items=items,
        )

    @staticmethod
    def _decode_audio_name(raw: str) -> str:
        try:
            return unquote(raw).strip()
        except Exception:
            return (raw or '').strip()

    @staticmethod
    def _question_text(container, items: List[Dict], directions: str) -> str:
        """题目要求（题目本身 + 指示），供没有原声的录音题写口语稿用。

        Exercise 2 这类主观题的结构是
        `.p-oral-personal-state > .oral-personal-state-wrapper > (题干段落 | .record-button-group)`，
        麦克风按钮所在的 `.record-button-group` 只是兄弟节点的一部分，题干在它上面一层，
        所以先在本层找，找不到再往上两三层找。
        """
        prompt_selectors = ('.oral-personal-state-sentence-container',
                            '.component-htmlview',
                            '.sentence-html-container',
                            '.question-title', '.topic-title',
                            '.layoutBody-title', '.direction-content')

        candidates = []
        scopes = [container]
        for xpath in ("ancestor::div[contains(@class,'oral-personal-state-wrapper')][1]",
                      "ancestor::div[contains(@class,'question-abs-question')][1]"):
            try:
                scopes.append(container.find_element(By.XPATH, xpath))
            except Exception:
                continue

        for scope in scopes:
            for selector in prompt_selectors:
                try:
                    nodes = scope.find_elements(By.CSS_SELECTOR, selector)
                except Exception:
                    continue
                for node in nodes:
                    value = (node.text or '').strip()
                    if value and value not in candidates:
                        candidates.append(value)
            if candidates:
                break

        if not candidates:
            try:
                body_text = (container.text or '').strip()
            except Exception:
                body_text = ''
            if body_text:
                candidates.append(body_text)
        if directions:
            candidates.insert(0, directions.strip())

        joined = "\n".join(c for c in candidates if c)
        if joined:
            return joined[:1200]
        if items and items[0].get('name'):
            return items[0]['name']
        return "录音题（跟读/自由作答）"


class TextInputStrategy(QuestionParserStrategy):
    """文本输入题策略"""

    WRITING_KEYWORDS = ['topic', 'topic sentence', 'outline', 'things to do',
                        'concluding sentence', 'more topics']

    def can_parse(self, container, driver) -> bool:
        textareas = container.find_elements(By.CSS_SELECTOR,
                                            'textarea.question-textarea-content, textarea.question-inputbox-input, textarea.scoopFill_textarea')
        if not textareas:
            return False

        container_class = container.get_attribute('class') or ''
        is_single_reply = 'question-common-abs-reply' in container_class

        if is_single_reply:
            has_inputbox = container.find_elements(By.CSS_SELECTOR, '.question-inputbox')
            if has_inputbox:
                return True

            has_scoop_container = container.find_elements(By.CSS_SELECTOR, '.question-common-abs-scoop, .fe-scoop')
            if has_scoop_container:
                return True

            return False

        has_material = container.find_elements(By.CSS_SELECTOR, '.layout-material-container')

        if has_material:
            material_text = ""
            try:
                material = container.find_element(By.CSS_SELECTOR, '.layout-material-container')
                material_text = material.text.lower()
            except:
                pass

            if any(kw in material_text for kw in self.WRITING_KEYWORDS):
                has_scoop = container.find_elements(By.CSS_SELECTOR, '.fe-scoop, .question-common-abs-scoop')
                if has_scoop:
                    return True

            if any(kw in material_text for kw in ['model', 'example', '示例', '例句']):
                return True

        direction_text = ""
        try:
            direction_elem = driver.find_element(By.CSS_SELECTOR, '.layout-direction-container .component-htmlview')
            direction_text = direction_elem.text.lower()
        except:
            direction_elem = WebDriverHelper.safe_find_element(
                driver, ['.layout-direction-container .content', '.abs-direction .content'], container)
            if direction_elem:
                direction_text = direction_elem.text.lower()

        if direction_text:
            if any(kw in direction_text for kw in ['write', 'essay', 'composition', 'paragraph']):
                has_options = container.find_elements(By.CSS_SELECTOR, '.option-wrapper, .banked-options, .option-wrap')
                has_scoop = container.find_elements(By.CSS_SELECTOR, '.fe-scoop, .question-common-abs-scoop')
                if not has_options and has_scoop:
                    return True

            if any(kw in direction_text for kw in ['answer', 'question', 'according to']):
                has_inputbox = container.find_elements(By.CSS_SELECTOR, '.question-inputbox')
                has_scoop = container.find_elements(By.CSS_SELECTOR, '.fe-scoop, .question-common-abs-scoop')
                if has_inputbox and not has_scoop:
                    return True

        if len(textareas) >= 2:
            has_inputbox = container.find_elements(By.CSS_SELECTOR, '.question-inputbox')
            has_scoop = container.find_elements(By.CSS_SELECTOR, '.fe-scoop, .question-common-abs-scoop')
            if has_inputbox and not has_scoop:
                return True

        if len(textareas) == 1:
            rows = textareas[0].get_attribute('rows')
            is_scoop = container.find_elements(By.CSS_SELECTOR, '.fe-scoop, .question-common-abs-scoop')
            if rows and int(rows) >= 5 and is_scoop:
                return True

        return False

    def parse(self, container, driver, question_number: int, directions: str = "") -> Optional[Question]:
        try:
            effective_directions = directions

            if not effective_directions:
                try:
                    direction_elem = driver.find_element(By.CSS_SELECTOR,
                                                         ".layout-direction-container .component-htmlview")
                    effective_directions = direction_elem.text.strip()
                except:
                    pass

            container_class = container.get_attribute('class') or ''
            is_single_reply = 'question-common-abs-reply' in container_class

            has_inputbox = container.find_elements(By.CSS_SELECTOR, '.question-inputbox')
            has_scoop = container.find_elements(By.CSS_SELECTOR, '.fe-scoop, .question-common-abs-scoop')

            if is_single_reply:
                if has_inputbox and not has_scoop:
                    is_writing = False
                elif has_scoop and not has_inputbox:
                    is_writing = True
                else:
                    is_writing = self._check_is_writing_by_material(container, driver)
            else:
                is_writing = self._check_is_writing_by_material(container, driver)

            material_text = self._extract_material_text(container, driver)

            items = []

            if is_writing:
                scoop_containers = container.find_elements(By.CSS_SELECTOR, '.fe-scoop')
                for i, scoop in enumerate(scoop_containers, 1):
                    try:
                        number_elem = scoop.find_element(By.CSS_SELECTOR, '.question-number')
                        number = number_elem.text.strip()

                        textarea = scoop.find_element(By.CSS_SELECTOR, 'textarea.question-textarea-content')
                        placeholder = textarea.get_attribute('placeholder') or "写作"

                        items.append({
                            'index': i,
                            'words': f"题{number}: {placeholder}",
                            'input': textarea,
                            'question_text': placeholder
                        })
                    except Exception as e:
                        continue
            else:
                if is_single_reply:
                    input_boxes = container.find_elements(By.CSS_SELECTOR, '.question-inputbox')
                else:
                    input_boxes = container.find_elements(By.CSS_SELECTOR, '.question-inputbox')

                for i, box in enumerate(input_boxes, question_number):
                    try:
                        header = box.find_element(By.CSS_SELECTOR, '.question-inputbox-header')
                        question_text = header.text.strip()
                        question_text = re.sub(rf'^\d+[\s.、)]+', '', question_text)

                        textarea = box.find_element(By.CSS_SELECTOR, 'textarea')

                        items.append({
                            'index': i,
                            'words': question_text,
                            'input': textarea,
                            'question_text': question_text
                        })
                    except Exception as e:
                        continue

            if not items:
                return None

            full_text = ""
            if effective_directions:
                full_text += f"【题目要求】{effective_directions}\n\n"

            if material_text:
                if is_writing:
                    full_text += f"【写作提纲/材料】\n{material_text[:500]}\n\n"
                else:
                    full_text += f"【阅读材料】\n{material_text[:800]}...\n\n（文章较长，根据问题回答即可）\n\n"

            full_text += "【问题列表】\n"
            for item in items:
                if is_writing:
                    full_text += f"{item['index']}. {item['words']}\n"
                else:
                    full_text += f"{item['index']}. {item['question_text']}\n"

            if is_single_reply and not is_writing and len(items) == 1:
                item = items[0]
                return Question(
                    number=item['index'],
                    text=full_text,
                    q_type=QuestionType.TEXT,
                    element=container,
                    inputs=[item['input']],
                    banked_blanks=[item],
                    directions=effective_directions,
                )

            return Question(
                number=question_number,
                text=full_text,
                q_type=QuestionType.TEXT,
                element=container,
                inputs=[item['input'] for item in items],
                banked_blanks=items,
                directions=effective_directions,
            )

        except Exception as e:
            error_msg = str(e)
            print(f"      TextInputStrategy解析失败: {error_msg[:100]}")
            logger.error(f"详细错误: {error_msg}", exc_info=True)
            return None

    def _check_is_writing_by_material(self, container=None, driver=None) -> bool:
        material_text = self._extract_material_text(container, driver)
        if material_text:
            material_lower = material_text.lower()
            return any(kw in material_lower for kw in self.WRITING_KEYWORDS)
        return False

    def _extract_material_text(self, container=None, driver=None) -> str:
        material_text = ""
        try:
            if container:
                try:
                    material = container.find_element(By.CSS_SELECTOR, '.layout-material-container')
                    material_text = material.text.strip()
                except:
                    pass
            if not material_text and driver:
                try:
                    material = driver.find_element(By.CSS_SELECTOR, '.layout-material-container')
                    material_text = material.text.strip()
                except:
                    pass
        except:
            pass
        return material_text


class ListeningFillInStrategy(QuestionParserStrategy):
    """音视频填空题解析策略（仅解析题目，转录由预处理完成）"""

    def can_parse(self, container, driver) -> bool:
        has_blanks = bool(container.find_elements(By.CSS_SELECTOR, '.fe-scoop input'))
        has_option_pool = bool(container.find_elements(By.CSS_SELECTOR, '.option-wrapper, .banked-options'))
        if not has_blanks or has_option_pool:
            return False

        try:
            direction = driver.find_element(By.CSS_SELECTOR, '.layout-direction-container, .abs-direction')
            text = direction.text.lower()
            has_media_hint = any(kw in text for kw in [
                'listen', 'audio', 'hear', 'talk', 'conversation',
                'watch', 'video', 'clip', 'view'
            ])
            has_fill_hint = any(kw in text for kw in [
                'fill in', 'complete', 'blank', 'blanks'
            ])
            return has_media_hint and has_fill_hint
        except:
            return False

    def parse(self, container, driver, question_number: int, directions: str = "") -> Optional[Question]:
        inputs = container.find_elements(By.CSS_SELECTOR, '.fe-scoop input')
        if not inputs:
            return None

        media_label = "视频填空题" if self._is_video_fill_page(directions) else "听力填空题"
        full_text = f"{media_label}（共{len(inputs)}个空）"
        if directions:
            full_text = f"【题目要求】{directions}\n\n{full_text}"

        blank_contexts = []
        for i, inp in enumerate(inputs):
            try:
                scoop = inp.find_element(By.XPATH, './ancestor::span[@class="fe-scoop"]')
                sentence = self._extract_blank_sentence(scoop)
            except:
                sentence = ""
            left_context, right_context = self._split_blank_context(sentence, i + 1)
            blank_contexts.append({
                'index': i,
                'sentence': sentence,
                'left_context': left_context,
                'right_context': right_context,
                'input': inp
            })

        return Question(
            number=question_number,
            text=full_text,
            q_type=QuestionType.LISTENING_FILL_IN,
            element=container,
            inputs=inputs,
            banked_blanks=blank_contexts,
            directions=directions,
        )

    @staticmethod
    def _is_video_fill_page(directions: str) -> bool:
        direction_text = (directions or "").lower()
        return any(kw in direction_text for kw in ['watch', 'video', 'clip', 'view'])

    def _extract_blank_sentence(self, scoop) -> str:
        for xpath in ['./ancestor::td[1]', './ancestor::p[1]', './ancestor::div[1]']:
            try:
                text = scoop.find_element(By.XPATH, xpath).text.strip()
                if text:
                    return text
            except:
                continue
        return ""

    @staticmethod
    def _split_blank_context(sentence: str, blank_number: int) -> Tuple[str, str]:
        if not sentence:
            return "", ""
        patterns = [
            rf'{blank_number}\s*[）).、:：]',
            rf'{blank_number}\s*[_—-]+',
            rf'{blank_number}\s*[）).、:：]?\s*空\s*{blank_number}?\s*[:：]?',
            rf'空\s*{blank_number}\s*[:：]?',
        ]
        for pattern in patterns:
            match = re.search(pattern, sentence)
            if match:
                return sentence[:match.start()].strip(), sentence[match.end():].strip()
        match = re.search(rf'(?<!\d){blank_number}(?!\d)', sentence)
        if match:
            return sentence[:match.start()].strip(), sentence[match.end():].strip()
        return sentence, ""

class FillInStrategy(QuestionParserStrategy):
    """填空题解析策略"""

    FILL_INPUTS = [
        'input.fill-blank--bc-input-DelG1',
        '.fe-scoop input:not([type="hidden"])',
        '.comp-abs-input input',
        '.blankinput',
        'input[type="text"]',
    ]

    def can_parse(self, container, driver) -> bool:
        # 先看空位：搭配填空（un____ la____）也是 .fe-scoop，不能因为页面上有材料就整页放弃
        scoops = container.find_elements(By.CSS_SELECTOR, '.fe-scoop input:not([type="hidden"])')
        has_options = container.find_elements(By.CSS_SELECTOR, '.option-wrapper .option, .banked-options')
        if scoops and not has_options:
            return True

        has_material_container = container.find_elements(
            By.CSS_SELECTOR, '.layout-material-container'
        )
        if has_material_container:
            return False

        has_textarea = container.find_elements(
            By.CSS_SELECTOR, 'textarea.question-textarea-content'
        )
        if has_textarea:
            return False

        inputs = WebDriverHelper.safe_find_elements(driver, self.FILL_INPUTS, container)

        if len(inputs) >= 2:
            return True

        if len(inputs) == 1:
            inp = inputs[0]
            placeholder = inp.get_attribute('placeholder') or ''
            if 'word' in placeholder.lower() or '不少于' in placeholder:
                return False
            return True

        return False

    def parse(self, container, driver, question_number: int, directions: str = "") -> Optional[Question]:
        title_elem = WebDriverHelper.safe_find_element(driver, Selectors.QUESTION_TITLE, container)
        text = title_elem.text.strip() if title_elem else ""
        text = re.sub(r"^\d+[.、)\]]\s*", "", text)

        scoops = container.find_elements(By.CSS_SELECTOR, '.fe-scoop input:not([type="hidden"])')
        if scoops:
            inputs = MatchingStrategy._sort_inputs(scoops)
        else:
            inputs = WebDriverHelper.safe_find_elements(driver, self.FILL_INPUTS, container)
        # 播放器会把其它练习/其它 Tab 的题也留在 DOM 里，必须只取当前可见的空位
        visible_inputs = []
        for inp in inputs:
            try:
                if inp.getClientRects():
                    visible_inputs.append(inp)
            except Exception:
                continue
        if visible_inputs:
            inputs = visible_inputs

        blanks = []
        segments = MatchingStrategy._container_segments(driver, container)
        for index, inp in enumerate(inputs):
            context = MatchingStrategy._text_before_blank(driver, container, inp, segments)
            context = re.sub(r'\s+', ' ', context).strip()
            if not context:
                context = MatchingStrategy._statement_for(inp)
            # 只要空位附近的一小段，避免把整段文章都塞给模型
            context = context[-180:] if len(context) > 180 else context
            blanks.append({
                'index': index,
                'context': context,
                'right_context': (
                    MatchingStrategy._leading_text(inp).get('trailing') or ''
                ).strip(),
                'hint': MatchingStrategy._hint_before(inp),
                'input': inp,
            })

        header = f"填空题（共{len(inputs)}个空）"
        material = self._page_material(container)
        if material:
            header += f"\n【题面/词库】{material}"
        if directions:
            header = f"【题目要求】{directions}\n{header}"

        return Question(
            number=question_number,
            text=header,
            q_type=QuestionType.FILL_IN,
            element=container,
            inputs=inputs,
            banked_blanks=blanks,
            directions=directions,
        )

    @staticmethod
    def _page_material(container, limit: int = 1500) -> str:
        """取当前可见题面（含词库），让模型知道可选的搭配/单词表。"""
        try:
            text = container.parent.execute_script("""
                const root = arguments[0];
                const clone = root.cloneNode(true);
                for (const el of clone.querySelectorAll('input, textarea, .fe-scoop')) { el.remove(); }
                return (clone.textContent || '').replace(/\\s+/g, ' ').trim();
            """, container) or ""
        except Exception:
            text = ""
        return text[-limit:] if len(text) > limit else text


class VideoStrategy(QuestionParserStrategy):
    """纯视频页面检测策略"""

    def can_parse(self, container, driver) -> bool:
        videos = container.find_elements(By.TAG_NAME, 'video')
        # 3.9.63（用户 m00656）：配音/跟读页里也嵌着视频（原声就是视频音轨），但真正的
        # 作答是逐句录音，有麦克风按钮就别按「纯视频页」处理，否则只会播一遍视频就报完成。
        try:
            if container.find_elements(By.CSS_SELECTOR, RECORD_BUTTON_SELECTOR):
                return False
        except Exception:
            pass

        if not videos:
            videos = container.find_elements(By.CSS_SELECTOR,
                                             '.video-js, .video-box, .question-video-player, video')

        if not videos:
            return False

        popup_questions = container.find_elements(By.CSS_SELECTOR,
                                                  '.popupBox .question-common-abs-choice, .questionReplyBox .question-common-abs-choice')

        if popup_questions:
            return False

        has_real_questions = (
                container.find_elements(By.CSS_SELECTOR,
                                        '.question-common-abs-choice:not(.popupBox *), '
                                        '.question-inputbox:not(.popupBox *), '
                                        '.option-wrap:not(.popupBox *), '
                                        '.fe-scoop') or
                container.find_elements(By.CSS_SELECTOR,
                                        'input[type="text"]:not(.ant-input)')
        )

        if has_real_questions:
            return False

        return True

    def parse(self, container, driver, question_number: int, directions: str = "") -> Optional[Question]:
        return Question(
            number=question_number,
            text="视频观看页面",
            q_type=QuestionType.VIDEO,
            element=container
        )


class VocabularyFlashcardStrategy(QuestionParserStrategy):
    """单词闪卡策略"""

    def can_parse(self, container, driver) -> bool:
        flashcard_indicators = [
            '.vocContainer',
            '.vocabulary-flashcard',
            '.flashcard-container',
            '.vocActions',
            '.vocabulary-actions'
        ]

        for indicator in flashcard_indicators:
            if container.find_elements(By.CSS_SELECTOR, indicator):
                has_choice = container.find_elements(By.CSS_SELECTOR, '.option-wrap, .question-common-abs-choice')
                if not has_choice:
                    return True

        return False

    def parse(self, container, driver, question_number: int, direction: str = "") -> Optional[Question]:
        return Question(
            number=question_number,
            text="单词闪卡",
            q_type=QuestionType.VOCABULARY_FLASHCARD,
            element=container
        )


class DropdownSelectStrategy(QuestionParserStrategy):
    """下拉选择填空题解析策略（旧播放器 select + course-v2 antd 自绘下拉）"""

    # course-v2 播放器（_explorationpc_default）用的是 antd 自绘下拉：
    #
    #   span.scoop-select-wrapper
    #     div[style*="visibility:hidden"] > i > p          候选清单（真值）
    #     span.ant-dropdown-trigger.user-answer.empty      未选 / selected 已选
    #     div.ant-dropdown ... ul > li.select-option       展开后的选项行
    #
    # 两个坑：
    #   1. 候选在 visibility:hidden 的容器里，Selenium 的 .text 对隐藏元素恒返回
    #      空串，只能走 textContent；
    #   2. 空位所在段落拿不到「带空位的句子」——直接取 .text 会把「点击选择」和
    #      候选原文全混进来（实测 'shaped likedecorated with点击选择...'），
    #      模型看到的就是一坨，只能回「无法确定」。必须克隆父段、把每个空位
    #      替换成 __N__ 占位再取文本。
    SCOOP_OPTIONS_JS = r"""
        const root = arguments[0];
        if (!root) return [];
        const norm = t => (t || '').replace(/\s+/g, ' ').trim();
        const out = [];
        root.querySelectorAll('div[style*="visibility"] i, div[style*="visibility"] p, li.select-option')
            .forEach(el => {
                const t = norm(el.textContent);
                if (t && out.indexOf(t) < 0) out.push(t);
            });
        return out;
    """

    SCOOP_CONTEXT_JS = r"""
        const wrapper = arguments[0];
        if (!wrapper) return '';
        const host = wrapper.closest('p') || wrapper.closest('.component-htmlview')
                     || wrapper.closest('.item');
        if (!host) return '';
        const clone = host.cloneNode(true);
        let n = 0;
        clone.querySelectorAll('.scoop-select-wrapper').forEach(el => {
            n += 1;
            const mark = document.createElement('span');
            mark.textContent = ' __' + n + '__ ';
            if (el.parentNode) el.parentNode.replaceChild(mark, el);
        });
        // 每句是独立 div，textContent 直接拼会得到 'faces.2. We will'，
        // 块级元素后面补一个空格，模型才知道这是两句。
        clone.querySelectorAll('div, p, li, br').forEach(el => {
            if (el.parentNode) el.parentNode.insertBefore(document.createTextNode(' '), el.nextSibling);
        });
        return (clone.textContent || '').replace(/\s+/g, ' ').trim();
    """

    def can_parse(self, container, driver) -> bool:
        selects = container.find_elements(By.CSS_SELECTOR, '.scoop-select-wrapper, select, .ant-dropdown-trigger')
        return bool(selects)

    @staticmethod
    def _scoop_options(driver, elem) -> List[str]:
        try:
            found = driver.execute_script(DropdownSelectStrategy.SCOOP_OPTIONS_JS, elem) or []
        except Exception:
            return []
        out = []
        for text in found:
            text = re.sub(r'\s+', ' ', str(text or '')).strip()
            if text and text not in out:
                out.append(text)
        return out

    @staticmethod
    def _scoop_context(driver, elem) -> str:
        try:
            text = driver.execute_script(DropdownSelectStrategy.SCOOP_CONTEXT_JS, elem) or ''
        except Exception:
            return ''
        return re.sub(r'\s+', ' ', str(text)).strip()

    def parse(self, container, driver, question_number: int, directions: str = "") -> Optional[Question]:
        blanks = []
        select_elements = container.find_elements(By.CSS_SELECTOR, '.scoop-select-wrapper')

        for i, elem in enumerate(select_elements):
            options = self._scoop_options(driver, elem)
            scoop_mode = bool(options)

            context = self._scoop_context(driver, elem) if scoop_mode else ""
            if not context:
                try:
                    context_elem = elem.find_element(By.XPATH, './ancestor::li')
                    context = context_elem.text.strip()
                except Exception:
                    pass

            if not options:
                try:
                    hidden_div = elem.find_element(By.CSS_SELECTOR, 'div[style*="visibility: hidden"]')
                    option_elems = hidden_div.find_elements(By.TAG_NAME, 'i')
                    for opt in option_elems:
                        text = opt.text.strip()
                        if text and text not in options:
                            options.append(text)
                except Exception:
                    try:
                        select = elem.find_element(By.TAG_NAME, 'select')
                        option_elems = select.find_elements(By.TAG_NAME, 'option')
                        for opt in option_elems:
                            text = opt.text.strip()
                            if text and text not in ['', '点击选择']:
                                options.append(text)
                    except Exception:
                        pass

            blanks.append({
                'index': i,
                'context': context,
                'element': elem,
                'options': options,
                # scoop = course-v2 的 antd 自绘下拉，填答要派发合成鼠标事件；
                # native = 老播放器的原生 select，走原来的 ActionChains 路径。
                'mode': 'scoop' if scoop_mode else 'native',
            })

        title_elem = WebDriverHelper.safe_find_element(driver, Selectors.QUESTION_TITLE, container)
        text = title_elem.text.strip() if title_elem else "下拉选择填空"
        if directions:
            text = directions + text
        return Question(
            number=question_number,
            text=text,
            q_type=QuestionType.DROPDOWN_SELECT,
            element=container,
            banked_blanks=blanks,
            banked_options=list(set(opt for b in blanks for opt in b['options']))
        )


class ParagraphMatchingStrategy(QuestionParserStrategy):
    """段落信息匹配题（Skimming and scanning）：读字母段落，给陈述填段落字母。

    DOM（Section B Extensive reading / Skimming and scanning）：
      .layout-material-container .component-htmlview ol[upper-alpha] > li  → 段落
      .question-common-abs-textmatch .input-wrapper
          > input.textbox                       → 每题一个字母输入框
          > .component-htmlview p              → 陈述文本

    FillInStrategy 见到 .layout-material-container 会直接放弃；MatchingStrategy
    只认 .fe-scoop + A-F 人物题；两者都覆盖不到本结构，必须单独识别。
    段落字母由 CSS `list-style-type: upper-alpha` 生成、不在 textContent 里，
    所以要按 <li> 顺序补上 A./B./… 前缀，字母池随段落数动态生成。
    """

    REPLY_SELECTOR = '.question-common-abs-textmatch .input-wrapper'
    INPUT_SELECTOR = REPLY_SELECTOR + ' input.textbox'

    def can_parse(self, container, driver) -> bool:
        return len(container.find_elements(
            By.CSS_SELECTOR, self.INPUT_SELECTOR)) >= 2

    @staticmethod
    def _paragraph_material(driver, container) -> Dict:
        try:
            raw = driver.execute_script("""
                var root = arguments[0];
                var scope = root.querySelector('.layout-material-container') || root;
                var out = [], letters = [];
                var title = scope.querySelector('.component-htmlview > p');
                if (title) out.push((title.innerText || title.textContent || '').trim());
                var ol = scope.querySelector('ol');
                if (ol) {
                    var lis = [].filter.call(ol.children, function (n) {
                        return n.tagName === 'LI';
                    });
                    for (var i = 0; i < lis.length; i++) {
                        var L = String.fromCharCode(65 + i);
                        letters.push(L);
                        out.push(L + '. ' + (lis[i].innerText || lis[i].textContent || '').trim());
                    }
                }
                if (!out.length) out.push((scope.innerText || scope.textContent || '').trim());
                return {text: out.join('\\n'), letters: letters};
            """, container)
            if not isinstance(raw, dict):
                return {'text': '', 'letters': []}
            text = re.sub(r'\n{3,}', '\n\n', raw.get('text') or '').strip()
            return {'text': text, 'letters': raw.get('letters') or []}
        except Exception:
            return {'text': '', 'letters': []}

    @staticmethod
    def _statements(driver, container) -> List[str]:
        try:
            raw = driver.execute_script("""
                var root = arguments[0];
                return [].map.call(
                    root.querySelectorAll('.question-common-abs-textmatch .input-wrapper'),
                    function (w) {
                        var p = w.querySelector('.component-htmlview');
                        return p ? (p.innerText || p.textContent || '').trim() : '';
                    });
            """, container) or []
        except Exception:
            return []
        return [re.sub(r'\s+', ' ', str(s)).strip() for s in raw]

    def parse(self, container, driver, question_number: int, directions: str = "") -> Optional[Question]:
        inputs = container.find_elements(By.CSS_SELECTOR, self.INPUT_SELECTOR)
        statements = self._statements(driver, container)
        if len(statements) < len(inputs):
            statements += [''] * (len(inputs) - len(statements))
        material = self._paragraph_material(driver, container)
        text = material.get('text') or ''
        if directions:
            text = '【题目要求】' + directions + '\n' + text
        return Question(
            number=question_number,
            text=text,
            q_type=QuestionType.PARAGRAPH_MATCH,
            element=container,
            inputs=inputs,
            banked_options=material.get('letters') or [],
            banked_blanks=[{'index': i, 'statement': s}
                           for i, s in enumerate(statements[:len(inputs)])],
            directions=directions,
        )


class MatchingStrategy(QuestionParserStrategy):
    """人物 A-F ↔ 陈述 的匹配题。

    典型题面（视听说 Watching street interviews - Exercise 3）：
      Directions: ... match the people to the answers. Filling the blanks with A-F.
      A B C D E F（照片）
      1. the environment ___  2. poverty ___ ...
    这类题每个空只填一个字母，旧版会把它们当成听力填空让模型写单词，必然 0 分。
    """

    MATCH_DIRECTION = re.compile(
        r'match\s+the\s+(?:people|persons?|speakers?|statements?|answers?)'
        r'|fill(?:ing)?\s+(?:in\s+)?the\s+blanks?\s+with\s+(?:the\s+)?(?:letters?\s+)?'
        r'(?:[A-Z]\s*[-–—~]\s*[A-Z])'
        r'|choose\s+the\s+correct\s+letter',
        re.I)

    @classmethod
    def is_matching_direction(cls, directions: str) -> bool:
        return bool(cls.MATCH_DIRECTION.search(directions or ""))

    @staticmethod
    def _page_direction(driver) -> str:
        for selector in (
                '.layout-direction-container .component-htmlview',
                '.layout-direction-container',
                '.abs-direction .content',
                '.abs-direction'):
            try:
                text = driver.find_element(By.CSS_SELECTOR, selector).text.strip()
                if text:
                    return text
            except Exception:
                continue
        return ""

    def can_parse(self, container, driver) -> bool:
        blanks = container.find_elements(By.CSS_SELECTOR, '.fe-scoop input')
        if len(blanks) < 2:
            return False
        return self.is_matching_direction(self._page_direction(driver))

    def parse(self, container, driver, question_number: int, directions: str = "") -> Optional[Question]:
        inputs = container.find_elements(By.CSS_SELECTOR, '.fe-scoop input')
        inputs = self._sort_inputs(inputs)

        segments = self._container_segments(driver, container)
        numbered = []
        for item in segments:
            text = re.sub(r'\s+', ' ', (item.get('text') or '')).strip()
            if re.match(r'^\d{1,2}\s*[.、)]', text):
                numbered.append(self._clean_statement(text))

        statements = []
        for index, inp in enumerate(inputs):
            hint = GenericReplyStrategy._hint_before(inp)
            if len(numbered) == len(inputs):
                statement = numbered[index]
            else:
                raw = self._text_before_blank(driver, container, inp, segments)
                statement = self._clean_statement(re.sub(r'\s+', ' ', raw))
            if not statement:
                statement = self._clean_statement(re.sub(r'\s+', ' ', self._statement_for(inp)))
            statements.append({
                'index': index,
                'statement': statement,
                'hint': hint,
                'input': inp,
            })

        letters = self._option_letters(container)
        if not letters:
            letters = [chr(65 + i) for i in range(min(8, max(2, len(inputs))))]

        text_lines = ["【匹配题】把陈述与人物字母对应起来，每个空只填一个字母。"]
        if directions:
            text_lines.append(f"题目要求：{directions}")
        text_lines.append(f"可选字母：{' / '.join(letters)}")
        text_lines.append("陈述：")
        for item in statements:
            text_lines.append(f"  {item['index'] + 1}. {item['statement']}")

        return Question(
            number=question_number,
            text="\n".join(text_lines),
            q_type=QuestionType.MATCHING,
            element=container,
            inputs=inputs,
            banked_blanks=statements,
            banked_options=letters,
            options=[Option(letter=letter, text="", element=None) for letter in letters],
            directions=directions,
        )

    @staticmethod
    def _clean_statement(segment: str) -> str:
        """把「A B C D E F 1. the environment」清成「1. the environment」。"""
        text = (segment or "").strip()
        if not text:
            return ""
        # 去掉开头的人物字母行
        text = re.sub(r'^(?:[A-H]\s*){2,}', '', text).strip()
        # 只保留最后一小节（避免把前面几题重复带进来）
        parts = re.split(r'(?=(?<!\d)\d{1,2}\s*[.、)]\s)', text)
        parts = [p.strip() for p in parts if p.strip()]
        if parts:
            text = parts[-1]
        return text[-200:]

    @staticmethod
    def _sort_inputs(inputs: List[Any]) -> List[Any]:
        def key(inp):
            try:
                scoop = inp.find_element(By.XPATH, './ancestor::span[contains(@class, "fe-scoop")][1]')
                return int(scoop.get_attribute('data-scoop-index') or 0)
            except Exception:
                return 0

        ordered = list(inputs)
        try:
            ordered.sort(key=key)
        except Exception:
            pass
        return ordered

    @staticmethod
    def _statement_for(inp) -> str:
        for xpath in ('./ancestor::td[1]', './ancestor::p[1]', './ancestor::li[1]', './ancestor::div[1]'):
            try:
                node = inp.find_element(By.XPATH, xpath)
                text = MatchingStrategy._node_text_without_input(node)
                if text:
                    return text
            except Exception:
                continue
        return ""

    @staticmethod
    def _container_segments(driver, container) -> List[str]:
        """按空位切分整段题面，返回每空前面那段文字（不含空位本身的输入框）。"""
        try:
            return driver.execute_script("""
                const root = arguments[0];
                const out = [];
                let buf = '';
                const walk = (n) => {
                  for (const child of n.childNodes) {
                    if (child.nodeType === 3) { buf += child.textContent; continue; }
                    if (child.nodeType !== 1) continue;
                    if (child.tagName === 'INPUT') { continue; }
                    if (child.classList && child.classList.contains('fe-scoop')) {
                      const idx = child.getAttribute('data-scoop-index');
                      out.push({text: buf, idx: idx === null ? null : Number(idx)});
                      buf = '';
                      continue;
                    }
                    walk(child);
                  }
                };
                walk(root);
                out.push({text: buf, idx: null});
                return out;
            """, container) or []
        except Exception:
            return []

    @staticmethod
    def _text_before_blank(driver, container, inp, segments=None) -> str:
        """按 data-scoop-index 找回「本空前面那段文字」。"""
        segments = segments if segments is not None else MatchingStrategy._container_segments(driver, container)
        if not segments or not isinstance(segments[0], dict):
            return ""
        try:
            scoop = inp.find_element(By.XPATH, './ancestor::span[contains(@class, "fe-scoop")][1]')
            index = int(scoop.get_attribute('data-scoop-index') or 0)
        except Exception:
            return ""
        for item in segments:
            if item.get('idx') == index:
                return (item.get('text') or '').strip()
        return ""

    @staticmethod
    def _leading_text(inp) -> Dict[str, str]:
        try:
            return inp.parent.execute_script("""
                const input = arguments[0];
                const scoop = input.closest('.fe-scoop');
                if (!scoop) return {leading: '', hint: ''};
                let node = scoop.previousSibling, out = '';
                for (let guard = 0; guard < 12 && node; guard++) {
                  if (node.nodeType === 1 && node.querySelector && node.querySelector('.fe-scoop')) break;
                  out = (node.textContent || '') + out;
                  if (node.nodeType === 1 && /^(P|DIV|TD|LI|TR|TABLE|SECTION)$/.test(node.tagName)) break;
                  node = node.previousSibling;
                }
                const rawTail = out;
                out = out.replace(/\\s+/g, ' ').trim();
                // 只有「紧贴空位、结尾没有空白」的 1-4 个字母才算教材给的首字母提示
                // （un____ / f____）；「in a ____」里的 a 只是普通单词
                let hint = '';
                const m = rawTail.match(/([A-Za-z]{1,4})$/);
                if (m && !/\\s$/.test(rawTail)) {
                  hint = m[1];
                  out = out.slice(0, out.length - hint.length).trim();
                }
                // 空位后面的文字也要给模型：un____ la____ 这种要看到后半句才知道填什么
                let next = scoop.nextSibling, after = '';
                for (let guard = 0; guard < 8 && next; guard++) {
                  if (next.nodeType === 1 && next.querySelector && next.querySelector('.fe-scoop')) break;
                  after += (next.textContent || '');
                  if (next.nodeType === 1 && /^(P|DIV|TD|LI|TR|TABLE|SECTION)$/.test(next.tagName)) break;
                  next = next.nextSibling;
                }
                after = after.replace(/\\s+/g, ' ').trim();
                return {leading: out, hint: hint, trailing: after.slice(0, 90)};
            """, inp) or {}
        except Exception:
            return {}

    @staticmethod
    def _hint_before(inp) -> str:
        """空位前面紧挨着的首字母提示（un____ → 'un'）。"""
        try:
            hint = (MatchingStrategy._leading_text(inp).get('hint') or '').strip()
        except Exception:
            return ""
        return hint if looks_like_given_prefix(hint) else ""

    @staticmethod
    def _node_text_without_input(node) -> str:
        try:
            text = node.parent.execute_script("""
                const node = arguments[0];
                const clone = node.cloneNode(true);
                for (const el of clone.querySelectorAll('input, .fe-scoop')) { el.remove(); }
                // 脱离文档的克隆节点没有 layout，innerText 会是空串，必须用 textContent
                return (clone.textContent || '').replace(/\\s+/g, ' ').trim();
            """, node)
        except Exception:
            text = ''
        if not text:
            try:
                text = re.sub(r'\s+', ' ', (node.text or '')).strip()
            except Exception:
                text = ''
        return text

    @staticmethod
    def _option_letters(container) -> List[str]:
        letters = []
        try:
            cells = container.find_elements(By.CSS_SELECTOR, 'td, .caption')
        except Exception:
            cells = []
        for cell in cells:
            try:
                text = (cell.text or '').strip()
            except Exception:
                continue
            if re.fullmatch(r'[A-H]', text) and text not in letters:
                letters.append(text)
        if letters:
            return sorted(letters)
        # 兜底：从 A B C D E F 这类纯字母单元格拿不到时，用题面里出现的字母
        try:
            body = (container.text or '')
        except Exception:
            body = ''
        found = re.findall(r'\b([A-H])\b', body)
        unique = sorted(set(found))
        return unique if len(unique) >= 2 else []


class ChecklistStrategy(QuestionParserStrategy):
    """Wrapping up 自评清单（Got it 列表）。"""

    def can_parse(self, container, driver) -> bool:
        text = ""
        try:
            text = (container.text or '').lower()
        except Exception:
            return False
        if 'got it' not in text:
            return False
        has_table = bool(container.find_elements(By.CSS_SELECTOR, 'table, .ant-table-tbody'))
        has_icons = bool(container.find_elements(By.CSS_SELECTOR, '.anticon-border, [aria-label="border"]'))
        return has_table and has_icons

    def parse(self, container, driver, question_number: int, directions: str = "") -> Optional[Question]:
        rows = []
        try:
            for row in container.find_elements(By.CSS_SELECTOR, 'tr.ant-table-row'):
                if 'category-name' in (row.get_attribute('class') or ''):
                    continue
                try:
                    text = row.find_element(By.CSS_SELECTOR, '.content-text').text.strip()
                except Exception:
                    continue
                try:
                    icon = row.find_element(By.CSS_SELECTOR, 'td:nth-child(2) .anticon')
                except Exception:
                    continue
                if text:
                    rows.append({'word': text, 'element': icon})
        except Exception:
            rows = []

        if not rows:
            return None

        return Question(
            number=question_number,
            text=f"自我评估清单（共{len(rows)}项，全部标记 Got it）",
            q_type=QuestionType.SELF_CHECK,
            element=container,
            banked_blanks=rows,
            directions=directions,
        )


class GenericReplyStrategy(QuestionParserStrategy):
    """兜底策略：任何带 textarea / 填空输入的容器都不再被整页放弃。

    用于翻译、总结、搭配填空这类结构各异但本质简单的页面：
      - textarea → TEXT（翻译方向会保留原文段落给模型）
      - scoop 输入 → FILL_IN（带首字母提示）
    """

    def can_parse(self, container, driver) -> bool:
        return bool(self._textareas(container)) or bool(self._scoop_inputs(container))

    def parse(self, container, driver, question_number: int, directions: str = "") -> Optional[Question]:
        textareas = self._textareas(container)
        if textareas:
            material = self._material_text(container, textareas[0])
            lines = []
            if directions:
                lines.append(f"【题目要求】{directions}")
            if material:
                lines.append(f"【原文/材料】{material}")
            if re.search(r'translat|翻译', directions or '', re.I):
                lines.append("请把上面的原文完整翻译成中文，只输出译文。")
            elif re.search(r'summari|总结|概括|main idea|general idea', directions or '', re.I):
                lines.append("请根据视频/音频内容用英文写 3-4 句总结，直接输出正文。")
            question = Question(
                number=question_number,
                text="\n\n".join(lines) or "请完成本页作答",
                q_type=QuestionType.TEXT,
                element=container,
                inputs=textareas,
                directions=directions,
            )
            return question

        inputs = self._scoop_inputs(container)
        if not inputs:
            return None
        blanks = []
        for index, inp in enumerate(inputs):
            blanks.append({
                'index': index,
                'context': MatchingStrategy._statement_for(inp),
                'hint': self._hint_before(inp),
                'input': inp,
            })
        return Question(
            number=question_number,
            text=f"填空题（共{len(inputs)}个空）",
            q_type=QuestionType.FILL_IN,
            element=container,
            inputs=inputs,
            banked_blanks=blanks,
            directions=directions,
        )

    @staticmethod
    def _textareas(container) -> List[Any]:
        found = []
        try:
            for area in container.find_elements(By.CSS_SELECTOR, 'textarea'):
                try:
                    if area.is_displayed():
                        found.append(area)
                except Exception:
                    continue
        except Exception:
            return []
        return found

    @staticmethod
    def _scoop_inputs(container) -> List[Any]:
        try:
            return MatchingStrategy._sort_inputs(
                container.find_elements(By.CSS_SELECTOR, '.fe-scoop input'))
        except Exception:
            return []

    @staticmethod
    def _material_text(container, textarea) -> str:
        for selector in ('.question-inputbox-header', '.layout-material-container',
                         '.question-common-abs-material', '.text-material-wrapper'):
            try:
                node = container.find_element(By.CSS_SELECTOR, selector)
                text = (node.text or '').strip()
                if len(text) > 20:
                    return text
            except Exception:
                continue
        try:
            raw = (container.text or '').strip()[:2000]
        except Exception:
            return ""
        # 去掉播放器控件文字，只留下真正有信息量的内容
        noise = ['倍速', 'Words & tips', 'Words &amp; tips', '播放', '暂停']
        lines = []
        for line in raw.splitlines():
            item = line.strip()
            if not item:
                continue
            if re.fullmatch(r'[\d:：/\s]+', item):
                continue
            if any(token in item for token in noise):
                continue
            lines.append(item)
        text = ' '.join(lines).strip()
        return text if len(text) > 20 else ""

    @staticmethod
    def _hint_before(inp) -> str:
        """抓空位前面紧挨着的首字母提示（如 un____ la____ 里的 un / la）。"""
        return MatchingStrategy._hint_before(inp)


class PromptBuilder:
    """Prompt构建器"""

    def __init__(self, ai_client, vocab_store: Optional["VocabularyStore"] = None):
        self.ai_client = ai_client
        self.vocab_store = vocab_store

    def build(self, questions: List[Question], global_directions: str = "") -> str:
        lines = []

        if len(self.ai_client.accumulated_passages) > 1:
            lines.append(f"【注意】本章节共有 {len(self.ai_client.accumulated_passages)} 份材料/音频转写，请根据问题判断使用哪份。")
            lines.append("")

        effective_directions = global_directions
        if not effective_directions and questions:
            effective_directions = questions[0].directions

        if effective_directions:
            lines.append(f"【题目指示】{effective_directions}")
            lines.append("")

        lines.extend(self._vocabulary_block(questions))

        type_counts = {}
        for q in questions:
            type_counts[q.q_type] = type_counts.get(q.q_type, 0) + 1

        if QuestionType.VOCABULARY_TEST in type_counts:
            lines.extend(self._vocabulary_test_hints())

        if QuestionType.BANKED_CLOZE in type_counts:
            lines.extend(self._banked_cloze_hints())

        for q in questions:
            builder_method = self._get_builder_method(q.q_type)
            lines.extend(builder_method(q))

        lines.extend(self._format_instructions(type_counts, questions))

        return '\n'.join(lines)

    def _needs_vocabulary(self, questions: List[Question]) -> bool:
        """题干里有中文括注、或要写口语稿时才需要把 Vocabulary 对照表塞给模型。"""
        for q in questions:
            if q.q_type == QuestionType.RECORD:
                return True
            if q.q_type in (QuestionType.FILL_IN, QuestionType.TEXT,
                            QuestionType.BANKED_CLOZE, QuestionType.MY_VOICE_TEXT):
                if extract_cjk_hints(q.text or '') or CJK_CHAR_PATTERN.search(q.text or ''):
                    return True
        return False

    def _vocabulary_block(self, questions: List[Question]) -> List[str]:
        """把 Vocabulary 页收来的中英对照塞进上下文，并要求优先复用。"""
        if not self.vocab_store or not len(self.vocab_store):
            return []
        if not self._needs_vocabulary(questions):
            return []
        lines = ["【Vocabulary 对照表（来自本单元 Vocabulary 页，填空/口语稿的用词以它为准）】"]
        lines.extend(self.vocab_store.prompt_lines())
        lines.append("【要求】中文括注的空位若在下表里出现，用词必须取自表里的英文写法，不要自己意译或换同义词。")
        lines.append("【词形】词形由你按句子语法判断——该用 -ing / -ed / 复数 / 首字母大写时就改，"
                     "但词干必须与表里一致；改完要保证整句读起来通顺。")
        lines.append("")
        return lines

    def _vocabulary_test_hints(self) -> List[str]:
        return [
            "【重要提示】这是词汇测试题，包含以下类型：",
            "- 类型A（英文→中文）：题干是英文单词，选项是中文释义",
            "- 类型B（中文→英文）：题干是中文释义，选项是英文单词",
            "- 类型C（语境填空）：题干是英文句子，选项是单词填入",
            "请仔细分析每道题的具体类型，选择最准确的答案。\n"
        ]

    def _banked_cloze_hints(self) -> List[str]:
        return [
            "【重要提示】这是选词填空题，请从给定的单词列表中选择最合适的填入空白处。\n",
            "【格式要求】只需返回答案本身，不要添加括号注释、不要解释、不要变形说明！"
        ]

    def _get_builder_method(self, q_type: QuestionType) -> Callable[[Question], List[str]]:
        builders = {
            QuestionType.VOCABULARY_TEST: self._build_vocab_test,
            QuestionType.BANKED_CLOZE: self._build_banked_cloze,
            QuestionType.DROPDOWN_SELECT: self._build_dropdown_select,
            QuestionType.SINGLE_CHOICE: self._build_single_choice,
            QuestionType.MULTIPLE_CHOICE: self._build_multiple_choice,
            QuestionType.TRUE_FALSE: self._build_true_false,
            QuestionType.SORTING: self._build_sorting,
            QuestionType.FILL_IN: self._build_fill_in,
            QuestionType.TEXT: self._build_text,
            QuestionType.MY_VOICE_TEXT: self._build_my_voice_text,
            QuestionType.VIDEO: lambda q: [],
            QuestionType.VOCABULARY_FLASHCARD: lambda q: [],
            QuestionType.LISTENING_FILL_IN: self._build_listening_fill_in,
            QuestionType.LISTENING_CHOICE: self._build_listening_choice,
            QuestionType.VIDEO_CHOICE: self._build_video_choice,
            QuestionType.MATCHING: self._build_matching,
            QuestionType.LINK_MATCH: self._build_link_match,
            QuestionType.PARAGRAPH_MATCH: self._build_paragraph_match,
            QuestionType.EVALUATION: self._build_evaluation,
        }
        return builders.get(q_type, self._build_unknown)

    def _build_link_match(self, q: Question) -> List[str]:
        prompts = [item for item in q.link_items if item.get('side') == 'right']
        lines = [
            f"{q.number}. 【连线匹配】把每个提示和它对应的选项连起来",
            "   提示:",
        ]
        for index, item in enumerate(prompts):
            label = PublishQuestionParser._link_label(item.get('text', ''), number=True)
            lines.append(f"     {index + 1}. {label}")
        lines.append("   选项:")
        for opt in q.options:
            lines.append(f"     {opt.letter}. {opt.text}")
        lines.extend([
            "   请判断每个提示对应哪个选项（同一选项不应重复使用），",
            f"   只返回 {{提示序号}}.{{选项字母}}，例如 1.D 2.C 3.A 4.B（共 {len(prompts)} 组）",
            "",
        ])
        return lines

    def _build_paragraph_match(self, q: Question) -> List[str]:
        letters = q.banked_options or list("ABCDEFGHIJKLMNO")
        lines = [
            f"{q.number}. 【段落信息匹配】阅读带字母的段落，判断每条陈述出自哪一段",
            f"   可选段落字母: {' '.join(letters)}",
            "   【阅读材料】",
            (q.text or "")[:12000],
            "",
            "   【陈述】",
        ]
        for item in q.banked_blanks:
            lines.append(f"   {item['index'] + 1}. {item.get('statement', '')}")
        lines.extend([
            "",
            "   要求：每条陈述只填一个段落字母，不要写单词或句子；同一个段落可以被多条陈述重复选用。",
            f"   只返回 空号.字母，例如 1.{letters[0]} 2.{letters[-1]}（共 {len(q.banked_blanks)} 个空）",
            "",
        ])
        return lines

    def _build_matching(self, q: Question) -> List[str]:
        letters = q.banked_options or [opt.letter for opt in q.options]
        lines = [
            f"{q.number}. 【匹配题】把陈述和人物字母配对",
            "   本题的空里只需要填一个字母，不要写单词或句子。",
            f"   可选字母: {' / '.join(letters)}",
        ]
        for item in q.banked_blanks:
            lines.append(f"   空{item['index'] + 1}: {item.get('statement', '')}")
        lines.extend([
            "   请根据音频/视频转写判断每个人说了哪一句，",
            f"   只返回 {{空号}}.{{字母}}，例如 1.A 2.C（共 {len(q.banked_blanks)} 个空）",
            "   同一个字母可以在不同题里重复使用，但如果人数与陈述数相同则不要重复。",
            "",
        ])
        return lines

    def _build_sorting(self, q: Question) -> List[str]:
        """排序题 / 配图配对题。用户 m00781：emoji 题 0 分。

        真机 2026-11-27：Unit 2 Opening up Exercise 1 是「五条陈述配五个 emoji」，
        平台用拖拽组件渲染，选项只有 <img>、没有文字。旧 prompt 只打印
        '   A. '（文字为空），模型等于什么都没看到，只能瞎猜。
        现在把每条陈述原文 + 每个字母对应的图片一起给出去，并明确要求
        「1.A 2.B … 字母互不相同」—— 实测这个 prompt 五条全对（EBACD）。
        """
        image_options = [opt for opt in q.options if opt.image_url]
        statements = q.sorting_statements or []
        if image_options and statements:
            lines = [
                f"{q.number}. 【配对题】{q.text}",
                "   下面是若干条陈述，以及若干张图片选项。请把每条陈述配到对应的图片上。",
                "   按 空号.字母 作答：第 1 条陈述的空号是 1，第 2 条是 2，依此类推。",
                "",
            ]
            for index, statement in enumerate(statements, 1):
                lines.append(f"   空{index}: {statement}")
            lines.append("")
            lines.append("   图片选项（按顺序随本消息附上，第 i 张对应第 i 个字母）：")
            for opt in q.options:
                label = opt.text.strip() or '（见图）'
                lines.append(f"   {opt.letter}. {label}")
            lines.append("")
            letters = [opt.letter for opt in q.options]
            example = ' '.join(f'{i}.{letter}' for i, letter in enumerate(letters, 1))
            lines.append(f"   要求：只返回 空号.字母，例如 {example}")
            lines.append(f"   （共 {len(statements)} 个空，{len(letters)} 个字母，"
                         f"每个字母只用一次，不要解释）")
            lines.append("")
            return lines
        lines = [
            f"{q.number}. 【排序题】{q.text}",
            "   请根据前面提供的音频/视频转写或材料内容，将以下选项按出现顺序排序。",
        ]
        for opt in q.options:
            lines.append(f"   {opt.letter}. {opt.text}")
        lines.append("")
        lines.append("   要求：只返回排序后的选项字母，格式如：B E A D C F")
        lines.append("")
        return lines

    def sorting_images(self, questions: List[Question]) -> List[str]:
        """配图配对题要随提问发出去的图片地址（按选项字母顺序）。

        只有「有图片选项 + 有陈述」的排序题才需要看图；纯文本排序题返回空，
        提问照旧是纯文本，不额外消耗 token。
        """
        urls = []
        for q in questions:
            if q.q_type != QuestionType.SORTING:
                continue
            if not (q.sorting_statements and any(opt.image_url for opt in q.options)):
                continue
            for opt in q.options:
                if opt.image_url:
                    urls.append(opt.image_url)
        return urls

    def _build_video_choice(self, q: Question) -> List[str]:
        lines = [
            f"{q.number}. 【视频选择题】{q.text}",
            "   请根据前面提供的视频转写内容选择最佳答案。",
        ]
        for opt in q.options:
            lines.append(f"   {opt.letter}. {opt.text}")
        lines.append("")
        return lines

    def _build_listening_choice(self, q: Question) -> List[str]:
        lines = [
            f"{q.number}. 【听力选择题】{q.text}",
            "   请根据前面提供的音频转写内容选择最佳答案。",
        ]
        for opt in q.options:
            lines.append(f"   {opt.letter}. {opt.text}")
        lines.append("")
        return lines

    def _build_listening_fill_in(self, q: Question) -> List[str]:
        media_label = "视频填空题" if any(kw in (q.directions or "").lower() for kw in ['watch', 'video', 'clip', 'view']) else "听力填空题"
        lines = [
            f"{q.number}. 【{media_label}】",
            f"{q.text}",
            "",
            "【答题要求】",
            "1. 这是一个音频/视频理解题，请同时根据转写内容和每个空的左右上下文作答",
            "2. 每空只填写缺失部分，不要重复空格左边或右边已经出现的词",
            "3. 如果左边已有 be going to / I'm going to / we're 等结构，答案要能直接拼进原句并保持语法通顺",
            "4. 不要填整句，不要串用其他空的答案",
            ""
        ]

        for blank in q.banked_blanks:
            lines.append(f"   空{blank['index'] + 1}: {blank['sentence']}")
            if blank.get('left_context') or blank.get('right_context'):
                lines.append(f"      左侧: {blank.get('left_context', '')}")
                lines.append(f"      右侧: {blank.get('right_context', '')}")

        lines.append("")
        return lines

    def _build_vocab_test(self, q: Question) -> List[str]:
        lines = [f"{q.number}. 【词汇题】{q.text}"]
        text_clean = re.sub(r"^\d+[.、)\]]\s*", "", q.text).strip()

        if bool(re.match(r"^[a-zA-Z\-]+$", text_clean)) and len(text_clean) <= 20:
            lines.append("   → 选择该英文单词的正确中文释义")
        elif bool(re.search(r"[\u4e00-\u9fff]", text_clean)):
            lines.append("   → 选择该中文释义对应的正确英文表达")
        elif "_" in text_clean or len(text_clean) > 50:
            lines.append("   → 根据句子语境选择最合适的单词")

        for opt in q.options:
            lines.append(f"   {opt.letter}. {opt.text}")
        lines.append("")
        return lines

    def _build_banked_cloze(self, q: Question) -> List[str]:
        is_phrase = q.is_phrase_mode
        lines = [
            f"{q.number}. 【选词填空】请从以下选项中选择最合适的{'短语' if is_phrase else '单词'}填入空白处：",
            f"   可选{'短语' if is_phrase else '单词'}: {', '.join(q.banked_options)}",
        ]
        # 整段题面（含词库）对选词填空很关键，模型需要看全文才能确定搭配
        material = ""
        for line in (q.text or "").splitlines():
            if line.startswith("【全文】"):
                material = line[len("【全文】"):].strip()
                break
        if material:
            lines.append(f"   全文: {material[:1800]}")
        lines.append("   注意：题干里的词库一般每个词只能用一次，且必须按语法改变词形。")

        if is_phrase:
            lines.extend([
                "注意：这是短语填空！请填写完整短语（如 'in advance' 而不是 'advance'）。",
                "必要时需要改变短语的形式（如时态、单复数等）。",
            ])
        else:
            lines.extend([
                " 注意：必要时需要改变单词形式（如时态、单复数等）。",
            ])

        lines.append("")

        for i, blank in enumerate(q.banked_blanks, 1):
            context = blank['context'][:250] + "..." if len(blank['context']) > 250 else blank['context']
            context = re.sub(r'<[^>]+>', '', context)
            lines.append(f"   空{i}: {context}")

        lines.append("")
        lines.append("   要求：")

        if is_phrase:
            lines.append("1. 必须填写完整短语（不要只填部分）")
            lines.append("2. 按顺序给出答案，格式：1.in advance 2.make the most of ...")
        else:
            lines.append("1. 按顺序给出答案，格式：1.word1 2.word2 ...")

        lines.append("")
        return lines

    def _build_single_choice(self, q: Question) -> List[str]:
        lines = [f"{q.number}. 【单选】{q.text}"]
        for opt in q.options:
            lines.append(f" {opt.letter}. {opt.text}")
        lines.append("")
        return lines

    def _build_multiple_choice(self, q: Question) -> List[str]:
        lines = [f"{q.number}. 【多选】{q.text}", "   （注意：本题有多个正确答案）"]
        for opt in q.options:
            lines.append(f"   {opt.letter}. {opt.text}")
        lines.append("")
        return lines

    def _build_true_false(self, q: Question) -> List[str]:
        lines = [
            f"{q.number}. 【判断】{q.text}",
            "   请根据材料/音频/视频内容判断正误，只回答 T（正确）或 F（错误）。",
            "",
        ]
        return lines

    def _build_fill_in(self, q: Question) -> List[str]:
        lines = [f"{q.number}. 【填空】{q.text}"]
        if len(q.inputs) > 1:
            lines.append(f"   （共 {len(q.inputs)} 个空）")
        if q.banked_options:
            lines.append(f"   可选词: {', '.join(q.banked_options)}")
            lines.append("   （只能从可选词中选择；必要时改变词形：单复数/时态/词性/派生词）")
            lines.append("   （若空位位于句子开头，首字母必须大写，否则会扣分）")
        hints = [b for b in q.banked_blanks if b.get('hint')]
        contexts = [b for b in q.banked_blanks if b.get('context')]

        # 题干用「中文括注」提示词义（Exercise 1 的翻译式填空），按 Vocabulary 对照表逐空对齐。
        # 只提供对照（锚定用词），词形该不该变、怎么变由模型按句子语法判断。
        cjk_hints = blank_cjk_hints(q)
        vocab_hits = []
        if cjk_hints and self.vocab_store:
            for i, hint in enumerate(cjk_hints):
                english = self.vocab_store.lookup(hint)
                if english:
                    vocab_hits.append(f"     空{i + 1}: {hint} → {english}")
        if vocab_hits:
            lines.append("   中文括注对应 Vocabulary 里的原词（用词以它为准）:")
            lines.extend(vocab_hits)
            lines.append("   （词形按句子语法自行判断：该用 -ing / -ed / 复数 / 首字母大写时就改，词干不要换词）")
        elif cjk_hints:
            lines.append("   中文括注提示:")
            lines.extend(f"     空{i + 1}: {hint}" for i, hint in enumerate(cjk_hints))
            lines.append("   （答案是从本单元 Vocabulary 学过的英文表达，请用教材里的固定搭配）")

        if hints:
            lines.append("   已给出的字母（题干已印在输入框外面，答案请给完整单词，程序会自动去掉这部分）:")
            lines.append("   优先使用上下文里 Learning 页出现的搭配原词，不要换成同前缀的其它词。")
            for item in hints:
                line = f"     空{item['index'] + 1}: 已给出 {item['hint']}"
                candidates = item.get('candidates') or []
                if candidates:
                    line += f"；课文里以它开头的词: {', '.join(candidates)}"
                lines.append(line)
        if contexts:
            lines.append("   上下文（只给空位附近的一小段）:")
            for item in contexts:
                line = f"     空{item['index'] + 1}: {item['context'][:140]}"
                right = (item.get('right_context') or '').strip()
                if right:
                    line += f"  ___  {right[:80]}"
                lines.append(line)
        lines.append("")
        return lines

    def _build_text(self, q: Question) -> List[str]:
        lines = [f"{q.number}. 【简答题】{q.text}"]
        if len(q.inputs) > 1:
            lines.append(f"   （共 {len(q.inputs)} 小题）")
        if re.search(r'translat|翻译', q.directions or '', re.I) or '翻译成中文' in (q.text or ''):
            lines.append("   （翻译题：把原文完整翻译成中文，只输出译文，不要保留英文原文）")
        else:
            lines.append("   （请提供简洁准确的回答，如果不是翻译题，那么只用英文回答）")
        lines.append("")
        return lines

    def _build_my_voice_text(self, q: Question) -> List[str]:
        lines = [
            f"{q.number}. 【My voice文字作答】{q.text}",
            "   要求：只输出一段可直接填写到输入框的英文介绍。",
            "   限制：500字符以内，不要说明自己无法录音或上传。",
            "",
        ]
        return lines

    def build_speaking_script(self, q: Question, directions: str = "",
                              target_seconds: float = 90.0) -> str:
        """没有原声的录音题（主观题）用：让模型写一段可以直接朗读的英文口语稿。"""
        target_seconds = float(target_seconds or 90.0)
        words_low = max(60, int(target_seconds * 2.1))
        words_high = max(words_low + 20, int(target_seconds * 2.6))

        lines = [
            "【口语录音题】页面上只有一个计时录音按钮，没有参考答案，需要你自己说一段英文。",
            f"【题目要求】{(q.text or '').strip()[:900]}",
        ]
        if directions and directions.strip() and directions.strip() not in (q.text or ''):
            lines.append(f"【题目指示】{directions.strip()[:400]}")
        if self.vocab_store and len(self.vocab_store):
            lines.append("【本单元 Vocabulary（尽量自然地用上这些表达，不要硬塞）】")
            lines.extend(self.vocab_store.prompt_lines(24))
        lines.extend([
            "【输出要求】",
            "1. 只输出可以直接朗读的英文正文；不要标题、不要 markdown、不要括号说明、不要中文。",
            f"2. 长度约 {words_low}-{words_high} 词，句子短、口语化，适合朗读。",
            "3. 紧扣题目要求组织内容，并结合相关材料给出具体回答。",
        ])
        return "\n".join(lines)

    def _build_evaluation(self, q: Question) -> List[str]:
        """单元自评：只把陈述列出来。评分不由模型决定，程序统一给满星。"""
        return [f"{q.number}. 【自评】{q.text}", "   （本题按 5 星满分作答，无需模型评分）", ""]

    def _build_unknown(self, q: Question) -> List[str]:
        lines = [f"{q.number}. 【题】{q.text}"]
        for opt in q.options:
            lines.append(f"   {opt.letter}. {opt.text}")
        lines.append("")
        return lines

    def _format_instructions(self, type_counts: Dict[QuestionType, int],
                             questions=None) -> List[str]:
        lines = ["-" * 50, "请按以下格式回答："]

        has_single = (
                QuestionType.SINGLE_CHOICE in type_counts or
                QuestionType.VOCABULARY_TEST in type_counts or
                QuestionType.LISTENING_CHOICE in type_counts or
                QuestionType.VIDEO_CHOICE in type_counts
        )
        has_multiple = QuestionType.MULTIPLE_CHOICE in type_counts

        if has_single and not has_multiple:
            lines.append("单选题: 直接返回选项字母，如：A 或 1.A")
            lines.append("注意：每道题只选一个答案！")

        elif has_multiple and not has_single:
            lines.append("多选题: 返回多个字母，如：AB 或 1.AB")
            lines.append("注意：每道题可能有一个或多个正确答案！")

        elif has_single and has_multiple:
            lines.append("混合题型：")
            lines.append("- 单选题: 返回单个字母，如：A")
            lines.append("- 多选题: 返回多个字母，如：AB")
            lines.append("请仔细判断每道题是单选还是多选！")
            lines.append("判断依据：题目明确标注'多选'或有多个正确选项时选多个，否则单选")

        if QuestionType.BANKED_CLOZE in type_counts or QuestionType.DROPDOWN_SELECT in type_counts:
            lines.append("选词/选择填空: 1.word1 2.word2 ...")

        if QuestionType.FILL_IN in type_counts:
            lines.append("填空题: 1.答案1 2.答案2 ...")

        if QuestionType.TRUE_FALSE in type_counts:
            lines.append("判断题: 每题回答 T 或 F，如：1.T 2.F")

        if QuestionType.TEXT in type_counts:
            lines.append("简答题: 1.答案内容...")

        if QuestionType.MY_VOICE_TEXT in type_counts:
            lines.append("My voice文字作答: 1.英文介绍内容（500字符以内）")

        if QuestionType.SORTING in type_counts:
            # 配图配对题（emoji）是按位配字母，必须给「空号.字母」；纯排序题仍是
            # 一串字母。两种都认，但明确写清楚能让模型少犯格式错。
            image_sorting = any(
                any(opt.image_url for opt in q.options) and q.sorting_statements
                for q in (questions or []) if q.q_type == QuestionType.SORTING)
            if image_sorting:
                lines.append("配对题: 按位作答，格式：1.A 2.B 3.C 4.D 5.E（字母不要重复）")
            else:
                lines.append("排序题: 直接返回排序后的字母，如：B E A D C F")

        if QuestionType.MATCHING in type_counts:
            lines.append("匹配题: 每空一个字母，格式：1.B 2.A 3.F（不要写单词）")

        if QuestionType.LINK_MATCH in type_counts:
            lines.append("连线匹配: 提示序号配选项字母，格式：1.D 2.C 3.A 4.B（不要写选项原文）")

        if QuestionType.PARAGRAPH_MATCH in type_counts:
            lines.append("段落信息匹配: 1.H 2.N ...（只填段落字母，同一段可重复）")

        if QuestionType.EVALUATION in type_counts:
            lines.append("自评题: 每题统一给 5 星（满分），如：1.5 2.5")

        # 最后一道选择题后面挂「答案依据 / 解析」会被题号切分当成答案的一部分，
        # 整组判失败重试（2026-11-16 日志里那批 4/5、0/3 全是这个）。
        choice_types = (QuestionType.SINGLE_CHOICE, QuestionType.MULTIPLE_CHOICE,
                        QuestionType.VOCABULARY_TEST, QuestionType.LISTENING_CHOICE,
                        QuestionType.VIDEO_CHOICE, QuestionType.TRUE_FALSE)
        if any(kind in type_counts for kind in choice_types):
            lines.append("【必须遵守】只输出题号+答案，不要写解析、依据、说明或任何解释文字；"
                         "最后一道题答案后面也不要追加任何内容。")
            lines.append("【必须遵守】不要用 markdown 加粗/星号包住答案，直接写字母本身。")

        lines.append("-" * 50)
        return lines

    def _build_dropdown_select(self, q: Question) -> List[str]:
        # course-v3 的下拉填空没有旧版的 banked_blanks（上下文按空位拆好），
        # 题面和空号都在 q.text 里，此时退回填空式提示词，否则模型看不到题目。
        if not q.banked_blanks:
            lines = [f"{q.number}. 【选择填空】{q.text}"]
            total = q.answer_count or len(re.findall(r'\(\d+\)', q.text)) or 1
            lines.append(f"   （共 {total} 个空，按空号 1..{total} 顺序作答）")
            if q.banked_options:
                lines.append(f"   可选选项: {', '.join(q.banked_options)}")
                lines.append("   （只能从选项中选择；必要时按语法改变词形，句首记得大写）")
            lines.append("   要求：按顺序给出答案，格式：1.答案1 2.答案2 ...")
            lines.append("")
            return lines

        # course-v2 的下拉题：每个空位共享一整段题面（空位已替换成 __N__ 占位），
        # 而候选是逐空独立的。旧写法把同一段题面按空重复打印 N 遍、候选却合成
        # 一个大池子，模型分不清哪个词属于哪个空，只会回「无法确定」。
        if any('__' in (blank.get('context') or '') for blank in q.banked_blanks):
            stem = ''
            for blank in q.banked_blanks:
                context = re.sub(r'<[^>]+>', '', blank.get('context') or '')
                if len(context) > len(stem):
                    stem = context
            lines = [
                f"{q.number}. 【选择填空】为下面每个空选一个词：",
                f"   题面: {stem[:400]}",
                "",
            ]
            for i, blank in enumerate(q.banked_blanks, 1):
                options = blank.get('options') or []
                if options:
                    lines.append(f"   空{i} 候选: {', '.join(options)}")
                else:
                    lines.append(f"   空{i} 候选: （同全部可选词）")
            lines.append("")
            lines.append("要求：每空只从它自己的候选里挑一个，原样照抄（含空格，不要改写词形），"
                         "格式：1.word1 2.word2 ...")
            lines.append("")
            return lines

        lines = [
            f"{q.number}. 【选择填空】请从选项中选择合适的词填入空白处：",
            f"   可选选项: {', '.join(q.banked_options)}",
            ""
        ]

        for i, blank in enumerate(q.banked_blanks, 1):
            context = blank['context'][:200] + "..." if len(blank['context']) > 200 else blank['context']
            context = re.sub(r'<[^>]+>', '', context)
            lines.append(f"   空{i}: {context}")

        lines.append("")
        lines.append("要求：按顺序给出答案，格式：1.do 2.make ...")
        lines.append("")
        return lines


class AnswerExecutor:
    """答案执行器 - 执行答案填写"""

    ANSWER_LABEL_PATTERN = r'(?:My voice文字作答|简答题|选词/选择填空|填空题|答案|选词填空|翻译|Answer)'
    NUMBER_PREFIX_PATTERN = r'(?:空\s*)?\d+\s*[.、:：\)\]]|Blank\s*\d+\s*[.、:：\)\]]'

    # 模型习惯在最后一道选择题后面接一段解释。按题号切分时，最后那个题号会把
    # 整段解释一起吞进答案里，字母解析随之失败（日志：「收到: C\n\n答案依据：…」）。
    EXPLANATION_HEAD_RE = re.compile(
        r'^\s*[-*•·>#\.\d]*\s*'
        r'(?:答案依据|简要依据|答案解析|解析要点|解析|依据|答案说明|答案解释|说明|分析|解释|考点|思路'
        r'|explanation|rationale|analysis|note)',
        re.IGNORECASE)

    # 选项被真正选中时，平台会在行/字母上挂这些类名或 aria 属性
    SELECTED_HINTS = ('selected', 'checked', 'active', 'chosen')

    def __init__(self, driver, tts: Optional["TTSEngine"] = None,
                 corpus_provider: Optional[Callable[[], str]] = None,
                 stop_requested: Optional[threading.Event] = None):
        self.driver = driver
        self.tts = tts
        # 词汇跟读卡这类「一张一张录」的流程必须能被打断；旧版逐题流程不用它，
        # 所以给一个永远不置位的默认值，行为与改动前一致。
        self.stop_requested = stop_requested or threading.Event()
        # 排序题校正要读材料原文（P1-8）。这里只存一个无参回调，
        # 执行器本身不认识 ai_client，也就不必为了排序题把整条对话链接进来。
        self.corpus_provider = corpus_provider

    def execute(self, question: Question, answer: str) -> bool:
        executors = {
            QuestionType.SINGLE_CHOICE: self._fill_single_choice,
            QuestionType.LISTENING_CHOICE: self._fill_single_choice,
            QuestionType.VIDEO_CHOICE: self._fill_single_choice,
            QuestionType.VOCABULARY_TEST: self._fill_single_choice,
            QuestionType.MULTIPLE_CHOICE: self._fill_multiple_choice,
            QuestionType.SORTING: self._fill_sorting,
            QuestionType.BANKED_CLOZE: self._fill_banked_cloze,
            QuestionType.DROPDOWN_SELECT: self._fill_dropdown_select,
            QuestionType.FILL_IN: self._fill_fill_in,
            QuestionType.TEXT: self._fill_text,
            QuestionType.MY_VOICE_TEXT: self._fill_text,
            QuestionType.LISTENING_FILL_IN: self._fill_listening_fill_in,
            QuestionType.MATCHING: self._fill_matching,
            QuestionType.PARAGRAPH_MATCH: self._fill_paragraph_match,
            QuestionType.RECORD: self._answer_record,
        }

        executor = executors.get(question.q_type, self._fill_unknown)
        return executor(question, answer)

    def _resolve_choice_letters(self, q: Question, answer: str,
                                single: bool = False) -> List[str]:
        """把模型答案解析成选项字母，逐级放宽，别让一段解释把整题作废。

        日志里那批「收到: C\n\n答案依据：…」和「没有有效的选项组合: **CE**」，
        都是模型在字母后面多写了解释或加了 markdown 强调，严格匹配直接判空。
        """
        valid = [opt.letter for opt in q.options]
        letters = self._parse_choice_letters(answer, valid)
        if letters:
            return letters

        # 前缀字母簇优先：解释里同样会出现 A/B/C/D，用选项原文反查容易被解释带偏
        cluster = self._letters_from_leading_cluster(answer, valid)
        text_hits = self._letters_from_option_text(answer, q)

        if single:
            # 单选只接受唯一字母；簇里给了多个说明答案是模棱两可的，交给选项原文裁决
            if len(cluster) == 1:
                print(f"\t答案带解释/强调，已截取前缀字母: {cluster}")
                return cluster
            if text_hits:
                print(f"\t答案不是字母，已按选项原文反查: {text_hits}")
                return text_hits
            return cluster

        if cluster:
            print(f"\t答案带解释/强调，已截取前缀字母: {cluster}")
            return cluster
        if text_hits:
            print(f"\t答案不是字母，已按选项原文反查: {text_hits}")
            return text_hits
        return []

    # 兜底：有些版本的选项行只听合成鼠标事件，Element.click() 打不动它
    FULL_CLICK_JS = """
        const el = arguments[0];
        if (!el) return false;
        const rect = el.getBoundingClientRect();
        const opt = {bubbles: true, cancelable: true, view: window,
                     clientX: rect.left + rect.width / 2,
                     clientY: rect.top + rect.height / 2};
        ['mousedown', 'mouseup', 'click'].forEach((type) => {
          el.dispatchEvent(new MouseEvent(type, opt));
        });
        return true;
    """

    def _click_once(self, opt: Option) -> bool:
        """只点一次就走：状态不可观测时用它，绝不做多次重试。

        多选题的选项是翻转语义，点偶数次等于没点。以前「四层兜底全打一遍」
        在状态探测失效时就变成了点两次，页面看着像没反应。
        """
        element = opt.element
        attempts = (
            lambda: WebDriverHelper.safe_click(self.driver, element),
            lambda: self.driver.execute_script("arguments[0].click();", element),
            lambda: element.find_element(By.XPATH, './..').click(),
        )
        for attempt in attempts:
            try:
                if attempt() is False:
                    continue
                return True
            except Exception:
                continue
        return False

    def _click_choice_option(self, q: Question, opt: Option, verify: bool = True,
                             target: bool = True) -> bool:
        """把选项点到 target 状态（True=选中，False=取消），并确认真的到了。

        关键约束：多选/单选的选项都是「翻转」语义，同一行点两次等于没点。所以
        换下一种点击方式的前提是**上一种方式确实没生效**（状态一点都没变），
        绝不因为「等太短/状态读不到」就再点一次。以前那版四层兜底就是这么把
        选项点成偶数次、页面看着像「选不上」的。
        """
        letter = (opt.letter or '').upper()

        def state():
            current = self._choice_selected_letters(q)
            if current is None:
                return None
            return letter in current

        def wait_state(want, timeout: float = 1.8):
            """等状态变化：返回 (到位?, 变了?)"""
            deadline = time.time() + timeout
            while True:
                now = state()
                if now is None:
                    return True, True      # 不可观测：交给上层按点击次数判断
                if now == want:
                    return True, True
                if time.time() >= deadline:
                    return False, False
                time.sleep(0.15)

        if not verify:
            # 平台不暴露选中状态：只点一次，绝不重复点击
            return self._click_once(opt)

        if state() is target:
            return True

        element = opt.element
        strategies = (
            ('普通点击', lambda: WebDriverHelper.safe_click(self.driver, element)),
            ('JS 点击', lambda: self.driver.execute_script("arguments[0].click();", element)),
            ('整行点击', lambda: element.find_element(By.XPATH, './..').click()),
            ('合成鼠标事件', lambda: self.driver.execute_script(self.FULL_CLICK_JS, element)),
        )
        for name, action in strategies:
            if state() is target:
                return True
            before = state()
            try:
                action()
            except Exception:
                continue
            hit, moved = wait_state(target)
            if hit:
                if name != '普通点击' and state() is not None:
                    print(f"\t选项 {letter} 普通点击无效，已用{name}命中")
                return True
            if moved or (before is not None and state() != before):
                # 点击生效了但没到目标（比如目标取消结果点成了选中），
                # 再点就是第二次翻转，交给上层重新算差异
                return False
            # 状态完全没动：这种点击方式确实没打中，才允许换下一种
        return False

    def _fill_single_choice(self, q: Question, answer: str) -> bool:
        valid_letters = [opt.letter or chr(65 + idx) for idx, opt in enumerate(q.options)]
        letters = self._resolve_choice_letters(q, answer, single=True)
        if len(letters) != 1:
            print(f"\t单选题需要一个有效选项，收到: {answer!r}")
            return False
        answer_letter = letters[0]

        print(f"\t寻找选项: {answer_letter}")
        print(f"\t可用选项: {[opt.letter for opt in q.options]}")

        target = None
        for opt in q.options:
            if opt.letter.upper() == answer_letter.upper():
                target = opt
                break
        if target is None:
            try:
                idx = ord(answer_letter.upper()) - ord('A')
                if 0 <= idx < len(q.options):
                    target = q.options[idx]
                    print(f"\t通过索引匹配选项 {target.letter}")
            except Exception:
                target = None
        if target is None:
            print(f"\t找不到选项 {answer_letter}，可选: {valid_letters}")
            return False

        print(f"\t点击选项 {target.letter}: {(target.text or '')[:30]}...")
        return self._ensure_single_selected(q, target)

    def _ensure_single_selected(self, q: Question, target: Option) -> bool:
        """把单选/判断题推到「只剩 target 选中」。每一步都先回读再决定要不要点。

        两个坑都在这里收掉：
          1. 以前是「点一次 → 复核 → 不对就再点一次」，第一次其实点上了只是状态
             读慢了，第二次点击就把答案又取消，最终交上去是空；
          2. 有些播放器的单选其实是 checkbox 语义（点 B 不会取消旧的 C），
             只保证 target 选中会留下两个答案，平台判错。
        """
        letter = (target.letter or '').upper()
        stalled = 0
        for _ in range(3):
            current = self._choice_selected_letters(q)
            if current is None:
                # 状态不可观测：只能点一次，绝不重试
                return self._click_choice_option(q, target, verify=False)
            extras = [opt for opt in q.options
                      if opt.letter.upper() in current and opt.letter.upper() != letter]
            for opt in extras:
                self._click_choice_option(q, opt, verify=True, target=False)
            if letter in current and not extras:
                return True
            if letter not in current:
                before = self._choice_selected_letters(q)
                if not self._click_choice_option(q, target, verify=True, target=True):
                    after = self._choice_selected_letters(q)
                    if after is None:
                        return True
                    if after == before:
                        # 四种点击方式都没让页面动一下：别再整轮重试，
                        # 连点十几次只会在延迟生效时把答案点成取消
                        print(f"\t选项 {letter} 点击无响应（状态没变化）")
                        return False
                    # 点击生效了但没到目标：下一轮重读状态再判断
                    continue
            current = self._choice_selected_letters(q)
            if current is None:
                return True
            if letter in current and current == {letter}:
                return True
        state = self._choice_selected_letters(q)
        if state is not None and state == {letter}:
            return True
        print(f"\t选项 {letter} 点完仍未单独选中（当前 {sorted(state) if state else '空'}）")
        return False

    def _fill_multiple_choice(self, q: Question, answer: str) -> bool:
        letters = self._resolve_choice_letters(q, answer)
        if not letters:
            print(f"\t多选题答案没有有效的选项组合: {answer!r}")
            return False
        desired = {letter.upper() for letter in letters}

        # 一轮只求「把每个选项推到目标状态」：点一个就回读一次，绝不批量盲点。
        # 多选题的选项是翻转语义，只要有一次点击被算成两次、或者没有生效而代码
        # 以为生效，最终集合就和目标差一位，整组被判 2/3 后重试三次全废。
        stalled = 0
        for _ in range(3):
            current = self._choice_selected_letters(q)
            if current is None:
                # 平台完全不暴露选中标记：只能按解析快照补，且每个选项只点一次
                snapshot = {opt.letter.upper() for opt in q.options if opt.is_selected}
                for opt in q.options:
                    want = opt.letter.upper() in desired
                    if want == (opt.letter.upper() in snapshot):
                        continue
                    if not self._click_choice_option(q, opt, verify=False):
                        return False
                    opt.is_selected = want
                return True

            pending = [opt for opt in q.options
                       if (opt.letter.upper() in desired) != (opt.letter.upper() in current)]
            if not pending:
                return True
            started_with = set(current)
            for opt in pending:
                letter = opt.letter.upper()
                want = letter in desired
                before = self._choice_selected_letters(q) or set()
                if (letter in before) == want:
                    continue
                self._click_choice_option(q, opt, verify=True, target=want)
                after = self._choice_selected_letters(q)
                if after is None:
                    return True
                if (letter in after) != want:
                    print(f"\t多选 {letter} 点击后仍未到位（当前 {sorted(after) or '空'}）")
            if self._choice_selected_letters(q) == started_with:
                stalled += 1
                if stalled >= 2:
                    print("\t多选连续两轮点击都没有任何变化，停止重试")
                    break

        final = self._choice_selected_letters(q)
        if final is not None and final != desired:
            print(f"\t多选最终状态不符: {sorted(final) or '空'} / 目标 {sorted(desired)}")
            return False
        return True

    # ---- 选项选中状态观测 ----------------------------------------------
    # 播放器各版本挂选中标记的位置都不一样（字母、行、input），所以既做“前后
    # 快照对比”判断点击有没有生效，也做“类名推断”复核最终状态。

    # 选项点击后不再用「class 快照变没变」判断是否生效——选中标记可能挂在行内
    # 后代节点上，快照永远不变，于是四层兜底会把同一行点偶数次（翻转语义 =
    # 等于没点）。唯一判据是页面上的真实选中集合 _choice_selected_letters()。

    # 浏览器里逐层向上找选中标记：类名、aria、input.checked 全看一遍。
    # 只返回确实带标记的字母；一个都没有时返回空列表（= 明确“没选中”），
    # 与“平台压根没暴露标记”区分开，后者才回 None。
    CHOICE_STATE_JS = """
        const nodes = arguments[0] || [];
        const selected = [];
        // 必须按整词判定：class 里的 'interactive' 含子串 'active'，用正则子串匹配
        // 会把所有行都当成已选，多选就一个都不点了。和 Python 侧同一口径。
        const hints = ['selected', 'checked', 'active', 'chosen'];
        const tokens = (cls) => String(cls || '').toLowerCase().split(/[^a-z0-9]+/);
        const isMark = (cls) => tokens(cls).some((t) => t &&
          (hints.indexOf(t) >= 0 || t.endsWith('selected') || t.endsWith('checked')));
        let exposed = false;
        for (const node of nodes) {
          if (!node || !node.element) continue;
          let el = node.element;
          let hit = false;
          for (let depth = 0; depth < 4 && el; depth++) {
            const cls = String(el.className || '');
            if (isMark(cls)) { hit = true; exposed = true; }
            if (el.getAttribute) {
              const ac = el.getAttribute('aria-checked');
              const as = el.getAttribute('aria-selected');
              if (ac === 'true' || as === 'true') { hit = true; exposed = true; }
              if (ac === 'false' || as === 'false') { exposed = true; }
            }
            if (el.tagName === 'INPUT') {
              exposed = true;
              if (el.checked) { hit = true; }
            }
            // class 里出现 select* / check* 这类词，说明这版播放器有选中态的样式机制
            // （'interactive' 这种只是碰巧含子串，token 化后不会被误认）。
            for (const t of tokens(cls)) {
              if (t && (t.indexOf('select') === 0 || t.indexOf('check') === 0)) {
                exposed = true;
                break;
              }
            }
            if (el.querySelector) {
              const box = el.querySelector('input[type=checkbox], input[type=radio]');
              if (box) {
                exposed = true;
                if (box.checked) { hit = true; }
              }
              // 勾选图标常常挂在行内更深的一层 span 上，只看祖先会漏掉
              const inner = el.querySelectorAll('[class*="select"], [class*="check"]');
              for (let k = 0; k < inner.length && k < 8; k++) {
                if (isMark(inner[k].className)) { hit = true; exposed = true; }
              }
            }
            el = el.parentElement;
          }
          if (hit) { selected.push(node.letter); }
        }
        return {exposed: exposed, selected: selected};
    """

    def _choice_selected_letters(self, q: Question):
        """推断当前选中项；平台完全没暴露标记时返回 None。

        优先用一次 JS 调用拿到整组状态（只 1 次往返）。逐元素 get_attribute 在
        5 个选项上要几十次往返，多选每点一下就回读一次会慢到影响播放器。
        """
        payload = [{'letter': opt.letter.upper(), 'element': opt.element}
                   for opt in q.options]
        try:
            result = self.driver.execute_script(self.CHOICE_STATE_JS, payload)
        except Exception:
            result = None
        if isinstance(result, dict):
            if result.get('exposed'):
                return {str(letter).upper() for letter in (result.get('selected') or [])}
            return None

        # JS 不可用（老驱动 / 元素跨 iframe）时才退回逐元素判定
        found = set()
        detectable = False
        for opt in q.options:
            classes = ''
            try:
                classes += ' ' + (opt.element.get_attribute('class') or '')
            except Exception:
                pass
            try:
                classes += ' ' + (opt.element.find_element(By.XPATH, './..')
                                  .get_attribute('class') or '')
            except Exception:
                pass
            if self._class_has_selected_mark(classes):
                detectable = True
                found.add(opt.letter.upper())
        return found if detectable else None

    @classmethod
    def _class_has_selected_mark(cls, class_text: str) -> bool:
        for token in re.split(r'[^a-z0-9]+', (class_text or '').lower()):
            if not token:
                continue
            if token in cls.SELECTED_HINTS or token.endswith('selected') \
                    or token.endswith('checked'):
                return True
        return False

    def _fill_sorting(self, q: Question, answer: str) -> bool:
        order = self._parse_sorting_order(answer, [opt.letter for opt in q.options])
        if not order:
            return False

        print(f"\t排序答案: {' '.join(order)}")
        order = self._correct_sorting_by_material(q, order)
        if self._apply_sorting_by_drag(q, order):
            return True

        if self._apply_sorting_by_js(q, order):
            return True

        return False

    def _correct_sorting_by_material(self, q: Question, order: List[str]) -> List[str]:
        """用材料原文校正排序题顺序（P1-8 / 上游 _reorder_sorting_by_transcript）。

        模型偶尔把选项顺序搞错，但材料原文就在上下文里：拿每个选项去原文里找位置，
        按出现先后重排即可。校正只在高置信度时生效，任何一环不确定就原样返回，
        绝不把本来对的答案改错（见 core/sorting_correction.py 的设计红线）。
        """
        provider = getattr(self, "corpus_provider", None)
        if not provider or len(order) < sorting_correction.CORRECTION_MIN_OPTIONS:
            return order
        try:
            corpus = provider() or ""
        except Exception as e:
            print(f"\t排序校正跳过：拿不到材料原文（{str(e)[:40]}）")
            return order
        texts = {opt.letter: (opt.text or "") for opt in q.options}
        if any(not texts.get(letter) for letter in order):
            return order
        corrected, reason = sorting_correction.correct_order(texts, corpus)
        # correct_order 在 skipped 时返回的是选项字典顺序，不是模型给的顺序，
        # 这里必须以模型答案为准，绝不能因为字典顺序不同就把答案改掉。
        if reason.startswith("skipped"):
            print(f"\t排序校正未生效（{reason}），按模型答案执行")
            return order
        if corrected == order:
            return order
        print(f"\t排序校正：{reason}（{' '.join(order)} → {' '.join(corrected)}）")
        return corrected

    def _parse_sorting_order(self, answer: str, valid_letters: List[str]) -> List[str]:
        valid = [letter.upper() for letter in valid_letters if letter]
        valid_set = set(valid)
        if not valid:
            return []

        numbered = re.findall(r'\d+\s*[.、)\]]\s*([A-Z])\b', answer.upper())
        candidates = numbered if numbered else re.findall(r'\b([A-Z])\b', answer.upper())

        if len(candidates) < len(valid):
            compact = re.findall(r'[A-Z]+', answer.upper())
            for chunk in compact:
                letters = [ch for ch in chunk if ch in valid_set]
                if len(letters) >= len(valid):
                    candidates = letters
                    break

        order = []
        for letter in candidates:
            letter = letter.upper()
            if letter in valid_set and letter not in order:
                order.append(letter)

        return order if len(order) == len(valid) else []

    def _get_sorting_items(self, q: Question) -> List[Dict[str, Any]]:
        items = []
        elems = q.element.find_elements(By.CSS_SELECTOR, '.sequence-reply-view-item-text')
        for elem in elems:
            text = elem.text.strip()
            letter = ""
            try:
                spans = elem.find_elements(By.TAG_NAME, 'span')
                if spans:
                    letter = spans[0].text.strip().replace('.', '').replace(')', '').upper()
            except:
                pass
            if not letter:
                match = re.match(r'^([A-Z])[\s.、)]*', text)
                if match:
                    letter = match.group(1).upper()
            if letter:
                items.append({'letter': letter, 'element': elem})
        return items

    def _current_sorting_order(self, q: Question) -> List[str]:
        return [item['letter'] for item in self._get_sorting_items(q)]

    def _apply_sorting_by_drag(self, q: Question, order: List[str]) -> bool:
        try:
            for target_index, target_letter in enumerate(order):
                items = self._get_sorting_items(q)
                current_order = [item['letter'] for item in items]
                if current_order == order:
                    return True
                if target_index >= len(items) or current_order[target_index] == target_letter:
                    continue

                source = next((item['element'] for item in items if item['letter'] == target_letter), None)
                target = items[target_index]['element']
                if not source or not target:
                    return False

                self.driver.execute_script(SCROLL_CENTER_JS, source)
                time.sleep(0.2)
                ActionChains(self.driver).click_and_hold(source).pause(0.2).move_to_element(target).pause(0.2).release().perform()
                time.sleep(0.5)

            return self._current_sorting_order(q) == order
        except Exception as e:
            print(f"\t拖拽排序失败: {str(e)[:60]}")
            return False

    def _apply_sorting_by_js(self, q: Question, order: List[str]) -> bool:
        js = """
        const root = arguments[0];
        const order = arguments[1];
        const wrapper = root.querySelector('.sortable-list-wrapper');
        if (!wrapper) return false;

        const children = Array.from(wrapper.children);
        const pairs = [];
        for (let i = 0; i < children.length; i++) {
            const node = children[i];
            if (!node.classList.contains('sequence-reply-view-item-text')) continue;
            const letterText = (node.querySelector('span')?.textContent || node.textContent || '').trim();
            const letter = (letterText.match(/[A-Z]/) || [''])[0];
            const numberNode = i > 0 && children[i - 1].classList.contains('sortable-list-question-no')
                ? children[i - 1]
                : null;
            if (letter) pairs.push({ letter, numberNode, itemNode: node });
        }

        const byLetter = new Map(pairs.map(pair => [pair.letter, pair]));
        if (!order.every(letter => byLetter.has(letter))) return false;

        // 搬动之前的真实顺序，用来算 onSortEnd 的 oldIndex
        const before = pairs.map(pair => pair.letter);

        order.forEach((letter, index) => {
            const pair = byLetter.get(letter);
            if (pair.numberNode) {
                const strong = pair.numberNode.querySelector('strong');
                if (strong) strong.textContent = String(index + 1);
                wrapper.appendChild(pair.numberNode);
            }
            wrapper.appendChild(pair.itemNode);
        });

        ['input', 'change', 'mouseup', 'drop', 'dragend', 'sortupdate'].forEach(type => {
            wrapper.dispatchEvent(new Event(type, { bubbles: true }));
        });

        const reactKey = Object.keys(wrapper).find(key => key.startsWith('__reactProps$'));
        if (reactKey) {
            const props = wrapper[reactKey];
            if (props && typeof props.onChange === 'function') props.onChange(order);
            // onSortEnd 以前写死 {oldIndex: 0, newIndex: 0}，等于每次都告诉 React
            // 「第 0 项挪到第 0 项」，受控组件按这个索引重排会把答案还原成原序。
            // 这里按「从当前顺序搬到目标顺序」逐次模拟，把每一次真实的
            // oldIndex/newIndex 交给它，React 的 arrayMove 才能得到同一结果。
            if (props && typeof props.onSortEnd === 'function') {
                const working = before.slice();
                for (let target = 0; target < order.length; target++) {
                    if (working[target] === order[target]) continue;
                    const from = working.indexOf(order[target]);
                    if (from < 0) continue;
                    props.onSortEnd({ oldIndex: from, newIndex: target });
                    working.splice(from, 1);
                    working.splice(target, 0, order[target]);
                }
            }
        }

        return Array.from(wrapper.querySelectorAll('.sequence-reply-view-item-text'))
            .map(node => ((node.querySelector('span')?.textContent || node.textContent || '').match(/[A-Z]/) || [''])[0])
            .join('') === order.join('');
        """
        try:
            result = self.driver.execute_script(js, q.element, order)
            time.sleep(0.5)
            return bool(result) and self._current_sorting_order(q) == order
        except Exception as e:
            print(f"\tJS排序失败: {str(e)[:60]}")
            return False

    def _fill_banked_cloze(self, q: Question, answer: str) -> bool:
        words = self._parse_banked_answer(answer, len(q.banked_blanks))
        is_phrase_mode = q.is_phrase_mode

        print(f"\t解析答案: {words}")
        print(f"\t填空数量: {len(q.banked_blanks)}")
        print(f"\t模式: {'短语' if is_phrase_mode else '单词'}")

        success_count = 0

        for i, (blank, word) in enumerate(zip(q.banked_blanks, words)):
            if blank['input'] and word:
                try:
                    clean_word = word.strip()
                    clean_word = self._strip_given_prefix(blank.get('hint', ''), clean_word)
                    matched = self._match_to_option(clean_word, q.banked_options, is_phrase_mode)
                    if matched:
                        clean_word = matched
                        print(f"        匹配到选项: {clean_word}")

                    self.driver.execute_script(
                        SCROLL_CENTER_SMOOTH_JS,
                        blank['input']
                    )
                    time.sleep(0.3)

                    blank['input'].clear()
                    time.sleep(0.1)
                    blank['input'].send_keys(clean_word)

                    self.driver.execute_script(SET_INPUT_EVENTS_JS, blank['input'])

                    print(f"        空{i + 1}: {clean_word}")
                    success_count += 1

                except Exception as e:
                    error_msg = str(e)
                    print(f"      填空 {i + 1} 失败:{error_msg[:50]} ")
                    logger.error(f"详细错误: {error_msg}", exc_info=True)

        return success_count > 0

    def _match_to_option(self, answer: str, options: List[str], is_phrase_mode: bool) -> Optional[str]:
        if not answer or not options:
            return None

        answer_lower = answer.lower().strip()

        for opt in options:
            if opt.lower() == answer_lower:
                return opt

        if is_phrase_mode:
            for opt in options:
                opt_lower = opt.lower()
                if '...' in opt_lower or '…' in opt_lower or '_' in opt_lower:
                    parts = [p.strip() for p in re.split(r'\.\.\.|…|_', opt_lower) if p.strip()]
                    for part in parts:
                        if len(part) >= 2 and (answer_lower.startswith(part[:3]) or part.startswith(answer_lower[:3])):
                            return answer
                    continue

                if answer_lower in opt_lower and len(answer_lower) >= 4:
                    return opt
                if opt_lower in answer_lower:
                    return answer
        else:
            for opt in options:
                opt_lower = opt.lower()
                if answer_lower.startswith(opt_lower[:3]):
                    if (answer_lower == opt_lower + 's' or
                            answer_lower == opt_lower + 'es' or
                            answer_lower == opt_lower + 'd' or
                            answer_lower == opt_lower + 'ed' or
                            answer_lower == opt_lower + 'ing' or
                            answer_lower == opt_lower[:-1] + 'ies' or
                            answer_lower == opt_lower[:-1] + 'ied' or
                            answer_lower == opt_lower[:-1] + 'ing' or
                            answer_lower == opt_lower + opt_lower[-1] + 'ed' or
                            answer_lower == opt_lower + opt_lower[-1] + 'ing'):
                        return answer

                if opt_lower.startswith(answer_lower[:3]):
                    if (opt_lower == answer_lower + 's' or
                            opt_lower == answer_lower + 'es' or
                            opt_lower == answer_lower + 'd' or
                            opt_lower == answer_lower + 'ed' or
                            opt_lower == answer_lower + 'ing'):
                        return opt

        return None

    def _fill_fill_in(self, q: Question, answer: str) -> bool:
        answers = self._parse_banked_answer(answer, len(q.inputs))
        print(f"\t解析答案: {answers}")
        print(f"\t输入框数量: {len(q.inputs)}")

        success_count = 0
        for i, inp in enumerate(q.inputs):
            ans = answers[i] if i < len(answers) else ""
            if ans:
                # 题目把首字母/前缀印在输入框外面（un____），输入框里只该填剩下的部分
                hint = ""
                if i < len(q.banked_blanks):
                    hint = q.banked_blanks[i].get('hint') or ''
                stripped = self._strip_given_prefix(hint, ans)
                if stripped != ans:
                    print(f"\t空{i + 1}: 去掉已给出的「{hint}」-> {stripped}")
                    ans = stripped
                print(f"\t空{i + 1}: {ans}")
                if self._fill_text_input_verified(inp, ans):
                    success_count += 1
                else:
                    print(f"\t空{i + 1}: 写入后校验失败")
            else:
                print(f"\t空{i + 1}: (空)")

        return success_count > 0

    @staticmethod
    def _strip_given_prefix(hint: str, answer: str) -> str:
        """答案里已经包含题干给出的前缀时，只把剩余部分写进输入框。

        例：题干 `un____`，模型答 `unhappy` → 输入框里写 `happy`；
            题干 `per____`，模型答 `personal` → 写 `sonal`。
        """
        text = (answer or "").strip()
        prefix = (hint or "").strip()
        if not text or not prefix:
            return text
        if len(text) > len(prefix) and text[:len(prefix)].lower() == prefix.lower():
            return text[len(prefix):].lstrip()
        return text

    @classmethod
    def _extract_answer_by_number(cls, answer: str, question_number: int) -> str:
        answer = cls._normalize_answer_labels(answer)
        label_prefix = rf'(?:{cls.ANSWER_LABEL_PATTERN}\s*[：:]\s*)?'
        number_prefix = cls._number_prefix_pattern(question_number)
        next_prefix = rf'(?<![$\w])(?:{cls.ANSWER_LABEL_PATTERN}\s*[：:]\s*)?(?:{cls.NUMBER_PREFIX_PATTERN})'
        pattern = rf'(?<![$\w]){label_prefix}{number_prefix}\s*(.+?)(?=\s*{next_prefix}\s*|$)'
        match = re.search(pattern, answer, re.DOTALL)
        if match:
            return cls._clean_extracted_answer(match.group(1))

        lines = [l.strip() for l in answer.split('\n') if l.strip()]
        for line in lines:
            clean = re.sub(
                rf'^(?:{cls.ANSWER_LABEL_PATTERN}\s*[：:]\s*)?(?:{cls.NUMBER_PREFIX_PATTERN})\s*',
                '',
                line,
                flags=re.I
            ).strip()
            if clean and not re.match(r'^\d', clean):
                if re.match(rf'^(?:{cls.ANSWER_LABEL_PATTERN}\s*[：:]\s*)?{number_prefix}', line, re.I):
                    return cls._clean_extracted_answer(clean)

        return ""

    @classmethod
    def _normalize_answer_labels(cls, answer: str) -> str:
        return re.sub(
            rf'(?<!^)(?<![$\w])\s+((?:{cls.ANSWER_LABEL_PATTERN}\s*[：:]\s*)?(?:{cls.NUMBER_PREFIX_PATTERN}))',
            r'\n\1',
            answer.strip(),
            flags=re.I
        )

    @classmethod
    def _clean_extracted_answer(cls, answer: str) -> str:
        if not answer:
            return ""
        answer = re.sub(rf'^{cls.ANSWER_LABEL_PATTERN}\s*[：:]\s*', '', answer.strip(), flags=re.I)
        answer = re.sub(rf'^(?:{cls.NUMBER_PREFIX_PATTERN})\s*', '', answer.strip(), flags=re.I)
        answer = re.sub(rf'\s*{cls.ANSWER_LABEL_PATTERN}\s*[：:]\s*$', '', answer.strip(), flags=re.I)
        return answer.strip()

    @staticmethod
    def _number_prefix_pattern(number: int) -> str:
        return rf'(?:(?:空\s*)?{number}\s*[.、:：\)\]]|Blank\s*{number}\s*[.、:：\)\]])'

    # 编号后面必须跟真正的分隔符；点号后面紧跟数字说明是小数（1.5 / 3.5%），
    # 不是第 1 空。英语教材里这类数字极常见，认错就会让答案整体错位。
    NUMBERED_ANSWER_RE = re.compile(
        r'(?<![\d.])(?:(?:空|Blank)\s*)?(\d{1,2})\s*(?:\.(?!\d)|[、。:：\)\]])',
        re.IGNORECASE)

    @staticmethod
    def _split_numbered_answers(answer: str, expected_count: int) -> List[str]:
        """按「1. / 2、/ 空3: / Blank 4)」这类编号切分填空答案。

        旧路径依赖 NUMBER_PREFIX_PATTERN，它不认识小数：'1.5 million' 会被当成
        「第 1 空」，'1. 1.5 million / 2. record' 会切出 4 段而不是 3 段，答案
        从第一空起全部错位。这里只在编号与空位数完全对得上时才返回结果，任何
        对不上的情况都返回空列表，让调用方走原来的逻辑。
        """
        if not answer or expected_count <= 0:
            return []

        text = AnswerExecutor._normalize_answer_labels(answer)
        text = re.sub(rf'^{AnswerExecutor.ANSWER_LABEL_PATTERN}\s*[：:]\s*',
                      '', text.strip(), flags=re.I)

        hits = list(AnswerExecutor.NUMBERED_ANSWER_RE.finditer(text))
        if len(hits) < expected_count:
            return []

        picked: Dict[int, str] = {}
        for idx, hit in enumerate(hits):
            number = int(hit.group(1))
            if not 1 <= number <= expected_count or number in picked:
                continue
            end = hits[idx + 1].start() if idx + 1 < len(hits) else len(text)
            # 不能复用 _clean_extracted_answer：它按 NUMBER_PREFIX_PATTERN 剥前缀，
            # 会把答案正文里的小数（1.5 / 3.5%）连头一起削掉。这里只剥答案标签。
            body = re.sub(rf'^{AnswerExecutor.ANSWER_LABEL_PATTERN}\s*[：:]\s*', '',
                          text[hit.end():end].strip(), flags=re.I)
            picked[number] = re.sub(r'\s+', ' ', body).strip()

        if len(picked) != expected_count:
            return []
        result = [picked[i] for i in range(1, expected_count + 1)]
        return result if any(result) else []

    # ===== 跟读/朗读录音题 =====
    # 录音器（chivox）在开始拉流后的前 ~0.6 秒会丢块并补静音，参考音频前面垫
    # 这么多静音才能让整句落进有效窗口（实测 0.8s：逐词 100/100/100，总分 95）。
    RECORD_LEAD_PAD = 0.8
    RECORD_RETRY_PAD = 1.3
    RECORD_MIN_SCORE = 60
    RECORD_MAX_SECONDS = 105.0  # 限时自由作答（页面写的 02:00）留一点余量
    RECORD_AUDIO_CACHE: Dict[str, bytes] = {}

    def _answer_record(self, q: Question, answer: str = "") -> bool:
        """完成录音题：有原声就借原声，没原声就把 answer 合成成语音再喂进麦克风。

        3.9.63（用户 m00656）：After you view 的配音题（dub）每行一句英文 + 一个麦克风，
        参考音频混在视频里（.question-audio 的 src 是空的，录过之后才变成自己的回放），
        所以这一类的稿件就是行内原文，逐句 TTS 后喂麦克风即可。
        """
        items = list(q.record_items or [])
        if not items:
            print("\t没有找到录音条目")
            return False
        if items[0].get('vocab'):
            # 词汇跟读卡：整组卡片逐张录音，与逐句跟读是两套流程
            return self._answer_vocabulary_read_aloud(q)

        self._dismiss_record_popup()
        probe = self.driver.execute_async_script(RECORD_MIC_JS, "", self.RECORD_LEAD_PAD, 0)
        if not probe or not probe.get("ok"):
            print(f"\t录音注入初始化失败: {probe}")
            return False

        texts = self._record_speech_texts(q, answer)
        if q.needs_speech_script:
            if any(texts):
                print(f"\t录音题没有原声，用 TTS 朗读模型稿件（约 {len(' '.join(texts).split())} 词）")
            else:
                print("\t录音题没有原声，也没有拿到口语稿，跳过")
        elif any(texts) and not any((it.get('url') or '').strip() for it in items):
            # 配音/跟读：参考音频在视频里，页面只给了要读的原文，直接读它
            print(f"\t配音题：按页面原文 TTS 逐句朗读（共 {len(items)} 句）")

        for idx in range(len(items)):
            if self._row_done(q, idx):
                print(f"\t第 {idx + 1} 条: 已有录音结果，保留")
                continue
            try:
                self._record_one_item(q, idx, texts)
            except Exception as exc:
                print(f"\t第 {idx + 1} 条录音失败: {str(exc)[:80]}")
                logger.error("录音题执行失败", exc_info=True)

        # 收尾：平台提交时会检查「有没有作答」，漏掉的条目补录一次
        missing = [i for i in range(len(items)) if not self._row_done(q, i)]
        if missing:
            print(f"\t有 {len(missing)} 条没有录制结果，补录: {[i + 1 for i in missing]}")
            for idx in missing:
                try:
                    self._record_one_item(q, idx, texts)
                except Exception:
                    logger.error("录音题补录失败", exc_info=True)

        done = sum(1 for i in range(len(items)) if self._row_done(q, i))
        print(f"\t录音题完成 {done}/{len(items)} 条")
        # 部分录上也交卷：交上去至少拿到这部分分，整页跳过就是 0 分；
        # 一条都没录上才返回 False，让上层把任务记成未完成。
        return done > 0

    def _row_state(self, q: Question, idx: int) -> Optional[dict]:
        try:
            return self.driver.execute_script(
                RECORD_ROW_STATE_JS, q.element, idx, list(record_button_selectors()))
        except Exception:
            return None

    @staticmethod
    def _row_recorded(state: dict, baseline: Optional[dict] = None) -> bool:
        """这一条是否已经有结果。

        跟读题看分数（`.score_layout`）；自由作答虽然没有参考答案，但平台上传音频后
        同样会给一个分数，同时页面里会出现可回放的 <audio src="http://...mp3">。
        """
        if not state:
            return False
        if state.get('score') is not None:
            return True
        if state.get('recorded'):
            return True
        if baseline:
            return (state.get('blob') or 0) > (baseline.get('blob') or 0) or \
                   (state.get('uploaded') or 0) > (baseline.get('uploaded') or 0)
        return False

    def _row_done(self, q: Question, idx: int) -> bool:
        return self._row_recorded(self._row_state(q, idx) or {})

    def _record_speech_texts(self, q: Question, answer: str) -> List[str]:
        """把模型给的稿件按条目切好；有原声、或条目自带原文的用不到这些文本。"""
        items = q.record_items or []
        count = len(items)
        if count <= 0:
            return []
        # 配音/跟读条目自带要读的英文，直接读它最贴题（模型改写反而会跑题）
        own = []
        for item in items:
            value = item.get('text') if isinstance(item, dict) else ''
            own.append(re.sub(r'\s+', ' ', str(value or '')).strip())
        if any(own):
            return [own[i] if i < len(own) else '' for i in range(count)]
        text = (answer or '').strip()
        if not text and q.needs_speech_script:
            fallback = (q.text or '').strip()
            # 退路：题干本身就是一句要朗读的英文，直接读它
            if (fallback and len(fallback) <= 200
                    and re.search(r'[A-Za-z]{3}', fallback)
                    and not CJK_CHAR_PATTERN.search(fallback)):
                text = fallback
        if not text:
            return [''] * count
        if count == 1:
            return [text]
        return self._split_speech(text, count)

    @staticmethod
    def _split_speech(text: str, count: int) -> List[str]:
        sentences = [s.strip() for s in re.split(r'(?<=[.!?])\s+', text or '') if s.strip()]
        if len(sentences) <= 1:
            return [text] + [''] * (count - 1)
        size = max(1, -(-len(sentences) // count))
        chunks = [' '.join(sentences[i:i + size]) for i in range(0, len(sentences), size)]
        chunks = [chunk for chunk in chunks if chunk]
        while len(chunks) < count:
            chunks.append('')
        return chunks[:count]

    def _tts(self) -> TTSEngine:
        if getattr(self, 'tts', None) is None:
            self.tts = TTSEngine()
        return self.tts

    def _speech_audio(self, text: str, idx: int) -> Optional[bytes]:
        text = (text or '').strip()
        if not text:
            print(f"\t第 {idx + 1} 条: 没有可朗读的稿件")
            return None
        engine = self._tts()
        fmt, data = engine.synthesize(text, self.RECORD_MAX_SECONDS)
        if not data:
            print(f"\t第 {idx + 1} 条: TTS 合成失败（{engine.last_error or '未知原因'}）")
            return None
        print(f"\t第 {idx + 1} 条: TTS 生成 {fmt} 音频 {len(data)} 字节")
        return data

    def _record_one_item(self, q: Question, idx: int, texts: Optional[List[str]] = None) -> bool:
        items = q.record_items or []
        if idx >= len(items):
            return False
        item = items[idx]
        url = (item.get('url') or '').strip()
        max_dur = 0.0
        if url:
            data = self._download_record_audio(url)
            if not data:
                print(f"\t第 {idx + 1} 条: 参考音频下载失败")
                return False
        else:
            # 主观题没有原声：模型写稿 → TTS → 当成麦克风输入
            text = texts[idx] if texts and idx < len(texts) else ''
            data = self._speech_audio(text, idx)
            if not data:
                return False
            max_dur = self.RECORD_MAX_SECONDS

        payload = base64.b64encode(data).decode()
        baseline = self._row_state(q, idx) or {}
        last_state = None
        # 有原声的跟读题、以及自带原文的配音题，失败时可以换更大的静音垫重试；
        # 纯自由作答一段要录几十秒，重录代价太大，只录一次。
        retryable = bool(url) or bool((item.get('text') or '').strip())
        pads = ((self.RECORD_LEAD_PAD, self.RECORD_RETRY_PAD) if retryable
                else (self.RECORD_LEAD_PAD,))
        for pad in pads:
            state = self.driver.execute_async_script(RECORD_MIC_JS, payload, pad, max_dur)
            if not state or not state.get("ok"):
                print(f"\t第 {idx + 1} 条: 音频注入失败 {state}")
                return False
            clip = float(state.get("dur") or 0) or (float(item.get('duration') or 0) + pad)

            buttons = find_record_buttons(self.driver, q.element)
            if idx >= len(buttons):
                print(f"\t第 {idx + 1} 条: 录音按钮已消失")
                return False
            button = buttons[idx]
            self.driver.execute_script(
                SCROLL_CENTER_JS, button)
            time.sleep(0.3)
            if not WebDriverHelper.safe_click(self.driver, button):
                print(f"\t第 {idx + 1} 条: 点击录音失败")
                return False
            # 平台在音频播完后会自己停（进度环走满即收），固定「睡够时长再点一下」
            # 会点成「重新开始录音」；只有明显超时还在录，才补一次停止点击。
            stopped = self._wait_record_stop(q, idx, button, clip, baseline) or {}
            score = stopped.get('score')
            if score is not None:
                print(f"\t第 {idx + 1} 条: 得分 {score}")
                last_state = stopped
                if int(score) >= self.RECORD_MIN_SCORE:
                    return True
                time.sleep(0.6)
                continue
            if not self._row_recorded(stopped, baseline):
                # 这一段根本没被平台收下（进度环没走、也没有回放音频），别白等评分
                print(f"\t第 {idx + 1} 条: 未拿到录制结果（可能录音未被识别）")
                last_state = stopped
                time.sleep(0.6)
                continue

            # 已经收下了，等平台上传完评分；长录音要多等一会儿
            timeout = max(20.0, min(120.0, clip * 1.2))
            last_state = self._wait_record_finish(q, idx, timeout=timeout, baseline=baseline)
            score = (last_state or {}).get('score')
            if score is None:
                if last_state and self._row_recorded(last_state, baseline):
                    print(f"\t第 {idx + 1} 条: 已录制（{clip:.1f}s，未返回分数）")
                    return True
                print(f"\t第 {idx + 1} 条: 未拿到录制结果（可能录音未被识别）")
            else:
                print(f"\t第 {idx + 1} 条: 得分 {score}")
                if int(score) >= self.RECORD_MIN_SCORE:
                    return True
            time.sleep(0.6)
            if last_state is None:
                break
        return bool(last_state) and self._row_recorded(last_state, baseline)

    def _wait_record_stop(self, q: Question, idx: int, button, clip: float,
                          baseline: Optional[dict] = None) -> Optional[dict]:
        """等这一段录完：正常靠平台自己收尾，超时未收才补点一次停止。"""
        deadline = time.time() + clip + 8.0
        stop_at = time.time() + clip + 1.6
        last = None
        while time.time() < deadline:
            state = self._row_state(q, idx) or {}
            last = state
            if state.get('score') is not None or self._row_recorded(state, baseline):
                return state
            if state.get('stop') and time.time() >= stop_at:
                try:
                    WebDriverHelper.safe_click(self.driver, button)
                    print(f"\t第 {idx + 1} 条: 录音超时未收，补一次停止点击")
                except Exception:
                    pass
                stop_at = time.time() + 3.0
            time.sleep(0.25)
        return last

    def _wait_record_finish(self, q: Question, idx: int, timeout: float = 25.0,
                            baseline: Optional[dict] = None) -> Optional[dict]:
        """等这一条录音出结果；若发现还停在录音状态，补一次停止点击。"""
        deadline = time.time() + timeout
        extra_stops = 0
        while time.time() < deadline:
            try:
                state = self.driver.execute_script(
                    RECORD_ROW_STATE_JS, q.element, idx, list(record_button_selectors()))
            except Exception:
                time.sleep(0.5)
                continue
            if state and (state.get('score') is not None
                          or self._row_recorded(state, baseline)):
                return state
            if state and state.get('stop') and extra_stops < 2:
                # 还在录：说明停止那一下没点中，补点一次
                extra_stops += 1
                try:
                    buttons = find_record_buttons(self.driver, q.element)
                    if idx < len(buttons):
                        WebDriverHelper.safe_click(self.driver, buttons[idx])
                        print(f"\t第 {idx + 1} 条: 检测到仍在录音，补一次停止点击")
                except Exception:
                    pass
                time.sleep(1.5)
                continue
            time.sleep(0.5)
        return None

    def _download_record_audio(self, url: str) -> Optional[bytes]:
        if not url:
            return None
        cached = self.RECORD_AUDIO_CACHE.get(url)
        if cached:
            return cached
        try:
            request = urllib.request.Request(url, headers={
                'User-Agent': ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                               'AppleWebKit/537.36 (KHTML, like Gecko) '
                               'Chrome/120.0 Safari/537.36'),
                'Referer': 'https://ucontent.unipus.cn/',
            })
            with urllib.request.urlopen(request, timeout=20) as response:
                data = response.read()
            if data:
                if len(self.RECORD_AUDIO_CACHE) >= 64:
                    self.RECORD_AUDIO_CACHE.clear()
                self.RECORD_AUDIO_CACHE[url] = data
                return data
        except Exception as exc:
            print(f"\t参考音频下载失败: {str(exc)[:80]}")
        return None

    # ===== 词汇跟读卡（Vocabulary / New words 页）=====
    # 一张卡一个单词一个麦克风，平台要求「每张卡都录一遍」。录完必须等平台把音频
    # 收下（回放 <audio> 出现 http src）再翻下一张，否则翻页动画没走完就点，
    # 录进去的是上一张的声音。
    VOCAB_CARD_WAIT_TRIES = 24
    VOCAB_CARD_WAIT_STEP = 0.25
    VOCAB_UPLOAD_TIMEOUT = 30.0

    def _answer_vocabulary_read_aloud(self, q: Question) -> bool:
        if self.stop_requested.is_set():
            return False
        first = (q.record_items or [{}])[0]
        total = int(first.get('vocab_total') or 0) or 0
        if total <= 0:
            # 读不到总数时退回「只录当前这张」：至少别整页放弃
            info = self._vocab_card_info(q)
            if not info.get('found'):
                print("\t未读到词汇卡片，跳过")
                return False
            if info.get('recordings') and not info.get('recording'):
                print(f"\t词汇跟读（单张）: {info.get('word') or '(未读到)'} -> 已有录音，保留")
                return True
            ok = self._record_vocab_card(q, info)
            print(f"\t词汇跟读（单张）: {info.get('word') or '(未读到)'} -> "
                  f"{'OK' if ok else '失败'}")
            return ok

        print(f"\t词汇跟读：共 {total} 张卡片，使用页面原声逐张跟读（不调用 AI）")
        self._dismiss_record_popup()
        probe = self.driver.execute_async_script(RECORD_MIC_JS, "", self.RECORD_LEAD_PAD, 0)
        if not probe or not probe.get("ok"):
            print(f"\t录音注入初始化失败: {probe}")
            return False

        current = self._vocab_card_info(q)
        done_before = int(current.get('recordedSlides') or 0)
        if done_before >= total and not current.get('recording'):
            # 整组已经录完（重试 / 断点续跑）：再录一遍会以最后一次上传算分，
            # 把已经拿到的分冲掉，直接按完成处理。
            print(f"\t词汇跟读：{total} 张卡片均已上传，保留现有结果")
            return True
        if int(current.get('index') or 0) != 1:
            if not self.driver.execute_script(VOCAB_NEXT_JS, q.element, True):
                print("\t无法回到第一张词汇卡片，停止")
                return False
            if self.stop_requested.wait(0.4):
                return False

        done = 0
        for index in range(1, total + 1):
            if self.stop_requested.is_set():
                break
            info = self._wait_vocab_card(q, index)
            if not info:
                print(f"\t第 {index} 张卡片尚未就绪，停止")
                break
            word = (info.get('word') or '').strip()
            if info.get('recordings') and not info.get('recording'):
                # 这张已经录过：保留原结果，不重录（重录会覆盖上次的评分）
                print(f"\t词汇跟读 [{index}/{total}] {word} -> 已有录音，保留")
                done += 1
                if index < total and not self._go_next_vocab_card(q):
                    break
                continue
            ok = self._record_vocab_card(q, info)
            print(f"\t词汇跟读 [{index}/{total}] {word} -> {'OK' if ok else '失败'}")
            if not ok:
                break
            done += 1
            if index == total:
                break
            if not self._go_next_vocab_card(q):
                break

        print(f"\t词汇跟读完成 {done}/{total} 张")
        return done == total and not self.stop_requested.is_set()

    def _go_next_vocab_card(self, q: Question) -> bool:
        """翻到下一张卡；翻不动就报一行日志交给上层收尾。"""
        if self.stop_requested.wait(0.3):
            return False
        try:
            moved = self.driver.execute_script(VOCAB_NEXT_JS, q.element)
        except Exception:
            moved = ''
        if not moved:
            print("\t找不到下一张卡片的切换方式，停止")
            return False
        return True

    def _vocab_card_info(self, q: Question) -> Dict:
        try:
            return self.driver.execute_script(VOCAB_CARD_JS, q.element) or {}
        except Exception:
            return {}

    def _wait_vocab_card(self, q: Question, index: int) -> Optional[Dict]:
        for _ in range(self.VOCAB_CARD_WAIT_TRIES):
            if self.stop_requested.is_set():
                return None
            info = self._vocab_card_info(q)
            if (int(info.get('index') or 0) == index
                    and (info.get('word') or '').strip()
                    and info.get('hasButton')
                    and self._vocab_record_button(q) is not None):
                return info
            if self.stop_requested.wait(self.VOCAB_CARD_WAIT_STEP):
                return None
        return None

    def _vocab_record_button(self, q: Question):
        try:
            slide = q.element.find_element(By.CSS_SELECTOR, '.swiper-slide-active')
        except Exception:
            slide = q.element
        buttons = find_record_buttons(self.driver, slide)
        return buttons[0] if buttons else None

    def _wait_vocab_upload(self, q: Question, baseline: Dict,
                           timeout: Optional[float] = None) -> bool:
        """等本次录音被平台收下：出现新的 http 回放音频，且已不在录音状态。"""
        timeout = self.VOCAB_UPLOAD_TIMEOUT if timeout is None else timeout
        previous = set(baseline.get('recordings') or [])
        attempts = max(1, int(timeout / self.VOCAB_CARD_WAIT_STEP))
        for _ in range(attempts):
            if self.stop_requested.is_set():
                return False
            info = self._vocab_card_info(q)
            if info and (info.get('index') != baseline.get('index')
                         or info.get('word') != baseline.get('word')):
                # 卡片已经翻过去了：本次录音算收下，别把下一张的状态算进来
                return True
            fresh = [src for src in (info.get('recordings') or []) if src not in previous]
            if fresh and not info.get('recording'):
                return True
            if self.stop_requested.wait(self.VOCAB_CARD_WAIT_STEP):
                return False
        return False

    def _record_vocab_card(self, q: Question, info: Dict) -> bool:
        """录一张卡：原声（没有就用 TTS 读单词）→ 喂麦克风 → 点录音 → 等收 → 等上传。"""
        if self.stop_requested.is_set():
            return False
        word = (info.get('word') or '').strip()
        raw = info.get('audio') or ''
        url = raw.split('#')[0].strip()
        duration = float(info.get('duration') or 0) or 1.2
        data = self._download_record_audio(url) if url else None
        if not data:
            data = self._speech_audio(word, 0)
        if not data:
            print(f"\t{word}: {'原声下载失败且' if url else ''}没有可用的朗读音频")
            return False

        payload = base64.b64encode(data).decode()
        state = self.driver.execute_async_script(
            RECORD_MIC_JS, payload, self.RECORD_LEAD_PAD, 0)
        if not state or not state.get('ok'):
            print(f"\t{word}: 音频注入失败 {state}")
            return False
        clip = float(state.get('dur') or 0) or (duration + self.RECORD_LEAD_PAD)

        # 录之前确认还停在这张卡上：翻页动画没走完就点，会录到上一张
        baseline = self._vocab_card_info(q) or {}
        want_index = int(info.get('index') or 0)
        if want_index and int(baseline.get('index') or 0) != want_index:
            print(f"\t{word}: 卡片已切换，跳过这张")
            return False
        if not baseline:
            baseline = info

        button = self._vocab_record_button(q)
        if button is None:
            print(f"\t{word}: 没找到录音按钮")
            return False
        try:
            self.driver.execute_script(SCROLL_CENTER_JS, button)
        except Exception:
            pass
        if self.stop_requested.wait(0.2):
            return False
        if not WebDriverHelper.safe_click(self.driver, button):
            print(f"\t{word}: 点击录音失败")
            return False

        # 单词很短，平台扫到静音会自己收；只有明显超时还在录才补一次停止点击，
        # 免得「睡够再点一下」点成重新开始录音，把刚录的盖掉。
        deadline = time.monotonic() + clip + 8.0
        stop_at = time.monotonic() + clip + 1.2
        while time.monotonic() < deadline:
            if self.stop_requested.is_set():
                return False
            if not self._vocab_card_info(q).get('recording'):
                break
            if time.monotonic() >= stop_at:
                again = self._vocab_record_button(q)
                if again is not None and WebDriverHelper.safe_click(self.driver, again):
                    print(f"\t{word}: 录音超时未收，补一次停止点击")
                stop_at = time.monotonic() + 3.0
            self.stop_requested.wait(0.25)

        if not self._wait_vocab_upload(q, baseline):
            print(f"\t{word}: 未确认本次录音上传完成")
            return False
        return True

    def _dismiss_record_popup(self):
        try:
            self.driver.execute_script("""
                const selectors = ['.system-info-cloud-ok-button',
                                   '.know-box .iKnow',
                                   '.ant-modal-close',
                                   '.ant-modal-confirm-btns .ant-btn-primary'];
                for (const sel of selectors) {
                    const btn = document.querySelector(sel);
                    if (btn) { btn.click(); }
                }
            """)
            time.sleep(0.4)
        except Exception:
            pass

    def _fill_text(self, q: Question, answer: str) -> bool:
        if not q.inputs:
            return False

        expected_count = len(q.inputs)

        if expected_count == 1:
            ans = self._extract_answer_by_number(answer, q.number)
            if not ans and q.q_type == QuestionType.TEXT:
                # 翻译/总结这类整段作答：模型常常直接给一整段，不能按题号切分而丢内容
                direct = self._clean_direct_text_answer(answer)
                if len(direct) > len(ans):
                    ans = direct
            if not ans:
                answers = self._parse_banked_answer(answer, expected_count)
                ans = answers[0] if answers else ""
        else:
            answers = self._parse_banked_answer(answer, expected_count)
            success_count = 0
            for idx, (inp, ans) in enumerate(zip(q.inputs, answers), 1):
                if not ans:
                    print(f"\t题{idx}: (空)")
                    continue

                print(f"\t题{idx}: {ans[:60]}...")
                self.driver.execute_script(
                    SCROLL_CENTER_SMOOTH_JS,
                    inp
                )
                time.sleep(0.2)
                if self._fill_text_input_verified(inp, ans):
                    success_count += 1
                else:
                    print(f"\t题{idx}: 写入后校验失败")

            return success_count > 0

        if ans and q.q_type == QuestionType.MY_VOICE_TEXT:
            ans = self._limit_text_answer(ans, 500)

        print(f"\t题{q.number}: {ans[:60]}..." if ans else f"\t题{q.number}: (空)")

        if ans:
            inp = q.inputs[0]
            self.driver.execute_script(
                SCROLL_CENTER_SMOOTH_JS,
                inp
            )
            time.sleep(0.2)
            if not self._fill_text_input_verified(inp, ans):
                return False
            if q.q_type == QuestionType.MY_VOICE_TEXT:
                if not self._upload_my_voice_answer_file(q, ans):
                    return False
            return True

        return False

    def _fill_text_input_verified(self, inp, ans: str) -> bool:
        WebDriverHelper.simulate_typing(self.driver, inp, ans)
        time.sleep(0.2)
        if self._input_value_matches(inp, ans):
            return True

        print("\t常规输入未生效，尝试JS同步输入框状态")
        self.driver.execute_script("""
            const el = arguments[0];
            const value = arguments[1];
            const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
            const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
            setter.call(el, value);
            el.dispatchEvent(new InputEvent('input', {
                bubbles: true,
                cancelable: true,
                inputType: 'insertText',
                data: value
            }));
            el.dispatchEvent(new Event('change', { bubbles: true }));
            el.dispatchEvent(new Event('blur', { bubbles: true }));
        """, inp, ans)
        time.sleep(0.3)
        return self._input_value_matches(inp, ans)

    @staticmethod
    def _input_value_matches(inp, ans: str) -> bool:
        try:
            current = inp.get_attribute('value') or ''
            return current.strip() == ans.strip()
        except:
            return False

    def _upload_my_voice_answer_file(self, q: Question, answer: str) -> bool:
        try:
            if self._my_voice_has_uploaded_file(q):
                print("\tMy voice 已存在上传文件，跳过自动上传")
                return True

            file_input = q.element.find_element(By.CSS_SELECTOR, '.question-multi-file-upload input[type="file"]')
            file_path = self._create_my_voice_pdf(answer)
            self.driver.execute_script("""
                arguments[0].style.display = 'block';
                arguments[0].style.visibility = 'visible';
                arguments[0].style.opacity = 1;
                arguments[0].style.width = '1px';
                arguments[0].style.height = '1px';
            """, file_input)
            file_input.send_keys(file_path)
            print(f"\tMy voice 已上传附件: {os.path.basename(file_path)}")
            return self._wait_my_voice_upload_ready(q)
        except Exception as e:
            print(f"\tMy voice 附件上传失败: {str(e)[:80]}")
            return False

    def _my_voice_has_uploaded_file(self, q: Question) -> bool:
        try:
            media_list = q.element.find_element(By.CSS_SELECTOR, '.question-multi-file-upload .media-list')
            return bool(media_list.find_elements(By.XPATH, './*')) or bool(media_list.text.strip())
        except:
            return False

    def _wait_my_voice_upload_ready(self, q: Question, timeout: int = 12) -> bool:
        start = time.time()
        while time.time() - start < timeout:
            if self._my_voice_has_uploaded_file(q):
                return True
            time.sleep(0.5)
        print("\tMy voice 上传后未检测到文件列表变化，继续尝试提交")
        return True

    def _create_my_voice_pdf(self, answer: str) -> str:
        filename = f"unipus_my_voice_{int(time.time())}.pdf"
        path = os.path.join(tempfile.gettempdir(), filename)
        lines = self._wrap_pdf_text(answer, 82)[:24]
        if not lines:
            lines = ["My voice answer"]

        text_ops = ["BT", "/F1 12 Tf", "72 760 Td", "16 TL"]
        for line in lines:
            escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            text_ops.append(f"({escaped}) Tj")
            text_ops.append("T*")
        text_ops.append("ET")
        stream = "\n".join(text_ops).encode("latin-1", errors="replace")

        objects = [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
            b"<< /Length " + str(len(stream)).encode("ascii") + b" >>\nstream\n" + stream + b"\nendstream",
        ]

        content = bytearray(b"%PDF-1.4\n")
        offsets = [0]
        for idx, obj in enumerate(objects, 1):
            offsets.append(len(content))
            content.extend(f"{idx} 0 obj\n".encode("ascii"))
            content.extend(obj)
            content.extend(b"\nendobj\n")

        xref_offset = len(content)
        content.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
        content.extend(b"0000000000 65535 f \n")
        for offset in offsets[1:]:
            content.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
        content.extend(
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode("ascii")
        )

        with open(path, "wb") as f:
            f.write(content)
        return path

    @staticmethod
    def _wrap_pdf_text(text: str, width: int) -> List[str]:
        words = re.sub(r'\s+', ' ', text).strip().split(' ')
        lines = []
        current = ""
        for word in words:
            if not current:
                current = word
            elif len(current) + 1 + len(word) <= width:
                current += " " + word
            else:
                lines.append(current)
                current = word
        if current:
            lines.append(current)
        return lines

    @staticmethod
    def _clean_direct_text_answer(answer: str) -> str:
        answer = re.sub(r'^(My voice文字作答|简答题|答案|Answer)[：:]\s*', '', answer.strip(), flags=re.I)
        answer = re.sub(r'^\d+\s*[.、)\]]\s*', '', answer).strip()
        return answer

    @staticmethod
    def _limit_text_answer(answer: str, max_chars: int) -> str:
        answer = re.sub(r'\s+', ' ', answer).strip()
        if len(answer) <= max_chars:
            return answer

        clipped = answer[:max_chars].rstrip()
        sentence_end = max(clipped.rfind('.'), clipped.rfind('!'), clipped.rfind('?'))
        if sentence_end >= max_chars * 0.6:
            return clipped[:sentence_end + 1]
        return clipped

    def _fill_matching(self, q: Question, answer: str) -> bool:
        """匹配题：每个空只写一个字母（A-F）。"""
        total = len(q.inputs) or len(q.banked_blanks)
        letters_pool = [opt.letter.upper() for opt in q.options] or list("ABCDEF")
        letters = self._parse_matching_letters(answer, total, letters_pool)
        if not letters:
            print(f"\t匹配题没有解析出字母: {answer[:80]}")
            return False

        print(f"\t匹配答案: {letters}")
        success = 0
        for idx, inp in enumerate(q.inputs):
            letter = letters[idx] if idx < len(letters) else ""
            if not letter:
                continue
            try:
                self.driver.execute_script(SCROLL_CENTER_JS, inp)
                time.sleep(0.1)
            except Exception:
                pass
            if self._fill_text_input_verified(inp, letter):
                success += 1
            else:
                print(f"\t空{idx + 1}: 写入 {letter} 失败")
        return success == total or (success > 0 and success == len(q.inputs))

    def _fill_paragraph_match(self, q: Question, answer: str) -> bool:
        """段落信息匹配：每个输入框只写一个段落字母。"""
        total = len(q.inputs) or len(q.banked_blanks)
        pool = [str(x).upper() for x in (q.banked_options or [])] or list("ABCDEFGHIJKLMNO")
        letters = self._parse_paragraph_letters(answer, total, pool)
        if not any(letters):
            print(f"\t段落匹配没有解析出字母: {answer[:80]}")
            return False
        print(f"\t段落匹配答案: {letters}")
        success = 0
        for idx, inp in enumerate(q.inputs):
            letter = letters[idx] if idx < len(letters) else ""
            if not letter:
                continue
            try:
                self.driver.execute_script(
                    SCROLL_CENTER_JS, inp)
                time.sleep(0.1)
            except Exception:
                pass
            if self._fill_text_input_verified(inp, letter):
                success += 1
            else:
                print(f"\t空{idx + 1}: 写入 {letter} 失败")
        return success == total

    @staticmethod
    def _parse_paragraph_letters(answer: str, total: int, pool: List[str]) -> List[str]:
        """解析 1.H 2.N 形式的答案；字母池由段落数决定，支持 A-Z 与重复使用。"""
        text = (answer or "").upper()
        valid = set(pool)
        found = {}
        for num, letter in re.findall(
                r'(?:^|[\s,;，；])(\d{1,2})\s*[.、:：)）=\-]?\s*([A-Z])(?![A-Z])', text):
            idx = int(num) - 1
            if 0 <= idx < total and letter in valid:
                found.setdefault(idx, letter)
        if found:
            return [found.get(i, "") for i in range(total)]
        seq = [c for c in re.findall(r'(?<![A-Z])([A-Z])(?![A-Z])', text)
               if c in valid]
        return (seq + [""] * total)[:total]

    @staticmethod
    def _parse_matching_letters(answer: str, total: int, pool: List[str]) -> List[str]:
        """把模型输出解析成按空号排序的字母列表。"""
        text = (answer or "").upper()
        valid = set(pool) if pool else set("ABCDEFGH")

        numbered = {}
        for num, letter in re.findall(r'(?:^|[\s,;，；])(\d{1,2})\s*[.、:：)）=\-]?\s*([A-H])(?![A-Z])', text):
            idx = int(num) - 1
            if 0 <= idx < total and letter in valid:
                numbered.setdefault(idx, letter)
        if numbered:
            return [numbered.get(i, "") for i in range(total)]

        seq = [ch for ch in re.findall(r'[A-H]', text) if ch in valid]
        # 去掉题目里常见的 A-F 说明文字造成的重复
        if len(seq) >= total:
            seq = seq[:total]
        return seq or []

    def _fill_unknown(self, q: Question, answer: str) -> bool:
        return False

    @staticmethod
    def _button_text(element) -> str:
        text = element.text or element.get_attribute('aria-label') or ''
        return re.sub(r'\s+', '', text).lower()

    @classmethod
    def _is_navigation_button(cls, element) -> bool:
        text = cls._button_text(element)
        return any(k in text for k in ['上一题', '下一题', '上一页', '下一页', 'prev', 'previous', 'next', 'nextquestion'])

    @classmethod
    def _is_submit_button(cls, element) -> bool:
        text = cls._button_text(element)
        if cls._is_navigation_button(element):
            return False
        if any(k in text for k in ['提交', '确认提交', '完成', 'submit', 'done', 'finish']):
            return True
        tag_name = (element.tag_name or '').lower()
        element_type = (element.get_attribute('type') or '').lower()
        return tag_name == 'button' and element_type == 'submit'

    def submit(self) -> bool:
        priority_selectors = [
            '.submit-bar-pc--btn-1_Xvo',
            'button[type="submit"]',
            'button.submit-btn',
            '.question-common-course-page a.btn',
            '.question-common-course-page .btn',
            'a.btn',
        ]
        for selector in priority_selectors:
            try:
                btns = self.driver.find_elements(By.CSS_SELECTOR, selector)
                for btn in btns:
                    if btn.is_displayed() and btn.is_enabled() and self._is_submit_button(btn):
                        return WebDriverHelper.safe_click(self.driver, btn)
            except:
                continue

        for selector in Selectors.SUBMIT_BUTTON:
            try:
                btns = self.driver.find_elements(By.CSS_SELECTOR, selector)
                for btn in btns:
                    if btn.is_displayed() and btn.is_enabled() and self._is_submit_button(btn):
                        return WebDriverHelper.safe_click(self.driver, btn)
            except:
                continue

        # 老播放器底部「提 交」是个 div.btn（不是 button），上面的选择器容易漏掉；
        # 这里按可见文本兜底点一次，否则整页做完也不会交卷。
        try:
            fallback = self.driver.execute_script("""
                const clean = t => (t || '').replace(/\\s+/g, '');
                const cands = [...document.querySelectorAll('button, a, div, span')];
                for (const el of cands) {
                  if (!el.getClientRects().length) continue;
                  const text = clean(el.innerText);
                  if (text !== '提交' && text !== '交卷' && text !== '确认提交') continue;
                  if (el.querySelector('button, a, div')) continue;
                  return el;
                }
                return null;
            """)
            if fallback is not None:
                print("\t通过文本兜底点击提交按钮")
                return WebDriverHelper.safe_click(self.driver, fallback)
        except Exception:
            pass

        return False

    @staticmethod
    def _strip_choice_noise(answer: str) -> str:
        """去掉 markdown 强调、括号注释和题干式外壳，只留字母骨架。"""
        text = (answer or '')
        # 模型爱写 **CE** / __A__ / `B` / 【C】
        text = re.sub(r'[*`_~]+', '', text)
        text = re.sub(r'[【\[（(]\s*(?:答案|Answer)?\s*[：:]?\s*([A-Za-z][A-Za-z\s,，、/;&+]*)\s*[】\]）)]',
                      r'\1', text)
        return text.strip()

    @classmethod
    def _parse_choice_letters(cls, answer: str, valid_letters: List[str]) -> List[str]:
        answer = cls._clean_extracted_answer(answer)
        answer = cls._strip_choice_noise(answer).rstrip('.。:：').upper()
        if not re.fullmatch(r'[A-Z][A-Z\s,，、/;&+]*', answer):
            return []
        letters = list(dict.fromkeys(re.findall(r'[A-Z]', answer)))
        valid = {letter.upper() for letter in valid_letters}
        return letters if set(letters) <= valid else []

    @classmethod
    def _letters_from_leading_cluster(cls, answer: str, valid_letters: List[str]) -> List[str]:
        """答案前面是纯字母簇、后面跟了解释时，只取前缀那段字母。

        只在「第一个非字母字符之前的字母全部合法」时才认，避免把解释里的
        A/B/C 当成答案（如 'A. 因为 B 选项错误' 会被拒绝而不是误选）。
        """
        text = cls._strip_choice_noise(answer)
        text = cls._clean_extracted_answer(text)
        text = text.strip()
        if not text:
            return []
        head = re.match(r'^([A-Za-z](?:[A-Za-z\s,，、/;&+]*[A-Za-z])?)', text)
        if not head:
            return []
        cluster = head.group(1)
        rest = text[len(cluster):]
        # 字母簇后面必须紧接分隔符或空白，不能是单词的一部分（'CE' in 'CELL'）
        if rest and not re.match(r'^[\s,，、/;&+.:：\-—*)）]', rest):
            return []
        letters = [ch.upper() for ch in re.findall(r'[A-Za-z]', cluster)]
        letters = list(dict.fromkeys(letters))
        valid = {letter.upper() for letter in valid_letters}
        if not letters or not set(letters) <= valid:
            return []
        # 前缀里既可能有 'CE' 这种紧凑写法，也可能有 'A C' 这种空格并列：
        # 空格分隔时按并列处理，连写时按连续字母处理，两种都还原成字母列表
        return letters

    # 解释段的起点：行首，或句读/换行之后，允许前面挂 bullet 和题号残留
    EXPLANATION_SPLIT_RE = re.compile(
        r'(?:^|[\n。；;！!？?]|[ \t]+)[ \t]*[-*•·>#\.\d、\)）]*[ \t]*'
        r'(?:答案依据|简要依据|答案解析|解析要点|解析|依据|答案说明|答案解释|说明|分析|解释|考点|思路'
        r'|Explanation|Rationale|Analysis|Notes?)\s*[：:]?',
        re.IGNORECASE | re.MULTILINE)

    @classmethod
    def _truncate_explanation(cls, answer: str) -> str:
        """截掉答案末尾接的解释段，避免最后一道题把解释一起吞进去。

        日志里「收到: C\n\n答案依据：…」就是最后一道选择题把整段解释当成了答案，
        字母解析自然失败，整组被判 4/5 后重试三次仍失败。
        """
        if not answer:
            return answer
        lines = answer.split('\n')
        kept = [lines[0]]
        for line in lines[1:]:
            if cls.EXPLANATION_HEAD_RE.match(line):
                break
            kept.append(line)
        text = '\n'.join(kept).strip()
        # 解释可能和答案挤在同一行，再按句读边界切一次
        match = cls.EXPLANATION_SPLIT_RE.search(text)
        if match and match.start() > 0:
            text = text[:match.start()].strip()
        return text or answer

    @staticmethod
    def _letters_from_option_text(answer: str, question: Question) -> List[str]:
        """模型把选项原文写回来时，反查对应的选项字母（修复「该填字母却填单词」）。"""
        text = (answer or '').strip()
        if not text:
            return []
        lowered = text.lower()
        hits = []
        for opt in question.options:
            body = (opt.text or '').strip().lower()
            if len(body) < 6:
                continue
            body = re.sub(r'\s+', ' ', body)
            if body and body[:40] in re.sub(r'\s+', ' ', lowered):
                hits.append(opt.letter.upper())
        return list(dict.fromkeys(hits))

    @staticmethod
    def _parse_banked_answer(answer: str, expected_count: int) -> List[str]:
        # 先试严格编号切分：能和小数/百分比区分开。对不上空位数就原样返回空列表，
        # 下面继续走老逻辑，行为与改造前完全一致。
        strict = AnswerExecutor._split_numbered_answers(answer, expected_count)
        if strict:
            print(f"    [调试] 编号切分命中 {expected_count} 空")
            return strict

        result = [''] * expected_count
        answer = AnswerExecutor._normalize_answer_labels(answer)
        answer = re.sub(rf'^{AnswerExecutor.ANSWER_LABEL_PATTERN}\s*[：:]\s*', '', answer.strip(), flags=re.I)
        print(f"    [调试] 清理后答案前200字: {answer[:200]}...")

        matched_any = False
        label_prefix = rf'(?:{AnswerExecutor.ANSWER_LABEL_PATTERN}\s*[：:]\s*)?'
        next_prefix = rf'(?<![$\w])(?:{AnswerExecutor.ANSWER_LABEL_PATTERN}\s*[：:]\s*)?(?:{AnswerExecutor.NUMBER_PREFIX_PATTERN})'

        for i in range(1, expected_count + 1):
            number_prefix = AnswerExecutor._number_prefix_pattern(i)
            pattern = rf'{label_prefix}{number_prefix}\s*(.*?)(?=\s*{next_prefix}\s*|$)'
            match = re.search(pattern, answer, re.DOTALL)

            if match:
                clean_ans = AnswerExecutor._clean_extracted_answer(match.group(1)).replace('\n', ' ')
                result[i - 1] = clean_ans
                matched_any = True
                print(f"    [调试] 成功提取空 {i}: '{clean_ans}'")
            else:
                print(f"    [调试] 题号 {i} 匹配失败或为空")

        if matched_any:
            return result

        print(f"    [调试] 题号匹配完全失效，启动降级切分模式")
        lines = [line.strip() for line in answer.split('\n') if line.strip()]
        content_lines = []

        for line in lines:
            clean = re.sub(
                rf'^(?:{AnswerExecutor.ANSWER_LABEL_PATTERN}\s*[：:]\s*)?(?:{AnswerExecutor.NUMBER_PREFIX_PATTERN})\s*',
                '',
                line,
                flags=re.I
            ).strip()
            if clean and not re.match(r'^\d+$', clean):
                content_lines.append(AnswerExecutor._clean_extracted_answer(clean))

        for i, content in enumerate(content_lines[:expected_count]):
            result[i] = content

        return result

    # course-v2 的 antd 自绘下拉只有合成鼠标事件能打开/选中：
    # Element.click() 与 ActionChains 都不改状态，平台真正监听的是
    # pointerdown -> mousedown -> pointerup -> mouseup -> click 这一串。
    SCOOP_EVENT_JS = r"""
        const el = arguments[0];
        if (!el) return false;
        const rect = el.getBoundingClientRect();
        const opts = {bubbles: true, cancelable: true, view: window,
                      clientX: rect.left + rect.width / 2,
                      clientY: rect.top + rect.height / 2};
        ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click'].forEach(t => {
            const Ctor = (t.indexOf('pointer') === 0 && typeof PointerEvent === 'function')
                ? PointerEvent : MouseEvent;
            el.dispatchEvent(new Ctor(t, opts));
        });
        return true;
    """

    # 在已展开的下拉里按文本找选项行并点它。先精确匹配，再双向包含兜底
    # （模型偶尔会带上冠词或漏掉句末标点）。
    SCOOP_PICK_JS = r"""
        const wrapper = arguments[0];
        const want = arguments[1];
        const norm = t => (t || '').replace(/\s+/g, ' ').trim();
        const key = norm(want).toLowerCase().replace(/[.。]$/, '');
        if (!key) return '';
        const items = [...wrapper.querySelectorAll('li.select-option, .ant-dropdown-menu-item')]
            .filter(el => el.getClientRects().length);
        if (!items.length) return '';
        const textOf = el => norm(el.textContent).toLowerCase().replace(/[.。]$/, '');
        let target = items.find(el => textOf(el) === key);
        if (!target) {
            target = items.find(el => {
                const t = textOf(el);
                return t && (t.includes(key) || key.includes(t));
            });
        }
        if (!target) return '';
        const rect = target.getBoundingClientRect();
        const opts = {bubbles: true, cancelable: true, view: window,
                      clientX: rect.left + rect.width / 2,
                      clientY: rect.top + rect.height / 2};
        ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click'].forEach(t => {
            const Ctor = (t.indexOf('pointer') === 0 && typeof PointerEvent === 'function')
                ? PointerEvent : MouseEvent;
            target.dispatchEvent(new Ctor(t, opts));
        });
        return norm(target.textContent);
    """

    SCOOP_STATE_JS = r"""
        const wrapper = arguments[0];
        if (!wrapper) return '';
        const box = wrapper.querySelector('.user-answer-text');
        return ((box && box.textContent) || '').replace(/\s+/g, ' ').trim();
    """

    # 读下拉当前是否展开、这道空是否已被平台批改（answer-right / answer-wrong）。
    # 批改后的空点开菜单还能看见选项，但选中事件被忽略，必须提前识别，
    # 否则会白点三次还以为是自己点不中。
    SCOOP_FLAGS_JS = r"""
        const wrapper = arguments[0];
        if (!wrapper) return {open: false, graded: ''};
        const dd = wrapper.querySelector('.ant-dropdown');
        const trig = wrapper.querySelector('.ant-dropdown-trigger');
        const cls = (trig && trig.className) || '';
        const graded = cls.indexOf('answer-right') >= 0 ? 'right'
                     : (cls.indexOf('answer-wrong') >= 0 ? 'wrong' : '');
        return {
            open: dd ? dd.className.indexOf('ant-dropdown-hidden') < 0 : false,
            graded: graded
        };
    """

    def _scoop_shown(self, wrapper) -> str:
        try:
            return (self.driver.execute_script(self.SCOOP_STATE_JS, wrapper) or '').strip()
        except Exception:
            return ''

    def _scoop_dispatch(self, element) -> bool:
        try:
            return bool(self.driver.execute_script(self.SCOOP_EVENT_JS, element))
        except Exception:
            return False

    def _scoop_flags(self, wrapper) -> dict:
        try:
            flags = self.driver.execute_script(self.SCOOP_FLAGS_JS, wrapper) or {}
        except Exception:
            flags = {}
        return {'open': bool(flags.get('open')), 'graded': str(flags.get('graded') or '')}

    def _fill_scoop_select(self, wrapper, answer: str) -> bool:
        """选中 course-v2 antd 下拉里的一项，回读 .user-answer-text 校验。

        绝不能改写 .user-answer-text 造「看着像选中」——平台提交时读的是它自己的
        React state，改 DOM 只会让页面显示答案、提交后整题 0 分。
        """
        want = re.sub(r'\s+', ' ', (answer or '')).strip()
        if not want:
            return False
        current = self._scoop_shown(wrapper)
        if current and current.lower().replace('.', '') == want.lower().replace('.', ''):
            return True

        try:
            trigger = wrapper.find_element(By.CSS_SELECTOR, '.ant-dropdown-trigger')
        except Exception:
            return False

        # 长页面的下面几个空不在视口里，把宿主滚到中间再开菜单，
        # 否则菜单会渲染到屏幕外，行元素量出 0 尺寸、合成事件全落空。
        try:
            self.driver.execute_script(SCROLL_CENTER_SMOOTH_JS, wrapper)
            time.sleep(0.2)
        except Exception:
            pass

        flags = self._scoop_flags(wrapper)
        if flags['graded']:
            # 已经批改过的空改不了（点开菜单照样能看见选项，但事件被忽略），
            # 再点只会浪费三轮，直接说明情况让上层跳过。
            print("         这道空已被平台批改，无法改选")
            return False

        for attempt in range(3):
            # 菜单若是本来就展开的（上一轮没关掉），再点 trigger 会把它关掉，
            # 于是「打开」变成「关闭」，选项一个都点不中。先按状态决定要不要点。
            if not self._scoop_flags(wrapper)['open']:
                self._scoop_dispatch(trigger)
                time.sleep(0.25 + 0.1 * attempt)
            try:
                picked = self.driver.execute_script(self.SCOOP_PICK_JS, wrapper, want) or ''
            except Exception:
                picked = ''
            if not picked:
                # 没命中就收起，下一轮重新按正常路径展开
                self._scoop_dispatch(trigger)
                time.sleep(0.15)
                continue
            time.sleep(0.2)
            shown = self._scoop_shown(wrapper)
            if shown and (want.lower() in shown.lower() or shown.lower() in want.lower()):
                return True
            print(f"         点了 '{picked[:24]}' 但显示仍是 '{shown[:24]}'")

        final = self._scoop_flags(wrapper)
        if final['graded']:
            print("         这道空已被平台批改，无法改选")
        return False

    def _fill_dropdown_select(self, q: Question, answer: str) -> bool:
        answers = self._parse_banked_answer(answer, len(q.banked_blanks))
        print(f"      解析答案: {answers}")
        print(f"      填空数量: {len(q.banked_blanks)}")

        success_count = 0

        for i, (blank, ans) in enumerate(zip(q.banked_blanks, answers)):
            if not ans:
                continue

            try:
                print(f"      空{i + 1}: '{ans}'")
                select_wrapper = blank['element']

                if blank.get('mode') == 'scoop':
                    if self._fill_scoop_select(select_wrapper, ans):
                        print(f"         已选中: {self._scoop_shown(select_wrapper)[:30]}")
                        success_count += 1
                    else:
                        print(f"         下拉选项里没有 '{ans}' 或点不中")
                    continue

                self.driver.execute_script(
                    SCROLL_CENTER_SMOOTH_JS,
                    select_wrapper
                )
                time.sleep(0.5)

                trigger = select_wrapper.find_element(By.CSS_SELECTOR, '.ant-dropdown-trigger')

                actions = ActionChains(self.driver)
                actions.move_to_element(trigger).click().perform()
                print(f"         点击触发器打开下拉")
                time.sleep(0.8)

                dropdown_menu = None
                for attempt in range(5):
                    try:
                        dropdown_menu = WebDriverWait(self.driver, 2).until(
                            EC.presence_of_element_located((
                                By.CSS_SELECTOR,
                                '.ant-dropdown:not(.ant-dropdown-hidden) .ant-dropdown-menu, '
                                '.ant-select-dropdown:not(.ant-select-dropdown-hidden) .ant-select-item'
                            ))
                        )
                        if dropdown_menu.is_displayed():
                            break
                    except:
                        pass
                    time.sleep(0.3)

                if not dropdown_menu:
                    print(f"         下拉菜单未出现，尝试备选方案")
                    if self._force_select_by_js(select_wrapper, ans):
                        success_count += 1
                    continue

                option_selectors = [
                    f'.ant-dropdown-menu-item:contains("{ans}")',
                    f'.ant-select-item-option:contains("{ans}")',
                    f'.ant-dropdown-menu-item[title="{ans}"]',
                    '//li[contains(@class,"ant-dropdown-menu-item") and contains(text(),"{}")]'.format(ans),
                    '//div[contains(@class,"ant-select-item-option-content") and contains(text(),"{}")]'.format(ans)
                ]

                option_clicked = False

                for selector in option_selectors[:3]:
                    try:
                        options = self.driver.find_elements(By.CSS_SELECTOR,
                                                            selector.replace(f':contains("{ans}")', ''))
                        for opt in options:
                            if ans.lower() in opt.text.lower() and opt.is_displayed():
                                ActionChains(self.driver).move_to_element(opt).click().perform()
                                print(f"         点击选项: {opt.text[:20]}")
                                option_clicked = True
                                break
                        if option_clicked:
                            break
                    except Exception as e:
                        continue

                if not option_clicked:
                    for xpath in option_selectors[3:]:
                        try:
                            option = self.driver.find_element(By.XPATH, xpath)
                            if option.is_displayed():
                                ActionChains(self.driver).move_to_element(option).click().perform()
                                print(f"         XPath点击选项")
                                option_clicked = True
                                break
                        except:
                            continue

                if option_clicked:
                    time.sleep(0.5)

                    try:
                        answer_text_elem = select_wrapper.find_element(By.CSS_SELECTOR, '.user-answer-text')
                        displayed_text = answer_text_elem.text.strip()
                        trigger_class = trigger.get_attribute('class') or ''

                        if ans.lower() in displayed_text.lower() or 'empty' not in trigger_class:
                            print(f"         验证成功，显示文本: {displayed_text[:20]}")
                            success_count += 1
                        else:
                            print(f"         视觉反馈异常，文本: {displayed_text[:20]}")
                            self._sync_react_state(select_wrapper, ans)

                    except Exception as e:
                        print(f"         验证失败: {str(e)[:50]}")
                        success_count += 1

                else:
                    print(f"         未找到选项 '{ans}'")
                    if self._force_select_by_js(select_wrapper, ans):
                        success_count += 1

            except Exception as e:
                print(f"        处理空{i + 1}失败: {str(e)[:50]}")
                logger.error(f"详细错误: {str(e)}", exc_info=True)
                continue

        wanted = sum(1 for ans in answers if ans)
        if not wanted:
            return False
        # 只要有一个空没选上就判失败：整题只要缺一个空，提交后这题照样 0 分，
        # 还会挡住 _repair_questions 的二次修正。
        if success_count < wanted:
            print(f"      仅选中 {success_count}/{wanted} 个空")
            return False
        return True

    def _fill_listening_fill_in(self, q: Question, answer: str) -> bool:
        answers = self._parse_banked_answer(answer, len(q.inputs))

        print(f"\t解析答案: {answers}")
        print(f"\t输入框数量: {len(q.inputs)}")

        success_count = 0
        for i, (blank_info, ans) in enumerate(zip(q.banked_blanks, answers)):
            if ans and blank_info['input']:
                original_ans = ans
                ans = self._normalize_listening_blank_answer(blank_info, ans)
                if ans != original_ans:
                    print(f"\t空{i + 1}: {original_ans} -> {ans}")
                else:
                    print(f"\t空{i + 1}: {ans}")
                if self._fill_text_input_verified(blank_info['input'], ans):
                    success_count += 1
                else:
                    print(f"\t空{i + 1}: 写入后校验失败")

        return success_count > 0

    def _normalize_listening_blank_answer(self, blank_info: Dict[str, Any], answer: str) -> str:
        ans = self._clean_extracted_answer(answer)
        ans = re.sub(r'\s+', ' ', ans).strip()
        left = (blank_info.get('left_context') or '').lower()
        right = (blank_info.get('right_context') or '').lower()

        if re.search(r"\b(to|for|at|in|on)\s*$", left):
            prep = re.search(r"\b(to|for|at|in|on)\s*$", left).group(1)
            ans = re.sub(rf"^{prep}\s+", "", ans, flags=re.I).strip()

        if right.startswith("at ") or right.startswith("at the "):
            ans = re.sub(r"\s+at\s+.+$", "", ans, flags=re.I).strip()
        if right.startswith("in ") or right.startswith("in the "):
            ans = re.sub(r"\s+in\s+.+$", "", ans, flags=re.I).strip()

        if len(ans.split()) > 8:
            for connector in [' at ', ' in ', ' to ', ' and ']:
                if connector in ans.lower():
                    ans = re.split(connector, ans, flags=re.I)[0].strip()
                    break

        if self._listening_left_expects_ing(left):
            ans = self._to_present_participle_phrase(ans)

        return ans

    @staticmethod
    def _listening_left_expects_ing(left_context: str) -> bool:
        left = left_context.strip().lower()
        return bool(re.search(r"\b(?:i'm|we're|you're|they're|he's|she's|is|are|am)\s*$", left))

    @staticmethod
    def _to_present_participle_phrase(answer: str) -> str:
        replacements = {
            'go': 'going',
            'have': 'having',
            'get': 'getting',
            'meet': 'meeting',
            'visit': 'visiting',
            'watch': 'watching',
            'see': 'seeing',
            'start': 'starting',
        }
        match = re.match(r"^([A-Za-z]+)\b(.*)$", answer.strip())
        if not match:
            return answer

        verb = match.group(1)
        rest = match.group(2)
        lower = verb.lower()
        if lower.endswith('ing'):
            return answer
        if lower in replacements:
            replacement = replacements[lower]
            if verb[:1].isupper():
                replacement = replacement[:1].upper() + replacement[1:]
            return replacement + rest
        return answer

    def _force_select_by_js(self, select_wrapper, value: str) -> bool:
        try:
            js = """
            var wrapper = arguments[0];
            var value = arguments[1];

            var trigger = wrapper.querySelector('.ant-dropdown-trigger');
            var events = ['mousedown', 'focus', 'click', 'input', 'change', 'blur'];

            events.forEach(function(eventType) {
                var event = new Event(eventType, { bubbles: true, cancelable: true });
                trigger.dispatchEvent(event);
            });

            var textElem = wrapper.querySelector('.user-answer-text');
            if (textElem) {
                textElem.innerHTML = '<p>' + value + '</p>';
                textElem.textContent = value;
            }

            trigger.classList.remove('empty');
            trigger.classList.add('selected');

            var reactKey = Object.keys(trigger).find(k => k.startsWith('__react'));
            if (reactKey) {
                var fiber = trigger[reactKey];
                while (fiber) {
                   if (fiber.memoizedProps && fiber.memoizedProps.onChange) {
                    fiber.memoizedProps.onChange(value);
                    return 'react_onChange_triggered';
                }
                fiber = fiber.return || fiber._debugOwner;
            }
        }

        var formEvent = new Event('submit', { bubbles: true });
        var form = trigger.closest('form');
        if (form) form.dispatchEvent(formEvent);

        return 'dom_updated';
        """

            result = self.driver.execute_script(js, select_wrapper, value)
            print(f"        JS强制设置结果: {result}")

            time.sleep(0.3)
            text_elem = select_wrapper.find_element(By.CSS_SELECTOR, '.user-answer-text')
            return value.lower() in text_elem.text.lower()

        except Exception as e:
            print(f"        JS强制设置失败: {str(e)[:50]}")
            return False

    def _sync_react_state(self, select_wrapper, value: str) -> bool:
        try:
            js = """
            var wrapper = arguments[0];
            var value = arguments[1];

            wrapper.setAttribute('data-selected-value', value);

            var hiddenInput = wrapper.querySelector('input[type="hidden"]');
            if (hiddenInput) {
                hiddenInput.value = value;
                hiddenInput.dispatchEvent(new Event('change', { bubbles: true }));
            }

            if (!window.__formData) window.__formData = {};
            var scoopIndex = wrapper.closest('[data-scoop-index]')?.getAttribute('data-scoop-index');
            if (scoopIndex) {
                window.__formData[scoopIndex] = value;
            }

            return true;
            """
            return self.driver.execute_script(js, select_wrapper, value)
        except:
            return False


# ============================================================================
# 新版 ipublish 播放器（course-v3 教材）适配
# ----------------------------------------------------------------------------
# 新农科大学英语等 course-v3 教材的题目不在顶层文档里：
#
#   ucontent.unipus.cn/_ipublishpc_default/pc.html      ← 播放器外壳（顶层文档）
#     └─ iframe#ipublish-pc-book-easy-iframe
#          └─ ipub.unipus.cn/learner/textbook/book/...  ← 题目 DOM（内容层）
#
# 旧版 .layoutBody-container / .question-common-abs-* 在顶层文档里全部失效，
# 内容层改用 data-ipublish-* 标记：
#
#   [data-ipublish-question-group-type="fill_blanks_group"]      题目组（提交单位）
#   [data-question-id][data-ipublish-question-type]              单题
#   span[data-dig-empty-id] > input[class*="answer_answerInput"] 填空空位
#   [data-option-value]                                          选词候选
#   div[class*="strongItem"]                                     单选选项字母
#   div[class*="answer_optionTF"]                                判断 T/F 选项
#   [data-ipublish-event-type="question-submit"]                 组内提交（已作答后变「重新作答」）
#
# CSS Modules 类名带 __hash 后缀（甚至含 +），只能按片段匹配，
# 例如 input[class*="answer_answerInput"]，不能写 input.answer_answerInput。
# ============================================================================


class PublishPlayer:
    """course-v3 ipublish 播放器：外壳/内容层切换与题目组状态判断。"""

    FRAME_CSS = (
        'iframe#ipublish-pc-book-easy-iframe',
        'iframe[id*="ipublish"][id*="iframe"]',
        'iframe[src*="ipub.unipus.cn"]',
    )
    SHELL_HOST_HINT = 'ucontent.unipus.cn'
    SHELL_PATH_HINT = 'publishpc_default'

    GROUP_CSS = '[data-ipublish-question-group-type]'
    QUESTION_CSS = '[data-question-id]'
    SUBMIT_CSS = '[data-ipublish-event-type="question-submit"]'

    SUBMITTED_KEYWORDS = ('重新作答', '已提交', '查看答案', '已批改')

    @staticmethod
    def reset(driver) -> None:
        """回到顶层文档；没有 iframe 或已被清理时静默忽略。"""
        try:
            driver.switch_to.default_content()
        except Exception:
            pass

    @classmethod
    def find_frame(cls, driver):
        """在顶层文档定位内容 iframe，找不到返回 None。"""
        cls.reset(driver)
        for css in cls.FRAME_CSS:
            try:
                frames = driver.find_elements(By.CSS_SELECTOR, css)
            except Exception:
                continue
            if frames:
                return frames[0]
        return None

    @classmethod
    def has_content_frame(cls, driver) -> bool:
        return cls.find_frame(driver) is not None

    @classmethod
    def is_publish_page(cls, driver) -> bool:
        """当前页面是否为新版 ipublish 播放器（course-v3）。

        判定条件（满足其一）：
        1. 地址是播放器外壳（ucontent.unipus.cn + _ipublishpc_default）；
        2. 内容 iframe 里确实有 ipublish 的题目组/提交按钮标记。

        第 2 条要求真的看到标记，避免旧教材页面上恰好嵌了 ipub 域名的
        iframe 时被误判成 course-v3，把旧版解析流程顶掉。
        """
        try:
            url = driver.current_url or ''
        except Exception:
            url = ''
        if cls.SHELL_HOST_HINT in url and cls.SHELL_PATH_HINT in url:
            return True

        frame = cls.find_frame(driver)
        if frame is None:
            return False
        try:
            driver.switch_to.frame(frame)
            try:
                return bool(driver.find_elements(By.CSS_SELECTOR, cls.GROUP_CSS)
                            or driver.find_elements(By.CSS_SELECTOR, cls.SUBMIT_CSS))
            finally:
                cls.reset(driver)
        except Exception:
            cls.reset(driver)
            return False

    @staticmethod
    def find_submit_button(group):
        """组内「提交」按钮：优先可见的，都不可见就退回第一个。

        PublishQuestionParser.submit_button 与 PublishAnswerExecutor.find_submit_button
        原来各写了一份逐字相同的实现（连 buttons[0] 兜底都一样），行为必须保持一致，
        否则「判已提交」和「点提交」会看不同的按钮。这里只留一份，两边都转发过来。
        group 为 None 时 find_elements 抛 AttributeError，被下面 except 吃掉返回 None。
        """
        try:
            buttons = group.find_elements(By.CSS_SELECTOR, PublishPlayer.SUBMIT_CSS)
        except Exception:
            return None
        for button in buttons:
            try:
                if button.is_displayed():
                    return button
            except Exception:
                continue
        return buttons[0] if buttons else None

    @staticmethod
    def button_text(element) -> str:
        """读取按钮/标签文本，兼容只有内部 span 有文字的实现。"""
        text = ''
        try:
            text = element.text or ''
        except Exception:
            text = ''
        if not text:
            try:
                text = element.get_attribute('innerText') or ''
            except Exception:
                text = ''
        if not text:
            try:
                # 折叠面板中的已完成组没有 innerText，仍应识别「重新作答」。
                text = element.get_attribute('textContent') or ''
            except Exception:
                text = ''
        return re.sub(r'\s+', '', text)


class PublishFrameContext:
    """进入 ipublish 内容 iframe 的上下文管理器，退出时回到顶层文档。"""

    def __init__(self, driver):
        self.driver = driver
        self.entered = False

    def __enter__(self):
        self.entered = self.enter()
        return self

    def __exit__(self, *_exc):
        PublishPlayer.reset(self.driver)
        return False

    def enter(self) -> bool:
        for _ in range(3):
            frame = PublishPlayer.find_frame(self.driver)
            if frame is None:
                return False
            try:
                self.driver.switch_to.frame(frame)
                self.entered = True
                return True
            except Exception:
                time.sleep(0.5)
        return False


@dataclass(frozen=True)
class PublishTaskScope:
    """同一 iframe 中当前目录任务的正文范围；保存锚点以兼容批改后的 DOM 重建。"""

    document_url: str
    start_anchor: str = ''
    end_anchor: str = ''
    title: str = ''
    block_only: bool = False

    @classmethod
    def capture_visible(cls, driver):
        """快速处理只取视口中的题块；iframe 初始锚点不随手动滚动更新。"""
        state = driver.execute_script("""
            const selector = '[data-lexical-node-type="question-block"]';
            const blocks = [...document.querySelectorAll(selector + ', [data-ipublish-question-group-type]')]
                .filter(el => el.matches(selector) || !el.closest(selector));
            const candidates = blocks.map(el => {
                const r = el.getBoundingClientRect();
                let top = Math.max(0, r.top), bottom = Math.min(innerHeight, r.bottom);
                let left = Math.max(0, r.left), right = Math.min(innerWidth, r.right);
                for (let p = el.parentElement; p; p = p.parentElement) {
                    const style = getComputedStyle(p), box = p.getBoundingClientRect();
                    if (/auto|scroll|hidden|clip/.test(style.overflowY)) {
                        top = Math.max(top, box.top); bottom = Math.min(bottom, box.bottom);
                    }
                    if (/auto|scroll|hidden|clip/.test(style.overflowX)) {
                        left = Math.max(left, box.left); right = Math.min(right, box.right);
                    }
                }
                const anchor = el.dataset.lexicalNodeAnchor || el.id;
                const visible = el.getClientRects().length && right > left && bottom > top;
                return {el, anchor, height: visible ? bottom - top : 0};
            }).filter(item => item.anchor && item.height > 0)
              .sort((a, b) => b.height - a.height);
            if (!candidates.length) return {error: '当前视口没有题目，请先滚动到需要处理的题块'};
            const {el, anchor} = candidates[0];
            const root = el.closest('.editor-content') || document.body;
            const headings = [...root.querySelectorAll('h1,h2,h3,h4,h5,h6')].filter(head =>
                !head.closest('[data-ipublish-question-group-type]') &&
                (head.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING));
            const heading = headings[headings.length - 1];
            return {document_url: location.href.split('#')[0], start_anchor: anchor,
                    title: heading ? (heading.innerText || heading.textContent || '').trim() : '当前题块',
                    block_only: true};
        """)
        if not state or state.get('error'):
            raise ValueError((state or {}).get('error', '无法定位当前可见题块'))
        return cls(**state)

    @classmethod
    def capture(cls, driver, anchor: str = ''):
        """调用前进入内容层。无法确认任务边界时抛错，禁止退回整单元作答。"""
        state = driver.execute_script("""
            const anchor = arguments[0] || decodeURIComponent(location.hash.slice(1));
            const url = location.href.split('#')[0];
            const find = id => document.getElementById(id) ||
                [...document.querySelectorAll('[data-lexical-node-anchor]')]
                    .find(el => el.dataset.lexicalNodeAnchor === id);
            if (!anchor) {
                if (document.querySelector('[data-lexical-node-type="heading"], [data-marker-id*="#"]'))
                    return {error: '没有当前任务锚点'};
                return {document_url: url};
            }
            const start = find(anchor);
            if (!start) return {error: '找不到当前任务正文锚点: ' + anchor};
            const title = (start.innerText || start.textContent || '').trim();
            if (!/^H[1-6]$/.test(start.tagName)) {
                if (start.matches('[data-lexical-node-type="question-block"], ' +
                                  '[data-ipublish-question-group-type]'))
                    return {document_url: url, start_anchor: anchor, title, block_only: true};
                return {error: '当前任务锚点不是可识别的章节标题或题块'};
            }
            const root = start.closest('.editor-content') || document.body;
            const rank = Number(start.tagName.slice(1));
            const end = [...root.querySelectorAll('h1,h2,h3,h4,h5,h6')].find(el =>
                !el.closest('[data-ipublish-question-group-type]') &&
                Number(el.tagName.slice(1)) <= rank &&
                (start.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING));
            const endAnchor = end && (end.dataset.lexicalNodeAnchor || end.id);
            if (end && !endAnchor) return {error: '下一任务标题缺少定位锚点'};
            return {document_url: url, start_anchor: anchor, end_anchor: endAnchor || '', title};
        """, anchor)
        if not state or state.get('error'):
            raise ValueError((state or {}).get('error', '无法读取当前任务范围'))
        return cls(**state)

    def select(self, driver, groups: List[Dict]) -> List[Dict]:
        """校验文档与边界后筛选组；忽略视口位置，折叠题也按正文所属任务判断。"""
        result = driver.execute_script("""
            const [url, startId, endId, blockOnly, groups] = arguments;
            const find = id => document.getElementById(id) ||
                [...document.querySelectorAll('[data-lexical-node-anchor]')]
                    .find(el => el.dataset.lexicalNodeAnchor === id);
            if (location.href.split('#')[0] !== url) return null;
            const start = startId ? find(startId) : null, end = endId ? find(endId) : null;
            if ((startId && !start) || (endId && !end)) return null;
            if (end && !(start.compareDocumentPosition(end) & Node.DOCUMENT_POSITION_FOLLOWING))
                return null;
            return groups.map(group => {
                if (!group.isConnected) return false;
                if (!start) return true;
                if (blockOnly) return start === group || start.contains(group);
                return (start === group || start.contains(group) ||
                    !!(start.compareDocumentPosition(group) & Node.DOCUMENT_POSITION_FOLLOWING)) &&
                    (!end || !!(group.compareDocumentPosition(end) & Node.DOCUMENT_POSITION_FOLLOWING));
            });
        """, self.document_url, self.start_anchor, self.end_anchor, self.block_only,
             [state['element'] for state in groups])
        if result is None:
            raise ValueError('当前任务文档或边界已变化，停止作答以免越界')
        return [state for state, included in zip(groups, result) if included]


class PublishQuestionParser:
    """course-v3 播放器题目解析：按 data-ipublish-* 标记读取题目组。"""

    GROUP_KINDS = {
        'single_choice_group': 'choice',
        'multiple_choice_group': 'choice',
        'multi_choice_group': 'choice',
        'true_false_group': 'true_false',
        'fill_blanks_group': 'fill',
        'fill_blanks_choice_group': 'fill',
        'fill_blanks_dropdown_group': 'dropdown',
        'short_answer_group': 'text',
        'translation_group': 'text',
        'writing_group': 'text',
        'multi_media_upload_group': 'upload',
        'rich_text_read_group': 'skip',
        'discussion_group': 'skip',
        'text_match_group': 'link_match',
        'oral_personal_state_group': 'record',
        'oral_sentence_scoop_group': 'record',
        'evaluation_group': 'evaluation',
        'vocabulary_group': 'record',
    }

    # 行/字母上的选中标记。各版本类名不完全一样，但都不会把「未选中」写成
    # 带 selected/checked 的样子，所以只认这些整词，别再拿 'sele' 做子串匹配。
    SELECTED_MARK_TOKENS = ('selected', 'checked', 'active', 'chosen')

    @classmethod
    def _has_selected_mark(cls, class_text: str) -> bool:
        for token in re.split(r'[\s_\-]+', (class_text or '').lower()):
            if not token:
                continue
            if token in cls.SELECTED_MARK_TOKENS:
                return True
            if token.endswith('selected') or token.endswith('checked'):
                return True
        return False

    QUESTION_TYPE_KINDS = {
        'single_choice': 'choice',
        'multiple_choice': 'choice',
        'true_false': 'true_false',
        'fill_blanks': 'fill',
        'fill_blanks_choice': 'fill',
        'fill_blanks_dropdown': 'dropdown',
        'short_answer': 'text',
        'translation': 'text',
        'writing': 'text',
        'oral_personal_state': 'record',
        'oral_sentence_scoop': 'record',
        'evaluation': 'evaluation',
    }
    CHOICE_HEADER_SKIP = 'strongListView'
    EXPLANATION_PLACEHOLDERS = ('请输入',)
    TITLE_NOISE_WORDS = ('自动判题', 'AI判题', 'AI 判题', '计分', '已提交', '重新作答', '提交')
    TRUE_FALSE_LABELS = {'T': ('T', 'TRUE', '正确'), 'F': ('F', 'FALSE', '错误')}

    def __init__(self, driver):
        self.driver = driver
        self.unsupported: List[str] = []

    # ---- 题目组 ---------------------------------------------------------
    @classmethod
    def classify_group(cls, group_type: str) -> str:
        return cls.GROUP_KINDS.get((group_type or '').strip(), 'unknown')

    def collect_groups(self) -> List[Dict[str, Any]]:
        """读取内容层全部题目组（调用前需已进入内容 iframe）。"""
        groups = []
        try:
            elements = self.driver.find_elements(By.CSS_SELECTOR, PublishPlayer.GROUP_CSS)
        except Exception:
            return groups
        for element in elements:
            group_type = (element.get_attribute('data-ipublish-question-group-type') or '').strip()
            if not group_type:
                continue
            try:
                visible = element.is_displayed()
            except Exception:
                visible = False
            groups.append({
                'element': element,
                'type': group_type,
                'kind': self.classify_group(group_type),
                'visible': visible,
            })
        return groups

    def submit_button(self, group):
        return PublishPlayer.find_submit_button(group)

    def group_submitted(self, group) -> bool:
        """已批改/已提交的题目组不再重复作答。"""
        button = self.submit_button(group)
        if button is None:
            return False
        text = PublishPlayer.button_text(button)
        return any(keyword in text for keyword in PublishPlayer.SUBMITTED_KEYWORDS)

    def group_key(self, group) -> str:
        """题目组指纹：组 id + 题目 id，用于去重。"""
        group_id = group.get_attribute('id') or ''
        group_type = group.get_attribute('data-ipublish-question-group-type') or ''
        question_ids = []
        for node in self._question_nodes(group):
            try:
                question_ids.append(node.get_attribute('data-question-id') or '')
            except Exception:
                continue
        if not group_id and not question_ids:
            return f'{group_type}:{self.element_text(group, 120)}'
        return f'{group_type}:{group_id}:{",".join(question_ids)}'

    # ---- 文本工具 -------------------------------------------------------
    @staticmethod
    def clean_text(text: str, limit: Optional[int] = 4000) -> str:
        text = re.sub(r'[ \t]+', ' ', text or '')
        text = re.sub(r'\n{3,}', '\n\n', text)
        return text.strip()[:limit]

    def element_text(self, element, limit: Optional[int] = 4000) -> str:
        text = ''
        try:
            text = element.text or ''
        except Exception:
            text = ''
        if not text.strip():
            try:
                text = self.driver.execute_script(
                    'return arguments[0] && arguments[0].innerText ? arguments[0].innerText : "";',
                    element) or ''
            except Exception:
                text = ''
        return self.clean_text(text, limit)

    def _stem_text(self, node, skip_class: str = '') -> str:
        """题目正文：Lexical 只读编辑器里的文本块（跳过选项区/理由框）。"""
        try:
            contents = node.find_elements(By.CSS_SELECTOR, '.editor-content')
        except Exception:
            contents = []
        parts = []
        for content in contents:
            try:
                if content.find_elements(By.XPATH, 'ancestor::*[contains(@class, "q-answer-and-analysis")]'):
                    continue
            except Exception:
                pass
            if skip_class:
                try:
                    ancestor = content.find_elements(
                        By.XPATH, f'ancestor::*[contains(@class, "{skip_class}")]')
                    if ancestor:
                        continue
                except Exception:
                    pass
            text = self.element_text(content, limit=None)
            if text and text not in parts:
                parts.append(text)
        return self.clean_text('\n\n'.join(parts), limit=None) if parts else self._fallback_text(node)

    def _fallback_text(self, node) -> str:
        return self._dom_text(node, limit=None)

    def _dom_text(self, node, numbered: bool = False, limit: Optional[int] = 4000) -> str:
        """剔除作答 UI，保留段落/表格边界；脱离文档的 clone.innerText 会粘连文本。"""
        script = """
        var node = arguments[0];
        if (!node) { return ""; }
        var clone = node.cloneNode(true);
        if (arguments[1]) {
            clone.querySelectorAll('span[data-dig-empty-id]').forEach((blank, i) => {
                blank.replaceWith(document.createTextNode('(' + (i + 1) + ')'));
            });
        }
        var drop = '[class*="options"], [class*="ListView"], [class*="shortAnswerWrap"], ' +
                   'textarea, input, button, [data-ipublish-event-type], ' +
                   '[class*="answerPreview"], [class*="upload"], [class*="title-content"], ' +
                   '[data-option-value], [class*="answerContent"], audio, video, ' +
                   'script, style, [aria-hidden="true"]';
        clone.querySelectorAll(drop).forEach(function (el) { el.remove(); });
        function text(el) {
            if (el.nodeType === Node.TEXT_NODE) return el.textContent;
            if (el.nodeType !== Node.ELEMENT_NODE) return '';
            if (el.tagName === 'BR') return '\\n';
            const children = Array.from(el.childNodes).map(text).join('');
            if (/^(TD|TH)$/.test(el.tagName)) return children.trim() + '\\t';
            if (/^(P|DIV|H[1-6]|LI|TR|TABLE|UL|OL|BLOCKQUOTE)$/.test(el.tagName))
                return '\\n' + children + '\\n';
            return children;
        }
        return text(clone);
        """
        try:
            text = self.driver.execute_script(script, node, numbered) or ''
        except Exception:
            text = ''
        # 表格的单元格使用分隔符，避免列标题和答案空位粘在一起。
        text = re.sub(r'\t[ \t]*\n', '\n', text).replace('\t', ' | ')
        return self.clean_text(text, limit)

    def group_direction(self, group) -> str:
        """收集组标题及小题外的公共题面，不混入各题选项或已答内容。"""
        text = ''
        try:
            titles = group.find_elements(
                By.CSS_SELECTOR, '[class*="title-content"], [class*="titleContent"]')
        except Exception:
            titles = []
        for title in titles:
            text = self.element_text(title, 300)
            if text:
                break
        for word in self.TITLE_NOISE_WORDS:
            text = text.replace(word, '')
        text = re.sub(r'得分[：:]\s*\d+(?:\.\d+)?\s*分', '', text)
        text = re.sub(r'小题\s*\d+', '', text)
        text = re.sub(r'^\s*\d+\s*分\s*$', '', text)
        title = re.sub(r'\s+', ' ', text).strip()
        try:
            introductions = self.driver.execute_script("""
                const group = arguments[0];
                return Array.from(group.querySelectorAll('.editor-content'))
                    .filter(el => !el.closest('[data-question-id]') &&
                        el.closest('[data-ipublish-question-group-type]') === group)
                    .map(el => el.innerText || '').filter(text => text.trim());
            """, group) or []
        except Exception:
            introductions = []
        preceding = self._preceding_direction(group)
        parts = list(dict.fromkeys([part for part in [preceding, title, *introductions] if part]))
        return self.clean_text('\n'.join(parts), 12000)

    def _preceding_direction(self, group) -> str:
        """Lexical 题块前连续的正文/提示块也是题面，不能只读组内的作答占位语。"""
        try:
            blocks = self.driver.execute_script("""
                const block = arguments[0].closest('[data-lexical-node-type="question-block"]');
                const parts = [];
                for (let el = block && block.previousElementSibling; el && parts.length < 12;
                     el = el.previousElementSibling) {
                    const type = el.getAttribute('data-lexical-node-type') || '';
                    if (!/^(base-paragraph|paragraph|highlight-block|table|list)$/.test(type) &&
                        !/^(P|TABLE|UL|OL|BLOCKQUOTE)$/.test(el.tagName)) break;
                    if (el.querySelector('[data-ipublish-question-group-type]')) break;
                    parts.unshift(el);
                }
                return parts;
            """, group) or []
            return '\n\n'.join(filter(None, (self._dom_text(block, limit=12000) for block in blocks)))
        except Exception:
            return ''

    # ---- 题目节点 -------------------------------------------------------
    def _question_nodes(self, group) -> List[Any]:
        """组内最外层题目节点（排除带 data-option-value 的候选项）。"""
        nodes = []
        try:
            candidates = group.find_elements(By.CSS_SELECTOR, PublishPlayer.QUESTION_CSS)
        except Exception:
            return nodes
        for node in candidates:
            try:
                if node.get_attribute('data-option-value'):
                    continue
                if node.find_elements(
                        By.XPATH, 'ancestor::*[@data-question-id][not(@data-option-value)]'):
                    continue
            except Exception:
                continue
            nodes.append(node)
        return nodes

    @staticmethod
    def _question_type(node) -> str:
        try:
            tagged = node.find_elements(By.CSS_SELECTOR, '[data-ipublish-question-type]')
        except Exception:
            tagged = []
        for element in tagged:
            value = (element.get_attribute('data-ipublish-question-type') or '').strip()
            if value:
                return value
        try:
            return (node.get_attribute('data-ipublish-question-type') or '').strip()
        except Exception:
            return ''

    # ---- 解析入口 -------------------------------------------------------
    def parse_group(self, group, group_type: str, start_number: int = 1) -> List[Question]:
        """解析单个题目组；不支持的题型记入 unsupported 并返回空列表。"""
        kind = self.classify_group(group_type)
        if kind == 'unknown':
            # 播放器新增了未登记的组类型时，退回题目自身的 data-ipublish-question-type
            kind = self._kind_from_questions(group)
        if kind == 'choice':
            return self._parse_choices(group, group_type, start_number)
        if kind == 'true_false':
            return self._parse_true_false(group, start_number)
        if kind == 'fill':
            return self._parse_fill_blanks(group, start_number, dropdown=False)
        if kind == 'dropdown':
            return self._parse_fill_blanks(group, start_number, dropdown=True)
        if kind == 'text':
            return self._parse_text(group, start_number)
        if kind == 'link_match':
            return self._parse_link_match(group, start_number)
        if kind == 'record':
            return self._parse_record(group, start_number, group_type)
        if kind == 'evaluation':
            return self._parse_evaluation(group, start_number)
        if kind != 'skip':
            self.unsupported.append(group_type)
        return []

    def _kind_from_questions(self, group) -> str:
        for node in self._question_nodes(group):
            kind = self.QUESTION_TYPE_KINDS.get(self._question_type(node))
            if kind:
                return kind
        return 'unknown'

    def collect_passages(self, groups: List[Dict[str, Any]]) -> List[str]:
        """收集阅读材料，作为 AI 上下文。"""
        passages = []
        for state in groups:
            if state['type'] != 'rich_text_read_group':
                continue
            text = self._dom_text(state['element'], limit=None)
            if len(text) >= 80:
                passages.append(text)
        return passages

    # ---- 各题型 ---------------------------------------------------------
    def _parse_choices(self, group, group_type: str, start_number: int) -> List[Question]:
        questions = []
        multiple = 'multiple' in group_type or 'multi_choice' in group_type
        nodes = self._question_nodes(group)
        for node in nodes:
            text = self._stem_text(node, skip_class=self.CHOICE_HEADER_SKIP)
            if not text and len(nodes) == 1:
                text = self.group_direction(group)
            options = self._choice_options(node)
            if not text or not options:
                continue
            questions.append(Question(
                number=start_number + len(questions),
                text=text,
                q_type=QuestionType.MULTIPLE_CHOICE if multiple else QuestionType.SINGLE_CHOICE,
                element=node,
                options=options,
                group=group,
            ))
        return questions

    def _parse_record(self, group, start_number: int, group_type: str = '') -> List[Question]:
        questions = []
        nodes = self._question_nodes(group)
        is_vocab = (group_type or '').strip() == 'vocabulary_group'
        for node in nodes:
            buttons = node.find_elements(
                By.CSS_SELECTOR,
                '[class*="i-record_record-wave-wrapper"], [class*="result_re-record-wrapper"], '
                '[class*="i-oral-reply_oral-base-re-record-wrapper"]')
            text = self._stem_text(node)
            if is_vocab:
                # 词汇跟读组：题面就是那个单词，原声在 q-oral-vocabulary-content_media 里
                words = node.find_elements(
                    By.CSS_SELECTOR, '[class*="q-oral-vocabulary-content_word-text"]')
                text = self.element_text(words[0]) if words else ''
            if not text and len(nodes) == 1:
                text = self.group_direction(group)
            if not buttons or not text:
                continue
            sample_css = ('[class*="q-oral-vocabulary-content_media"] audio' if is_vocab
                          else '[class*="answer_sample-audio-wrapper"] audio')
            samples = node.find_elements(By.CSS_SELECTOR, sample_css)
            url = samples[0].get_attribute('src') if samples else ''
            if (group_type == 'oral_sentence_scoop_group' or
                    self._question_type(node) == 'oral_sentence_scoop') and not url:
                continue
            questions.append(Question(
                number=start_number + len(questions), text=text,
                q_type=QuestionType.RECORD, element=node, group=group,
                record_items=[{'url': url or '', 'element': buttons[0],
                               'prompt': text,
                               # 词汇跟读没有原声时按这个词合成，不必让模型写稿
                               'text': text if is_vocab else '',
                               'sample': samples[0] if samples else None}],
            ))
        return questions

    # 自评题（Wrapping up）：每题一个 antd 五星控件，题面是那句 "I can ..." 陈述
    EVALUATION_RATE_CSS = '.ant-rate, [class*="rateWrapper"]'

    def _parse_evaluation(self, group, start_number: int) -> List[Question]:
        """单元自评：每题一个五星评分控件，答案由程序统一按满星给。"""
        questions = []
        nodes = self._question_nodes(group)
        for node in nodes:
            rates = node.find_elements(By.CSS_SELECTOR, self.EVALUATION_RATE_CSS)
            text = self._stem_text(node)
            if not text and len(nodes) == 1:
                text = self.group_direction(group)
            if not rates or not text:
                continue
            questions.append(Question(
                number=start_number + len(questions), text=text,
                q_type=QuestionType.EVALUATION, element=node, group=group,
            ))
        return questions

    def _choice_options(self, node) -> List[Option]:
        options = []
        try:
            rows = node.find_elements(By.CSS_SELECTOR, '[class*="strongListView"]')
        except Exception:
            rows = []
        for row in rows:
            try:
                letter_element = row.find_element(By.CSS_SELECTOR, '[class*="strongItem"]')
            except Exception:
                continue
            letter = self.element_text(letter_element, 8).strip().strip('.、):：')
            option_text = ''
            for content in row.find_elements(By.CSS_SELECTOR, '.editor-content'):
                option_text = self.element_text(content)
                if option_text:
                    break
            if not letter:
                letter = chr(65 + len(options))
            try:
                classes = ((letter_element.get_attribute('class') or '') + ' ' +
                           (row.get_attribute('class') or ''))
            except Exception:
                classes = ''
            options.append(Option(
                letter=letter.upper(),
                text=option_text,
                element=letter_element,
                # 原来用 'sele' in classes 判定，只要行里带 select/selector 这类
                # 类名就全被当成已选，多选时该点的选项一个都不点。
                is_selected=PublishQuestionParser._has_selected_mark(classes),
            ))
        return options

    def _parse_true_false(self, group, start_number: int) -> List[Question]:
        questions = []
        for node in self._question_nodes(group):
            text = self._stem_text(node, skip_class='answer_shortAnswerWrap')
            options = self._true_false_options(node)
            if not text or not options:
                continue
            questions.append(Question(
                number=start_number + len(questions),
                text=text,
                q_type=QuestionType.TRUE_FALSE,
                element=node,
                options=options,
                group=group,
            ))
        return questions

    def _true_false_options(self, node) -> List[Option]:
        options = []
        try:
            rows = node.find_elements(By.CSS_SELECTOR, 'div[class*="answer_option"]')
        except Exception:
            rows = []
        for row in rows:
            label = self.element_text(row, 12).strip().upper()
            letter = ''
            for candidate, labels in self.TRUE_FALSE_LABELS.items():
                if label in labels:
                    letter = candidate
                    break
            if not letter:
                continue
            if any(option.letter == letter for option in options):
                continue
            try:
                classes = (row.get_attribute('class') or '')
            except Exception:
                classes = ''
            options.append(Option(
                letter=letter,
                text='True' if letter == 'T' else 'False',
                element=row,
                is_selected=PublishQuestionParser._has_selected_mark(classes),
            ))
        return options

    def _parse_fill_blanks(self, group, start_number: int,
                           dropdown: bool = False) -> List[Question]:
        nodes = self._question_nodes(group) or [group]
        questions = []
        for node in nodes:
            text = self._numbered_stem_text(node) or self._stem_text(node)
            if not text:
                continue
            questions.append(Question(
                number=start_number + len(questions),
                text=text,
                q_type=QuestionType.DROPDOWN_SELECT if dropdown else QuestionType.FILL_IN,
                element=node,
                inputs=self._blank_inputs(node),
                banked_options=self._banked_options(node),
                group=group,
                blank_count=len(node.find_elements(By.CSS_SELECTOR, 'span[data-dig-empty-id]')),
            ))
        return questions

    def _numbered_stem_text(self, node) -> str:
        """填空/下拉题：把每个空位替换成 (N) 标记，保证 AI 能对上空号。"""
        return self._dom_text(node, numbered=True, limit=None)

    # ---- 连线匹配 -------------------------------------------------------
    LINK_NODE_WAIT_SECONDS = 12.0
    # 一次运行最多存几份连线现场快照；调试够了就别继续写盘
    LINK_DEBUG_DUMP_LIMIT = 5

    LINK_NODES_JS = """
    const group = arguments[0];
    const nodes = [...group.querySelectorAll('.react-flow__node')];
    return nodes.map((node, index) => {
      // 一个节点可能有多个连接点（React Flow 默认 source/target 各一个，
      // 也可能同时存在 left/right 两侧）。只取第一个会把方向判反，
      // 所以这里把全部连接点都报上去，由 Python 侧按需挑。
      const handles = [...node.querySelectorAll('.react-flow__handle')].map((h) => ({
        pos: h.getAttribute('data-handlepos') || '',
        cls: h.className || '',
        isSource: h.classList.contains('source'),
        isTarget: h.classList.contains('target'),
      }));
      const positions = handles.map((h) => h.pos).filter(Boolean);
      // 只有一侧连接点才算「某一列」；两侧都有的节点无法靠 handlepos 判断，
      // 标成 both 交给 Python 用节点横向坐标再定左右。
      const side = (positions.indexOf('right') >= 0 && positions.indexOf('left') < 0) ? 'right'
                 : (positions.indexOf('left') >= 0 && positions.indexOf('right') < 0) ? 'left'
                 : (positions.length ? 'both' : '');
      return {
        i: index,
        id: node.getAttribute('data-id') || '',
        side: side,
        x: (function () {
          const r = node.getBoundingClientRect();
          return Math.round(r.x + r.width / 2);
        })(),
        handlePositions: positions,
        handles: handles,
        text: (node.innerText || '').replace(/\\s+/g, ' ').trim(),
      };
    });
    """

    def _link_nodes(self, group) -> List[Dict[str, Any]]:
        """读取画布节点。

        连线题是 React Flow 画布：左列提示节点的连接点在自己的**右**侧
        （data-handlepos=right），右列选项节点的连接点在**左**侧（left）。
        节点文字跟正文一样是懒渲染的，没等齐就取会拿到空串，AI 只能瞎配，
        所以这里等到全部有字再返回。

        有些画布不给 data-handlepos，或者节点两侧都有连接点（side='both'），
        这时退回用节点的横向坐标分左右：左半边是提示列，右半边是选项列。
        """
        deadline = time.time() + self.LINK_NODE_WAIT_SECONDS
        nodes: List[Dict[str, Any]] = []
        while True:
            try:
                raw = self.driver.execute_script(self.LINK_NODES_JS, group)
            except Exception:
                raw = None
            nodes = [item for item in (raw or []) if isinstance(item, dict)]
            if nodes and all((item.get('text') or '').strip() for item in nodes):
                break
            if time.time() >= deadline:
                break
            time.sleep(0.8)

        self._link_resolve_sides(nodes)
        return nodes

    @staticmethod
    def _link_resolve_sides(nodes: List[Dict[str, Any]]) -> None:
        """按几何位置补判左右列，就地写回 node['side']。

        优先信任 data-handlepos；只有判不出来（both / 空）的节点才用坐标兜底。
        用的中位数而不是平均值，避免个别异常节点把分界线拉偏。
        """
        if not nodes:
            return
        xs = sorted(item.get('x') for item in nodes if isinstance(item.get('x'), (int, float)))
        if not xs:
            return
        mid = (xs[0] + xs[-1]) / 2.0
        for item in nodes:
            if item.get('side') in ('left', 'right'):
                continue
            x = item.get('x')
            if not isinstance(x, (int, float)):
                continue
            item['side'] = 'left' if x <= mid else 'right'
        unresolved = [item for item in nodes if item.get('side') not in ('left', 'right')]
        if unresolved:
            print(f"\\t连线匹配：{len(unresolved)} 个节点无法判定左右列")

    def _parse_link_match(self, group, start_number: int) -> List[Question]:
        """连线匹配：一个题目组 = 一张画布，作为单题交给 AI 配对。"""
        nodes = self._link_nodes(group)
        prompts = [item for item in nodes if item.get('side') == 'right']
        options = [item for item in nodes if item.get('side') == 'left']
        if not prompts or not options:
            self.unsupported.append('text_match_group')
            return []
        prompt_lines = [f"{index + 1}. {self._link_label(item.get('text', ''), number=True)}"
                        for index, item in enumerate(prompts)]
        return [Question(
            number=start_number,
            text='\n'.join(prompt_lines),
            q_type=QuestionType.LINK_MATCH,
            element=group,
            options=[Option(letter=chr(65 + index),
                            text=self._link_label(item.get('text', ''), number=False),
                            element=None)
                     for index, item in enumerate(options)],
            group=group,
            directions=self.group_direction(group),
            link_items=nodes,
        )]

    @staticmethod
    def _link_label(text: str, number: bool = True) -> str:
        """去掉节点自带的「1.」「A.」前缀，避免和我们的编号重复。

        画布节点文字本身就带序号（提示是 `1. Paras. 1-2`，选项是 `A. The role …`），
        直接拼会变成「1. 1. Paras. 1-2」。只在前缀后跟空白时才剥，避免误伤
        「5G」「A-level」这类正文。
        """
        pattern = r'^\s*\d{1,2}\s*[.、:：)）]\s+' if number else r'^\s*[A-Za-z]\s*[.、:：)）]\s+'
        return re.sub(pattern, '', text or '').strip()

    def _parse_text(self, group, start_number: int) -> List[Question]:
        questions = []
        for node in self._question_nodes(group):
            # TEXT 组的第一段 .editor-content 往往只是「请在此处作答」，
            # 真正题面在组内其他块里，所以优先取整组文本（已剔除按钮/输入框）。
            text = self._fallback_text(node) or self._stem_text(node)
            areas = self._answer_textareas(node)
            if not text or not areas:
                continue
            questions.append(Question(
                number=start_number + len(questions),
                text=text,
                q_type=QuestionType.TEXT,
                element=node,
                inputs=areas,
                group=group,
            ))
        return questions

    def _blank_inputs(self, node) -> List[Any]:
        inputs = []
        try:
            blanks = node.find_elements(By.CSS_SELECTOR, 'span[data-dig-empty-id]')
        except Exception:
            blanks = []
        for blank in blanks:
            try:
                inputs.extend(blank.find_elements(By.CSS_SELECTOR, 'input'))
            except Exception:
                continue
        if inputs and len(inputs) >= len(blanks):
            return inputs
        # 空位里的输入框没有被完整识别（结构被重排或空位里没有 input）时，
        # 按 DOM 顺序直接取所有填空框，避免少数空位漏填。
        try:
            all_inputs = node.find_elements(
                By.CSS_SELECTOR, 'input[class*="answer_answerInput"]')
        except Exception:
            all_inputs = []
        return all_inputs or inputs

    def _banked_options(self, node) -> List[str]:
        options = []
        try:
            chips = node.find_elements(By.CSS_SELECTOR, '[data-option-value]')
        except Exception:
            chips = []
        for chip in chips:
            try:
                value = (chip.get_attribute('data-option-value') or '').strip()
            except Exception:
                value = ''
            if value and value not in options:
                options.append(value)
        return options

    def _answer_textareas(self, node) -> List[Any]:
        try:
            areas = node.find_elements(By.CSS_SELECTOR, 'textarea')
        except Exception:
            return []
        answer_areas = []
        for area in areas:
            try:
                placeholder = (area.get_attribute('placeholder') or '').strip()
            except Exception:
                placeholder = ''
            if placeholder in self.EXPLANATION_PLACEHOLDERS:
                continue
            answer_areas.append(area)
        return answer_areas or areas


class PublishAnswerExecutor(AnswerExecutor):
    """course-v3 作答执行器：复用基础填写，补充判断题、下拉填空与组内提交。"""

    RULE_POPUP_TEXTS = ('我知道了', '知道了', '确定')
    last_rejection = ''  # 最近一次提交被平台拒绝时的提示文案
    # 一次运行最多存几份连线现场快照；调试够了就别继续写盘
    LINK_DEBUG_DUMP_LIMIT = 5

    def __init__(self, driver, tts=None, stop_requested=None,
                 corpus_provider: Optional[Callable[[], str]] = None):
        super().__init__(driver, tts=tts, corpus_provider=corpus_provider)
        self.stop_requested = stop_requested or threading.Event()

    def play_material(self, media, timeout: float = 20.0) -> bool:
        """实际播放材料至少三秒；短音频须播放到结束。"""
        try:
            start = self.driver.execute_script("""
                const media = arguments[0];
                media.currentTime = 0;
                const start = media.currentTime || 0;
                media.muted = true;
                const playing = media.play();
                if (playing && playing.catch) playing.catch(() => {});
                return start;
            """, media)
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline and not self.stop_requested.is_set():
                state = self.driver.execute_script("""
                    const media = arguments[0];
                    return {time: media.currentTime || 0, ended: media.ended,
                            error: !!media.error};
                """, media) or {}
                elapsed = float(state.get('time') or 0) - float(start or 0)
                if elapsed >= 3 or (state.get('ended') and elapsed > 0):
                    return True
                if state.get('error') or self.stop_requested.wait(0.25):
                    break
        except Exception as exc:
            print(f"    材料播放失败: {str(exc)[:80]}")
        finally:
            try:
                self.driver.execute_script('arguments[0].pause();', media)
            except Exception:
                pass
        return False

    def _answer_record(self, q: Question, answer: str = "") -> bool:
        """新版口语题按准备时间、真实录音和上传状态逐题处理。"""
        item = q.record_items[0]
        url = (item.get('url') or '').strip()
        if url and item.get('sample') and not self.play_material(item['sample']):
            print("\t样音播放失败")
            return False
        if url:
            data = self._download_record_audio(url)
        else:
            # 词汇跟读这类「页面给了单词、没有原声」的题，answer 是空的，
            # 用条目自带的原文去合成，别把空串丢给 TTS。
            speech = (answer or '').strip() or (item.get('text') or '').strip()
            data = self._speech_audio(speech, 0)
        if not data or self.stop_requested.is_set():
            return False
        started = False
        try:
            prep = self.driver.execute_script(r"""
                const boxes = arguments[0].querySelectorAll('[class*="i-record-count-down_title-wrapper"]');
                for (const box of boxes) {
                    const text = (box.innerText || '').replace(/\s/g, '');
                    const match = text.match(/准备时长(\d{2}):(\d{2})/);
                    if (match) return Number(match[1]) * 60 + Number(match[2]);
                }
                return 3;
            """, q.element)
            prep = max(0.0, min(float(prep), 30.0))
            state = self.driver.execute_async_script(
                RECORD_MIC_JS, base64.b64encode(data).decode(),
                prep + self.RECORD_LEAD_PAD, self.RECORD_MAX_SECONDS)
            if not state or not state.get('ok') or not state.get('dur'):
                print("\t录音注入初始化失败")
                return False
            before = self._publish_record_state(q)
            if not self._click_publish_record(q):
                return False
            started = True
            deadline = time.monotonic() + prep + 15
            while time.monotonic() < deadline and not self.stop_requested.is_set():
                current = self._publish_record_state(q)
                if current.get('calls', 0) > before.get('calls', 0):
                    break
                if self.stop_requested.wait(0.25):
                    break
            else:
                current = {}
            if not current or current.get('calls', 0) <= before.get('calls', 0):
                print("\t录音器未启动，停止本题")
                return False
            if self.stop_requested.wait(float(state['dur']) + 1.0):
                return False
            if not self._click_publish_record(q):
                return False
            started = False
            deadline = time.monotonic() + max(30.0, min(120.0, float(state['dur'])))
            previous = set(before.get('uploaded') or [])
            while time.monotonic() < deadline and not self.stop_requested.is_set():
                current = self._publish_record_state(q)
                if set(current.get('uploaded') or []) - previous:
                    print("\t录音已上传")
                    return True
                if self.stop_requested.wait(0.5):
                    break
            print("\t未能确认录音上传完成，不提交")
        except Exception as exc:
            print(f"\t录音失败: {str(exc)[:80]}")
        finally:
            if started:
                try:
                    self._click_publish_record(q)
                except Exception:
                    pass
        return False

    # ---- 自评题（Wrapping up）---------------------------------------------
    # 每题一个 antd Rate（ul.ant-rate），内部 5 个 li.ant-rate-star。类名带构建
    # hash（i-rate_i-rate__zbWcF / q-rates_rateWrapper__FXq4K），只认 .ant-rate
    # 和 rateWrapper 前缀。实测结论：直接改 class/aria 会被 React 覆盖回去，
    # 必须按 mouseover → mousemove → click 派发真实的 MouseEvent 才记进状态。
    EVALUATION_STARS = 5
    EVALUATION_RATE_JS = """
    const q = arguments[0], want = arguments[1];
    if (!q) return {ok: false, reason: 'no-question'};
    const rate = q.querySelector('.ant-rate');
    if (!rate) return {ok: false, reason: 'no-rate'};
    const stars = [...rate.querySelectorAll('li.ant-rate-star')];
    if (!stars.length) return {ok: false, reason: 'no-star'};
    const index = Math.max(1, Math.min(want, stars.length)) - 1;
    const star = stars[index];
    const hit = star.querySelector('.ant-rate-star-second') || star;
    for (const type of ['mouseover', 'mousemove', 'click']) {
        hit.dispatchEvent(new MouseEvent(type, {bubbles: true, cancelable: true, view: window}));
    }
    return {ok: true, want: index + 1, stars: stars.length};
    """

    EVALUATION_STATE_JS = """
    const q = arguments[0];
    if (!q) return 0;
    const rate = q.querySelector('.ant-rate');
    if (!rate) return 0;
    const full = rate.querySelectorAll('li.ant-rate-star-full').length;
    const checked = [...rate.querySelectorAll('[role="radio"]')]
        .filter(el => el.getAttribute('aria-checked') === 'true').length;
    return Math.max(full, checked);
    """

    @classmethod
    def _evaluation_target(cls, answer: str = "") -> int:
        """自评星级：默认满分。答案里只给一位 1-5 时才按它来。"""
        text = (answer or "").strip()
        if text in ('1', '2', '3', '4', '5'):
            return int(text)
        return cls.EVALUATION_STARS

    def _evaluation_state(self, element) -> int:
        try:
            return int(self.driver.execute_script(self.EVALUATION_STATE_JS, element) or 0)
        except Exception:
            return 0

    def _fill_evaluation(self, q: Question, answer: str = "") -> bool:
        """自评题：把该小题的五星控件点到满分（默认 5 星），回读确认。

        2026-11-25 真机踩到的坑：antd Rate 默认 allowClear，再点同一颗星会把
        评分清空（回读是 5，点一下变 0）。所以已经达标就不许再点，否则
        「补一刀」反而把满分打回 0。
        """
        want = self._evaluation_target(answer)
        if self._evaluation_state(q.element) >= want:
            return True
        for _ in range(2):
            try:
                state = self.driver.execute_script(self.EVALUATION_RATE_JS, q.element, want) or {}
            except Exception as exc:
                print(f"\t自评题点击失败: {str(exc)[:80]}")
                return False
            if not state.get('ok'):
                print(f"\t自评题未点到 {want} 星: {state.get('reason') or 'unknown'}")
                return False
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                stars = self._evaluation_state(q.element)
                if stars >= want:
                    return True
                if self.stop_requested.wait(0.2):
                    return False
            # 被 allowClear 清成 0 时补点一次；其它情况直接判失败
            if self._evaluation_state(q.element) > 0:
                break
        print(f"\t自评题回读星级不足: {self._evaluation_state(q.element)}/{want}")
        return False

    def _click_publish_record(self, q: Question) -> bool:
        buttons = q.element.find_elements(
            By.CSS_SELECTOR,
            '[class*="i-record_record-wave-wrapper"], [class*="result_re-record-wrapper"], '
            '[class*="i-oral-reply_oral-base-re-record-wrapper"]')
        return bool(buttons and WebDriverHelper.safe_click(self.driver, buttons[0]))

    def _publish_record_state(self, q: Question) -> Dict[str, Any]:
        return self.driver.execute_script("""
            const root = arguments[0];
            return {
                calls: (window.__ucRec && window.__ucRec.calls) || 0,
                uploaded: Array.from(root.querySelectorAll('audio[src]'))
                    .filter(audio => !audio.closest('[class*="answer_sample-audio-wrapper"], ' +
                        '[class*="sample-audio"], [class*="q-oral-vocabulary-content_media"], ' +
                        '[data-lexical-node-type="insert-audio"]'))
                    .map(audio => audio.getAttribute('src') || '')
                    .filter(src => /^https?:/i.test(src))
            };
        """, q.element) or {}

    def publish_record_uploaded(self, q: Question) -> bool:
        return bool(self._publish_record_state(q).get('uploaded'))

    def reveal_group(self, group, stop_requested: Optional[threading.Event] = None) -> bool:
        """从外向内点击折叠标题，使隐藏题块真正可见，不修改页面的 hidden 状态。"""
        try:
            contents = self.driver.execute_script("""
                const contents = [];
                for (let el = arguments[0].parentElement; el; el = el.parentElement) {
                    if (el.matches('[data-lexical-node-type="collapsible-content"]'))
                        contents.unshift(el);
                }
                return contents;
            """, group) or []
            for content in contents:
                if stop_requested is not None and stop_requested.is_set():
                    return False
                head = self.driver.execute_script("""
                    const content = arguments[0];
                    const style = getComputedStyle(content);
                    if (!content.hasAttribute('hidden') && style.display !== 'none' &&
                        style.contentVisibility !== 'hidden') return null;
                    return Array.from(content.parentElement.children).find(el =>
                        el.matches('[data-lexical-node-type="collapsible-head"], summary')) || null;
                """, content)
                if head is None:
                    continue
                if not WebDriverHelper.safe_click(self.driver, head):
                    return False
                WebDriverWait(self.driver, 2).until(lambda driver: driver.execute_script("""
                    const el = arguments[0], s = getComputedStyle(el);
                    return !el.hasAttribute('hidden') && s.display !== 'none' &&
                        s.contentVisibility !== 'hidden';
                """, content))
            return True
        except Exception:
            return False

    def execute(self, question: Question, answer: str) -> bool:
        if question.q_type == QuestionType.TRUE_FALSE:
            return self._fill_true_false(question, answer)
        if question.q_type == QuestionType.DROPDOWN_SELECT:
            return self._fill_publish_dropdown(question, answer)
        if question.q_type == QuestionType.LINK_MATCH:
            return self._fill_link_match(question, answer)
        if question.q_type == QuestionType.EVALUATION:
            return self._fill_evaluation(question, answer)
        return super().execute(question, answer)

    def _fill_fill_in(self, q: Question, answer: str) -> bool:
        if q.blank_count and q.blank_count != len(q.inputs):
            print("\t空位与输入框数量不一致，不填写该题")
            return False
        return self._fill_required_inputs(q.inputs, self._parse_banked_answer(answer, len(q.inputs)))

    def _fill_text(self, q: Question, answer: str) -> bool:
        if len(q.inputs) <= 1:
            return super()._fill_text(q, answer)
        return self._fill_required_inputs(q.inputs, self._parse_banked_answer(answer, len(q.inputs)))

    # 只剩最后一道计数兜底：API 和 store 都读不到时，只能数画布上的边。
    # 数不准（分不清哪条连哪对），所以只用来判「够不够条数」，不做配对校验。
    LINK_EDGES_JS = "return arguments[0].querySelectorAll('.react-flow__edge').length;"

    # 当前画布的体检信息：定位到哪块画布、上面有多少节点/边、平台接口在不在。
    # 连线出问题时第一眼看这一行，能立刻区分「找错画布」和「回调失效」。
    LINK_CANVAS_INFO_JS = """
    const g = window.__unipusLinkRoot ? window.__unipusLinkRoot() : null;
    if (!g) return {found: false};
    const nodes = [...g.querySelectorAll('.react-flow__node')];
    const visible = nodes.filter((n) => {
      const r = n.getBoundingClientRect();
      return r.width > 0 && r.height > 0;
    });
    const api = window.__unipusLinkApi ? window.__unipusLinkApi() : null;
    return {
      found: true,
      nodes: nodes.length,
      visibleNodes: visible.length,
      edges: g.querySelectorAll('.react-flow__edge').length,
      canvases: document.querySelectorAll('.react-flow').length,
      hasApi: !!api,
      storeEdges: api && api.store ? ((api.store.getState().edges || []).length) : -1,
    };
    """

    # 当前画布（按作用域取）的边数，不需要传容器。清残留/连线核对都用它。
    LINK_EDGE_TOTAL_JS = """
    const g = window.__unipusLinkRoot ? window.__unipusLinkRoot() : null;
    return g ? g.querySelectorAll('.react-flow__edge').length : 0;
    """

    # ---- 连线（真机实测版）------------------------------------------------
    # 真机取证结论（详细过程见 HANDBOOK_连线修复.md）：
    #   1. 这个画布把 React Flow 的 onConnect / onConnectStart 写成了
    #      `function(){ return !1 }`，**拖拽在平台上根本连不上**。
    #      历史上"返回 ok-mouse 但连上 0 组"全是因为这个，跟事件可不可信
    #      无关（CDP 可信事件也一样连不上）；
    #   2. handle 只挂 onMouseDown，实现要读 event.nativeEvent.getRootNode()，
    #      所以 dispatchEvent 造的非可信事件一律无效；
    #   3. 把边写进 store（setEdges）只能画出线，**不算作答**——节点上的
    #      data.targets / data.connected 由平台从 questionStore 的
    #      userAnswerValue 重算，提交打分读的是那一份；
    #   4. 唯一会被记成答案的入口是画布组件自己的 onConnect 回调
    #      （注意 flowConfig 里那个同名的 onConnect 是假的，别拿错），
    #      残留连线要用组件的 onChange(edge,'delete') 删，setEdges([])
    #      抹不掉 targets，下一轮就变成"清不掉的残留连线"；
    #   5. 调用必须一条一条来、中间留间隔：组件内部是 React setState，
    #      连发会读到同一份旧状态，后面的被当成重复连接丢掉。
    # 下面这批 LINK_STORE_* 只作兜底，主路径见 LINK_API_*。
    LINK_STORE_BOOTSTRAP_JS = """
    // ---- 画布作用域 ------------------------------------------------------
    // 2026-11-22 真机故障根因：页面上不止一个 .react-flow，document.querySelector
    // 拿到的是**上一个**画布（隐藏/残留），于是
    //   · store 里躺着 10 条上一题的边（DOM 上 0 条）；
    //   · store.getNodes() 的 id 属于旧画布，跟当前 DOM 的 data-id 对不上，
    //     逐条连线全被判 node-missing，7 条一条没连上；
    //   · onChange('delete') 删的是旧画布的边，当前画布永远清不干净，
    //     旧循环还照着「删掉 1 条」累加到 300。
    // 现在由 Python 侧把当前题目组传进来，只在这个组所在的画布里操作。
    window.__unipusLinkPick = function (list) {
      // 一个容器里可能有多个画布（隐藏的、预渲染的）。挑「可见节点最多」的那个：
      // 当前题目组的画布一定有一屏节点，残留画布通常 0 个可见节点。
      let best = null, bestScore = -1;
      list.forEach((c) => {
        const all = [...c.querySelectorAll('.react-flow__node')];
        const visible = all.filter((n) => {
          const r = n.getBoundingClientRect();
          return r.width > 0 && r.height > 0;
        });
        const score = visible.length * 1000 + all.length;
        if (score > bestScore) { bestScore = score; best = c; }
      });
      return best;
    };
    window.__unipusLinkRoot = function (el) {
      if (el) {
        try {
          const up = el.closest ? el.closest('.react-flow') : null;
          if (up) {
            window.__unipusLinkCanvas = up;
          } else if (el.querySelectorAll) {
            const inside = [...el.querySelectorAll('.react-flow')];
            const found = window.__unipusLinkPick(inside);
            if (found) window.__unipusLinkCanvas = found;
          }
        } catch (e) {}
      }
      if (!window.__unipusLinkCanvas || !document.contains(window.__unipusLinkCanvas)) {
        window.__unipusLinkCanvas = window.__unipusLinkPick(
          [...document.querySelectorAll('.react-flow')]);
      }
      return window.__unipusLinkCanvas || null;
    };
    // 引导脚本本身就把作用域定下来：调用方把当前题目组当参数传进来，
    // 后续所有 __unipusLinkStore / __unipusLinkApi / __unipusLinkNodes
    // 都只在那个画布里取数据。
    window.__unipusLinkRoot(arguments[0] || null);
    window.__unipusLinkStore = function () {
      const g = window.__unipusLinkRoot ? window.__unipusLinkRoot() : null;
      if (!g) return null;
      const key = Object.keys(g).find((k) => k.indexOf('__reactFiber$') === 0);
      if (!key) return null;
      let fiber = g[key];
      while (fiber) {
        const props = fiber.memoizedProps;
        if (props && props.value && typeof props.value.getState === 'function') {
          return props.value;
        }
        fiber = fiber.return;
      }
      return null;
    };

    // ---- 节点表：三个来源合并，谁的 data.isLeft 可信就用谁的 --------------
    // 实测（2026-11-22 现场快照）：这个画布的 store.getState().getNodes() 与
    // 画布组件的 props.node 并不是同一份数据 —— 前者拿到的节点 id 对不上
    // DOM 的 data-id，data.isLeft 也缺失。连线时用它查节点，结果是
    // 「node-missing / same-side」全军覆没，而 props.node 里 14 个节点
    // 齐全、targets 也在。所以这里按可信度合并：props.node(3) > DOM(2) > store(1)。
    window.__unipusLinkNodes = function () {
      const best = {};
      const order = [];
      const add = (id, isLeft, rank) => {
        if (!id) return;
        const key = String(id);
        const has = typeof isLeft === 'boolean';
        const prev = best[key];
        if (!prev) {
          best[key] = {id: key, isLeft: has ? isLeft : null, rank: rank};
          order.push(key);
          return;
        }
        if (rank > prev.rank) {
          prev.rank = rank;
          if (has) prev.isLeft = isLeft;
        } else if (prev.isLeft === null && has) {
          prev.isLeft = isLeft;
        }
      };
      const g = window.__unipusLinkRoot ? window.__unipusLinkRoot() : null;
      // 1) 画布组件的 props.node（最可信：平台作答状态 data.targets 就住这里）
      if (g) {
        const key = Object.keys(g).find((k) => k.indexOf('__reactFiber$') === 0);
        let fiber = key ? g[key] : null;
        while (fiber) {
          const p = fiber.memoizedProps;
          if (p && p.allowMultipleConnections !== undefined && Array.isArray(p.node)) {
            p.node.forEach((n) => {
              const d = (n && n.data) || {};
              add(n && n.id, d.isLeft, 3);
            });
            break;
          }
          fiber = fiber.return;
        }
      }
      // 2) DOM：data-id 一定有；左右列看 handle 的 data-handlepos
      //    （提示列节点自己的连接点在右侧，选项列在左侧）
      if (g) {
        [...g.querySelectorAll('.react-flow__node')].forEach((el) => {
          const h = el.querySelector('.react-flow__handle');
          const pos = h ? (h.getAttribute('data-handlepos') || '') : '';
          add(el.getAttribute('data-id'), pos === 'right' ? true : (pos === 'left' ? false : null), 2);
        });
      }
      // 3) React Flow store（新版可能裁掉 isLeft、id 也可能不一致，只作补充）
      try {
        const store = window.__unipusLinkStore ? window.__unipusLinkStore() : null;
        const st = store && store.getState ? store.getState() : null;
        const nodes = (st && typeof st.getNodes === 'function') ? (st.getNodes() || []) : [];
        nodes.forEach((n) => {
          const d = (n && n.data) || {};
          add(n && n.id, d.isLeft, 1);
        });
      } catch (e) {}
      return order.map((k) => ({id: best[k].id, isLeft: best[k].isLeft}));
    };
    return true;
    """



    # 从 store 读已有连线。DOM 上没有 data-source/data-target，只能走 store。
    LINK_STORE_EDGES_JS = """
    const store = window.__unipusLinkStore ? window.__unipusLinkStore() : null;
    if (!store) return null;
    const edges = store.getState().edges || [];
    return edges.map((e) => ({ source: e.source || '', target: e.target || '' }));
    """

    # 清空残留连线：点 DOM 删不掉，必须写回 store
    LINK_STORE_CLEAR_JS = """
    const store = window.__unipusLinkStore ? window.__unipusLinkStore() : null;
    if (!store) return -1;
    const st = store.getState();
    const before = (st.edges || []).length;
    if (!before) return 0;
    if (typeof st.setEdges === 'function') st.setEdges([]);
    else if (typeof store.setState === 'function') store.setState({ edges: [] });
    return before;
    """

    # 直接写边进 store —— 这是最可靠的做法。
    # 拖拽要经过 React Flow 的手势状态机（handle 只挂 onMouseDown、依赖
    # event.nativeEvent、还要 pointer capture），任何一环对不上就连不上；
    # 而 setEdges() 是 store 自己的公开接口，写进去画布立刻渲染出连线。
    # handle id 的命名要看 data-isLeft：提示列（isLeft=true）的 handle id
    # 叫 'left-handle'，选项列（isLeft=false）叫 'right-handle'，
    # 命名用的是「逻辑列」而不是屏幕左右，别按几何位置猜。
    LINK_STORE_WRITE_JS = """
    const store = window.__unipusLinkStore ? window.__unipusLinkStore() : null;
    if (!store) return {ok: false, reason: 'no-store'};
    const pairs = arguments[0] || [];
    const st = store.getState();
    // 节点表走合并来源：store.getNodes() 的 id 与 DOM/props 对不上（见引导脚本注释），
    // 只认它会一律 node-missing。
    const nodes = window.__unipusLinkNodes ? window.__unipusLinkNodes() : [];
    const byId = {};
    nodes.forEach((n) => { byId[n.id] = n; });
    const isLeftOf = (node) => {
      if (!node) return null;
      return typeof node.isLeft === 'boolean' ? node.isLeft : null;
    };
    const handleOf = (nodeId, wantIsLeft) => {
      const node = byId[nodeId];
      const el = document.querySelector('.react-flow__node[data-id="' + nodeId + '"]');
      if (!el) return '';
      const h = el.querySelector('.react-flow__handle');
      if (!h) return '';
      const hid = h.getAttribute('data-handleid');
      if (hid) return hid;
      const left = isLeftOf(node);
      if (left === null) return '';
      return left ? 'left-handle' : 'right-handle';
    };
    const built = [];
    const skipped = [];
    pairs.forEach((p, index) => {
      const src = p && p.source, dst = p && p.target;
      if (!src || !dst || !byId[src] || !byId[dst]) {
        skipped.push({index: index, reason: 'node-missing'});
        return;
      }
      built.push({
        id: 'e' + src + '-' + dst,
        source: src,
        target: dst,
        sourceHandle: handleOf(src, true),
        targetHandle: handleOf(dst, false),
        type: 'custom',
        data: {status: null},
      });
    });
    let error = '';
    try {
      if (typeof st.setEdges === 'function') st.setEdges(built);
      else if (typeof store.setState === 'function') store.setState({edges: built});
      else error = 'no-setEdges';
    } catch (e) {
      error = String(e && e.message || e);
    }
    return {ok: !error, error: error, written: built.length,
            skipped: skipped, want: pairs.length};
    """

    # ---- 平台自己的连线接口 ----
    # 实测结论（读 ipub.cdn.unipus.cn 的 main-*.js + 真机验证）：
    #   1. 这个画布把 React Flow 的 onConnect / onConnectStart 写成了
    #      `function(){ return !1 }`，所以**拖拽永远连不上**；
    #   2. 组件内部真正的连线入口是节点 onNodeClick 的两段式选择
    #      （先点提示、再点选项），以及它自己的 ce 处理器；
    #   3. 边写进 store（setEdges）只画线，**不算作答**——节点上的
    #      data.targets / data.connected 由平台从 questionStore 的
    #      userAnswerValue 重算，提交打分读的是那份；
    #   4. 只有调用组件真实的 onConnect / onChange('delete')，
    #      data.targets 才会真的写进去（实测 8 条 → targets=8、connected=16）。
    # 所以这里把这两个回调从 fiber 上取出来，直接调用。
    LINK_API_BOOTSTRAP_JS = """
    window.__unipusLinkApi = function () {
      const g = window.__unipusLinkRoot ? window.__unipusLinkRoot() : null;
      if (!g) return null;
      const key = Object.keys(g).find((k) => k.indexOf('__reactFiber$') === 0);
      if (!key) return null;
      let fiber = g[key];
      let store = null, onConnect = null, onChange = null;
      while (fiber) {
        const p = fiber.memoizedProps;
        if (p) {
          if (!store && p.value && typeof p.value.getState === 'function') {
            const s = p.value.getState();
            if (s && typeof s.setEdges === 'function') store = p.value;
          }
          // 真正的连线回调在画布组件上（不是 flowConfig 里那两个 return !1）
          if (!onConnect && typeof p.onConnect === 'function'
              && p.onConnect.toString().indexOf('return !1') < 0) {
            onConnect = p.onConnect;
          }
          // 写作答的回调在外层（带 allowMultipleConnections 的那个组件）
          if (!onChange && typeof p.onChange === 'function'
              && p.allowMultipleConnections !== undefined) {
            onChange = p.onChange;
          }
        }
        fiber = fiber.return;
      }
      if (!store || !onConnect || !onChange) return null;
      return {store: store, onConnect: onConnect, onChange: onChange};
    };
    return true;
    """

    # 走平台 onConnect 逐条连线。source 必须是提示列（isLeft=true），
    # target 必须是选项列，否则组件内部会直接 return。
    # 必须**一条一条**调、每条之间留间隔：组件内部是 React setState，
    # 一次性循环调用会读到同一份旧状态，后面的全被当成重复连接丢掉
    # （实测连 8 条只留下 2 条）。所以这里一次只连一条，由 Python 侧循环。
    LINK_API_CONNECT_JS = """
    const api = window.__unipusLinkApi ? window.__unipusLinkApi() : null;
    if (!api) return {ok: false, reason: 'no-api'};
    const pair = arguments[0] || {};
    const src = pair.source, dst = pair.target;
    if (!src || !dst) return {ok: false, reason: 'bad-pair'};
    // 节点表走合并来源：store.getState().getNodes() 的 id 与 DOM/props 对不上，
    // data.isLeft 也可能缺失（2026-11-22 现场快照实测），只认它会一律 node-missing。
    const nodes = window.__unipusLinkNodes ? window.__unipusLinkNodes() : [];
    const byId = {};
    nodes.forEach((n) => { byId[n.id] = n; });
    const a = byId[src], b = byId[dst];
    if (!a || !b) return {ok: false, reason: 'node-missing'};
    // isLeft 未知时不再直接判死：只按「两边都确定且相同」才拒绝
    const aLeft = a.isLeft, bLeft = b.isLeft;
    if (typeof aLeft === 'boolean' && typeof bLeft === 'boolean' && aLeft === bLeft) {
      return {ok: false, reason: 'same-side'};
    }
    // 方向归一化：提示列（isLeft=true）必须是 source。两边都未知时按调用方
    // 给的方向走——_fill_link_match 传进来的 source 本来就是提示列节点。
    const aIsPrompt = (aLeft === true) || (aLeft === null && bLeft !== true);
    const normal = aIsPrompt ? {source: src, target: dst} : {source: dst, target: src};
    const edges = api.store.getState().edges || [];
    const dup = edges.some((e) => e.source === normal.source && e.target === normal.target);
    if (dup) return {ok: true, dup: true, source: normal.source, target: normal.target};
    const before = edges.length;
    try {
      api.onConnect(normal);
    } catch (e) {
      return {ok: false, reason: String((e && e.message) || e)};
    }
    // 回调是 React setState，边要下一帧才出现，脚本里读不到变化。
    // 这里只把「调用前的边数」带回去，由 Python 侧睡一下再核对——
    // 这样能区分「真的连上了」和「回调静默失败」（2026-11-22 遇到过后一种）。
    return {ok: true, source: normal.source, target: normal.target, edgesBefore: before};
    """

    # 走平台 onChange(edge, 'delete') 逐条删边——setEdges([]) 只抹画布，
    # 节点上的 targets 会留在那儿，下一轮就变成「清不掉的残留连线」。
    # 一次只删一条：React 的 setState 是异步批处理的，同一个脚本里连续删
    # 会读到同一份旧 edges（实测只删掉 1 条）。由 Python 侧循环 + 间隔。
    LINK_API_CLEAR_JS = """
    const api = window.__unipusLinkApi ? window.__unipusLinkApi() : null;
    if (!api) return {ok: false, reason: 'no-api'};
    const edges = (api.store.getState().edges) || [];
    if (!edges.length) return {ok: true, removed: 0, left: 0};
    const e = edges[0];
    if (!e || typeof e.source !== 'string' || typeof e.target !== 'string') {
      api.store.getState().setEdges([]);
      return {ok: true, removed: 0, left: 0, fallback: true};
    }
    try {
      api.onChange([{id: e.id || ('e' + e.source + '-' + e.target),
                     source: e.source, target: e.target}], 'delete');
    } catch (err) {
      return {ok: false, reason: String((err && err.message) || err)};
    }
    return {ok: true, removed: 1, left: Math.max(0, edges.length - 1)};
    """

    # 按「配对」删一条边。store 里没有对应边时（上一轮提交后画布被重建成
    # 只剩 targets、edges 空），逐条删 edges 根本够不着那些旧配对，
    # 于是带着旧答案提交、判分按旧答案走。这里直接用配对造一条 edge 喂给
    # 平台的 onChange(edge,'delete')，让 targets 也一起清掉。
    LINK_API_DELETE_JS = """
    const api = window.__unipusLinkApi ? window.__unipusLinkApi() : null;
    if (!api) return {ok: false, reason: 'no-api'};
    const pair = arguments[0] || {};
    const src = pair.source, dst = pair.target;
    if (!src || !dst) return {ok: false, reason: 'bad-pair'};
    try {
      api.onChange([{id: 'e' + src + '-' + dst, source: src, target: dst}], 'delete');
    } catch (e) {
      return {ok: false, reason: String((e && e.message) || e)};
    }
    return {ok: true};
    """

    # 读平台记下的作答状态：targets 才是真答案，edges 只是画出来的线。
    # 注意 targets 只存在于组件的 props.node（画布自己那份），
    # store.getState().getNodes() 里永远是空的——两边都读过，实测对比过。
    LINK_API_STATE_JS = """
    const api = window.__unipusLinkApi ? window.__unipusLinkApi() : null;
    if (!api) return null;
    let nodes = null;
    const g = window.__unipusLinkRoot ? window.__unipusLinkRoot() : null;
    if (g) {
      const key = Object.keys(g).find((k) => k.indexOf('__reactFiber$') === 0);
      let fiber = key ? g[key] : null;
      while (fiber) {
        const p = fiber.memoizedProps;
        if (p && p.allowMultipleConnections !== undefined && Array.isArray(p.node)) {
          nodes = p.node;
          break;
        }
        fiber = fiber.return;
      }
    }
    const edges = (api.store.getState().edges) || [];
    if (!nodes) {
      return {edgeCount: edges.length, nodeCount: 0, connected: 0,
              withTargets: 0, pairs: [], noProps: true};
    }
    const pairs = [];
    nodes.forEach((n) => {
      const data = n.data || {};
      if (data.isLeft === true) {
        (data.targets || []).forEach((t) => { pairs.push([n.id, String(t)]); });
      }
    });
    return {
      edgeCount: edges.length,
      edges: edges.map((e) => ({source: e.source || '', target: e.target || ''})),
      nodeCount: nodes.length,
      connected: nodes.filter((n) => n.data && n.data.connected).length,
      withTargets: nodes.filter((n) => n.data && (n.data.targets || []).length > 0).length,
      pairs: pairs,
    };
    """

    # 现场快照：连线失败时把画布的结构原样抓下来，供离线复现和调试。
    LINK_DEBUG_JS = """
    const group = arguments[0];
    const box = (el) => {
      if (!el) return null;
      const r = el.getBoundingClientRect();
      return { x: Math.round(r.x), y: Math.round(r.y),
               w: Math.round(r.width), h: Math.round(r.height),
               cx: Math.round(r.x + r.width / 2), cy: Math.round(r.y + r.height / 2) };
    };
    const styleOf = (el, props) => {
      if (!el) return null;
      const cs = getComputedStyle(el);
      const out = {};
      props.forEach((p) => { out[p] = cs.getPropertyValue(p); });
      return out;
    };
    const nodes = [...group.querySelectorAll('.react-flow__node')].map((node, index) => {
      const handles = [...node.querySelectorAll('.react-flow__handle')].map((h) => ({
        pos: h.getAttribute('data-handlepos') || '',
        type: h.getAttribute('data-handleid') || h.className || '',
        rect: box(h),
        style: styleOf(h, ['width', 'height', 'pointer-events', 'visibility',
                           'opacity', 'transform', 'z-index']),
        className: h.className,
      }));
      return {
        index: index,
        id: node.getAttribute('data-id') || '',
        rect: box(node),
        className: node.className,
        text: (node.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 300),
        handleCount: handles.length,
        handles: handles,
      };
    });
    const edges = [...group.querySelectorAll('.react-flow__edge')].map((e) => ({
      id: e.getAttribute('data-id') || e.id || '',
      source: e.getAttribute('data-source') || '',
      target: e.getAttribute('data-target') || '',
      className: e.className,
    }));
    const viewport = group.querySelector('.react-flow__viewport');
    const pane = group.querySelector('.react-flow__pane');
    return {
      nodeCount: nodes.length,
      edgeCount: edges.length,
      nodes: nodes,
      edges: edges,
      viewportTransform: viewport ? getComputedStyle(viewport).transform : '',
      viewportStyle: viewport ? viewport.getAttribute('style') || '' : '',
      paneRect: box(pane),
      groupRect: box(group),
      groupClass: group.className,
      hasReactFlow: !!group.querySelector('.react-flow'),
      reactFlowRoot: !!group.closest('.react-flow'),
      iframeUrl: (function () {
        try { return document.location.href; } catch (e) { return ''; }
      })(),
      reactFlowKeys: (function () {
        // React Flow 实例通常挂在容器的 __reactFiber / __reactProps 上，
        // 这里只报存在性，不展开（展开会循环引用，JSON 序列化会炸）
        const holder = group.closest('.react-flow') || group;
        const keys = Object.keys(holder).filter(
          (k) => k.indexOf('__reactFiber$') === 0 || k.indexOf('__reactProps$') === 0);
        return keys;
      })(),
    };
    """

    def _link_stub(self, group=None) -> None:
        """把 store 句柄和平台 onConnect 挂到 window 上（每次作答前调一次）。

        group 必须是**当前这道题**的画布容器：页面上可能同时存在多个
        .react-flow（上一题残留、隐藏预渲染），按 document.querySelector
        取会拿到别人的画布，于是 store 里全是别人的边和别人的节点 id。
        引导脚本拿它锁定作用域，之后所有 __unipusLink* 都只在这个画布里取数据。
        """
        try:
            self.driver.execute_script(self.LINK_STORE_BOOTSTRAP_JS, group)
        except Exception:
            pass
        try:
            self.driver.execute_script(self.LINK_API_BOOTSTRAP_JS, group)
        except Exception:
            pass

    def _link_store_edges(self) -> Optional[List[Dict[str, str]]]:
        """从 React Flow store 读连线。

        DOM 上的 .react-flow__edge **没有** data-source / data-target 属性，
        只数条数会被残留边骗。store 里的 edges 才有真实配对。
        返回 None 表示读不到 store（调用方应退回 DOM 计数）。
        """
        try:
            raw = self.driver.execute_script(self.LINK_STORE_EDGES_JS)
        except Exception:
            return None
        if not isinstance(raw, list):
            return None
        return [item for item in raw if isinstance(item, dict)]

    def _link_store_clear(self) -> int:
        """清空 store 里的连线。DOM 点击删不掉，只有写回 store 才彻底。"""
        try:
            return int(self.driver.execute_script(self.LINK_STORE_CLEAR_JS) or 0)
        except Exception:
            return 0

    def _link_store_write(self, pairs: List[Tuple[str, str]]) -> Dict[str, Any]:
        """一次把所有配对写进 store，返回 {ok, written, skipped, error}。

        比逐条模拟拖拽可靠得多：不依赖手势状态机、不受视口影响、
        也不会有中途失败留下半成品。写完整批边之后画布会自己重绘。
        """
        payload = [{'source': s, 'target': t} for s, t in pairs]
        try:
            raw = self.driver.execute_script(self.LINK_STORE_WRITE_JS, payload)
        except Exception as exc:
            return {'ok': False, 'written': 0, 'skipped': [], 'error': type(exc).__name__}
        if not isinstance(raw, dict):
            return {'ok': False, 'written': 0, 'skipped': [], 'error': 'bad-return'}
        return raw

    # ---- 通过平台自己的回调连线 / 清线 / 读作答 ----
    def _link_log_canvas(self) -> Dict[str, Any]:
        """打印一行画布体检：定位到哪块、几个节点、几条边、平台接口在不在。

        连线出问题时先看这一行——「画布上有 14 个可见节点」说明找对了；
        「canvases>1 且可见节点 0」就是找错了画布（2026-11-22 的故障）。
        """
        try:
            info = self.driver.execute_script(self.LINK_CANVAS_INFO_JS)
        except Exception:
            return {}
        if not isinstance(info, dict):
            return {}
        if not info.get('found'):
            print("\t连线匹配：找不到画布（.react-flow 不存在）")
            return info
        print(f"\t连线匹配：画布定位 节点 {info.get('visibleNodes')}/"
              f"{info.get('nodes')} 可见 · DOM 边 {info.get('edges')} · "
              f"store 边 {info.get('storeEdges')} · 平台接口"
              f"{'可用' if info.get('hasApi') else '不可用'}"
              f" · 页面画布数 {info.get('canvases')}")
        return info

    def _link_api_bootstrap(self, group=None) -> bool:
        """把平台组件的 onConnect / onChange 挂到 window 上，返回是否成功。"""
        try:
            self.driver.execute_script(self.LINK_API_BOOTSTRAP_JS, group)
            return bool(self.driver.execute_script(
                "return typeof window.__unipusLinkApi === 'function'"
                " && !!window.__unipusLinkApi();"))
        except Exception:
            return False

    def _link_api_connect(self, pairs: List[Tuple[str, str]]) -> Dict[str, Any]:
        """走平台 onConnect 逐条连线。

        一次只连一条、中间留间隔：组件内部是 React setState，
        连发时会读到同一份旧状态，后面的被当成重复连接丢弃
        （实测连发 8 条只剩 2 条，逐条则 8/8）。
        """
        written = 0
        skipped: List[Dict[str, Any]] = []
        error = ''
        for index, (source, target) in enumerate(pairs):
            try:
                raw = self.driver.execute_script(
                    self.LINK_API_CONNECT_JS, {'source': source, 'target': target})
            except Exception as exc:
                error = type(exc).__name__
                skipped.append({'index': index, 'reason': error})
                continue
            if not isinstance(raw, dict):
                error = 'bad-return'
                skipped.append({'index': index, 'reason': error})
                continue
            if raw.get('ok'):
                # 回调返回成功不代表边真写进去了：2026-11-22 遇到过
                # onConnect 静默不生效的情况。这里睡一下再核对 store 边数，
                # 没涨就当这条没连上，交给调用方判失败重试。
                time.sleep(0.25)
                after = self._link_edge_total()
                before = raw.get('edgesBefore')
                if isinstance(after, int) and isinstance(before, int) and after <= before:
                    skipped.append({'index': index, 'reason': 'not-applied'})
                    continue
                written += 1
            else:
                skipped.append({'index': index, 'reason': raw.get('reason') or 'rejected'})
            time.sleep(0.05)
        return {'ok': not error and written > 0, 'written': written,
                'skipped': skipped, 'error': error, 'want': len(pairs)}

    def _link_api_clear(self) -> int:
        """走平台 onChange(edge,'delete') 逐条删干净，返回删掉几条。

        setEdges([]) 只抹画布，节点上的 data.targets 留着不动，
        下一轮就会看到「残留连线清不掉」——必须走平台自己的删除回调。
        一次只删一条：React setState 是异步批处理，同一脚本里连删
        会读到同一份旧 edges（实测只删掉 1 条）。

        **必须核对边数真的在减**：2026-11-22 真机遇到新版画布，onChange('delete')
        返回成功但 edges 一条没少，旧循环照着「删掉 1 条」累加，空转 300 次
        白等 36 秒，最后还打印「清掉 300 条」误导判断。这里每删一条就重读一次
        边数，不降立刻收手，交给调用方退回 store 清理。
        """
        claimed = 0
        start = self._link_edge_total()
        last = start
        stagnant = 0
        for _ in range(300):
            try:
                raw = self.driver.execute_script(self.LINK_API_CLEAR_JS)
            except Exception:
                break
            if not isinstance(raw, dict):
                break
            if not raw.get('ok'):
                break
            count = int(raw.get('removed') or 0)
            claimed += count
            if count <= 0:
                break
            time.sleep(0.12)
            current = self._link_edge_total()
            if current is not None:
                if last is not None and current < last:
                    last = current
                    stagnant = 0
                else:
                    # 回调说删了，边数却没动——连续两次就认定它没生效
                    stagnant += 1
                    if stagnant >= 2:
                        print(f"\t连线匹配：平台删除回调没生效（边数停在 {current} 条），改走 store 清理")
                        break
                if current <= 0:
                    break
        if start is None or last is None:
            # 边数测不到就退回「信回调自报」，至少不会把已删的说成没删
            return claimed
        # 只报「边数真的少了多少」，不再照抄回调的 removed——
        # 那个数字在回调没生效时会把 300 次空转说成「清掉 300 条」。
        return max(0, start - last)

    def _link_api_delete(self, pairs: List[Tuple[str, str]]) -> int:
        """按配对逐条删边（用于 store 里没有对应边的旧 targets）。

        实测：上一轮提交后画布会被重建成「只有 targets、edges 空」的状态，
        这时逐条删 edges 一条也删不到，旧配对就留在那儿，
        新一轮提交会带着旧答案被判分。所以这里直接用配对造 edge 喂给
        平台的 onChange(edge,'delete')——它认的是配对，不要求 store 里先有边。
        返回真正删掉几条（按 targets 前后变化核对，不信回调自报）。
        """
        if not pairs:
            return 0
        before = self._link_pair_count()
        removed = 0
        for source, target in pairs:
            try:
                raw = self.driver.execute_script(
                    self.LINK_API_DELETE_JS, {'source': source, 'target': target})
            except Exception:
                break
            if not isinstance(raw, dict) or not raw.get('ok'):
                break
            removed += 1
            time.sleep(0.12)
        after = self._link_pair_count()
        if before is not None and after is not None:
            return max(0, before - after)
        return removed

    def _link_pair_count(self) -> Optional[int]:
        """平台记下的配对条数（data.targets）。读不到返回 None。"""
        state = self._link_api_state()
        if not isinstance(state, dict):
            return None
        if state.get('noProps'):
            return None
        return len(state.get('pairs') or [])

    def _link_edge_total(self) -> Optional[int]:
        """当前画布上的边数（store 优先，读不到再数 DOM）。读不到返回 None。"""
        try:
            edges = self.driver.execute_script(self.LINK_STORE_EDGES_JS)
            if isinstance(edges, list):
                return len(edges)
        except Exception:
            pass
        try:
            raw = self.driver.execute_script(self.LINK_EDGE_TOTAL_JS)
        except Exception:
            return None
        if raw is None:
            # 驱动给不出结果（假驱动/脚本异常）就明确表示「测不到」，
            # 别当成 0——那会让调用方误判「已经清干净了」。
            return None
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None

    def _link_api_state(self) -> Optional[Dict[str, Any]]:
        """读平台记下的作答状态：pairs 来自 data.targets，是真答案。"""
        try:
            raw = self.driver.execute_script(self.LINK_API_STATE_JS)
        except Exception:
            return None
        return raw if isinstance(raw, dict) else None

    def _link_edge_count(self, group) -> int:
        try:
            return int(self.driver.execute_script(self.LINK_EDGES_JS, group) or 0)
        except Exception:
            return 0

    def _dump_link_snapshot_once(self, group, answer: str = '') -> str:
        """同一次运行最多存 LINK_DEBUG_DUMP_LIMIT 份快照，避免刷爆磁盘。"""
        if getattr(self, '_link_dump_count', 0) >= self.LINK_DEBUG_DUMP_LIMIT:
            return ''
        self._link_dump_count = getattr(self, '_link_dump_count', 0) + 1
        return self._dump_link_snapshot(group, answer, tag=f'fail{self._link_dump_count}')

    def _dump_link_snapshot(self, group, answer: str = '', tag: str = 'fail') -> str:
        """抓一份连线现场的 JSON 快照，返回文件路径。

        连线是 React Flow 画布，线上调不通时只看「连上 0 组」根本判断不出是
        handle 选错、事件类型不对还是坐标算错。把节点/handle 的几何、类名、
        行内样式，以及边和 viewport 变换全抓下来，就能在本地用最小页面复现，
        不用每次真机登录重跑一遍。
        """
        try:
            snapshot = self.driver.execute_script(self.LINK_DEBUG_JS, group)
        except Exception as exc:
            print(f"\t连线快照：抓取失败 {type(exc).__name__}")
            return ''
        try:
            debug_dir = os.path.join(BASE_DIR, 'logs', 'link_debug')
            os.makedirs(debug_dir, exist_ok=True)
            stamp = time.strftime('%Y-%m-%d_%H-%M-%S')
            path = os.path.join(debug_dir, f'link_{tag}_{stamp}.json')
            payload = {
                'captured_at': stamp,
                'tag': tag,
                'ai_answer': answer,
                'snapshot': snapshot,
            }
            with open(path, 'w', encoding='utf-8') as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2)
            node_count = (snapshot or {}).get('nodeCount', 0)
            edge_count = (snapshot or {}).get('edgeCount', 0)
            print(f"\t连线快照已保存: {path}（节点 {node_count}，边 {edge_count}）")
            return path
        except Exception as exc:
            print(f"\t连线快照：写入失败 {type(exc).__name__} {str(exc)[:60]}")
            return ''

    @staticmethod
    def _parse_link_answer(answer: str, prompt_count: int,
                           option_count: int) -> List[Tuple[int, str]]:
        """把「1.D 2.C 3.A」解析成 [(0, 'D'), (1, 'C'), (2, 'A')]；非法项直接丢弃。"""
        pairs: List[Tuple[int, str]] = []
        seen = set()
        for number, letter in re.findall(r'(\d+)\s*[.\-:：)）]?\s*([A-Za-z])', answer or ''):
            index = int(number) - 1
            position = ord(letter.upper()) - 65
            if not (0 <= index < prompt_count and 0 <= position < option_count):
                continue
            if index in seen:
                continue
            seen.add(index)
            pairs.append((index, letter.upper()))
        return pairs

    def _fill_link_match(self, q: Question, answer: str) -> bool:
        """按 AI 给出的配对连线。

        真机取证后的实现（细节见 HANDBOOK_连线修复.md）：
        1. 这个画布把 React Flow 的 onConnect / onConnectStart 写成了
           `function(){ return !1 }`，**拖拽在平台上根本不可用**；
        2. 边写进 store（setEdges）只画线、不算作答——节点上的
           data.targets / data.connected 由平台从 questionStore 的
           userAnswerValue 重算，提交打分读的是那一份；
        3. 所以主路径是调组件真实的 onConnect 逐条连线，这是唯一会被
           平台记成答案的方式（实测 8 条 → targets=8、connected=16）；
        4. 清残留必须走 onChange(edge,'delete')，setEdges([]) 只抹画布，
           节点上的 targets 留着不动，下一轮就变成「清不掉的残留连线」；
        5. 判定读 data.targets 的配对集合，不是数边的条数。
        """
        group = q.group or q.element
        prompts = [item for item in q.link_items if item.get('side') == 'right']
        options = [item for item in q.link_items if item.get('side') == 'left']
        if not prompts or not options:
            print("\t连线匹配：画布节点不完整，跳过")
            return False
        letter_to_item = {chr(65 + index): item for index, item in enumerate(options)}
        parsed = self._parse_link_answer(answer, len(prompts), len(options))
        if not parsed:
            print("\t连线匹配：未能从回答里解析出配对，跳过")
            return False

        try:
            self.driver.execute_script(
                SCROLL_CENTER_JS, group)
        except Exception:
            pass
        self._link_stub(group)
        self._link_log_canvas()

        wanted: List[Tuple[str, str]] = []
        for index, letter in parsed:
            source = prompts[index]
            target = letter_to_item.get(letter)
            if not target:
                continue
            source_id = source.get('id') or ''
            target_id = target.get('id') or ''
            if source_id and target_id:
                wanted.append((source_id, target_id))
        if not wanted:
            print("\t连线匹配：配对照不上节点 id，跳过")
            return False

        cleared = self._link_api_clear()
        if not cleared:
            cleared = self._link_store_clear()
        if cleared > 0:
            print(f"\t连线匹配：清掉 {cleared} 条残留连线")

        # 清完还要对一次账：平台记的旧配对（data.targets）如果还在，
        # 说明这批残留不在 store 的 edges 里，逐条删 edges 够不着它们。
        # 上一轮提交后画布会被重建成「只有 targets、edges 空」，这种情况
        # 逐条删 edges 一条也删不到——改按配对直接喂 onChange('delete')。
        stale = self._link_api_state()
        stale_pairs = list((stale or {}).get('pairs') or [])
        if stale_pairs:
            print(f"\t连线匹配：平台还记着 {len(stale_pairs)} 条旧配对"
                  f"（store 里没有对应边），按配对逐条删除")
            extra = self._link_api_delete([(str(s), str(t)) for s, t in stale_pairs])
            cleared += extra
            if extra:
                print(f"\t连线匹配：按配对再清掉 {extra} 条")
            left = self._link_pair_count()
            if left:
                print(f"\t连线匹配：仍有 {left} 条旧配对删不掉，本轮提交可能带旧答案")

        # ---- 主路径：调平台自己的 onConnect ----
        # 这是唯一会被平台记进作答状态的方式（见 LINK_API_BOOTSTRAP_JS 注释）。
        api_ok = self._link_api_bootstrap(group)
        result: Dict[str, Any] = {'ok': False, 'written': 0, 'skipped': []}
        use_api = False
        if api_ok:
            result = self._link_api_connect(wanted)
            use_api = bool(result.get('ok')) and int(result.get('written') or 0) > 0
            if result.get('skipped'):
                print(f"\t连线匹配：{len(result['skipped'])} 条配对不被接受，已忽略")
            if use_api:
                written = int(result.get('written') or 0)
                if written < len(wanted):
                    print(f"\t连线匹配：期望 {len(wanted)} 条，实际连上 {written} 条")
        if not use_api:
            print("\t连线匹配：平台回调不可用，退回直接写 store")

        # ---- 次要路径：直接写 store（只画出线，不算作答，仅作兜底） ----
        if not use_api:
            result = self._link_store_write(wanted)
            use_store = bool(result.get('ok'))
            if use_store:
                written = int(result.get('written') or 0)
                if result.get('skipped'):
                    print(f"\t连线匹配：{len(result['skipped'])} 条配对找不到节点，已忽略")
                if written < len(wanted):
                    print(f"\t连线匹配：期望 {len(wanted)} 条，实际写入 {written} 条")
            else:
                print(f"\t连线匹配：store 写入不可用（{result.get('error')}），只按边数判定")

        time.sleep(0.2)
        # 判定以平台记下的 targets 为准；读不到就退回 store 的 edges。
        state = self._link_api_state()
        if state and state.get('pairs'):
            after_pairs = {(str(s), str(t)) for s, t in state['pairs']}
            after = int(state.get('edgeCount') or 0)
        else:
            edges = self._link_store_edges()
            if edges is not None:
                after_pairs = {(item.get('source'), item.get('target'))
                               for item in edges if item.get('source') and item.get('target')}
            else:
                # 只剩 DOM 计数可用：配对集合留空，交给下面的 after >= len(prompts) 兜底。
                after_pairs = set()
            after = self._link_edge_count(group)
        print(f"\t连线匹配：画布共 {after} 条连线"
              f"（提示 {len(prompts)} 条，期望 {len(wanted)} 条）")

        expected = set(wanted)
        if expected and after_pairs:
            missing = expected - after_pairs
            matched = not missing
            if missing:
                print(f"\t连线匹配：缺 {len(missing)} 条目标连线，"
                      f"画布上实际有 {len(after_pairs)} 条")
            extra = after_pairs - expected
            if extra:
                print(f"\t连线匹配：有 {len(extra)} 条多余连线")
        else:
            matched = after >= len(prompts)

        if not matched:
            self._dump_link_snapshot_once(group, answer)
        return matched

    def _fill_required_inputs(self, inputs: List[Any], answers: List[str]) -> bool:
        """整题的所有空位均有答案且实际写入成功，才能交给上层提交。"""
        if not inputs or len(answers) != len(inputs) or not all(answers):
            print("\t答案不完整，不填写该题")
            return False
        for index, (inp, answer) in enumerate(zip(inputs, answers), 1):
            print(f"\t空{index}: {answer[:80]}")
            if not self._fill_text_input_verified(inp, answer):
                print(f"\t空{index}: 写入后校验失败")
                return False
        return True

    def _fill_text_input_verified(self, inp, ans: str) -> bool:
        """course-v3 填空必须用真实键盘输入才会计分。

        真机上直接 JS 赋值虽然能通过回读校验，但平台评分读到的是 0 分；
        所以键盘输入失败时重试一次，仍失败则阻止整组提交。
        """
        try:
            self.driver.execute_script(
                SCROLL_CENTER_NEAREST_JS, inp)
            time.sleep(0.2)
        except Exception:
            pass

        for _ in range(2):
            if self._type_by_keyboard(inp, ans):
                return True
        print("\t真实键盘输入失败，不提交该题目组")
        return False

    def _type_by_keyboard(self, inp, ans: str) -> bool:
        """聚焦输入框，用真实按键清空后逐字输入。"""
        try:
            self.driver.execute_script("arguments[0].focus();", inp)
            time.sleep(0.2)
            inp.send_keys(Keys.CONTROL, 'a')
            inp.send_keys(Keys.DELETE)
            current = inp.get_attribute('value') or ''
            for _ in range(len(current)):
                inp.send_keys(Keys.BACKSPACE)
            inp.send_keys(ans)
            inp.send_keys(Keys.TAB)
            time.sleep(0.2)
            return self._input_value_matches(inp, ans)
        except Exception:
            return False

    # ---- 判断题 ---------------------------------------------------------
    @staticmethod
    def normalize_true_false(answer: str) -> str:
        """把 T/F、True/False、正确/错误 统一成 T 或 F。"""
        raw = (answer or '').strip()
        if '正确' in raw or raw in ('对', '是', '√'):
            return 'T'
        if '错误' in raw or raw in ('错', '否', '×', '不对'):
            return 'F'
        text = re.sub(r'^[\d\s.、):：\]]+', '', raw.upper())
        # 只认独立出现的 T/F，避免把 "IT IS CHEAP" 里的 T 当成答案
        match = re.search(r'(?<![A-Z])(TRUE|FALSE|T|F)(?![A-Z])', text)
        if not match:
            return ''
        return 'T' if match.group(1) in ('TRUE', 'T') else 'F'

    def _fill_true_false(self, question: Question, answer: str) -> bool:
        letter = self.normalize_true_false(answer)
        if not letter:
            print(f"\t判断题答案无法识别: {str(answer)[:40]!r}")
            return False
        target = None
        for option in question.options:
            if option.letter.upper() == letter:
                target = option
                break
        if target is None:
            print(f"\t判断题找不到选项 {letter}，现有: {[o.letter for o in question.options]}")
            return False
        current = self._choice_selected_letters(question)
        if current is not None and letter.upper() in current:
            print(f"\t判断 {letter} 已是选中状态，跳过重复点击")
            return True
        print(f"\t选择 {target.letter}（{target.text}）")
        return self._ensure_single_selected(question, target)

    # ---- 下拉填空 -------------------------------------------------------
    def _fill_publish_dropdown(self, question: Question, answer: str) -> bool:
        blanks = self._dropdown_blanks(question)
        if not blanks:
            return self._fill_fill_in(question, answer)
        answers = self._parse_banked_answer(answer, len(blanks))
        if len(answers) != len(blanks) or not all(answers):
            print("\t下拉填空答案不完整，不填写该题")
            return False
        filled = 0
        for blank, value in zip(blanks, answers):
            if value and self._select_dropdown_value(blank, value):
                filled += 1
        if filled < len(blanks):
            print(f"\t下拉填空仅选中 {filled}/{len(blanks)} 个")
            return False
        return True

    def _dropdown_blanks(self, question: Question) -> List[Any]:
        try:
            return question.element.find_elements(
                By.CSS_SELECTOR, 'span[data-dig-empty-id]')
        except Exception:
            return []

    def _select_dropdown_value(self, blank, value: str) -> bool:
        """一个空位：可输入就直接写入，否则点开下拉弹层按文本选择。

        course-v3 的下拉空位是 .digEmptySelectView_selectTrigger，
        选项要点开触发器后才会渲染到弹层里。
        """
        trigger = self._dropdown_trigger(blank)
        if trigger is not None:
            if self._select_trigger_option(trigger, value):
                return True

        optional_inputs = []
        try:
            elements = blank.find_elements(By.CSS_SELECTOR, 'input, textarea, select')
        except Exception:
            elements = []
        for element in elements:
            try:
                tag = (element.tag_name or '').lower()
                readonly = (element.get_attribute('readonly') or '').strip().lower()
                disabled = (element.get_attribute('disabled') or '').strip().lower()
            except Exception:
                continue
            if tag == 'select':
                if self._select_native_option(element, value):
                    return True
                continue
            if readonly in ('true', 'readonly') or disabled == 'true':
                continue
            optional_inputs.append(element)

        for element in optional_inputs:
            if self._fill_text_input_verified(element, value):
                return True

        if not WebDriverHelper.safe_click(self.driver, trigger or blank):
            return False
        time.sleep(0.6)
        if self._click_dropdown_option(value):
            return True
        for element in optional_inputs:
            if self._fill_text_input_verified(element, value):
                return True
        try:
            ActionChains(self.driver).send_keys('\ue00c').perform()  # ESC 收起弹层
        except Exception:
            pass
        return False

    @staticmethod
    def _dropdown_trigger(blank):
        """course-v3 下拉空位的可点击触发器。"""
        selectors = (
            '[class*="selectTrigger"]',
            '[class*="digEmptySelectView"]',
            '[role="combobox"]',
            '[class*="select"]',
        )
        for css in selectors:
            try:
                candidates = blank.find_elements(By.CSS_SELECTOR, css)
            except Exception:
                continue
            for element in candidates:
                try:
                    if element.is_displayed():
                        return element
                except Exception:
                    continue
        return None

    DROPDOWN_POPUP_CSS = ('[class*="digEmptySelectView_dropdownContent"], '
                          '[class*="digEmptySelectView_dropdown"]')

    def _visible_dropdown_popup(self):
        """当前可见的下拉弹层容器。"""
        try:
            candidates = self.driver.find_elements(By.CSS_SELECTOR,
                                                   self.DROPDOWN_POPUP_CSS)
        except Exception:
            return None
        for element in candidates:
            try:
                rect = element.rect
                if element.is_displayed() and rect.get('height', 0) > 10:
                    return element
            except Exception:
                continue
        return None

    def _nearest_dropdown_trigger(self, popup):
        """离弹层最近的下拉触发器（用于点开关闭弹层）。"""
        try:
            popup_rect = popup.rect
            triggers = self.driver.find_elements(
                By.CSS_SELECTOR, '[class*="selectTrigger"], [role="combobox"]')
        except Exception:
            return None
        best = None
        best_distance = None
        for trigger in triggers:
            try:
                if not trigger.is_displayed():
                    continue
                rect = trigger.rect
                distance = (abs(rect['x'] - popup_rect['x'])
                            + abs(rect['y'] - popup_rect['y']))
            except Exception:
                continue
            if best_distance is None or distance < best_distance:
                best, best_distance = trigger, distance
        return best

    def _wait_dropdown_popup(self, timeout: float = 1.6):
        """轮询等待下拉弹层出现。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            popup = self._visible_dropdown_popup()
            if popup is not None:
                return popup
            time.sleep(0.12)
        return None

    def _dropdown_chevron(self, trigger):
        try:
            return trigger.find_element(By.CSS_SELECTOR,
                                        '[class*="close-icon"], [class*="icon"]')
        except Exception:
            return None

    def _js_mouse_click(self, element) -> None:
        """用 JS 派发完整鼠标事件序列（原生点击被遮挡时兜底）。"""
        self.driver.execute_script("""
        const el = arguments[0];
        ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click'].forEach(function (type) {
            el.dispatchEvent(new MouseEvent(type, {bubbles: true, cancelable: true, view: window}));
        });
        """, element)

    def _close_visible_dropdowns(self, max_rounds: int = 4) -> None:
        """收起当前打开的下拉弹层。真机上 ESC 无效，只能再点一次触发器。"""
        for round_index in range(max_rounds):
            popup = self._visible_dropdown_popup()
            if popup is None:
                return
            trigger = self._nearest_dropdown_trigger(popup)
            if trigger is None:
                return
            if DEBUG_MODE:
                try:
                    text = PublishPlayer.button_text(trigger)
                except Exception:
                    text = ''
                print(f" [dd] 关闭弹层 第{round_index + 1}轮: trigger={text!r} "
                      f"h={popup.rect.get('height')}")
            try:
                ActionChains(self.driver).move_to_element(trigger).pause(0.15).click().perform()
            except Exception:
                WebDriverHelper.safe_click(self.driver, trigger)
            time.sleep(0.55)
            if self._visible_dropdown_popup() is None:
                return
            # ActionChains 被遮挡时用 JS 事件再切换一次
            try:
                self._js_mouse_click(trigger)
            except Exception:
                return
            time.sleep(0.55)

    def _open_dropdown(self, trigger) -> bool:
        """点开下拉弹层：多种点击方式轮试，每次都验证弹层是否真的出现。"""
        self._close_visible_dropdowns()
        chevron = self._dropdown_chevron(trigger)
        targets = [trigger]
        if chevron is not None:
            targets.append(chevron)
        for target in targets:
            try:
                self.driver.execute_script(
                    SCROLL_CENTER_NEAREST_JS,
                    target)
                time.sleep(0.2)
            except Exception:
                pass
            strategies = (
                ('actionchains', lambda t=target: ActionChains(self.driver)
                    .move_to_element(t).pause(0.2).click().perform()),
                ('native', lambda t=target: t.click()),
                ('js-events', lambda t=target: self._js_mouse_click(t)),
            )
            for name, action in strategies:
                try:
                    action()
                except Exception as exc:
                    if DEBUG_MODE:
                        print(f" [dd] {name} 点击失败: {str(exc).splitlines()[0][:60]}")
                    continue
                if self._wait_dropdown_popup(1.3) is not None:
                    if DEBUG_MODE:
                        print(f" [dd] 弹层已打开（{name}）")
                    return True
        if DEBUG_MODE:
            print(" [dd] 所有打开方式都没能打开弹层")
        return False

    def _dropdown_options_from_popup(self) -> List[str]:
        popup = self._visible_dropdown_popup()
        if popup is None:
            return []
        options = []
        try:
            items = popup.find_elements(By.CSS_SELECTOR, '[class*="optionItem"]')
        except Exception:
            items = []
        for item in items:
            try:
                if not item.is_displayed():
                    continue
                text = re.sub(r'\s+', ' ', item.text or '').strip()
            except Exception:
                continue
            if text and 2 < len(text) <= 160 and text not in options:
                options.append(text)
        return options

    def collect_dropdown_options(self, blank) -> List[str]:
        """点开一个下拉空位，抓取弹层容器里的候选选项。

        真机确认：弹层是 body 下的 .digEmptySelectView_dropdownContent，
        每个空位给出的是同一组候选；ESC 收不起来，只能再点触发器。
        """
        trigger = self._dropdown_trigger(blank)
        if trigger is None:
            if DEBUG_MODE:
                print(" [dd] 没找到下拉触发器")
            return []
        popup = self._visible_dropdown_popup()
        if popup is None:
            if not self._open_dropdown(trigger):
                return []
            popup = self._visible_dropdown_popup()
        options = self._dropdown_options_from_popup() if popup is not None else []
        if DEBUG_MODE:
            print(f" [dd] 候选数量: {len(options)}")
        self._close_visible_dropdowns()
        return options[:20]

    def _select_trigger_option(self, trigger, value: str) -> bool:
        """点开下拉触发器，在弹层里选择与答案文本匹配的选项，并校验回显。"""
        target = re.sub(r'\s+', '', value or '').lower()
        if not target:
            return False
        try:
            current = re.sub(r'\s+', '', PublishPlayer.button_text(trigger)).lower()
        except Exception:
            current = ''
        if current == target:
            return True

        if not self._open_dropdown(trigger):
            return False
        popup = self._visible_dropdown_popup()
        if popup is None:
            return False
        items = []
        try:
            items = popup.find_elements(By.CSS_SELECTOR, '[class*="optionItem"]')
        except Exception:
            items = []

        match = None
        for item in items:
            try:
                if not item.is_displayed():
                    continue
                text = re.sub(r'\s+', '', PublishPlayer.button_text(item)).lower()
            except Exception:
                continue
            if not text:
                continue
            if text == target:
                match = item
                break
        chosen = match
        if chosen is None:
            self._close_visible_dropdowns()
            return False

        clicked = False
        try:
            ActionChains(self.driver).move_to_element(chosen).pause(0.15).click().perform()
            clicked = True
        except Exception:
            clicked = WebDriverHelper.safe_click(self.driver, chosen)
        time.sleep(0.5)
        try:
            updated = re.sub(r'\s+', '', PublishPlayer.button_text(trigger)).lower()
        except Exception:
            updated = ''
        if not clicked or updated != target:
            # 选项点击被遮挡时用 JS 事件兜底
            try:
                self._js_mouse_click(chosen)
                clicked = True
            except Exception:
                pass
            time.sleep(0.5)
            try:
                updated = re.sub(r'\s+', '', PublishPlayer.button_text(trigger)).lower()
            except Exception:
                updated = ''
        self._close_visible_dropdowns()
        if not clicked:
            return False
        return updated == target

    @staticmethod
    def _select_native_option(select, value: str) -> bool:
        target = re.sub(r'\s+', '', value or '').lower()
        if not target:
            return False
        try:
            options = select.find_elements(By.TAG_NAME, 'option')
        except Exception:
            return False
        for option in options:
            text = re.sub(r'\s+', '', PublishPlayer.button_text(option)).lower()
            if not text:
                continue
            if text == target:
                try:
                    option.click()
                    return True
                except Exception:
                    continue
        return False

    def _click_dropdown_option(self, value: str) -> bool:
        target = re.sub(r'\s+', '', (value or '')).lower()
        if not target:
            return False
        selectors = (
            '[role="option"]',
            '.ant-select-item-option',
            '[class*="option"]',
            '[class*="OptionItem"]',
            'li',
        )
        for css in selectors:
            try:
                candidates = self.driver.find_elements(By.CSS_SELECTOR, css)
            except Exception:
                continue
            for element in candidates[:300]:
                try:
                    if not element.is_displayed():
                        continue
                    text = re.sub(r'\s+', '', PublishPlayer.button_text(element)).lower()
                except Exception:
                    continue
                if text == target:
                    if WebDriverHelper.safe_click(self.driver, element):
                        return True
        return False

    # ---- 组内提交 -------------------------------------------------------
    def find_submit_button(self, group):
        return PublishPlayer.find_submit_button(group)

    @staticmethod
    def button_is_submitted(button) -> bool:
        text = PublishPlayer.button_text(button)
        return any(keyword in text for keyword in PublishPlayer.SUBMITTED_KEYWORDS)

    REJECTION_HINTS = ('正确率未达到', '正确率不足', '正确率未达', '未达到60%', '未达到 60%')

    def rejection_message(self) -> str:
        """提交后被平台拒绝时的顶部提示（如「客观题正确率未达到60%」）。

        注意：只认否定句（未达到/不足），不能把「本单元学习规则」弹窗里的
        「客观题正确率60%」过关条件误判成拒绝。
        """
        script = """
        const hints = arguments[0];
        const out = [];
        for (const el of document.querySelectorAll('body *')) {
            if (el.children.length > 2) continue;
            const t = (el.innerText || '').trim();
            if (!t || t.length > 120) continue;
            if (!hints.some(h => t.indexOf(h) >= 0)) continue;
            const r = el.getBoundingClientRect();
            if (!r.width || !r.height) continue;
            out.push(t.replace(/\\s+/g, ' ').slice(0, 120));
            if (out.length >= 2) break;
        }
        return out;
        """
        messages = []
        try:
            messages = self.driver.execute_script(script, list(self.REJECTION_HINTS)) or []
        except Exception:
            messages = []
        if not messages:
            # 提示也可能挂在外壳层
            in_content = False
            try:
                in_content = self.driver.execute_script('return window !== window.top;') is True
                PublishPlayer.reset(self.driver)
                messages = self.driver.execute_script(script, list(self.REJECTION_HINTS)) or []
            except Exception:
                messages = []
            finally:
                if in_content:
                    PublishFrameContext(self.driver).enter()
        return ' | '.join(messages)

    def submit(self, group=None, timeout: float = 20.0, resolver=None) -> bool:
        """提交一个 course-v3 题目组，并等待进入已批改状态。

        平台在客观题正确率不足 60% 时会拒绝提交并弹 toast，
        这种情况记录到 self.last_rejection，由上层决定是否继续。
        resolver: 可选的「按 key 重新定位题目组」回调；批改后 DOM 会重渲染，
        提交前的元素引用会失效，需要用新元素判断按钮是否变成「重新作答」。
        """
        self.last_rejection = ''
        if group is None:
            return False
        button = self.find_submit_button(group)
        if button is None:
            print("\t未找到该题目组的提交按钮")
            return False
        if self.button_is_submitted(button):
            return True
        print("\t点击「提交」...")
        if not WebDriverHelper.safe_click(self.driver, button):
            print("\t点击提交按钮失败")
            return False
        return self.wait_graded(group, timeout, resolver)

    def wait_graded(self, group, timeout: float = 20.0, resolver=None) -> bool:
        """等待题目组进入已批改状态：按钮变「重新作答」或出现答案预览。"""
        deadline = time.time() + timeout
        current = group
        while time.time() < deadline:
            if resolver is not None:
                try:
                    # 批改可能重载 iframe；resolver 必须始终在内容层执行。
                    PublishFrameContext(self.driver).enter()
                    fresh = resolver()
                    if fresh is not None:
                        current = fresh
                except Exception:
                    pass
            try:
                button = self.find_submit_button(current)
                if button is not None and self.button_is_submitted(button):
                    return True
                if current.find_elements(By.CSS_SELECTOR, '[class*="answerPreview"]'):
                    return True
            except StaleElementReferenceException:
                current = group
            except Exception:
                pass
            rejection = self.rejection_message()
            if rejection:
                self.last_rejection = rejection
                print(f"\t平台拒绝提交：{rejection}")
                return False
            time.sleep(0.5)
        print("\t提交后未检测到已批改状态，请人工确认")
        return False

    # ---- 外壳层弹窗 -----------------------------------------------------
    def dismiss_rules_popup(self, max_candidates: int = 400) -> bool:
        """关闭「本单元学习规则」弹窗：挂在外壳层，且只认真实鼠标点击。"""
        PublishPlayer.reset(self.driver)
        # 一次浏览器端查询定位规则弹窗及按钮，避免全页逐元素往返 WebDriver。
        script = r"""
        const labels = arguments[0], limit = arguments[1];
        const visible = el => {
            const rect = el.getBoundingClientRect(), style = getComputedStyle(el);
            return rect.width > 0 && rect.height > 0 &&
                style.display !== 'none' && style.visibility !== 'hidden';
        };
        const textOf = el => (el.innerText || '').replace(/\s+/g, '');
        const selectors = ['.ipublish-modal', '[role="dialog"]', '[class*="modal"], [class*="dialog"]'];
        for (const selector of selectors) {
            for (const modal of [...document.querySelectorAll(selector)].slice(0, limit)) {
                if (!visible(modal) || !textOf(modal).includes('单元学习规则')) continue;
                if (arguments[2]) return true;
                for (const css of ['button, [role="button"], [class*="btn"]', 'a, span, div']) {
                    const buttons = [...modal.querySelectorAll(css)].slice(0, limit);
                    for (const button of buttons) {
                        if (visible(button) && !button.disabled && labels.includes(textOf(button))) {
                            return button;
                        }
                    }
                }
            }
        }
        return arguments[2] ? false : null;
        """
        try:
            button = self.driver.execute_script(script, list(self.RULE_POPUP_TEXTS),
                                                max_candidates, False)
            if button is None:
                return False
        except Exception:
            return False
        try:
            ActionChains(self.driver).move_to_element(button).click().perform()
        except Exception:
            if not WebDriverHelper.safe_click(self.driver, button):
                return False
        try:
            WebDriverWait(self.driver, 2, poll_frequency=0.1).until(
                lambda driver: not driver.execute_script(
                    script, list(self.RULE_POPUP_TEXTS), max_candidates, True))
        except Exception:
            return False
        print("    已关闭「本单元学习规则」弹窗")
        return True


class ContentHandler(ABC):
    """内容处理器基类"""

    @abstractmethod
    def can_handle(self, question: Question) -> bool:
        pass

    @abstractmethod
    def handle(self, question: Question) -> bool:
        pass


class DiscussionBoardHandler(ContentHandler):
    """讨论板处理器：读题 → 生成一段观点 → 发帖。"""

    def __init__(self, driver, ai_client=None, stop_requested: Optional[threading.Event] = None):
        self.driver = driver
        self.ai_client = ai_client
        self.stop_requested = stop_requested or threading.Event()

    def can_handle(self, question: Question) -> bool:
        return question.q_type == QuestionType.DISCUSSION_BOARD

    def handle(self, question: Question) -> bool:
        textarea = self._find_textarea()
        if not textarea:
            print("     讨论板未找到输入框，跳过")
            return True

        topic = self._topic_text()
        print(f"     讨论板发帖：{topic[:60]}")

        body = self._compose(topic)
        if not body:
            print("     讨论板内容生成失败，跳过")
            return True

        try:
            textarea.click()
            textarea.clear()
        except Exception:
            pass
        filled = False
        try:
            self.driver.execute_script("""
                const el = arguments[0], value = arguments[1];
                el.focus();
                const desc = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(el), 'value');
                if (desc && desc.set) { desc.set.call(el, value); } else { el.value = value; }
                el.dispatchEvent(new Event('input', {bubbles: true}));
                return el.value;
            """, textarea, body)
            filled = True
        except Exception as exc:
            print(f"     讨论板写入失败: {str(exc)[:50]}")
        if not filled:
            textarea.send_keys(body)

        # 触发 antd 的字符计数与提交按钮状态
        try:
            textarea.send_keys(Keys.SPACE)
            textarea.send_keys(Keys.BACKSPACE)
        except Exception:
            pass

        if self.stop_requested.wait(0.6):
            return False

        submit = self._find_submit()
        if not submit:
            print("     讨论板未找到发布按钮")
            return False
        clicked = WebDriverHelper.safe_click(self.driver, submit)
        if not clicked:
            try:
                self.driver.execute_script("""
                    const btn = arguments[0];
                    btn.scrollIntoView({block: 'center'});
                    btn.dispatchEvent(new MouseEvent('mousedown', {bubbles: true}));
                    btn.dispatchEvent(new MouseEvent('mouseup', {bubbles: true}));
                    btn.click();
                """, submit)
                clicked = True
            except Exception:
                clicked = False
        if not clicked:
            return False

        self.stop_requested.wait(2.5)
        if self._posted_successfully():
            print("     讨论板已发布")
            return True
        print("     讨论板发布后未检测到评论，可能被限流或需要人机验证")
        return False

    def _posted_successfully(self) -> bool:
        try:
            return bool(self.driver.execute_script("""
                const area = document.querySelector('.ds-discussion-bottom textarea, textarea[placeholder*="评论"]');
                if (area && (area.value || '').trim().length === 0) return true;
                const text = document.body.innerText || '';
                return /全部评论（[1-9]/.test(text);
            """))
        except Exception:
            return False

    def _find_textarea(self):
        for selector in ('.ds-discussion-bottom textarea',
                         'textarea[placeholder*="评论"]',
                         '.ds-discussion-reply textarea'):
            try:
                for area in self.driver.find_elements(By.CSS_SELECTOR, selector):
                    if area.is_displayed():
                        return area
            except Exception:
                continue
        return None

    def _find_submit(self):
        # 优先点真正的 <button>：外层 .btns-submit 只是个容器，点了不会发帖
        for selector in ('button.submit-btn',
                         '.btns-submit button',
                         '.ds-discussion-bottom-btns button',
                         '.ds-discussion-bottom button',
                         'button.ant-btn-default'):
            try:
                for btn in self.driver.find_elements(By.CSS_SELECTOR, selector):
                    text = re.sub(r'\s+', '', btn.text or '')
                    if btn.is_displayed() and ('发布' in text or 'submit' in text.lower()):
                        return btn
            except Exception:
                continue
        return None

    def _topic_text(self) -> str:
        parts = []
        try:
            parts = self.driver.execute_script("""
                const clean = t => (t || '').replace(/\\s+/g, ' ').trim();
                const out = [];
                const dir = document.querySelector('.layout-direction-container');
                if (dir) out.push(clean(dir.innerText));
                // 真正的问题通常是一个独立的段落/富文本块
                for (const el of document.querySelectorAll('.component-htmlview, p, .question-common-abs-scoop')) {
                  if (el.closest('.ds-discussion-bottom, [class*="recordList"], [class*="comment"], .layout-sidebar')) continue;
                  const text = clean(el.innerText);
                  if (text.length < 15 || text.length > 400) continue;
                  if (text.includes('全部评论') || text.includes('我来评论')) continue;
                  if (out.includes(text)) continue;
                  out.push(text);
                  if (out.length >= 3) break;
                }
                return out;
            """) or []
        except Exception:
            parts = []
        text = "\n".join([p for p in parts if p])[:1200]
        if len(text) > 10:
            return text
        return ""

    def _compose(self, topic: str) -> str:
        if self.ai_client and topic:
            prompt = (f"【讨论题】{topic}\n\n"
                      "请用英文写一段 60-90 词、观点明确的讨论回复（3 个要点，可举例），"
                      "直接输出正文，不要标题、不要编号、不要解释。")
            try:
                answer = self.ai_client.ask(prompt, retry_count=2, stop_requested=self.stop_requested)
                if answer:
                    return re.sub(r'^[\s"“”]+|[\s"“”]+$', '', answer).strip()[:1200]
            except Exception as exc:
                print(f"     讨论板生成失败: {str(exc)[:50]}")
        return ""


class SelfCheckHandler(ContentHandler):
    """Self-check 词汇勾选处理器"""

    def __init__(self, driver, stop_requested: threading.Event):
        self.driver = driver
        self.stop_requested = stop_requested

    def can_handle(self, question: Question) -> bool:
        return question.q_type == QuestionType.SELF_CHECK

    def handle(self, question: Question) -> bool:
        print("     处理 Self-check 词汇勾选表...")
        clicked = 0

        row_count = len(question.element.find_elements(By.CSS_SELECTOR, 'tbody tr.ant-table-row:not(.category-name)'))
        for row_index in range(row_count):
            if self.stop_requested.is_set():
                return False
            try:
                rows = question.element.find_elements(By.CSS_SELECTOR, 'tbody tr.ant-table-row:not(.category-name)')
                if row_index >= len(rows):
                    break
                row = rows[row_index]

                word = ""
                try:
                    word = row.find_element(By.CSS_SELECTOR, '.content-text').text.strip()
                except:
                    pass

                got_it_cell = row.find_element(By.CSS_SELECTOR, 'td:nth-child(2)')
                icon = got_it_cell.find_element(By.CSS_SELECTOR, '.anticon')
                icon_class = icon.get_attribute('class') or ''
                aria_label = (icon.get_attribute('aria-label') or '').lower()

                if 'anticon-border' not in icon_class and aria_label != 'border':
                    continue

                self.driver.execute_script(SCROLL_CENTER_JS, icon)
                if self.stop_requested.wait(0.1):
                    return False

                if WebDriverHelper.safe_click(self.driver, icon):
                    clicked += 1
                    print(f"      勾选: {word or clicked}")
                else:
                    self.driver.execute_script("""
                        arguments[0].click();
                        arguments[0].dispatchEvent(new MouseEvent('click', { bubbles: true }));
                    """, icon)
                    clicked += 1
                    print(f"      JS勾选: {word or clicked}")

                if self.stop_requested.wait(0.1):
                    return False
            except Exception as e:
                print(f"      勾选失败: {str(e)[:50]}")
                continue

        print(f"     Self-check 完成，共勾选 {clicked} 项")
        return True


class VideoHandler(ContentHandler):
    """视频处理器"""

    def __init__(self, driver, config: Config, stop_requested: threading.Event):
        self.driver = driver
        self.config = config
        self.stop_requested = stop_requested
        self.popup_monitor_thread = None
        self.stop_monitoring = threading.Event()

        self.transcriber = AudioTranscriber()

        self.analyzer_client = OpenAI(
            api_key=config.api_key,
            base_url=config.base_url
        )

        self.video_transcript = ""
        self.current_video_url = ""
        # 起播倍速相关的状态（P2）：_current_video 给监视线程升级倍速用，
        # _current_rate 是"已经生效的档位"，避免重复下发同一档。
        self._current_video = None
        self._current_rate = 0.0

    def _play_video_and_handle_popups(self, on_transcript=None):
        """播放视频并自动处理弹窗选择题（供外部预处理调用）

        on_transcript(转录文本) 在「转录已拿到、播放还没开始」的那一刻回调（P1-9）：
        调用方拿它把转录写进 AI 上下文并启动后台答案预取，预取与这段视频的
        播放并行，等播完题目直接取现成答案，不用再串行等模型。
        """
        if self.stop_requested.is_set():
            return
        video_info = self._get_video_info()
        if not video_info:
            print("      未找到视频元素")
            return

        video_url = video_info.get('url', '')
        duration = video_info.get('duration', 0)

        if video_url and video_url == self.current_video_url and self.video_transcript:
            print(f"      使用已缓存的视频转录（{len(self.video_transcript)}字符）")
        else:
            self.current_video_url = video_url
            self.video_transcript = self._transcribe_video(video_url, duration)
        if self.stop_requested.is_set():
            return
        if on_transcript is not None:
            # 回调放在播放之前：这段视频可能播几分钟，预取正好在这段时间里跑完。
            # 回调本身不许抛异常把播放带崩，预取只是提速，失败也要照常播。
            try:
                on_transcript(self.video_transcript)
            except Exception as exc:
                logger.debug('预取回调异常: %s', str(exc)[:120])
        self.stop_monitoring.clear()
        self.popup_monitor_thread = threading.Thread(
            target=self._monitor_popup_questions,
            daemon=True
        )
        self.popup_monitor_thread.start()

        # 播放前先判一次「这页有没有题」（P2，用户 m00597 第 2 条 + m00837）：
        # 纯视频页没有题，平台按真实播放时长记学习时间，用慢档；
        # 带题页要给转写和答题抢时间，用快档。
        # 判不出来的（弹窗题在 DOM 里没有可辨认容器）先按慢档起播，
        # 等题真弹出来由 _monitor_popup_questions 补一次升速，见 _escalate_rate。
        rate, reason = self._resolve_playback_rate()
        print(f"      【倍速】{rate:g} 倍（{reason}）")
        try:
            self._play_video(duration, playback_rate=rate)
            if not self.stop_requested.is_set():
                print("      视频播放完成")
        finally:
            self.stop_monitoring.set()
            if self.popup_monitor_thread.is_alive():
                self.popup_monitor_thread.join(timeout=1)

    # 判「这一页有没有题」用的选择器。与 VideoStrategy.can_parse 那套
    # （本文件 3345 行）口径必须一致，否则同一页会被两边判成不同的东西。
    # 弹窗题的容器：播到一半才显示，但页面加载时就挂在 DOM 里了，
    # 所以只判"在不在"，不判可见性 —— 判可见性等于永远判不出来。
    _POPUP_CONTAINERS = (
        '.popupBox', '.questionReplyBox', '.video-box .popupBox',
        '.question-common-abs-drag',
    )
    # 随堂题/输入题：这些在纯视频页上也可能以隐藏模板的形式留在 DOM 里
    # （题库模板、下一页的题），所以必须判可见，否则纯视频页会被误判成带题页，
    # 白白用上 2 倍速 —— 正是用户 m00597 第 2 条要避免的那种浪费。
    _VISIBLE_QUESTIONS = (
        '.question-common-abs-choice', '.option-wrap', '.question-inputbox',
        '.fe-scoop',
    )

    def _page_has_question(self) -> bool:
        """视频页面上有没有题（含还没弹出来的弹窗题）。"""
        for selector in self._POPUP_CONTAINERS:
            try:
                if self.driver.find_elements(By.CSS_SELECTOR, selector):
                    return True
            except Exception:
                continue
        for selector in self._VISIBLE_QUESTIONS:
            try:
                for elem in self.driver.find_elements(By.CSS_SELECTOR, selector):
                    if elem.is_displayed():
                        return True
            except Exception:
                continue
        return False

    def _resolve_playback_rate(self):
        """起播倍速定档，返回 (倍速, 判断依据)。

        用户 m00597 第 2 条要"纯视频页 1 倍速、带题视频页 2 倍速"，
        m00837 指定要用播放前预判 —— 不看播放中表现、不做先快后降：
        纯视频页平台按真实播放时长记学习时间，调快了等于自找"时长不足"；
        带题页有弹窗题要抢转写和答题的时间，慢档会把整段拉长。
        """
        plain_rate = _clamp_rate(getattr(self.config, 'answer_video_rate', 1.0), 1.0)
        fast_rate = _clamp_rate(
            getattr(self.config, 'answer_video_rate_with_question', 2.0), 2.0)
        if self._page_has_question():
            return fast_rate, "页面上有题，用带题档"
        return plain_rate, "纯视频页，用慢档"

    def _escalate_rate(self):
        """检测到弹窗题后把倍速提到带题档（只升不降）。

        预判是主判据，但弹窗题有时在 DOM 里没有可辨认的容器、要等它真弹出来
        才看得见。这时候仍按慢档播完，抢时间的机会就白丢了 —— 所以题出现之后
        补一刀升速。升速不影响已经播过的那段（平台按真实播放时长计时），
        也不会把倍速降到比预判更低，与"先快后降"是两回事。
        """
        video = getattr(self, '_current_video', None)
        if video is None:
            return
        fast_rate = _clamp_rate(
            getattr(self.config, 'answer_video_rate_with_question', 2.0), 2.0)
        if fast_rate <= float(getattr(self, '_current_rate', 0.0) or 0.0) + 1e-6:
            return
        try:
            self.driver.execute_script(SET_RATE_JS.format(rate=fast_rate), video)
        except Exception:
            return
        self._current_rate = fast_rate
        print(f"      【倍速】弹窗题出现，提到 {fast_rate:g} 倍")

    def can_handle(self, question: Question) -> bool:
        return question.q_type == QuestionType.VIDEO

    def handle(self, question: Question) -> bool:
        if self._check_video_completed():
            print("     视频已标记为完成，跳过")
            return True

        print("     视频页面，开始处理...")
        self._play_video_and_handle_popups()
        print("     视频处理完成")
        return True

    def _get_video_info(self) -> Optional[Dict]:
        try:
            video = self.driver.find_element(By.TAG_NAME, 'video')
            url = video.get_attribute('src') or ''

            if not url:
                sources = video.find_elements(By.TAG_NAME, 'source')
                for source in sources:
                    url = source.get_attribute('src')
                    if url:
                        break

            duration = self.driver.execute_script("return arguments[0].duration;", video)

            return {
                'url': url,
                'duration': duration or 0,
                'element': video
            }
        except:
            return None

    def _transcribe_video(self, video_url: str, duration: float) -> str:
        if not video_url:
            return ""

        print(f"     开始识别视频音频（时长: {int(duration)}秒）...")

        try:
            transcript = self.transcriber.transcribe(video_url, language="en")

            if transcript:
                preview = transcript[:200] + "..." if len(transcript) > 200 else transcript
                print(f"     识别成功: {preview}")
                return transcript
            else:
                print("     未能识别音频内容")
                return ""

        except Exception as e:
            print(f"     音频识别失败: {str(e)[:50]}")
            return ""

    def _play_video(self, duration: float, playback_rate: float = 2.0):
        """播放视频到结束。

        playback_rate 默认 2.0（刷题模式，只为转写争取时间，行为与旧版一致）；
        刷时长模式传 1.0，让平台按真实耗时累计学习时间。
        """
        video = None
        rate = _clamp_rate(playback_rate, 1.0)
        try:
            video = self.driver.find_element(By.TAG_NAME, 'video')
            # 给 _escalate_rate 用：监视线程看到弹窗题时要把这一档提上去，
            # 它拿不到 video 元素就只能干看着。
            self._current_video = video
            self._current_rate = rate

            if duration > 0:
                print(f"      【播放】开始播放视频（{int(duration)} 秒，{rate:g} 倍速）...")
                self.driver.execute_script(PLAY_MEDIA_JS.format(rate=rate), video)

                self._wait_for_video_complete(video, duration, playback_rate=rate)
            else:
                self.driver.execute_script(PLAY_MEDIA_JS.format(rate=rate), video)
                print(f"      【等待】等待 10 秒...")
                self.stop_requested.wait(10)

        except Exception as e:
            print(f"       视频播放失败: {str(e)[:50]}")

        finally:
            if self.stop_requested.is_set() and video is not None:
                try:
                    self.driver.execute_script("arguments[0].pause();", video)
                except Exception:
                    pass
            # 视频元素随页面切换就失效了，别让下一段视频拿到上一段的句柄
            self._current_video = None
            self._current_rate = 0.0

    def _monitor_popup_questions(self):
        print("      [监视器] 开始监视弹窗...")
        check_interval = 0.5
        processed_popups = set()

        while not self.stop_monitoring.is_set() and not self.stop_requested.is_set():
            try:
                popup = self._find_popup_question()

                if popup and popup.is_displayed():
                    popup_id = self._get_popup_id(popup)

                    if popup_id in processed_popups:
                        if self.stop_requested.wait(0.5):
                            break
                        continue

                    print("      [监视器]  检测到新弹窗题目！")
                    # 预判没看出有题的页面，靠这里补一刀（见 _escalate_rate）
                    self._escalate_rate()
                    question_data = self._parse_popup_question(popup)

                    if not question_data:
                        print("      [监视器]  未能解析题目")
                        continue

                    if self.video_transcript and question_data['options']:
                        answer = self._intelligent_select_answer(question_data)
                    else:
                        answer = self._random_select(question_data)
                        print(f"      [监视器]  随机选择: {answer}")

                    if self.stop_requested.is_set() or self.stop_monitoring.is_set():
                        break
                    success = self._click_option(popup, answer)

                    if success:
                        print(f"      [监视器]  已选择: {answer}")
                        processed_popups.add(popup_id)
                        if self.stop_requested.wait(0.5) or self.stop_monitoring.is_set():
                            break
                        self._click_submit_if_exists(popup)
                        self.stop_requested.wait(1.0)
                    else:
                        print(f"      [监视器]  点击失败: {answer}")

            except Exception as e:
                pass

            self.stop_monitoring.wait(check_interval)

        print("      [监视器] 已停止")

    def _find_popup_question(self) -> Optional[Any]:
        selectors = [
            '.video-box .popupBox .questionReplyBox',
            '.popupBox .question-common-abs-choice',
            '.questionReplyBox .question-common-abs-choice',
            '.video-popup .question-common-abs-choice',
            '.popupBox:has(.option)',
        ]

        for selector in selectors:
            try:
                elements = self.driver.find_elements(By.CSS_SELECTOR, selector)
                for elem in elements:
                    if elem.is_displayed():
                        options = elem.find_elements(By.CSS_SELECTOR, '.option, .option-wrap .option')
                        if len(options) >= 2:
                            return elem
            except:
                continue
        return None

    def _get_popup_id(self, popup) -> str:
        try:
            text = popup.text
            return hashlib.md5(text[:200].encode()).hexdigest()[:16]
        except:
            return str(time.time())

    # 弹窗选项字母可能挂在这几个类上（不同题型模板不一样）
    LETTER_SELECTORS = ('.caption', '.index', '.option-label', '.choice-label')

    @classmethod
    def _option_letter(cls, opt_elem) -> str:
        """读选项自带的字母（A/B/C…），读不到返回空串，由调用方决定怎么兜底。

        _parse_popup_question 与 _click_option 原来各抄了一份同样的循环，后者漏了
        .choice-label —— 同一种题在「解析」和「点选」两步认出的字母可能不一样。
        合成一份之后两边口径一致。
        """
        for sel in cls.LETTER_SELECTORS:
            try:
                letter_elem = opt_elem.find_element(By.CSS_SELECTOR, sel)
                letter = letter_elem.text.strip().replace('.', '').replace(')', '').upper()
                if letter:
                    return letter
            except Exception:
                continue
        return ""

    def _parse_popup_question(self, popup) -> Optional[Dict]:
        try:
            title_selectors = ['.ques-title', '.question-title', '.title', '.question-stem']
            title = ""
            for sel in title_selectors:
                try:
                    elem = popup.find_element(By.CSS_SELECTOR, sel)
                    title = elem.text.strip()
                    if title:
                        break
                except:
                    continue

            option_elems = popup.find_elements(By.CSS_SELECTOR,
                                               '.option.isNotReview, .option-wrap .option, .choice-option')

            options = []
            for i, opt_elem in enumerate(option_elems):
                try:
                    letter = self._option_letter(opt_elem)

                    if not letter:
                        letter = chr(65 + i)

                    content_selectors = ['.content', '.option-content', '.text', '.choice-text']
                    content = ""
                    for sel in content_selectors:
                        try:
                            content_elem = opt_elem.find_element(By.CSS_SELECTOR, sel)
                            content = content_elem.text.strip()
                            if content:
                                break
                        except:
                            continue

                    if not content:
                        content = opt_elem.text.strip()

                    options.append({
                        'letter': letter,
                        'text': content,
                        'element': opt_elem
                    })

                except:
                    continue

            if not options:
                return None

            return {
                'question': title,
                'options': options
            }

        except Exception as e:
            print(f"      [监视器] 解析失败: {str(e)[:50]}")
            return None

    def _intelligent_select_answer(self, question_data: Dict) -> str:
        question = question_data['question']
        options = question_data['options']

        print(f"      [监视器]  分析问题: {question[:50]}...")
        prompt = self._build_analysis_prompt(question, options)

        try:
            response = self.analyzer_client.chat.completions.create(
                model="kimi-k2-turbo-preview",
                messages=[
                    {
                        "role": "system",
                        "content": "你是视频理解助手。根据视频内容选择最正确的答案，只返回选项字母，不要解释。"
                    },
                    {"role": "user", "content": prompt}
                ],
                temperature=0.1,
                max_tokens=5
            )

            answer_text = response.choices[0].message.content.strip().upper()

            valid_letters = [opt['letter'] for opt in options]
            for letter in valid_letters:
                if letter in answer_text:
                    print(f"      [监视器]  AI选择: {letter}")
                    return letter

            return self._keyword_match(question, options)

        except Exception as e:
            print(f"      [监视器]  AI分析失败: {str(e)[:50]}，使用关键词匹配")
            return self._keyword_match(question, options)

    def _build_analysis_prompt(self, question: str, options: List[Dict]) -> str:
        transcript = self.video_transcript[:2000] if len(self.video_transcript) > 2000 else self.video_transcript

        prompt = f"""【视频内容】
        {transcript}

        【问题】
        {question}

        【选项】
        """
        for opt in options:
            prompt += f"{opt['letter']}. {opt['text']}\n"

        prompt += """
        【任务】
        根据视频内容，选择最正确的答案。只返回选项字母（如：A 或 B），不要任何解释。

        答案："""

        return prompt

    def _keyword_match(self, question: str, options: List[Dict]) -> str:
        transcript_lower = self.video_transcript.lower()
        question_lower = question.lower()

        best_option = None
        best_score = -1

        for opt in options:
            opt_text = opt['text'].lower()
            score = 0
            score += transcript_lower.count(opt_text) * 2

            keywords = [w for w in opt_text.split() if len(w) > 3]
            for kw in keywords:
                if kw in transcript_lower:
                    score += 1

            if any(word in question_lower for word in opt_text.split()[:3]):
                score += 3

            if score > best_score:
                best_score = score
                best_option = opt

        if best_option:
            print(f"      [监视器]  关键词匹配: {best_option['letter']} (得分: {best_score})")
            return best_option['letter']

        return options[0]['letter'] if options else "A"

    def _random_select(self, question_data: Dict) -> str:
        options = question_data.get('options', [])
        if not options:
            return "C"
        choice = random.choice(options)
        return choice['letter']

    def _click_option(self, popup, answer: str) -> bool:
        try:
            option_elems = popup.find_elements(By.CSS_SELECTOR,
                                               '.option.isNotReview, .option-wrap .option')

            for opt_elem in option_elems:
                try:
                    letter = self._option_letter(opt_elem)

                    if letter == answer.upper():
                        self.driver.execute_script(
                            SCROLL_CENTER_SMOOTH_JS,
                            opt_elem
                        )
                        time.sleep(0.2)

                        try:
                            opt_elem.click()
                        except:
                            self.driver.execute_script("arguments[0].click();", opt_elem)

                        return True

                except:
                    continue

            try:
                idx = ord(answer.upper()) - ord('A')
                if 0 <= idx < len(option_elems):
                    opt_elem = option_elems[idx]
                    self.driver.execute_script(
                        SCROLL_CENTER_SMOOTH_JS,
                        opt_elem
                    )
                    time.sleep(0.2)
                    opt_elem.click()
                    return True
            except:
                pass

            return False

        except Exception as e:
            print(f"      [监视器] 点击失败: {str(e)[:50]}")
            return False

    def _click_submit_if_exists(self, popup):
        submit_selectors = [
            '.submit-btn', '.confirm-btn', '.ok-btn',
            'button[type="submit"]', '.popup-submit',
            '.questionReplyBox .submit'
        ]

        for selector in submit_selectors:
            try:
                btn = popup.find_element(By.CSS_SELECTOR, selector)
                if btn.is_displayed():
                    btn.click()
                    print("      [监视器]  已提交")
                    return True
            except:
                continue
        return False

    def _wait_for_video_complete(self, video, duration: float, playback_rate: float = 2.0):
        # 超时预算必须跟倍速走：以前写死 duration/2，一旦降到 1.0 倍速，
        # 视频还没播完循环就静默退出，且不会打印「视频播放完成」。
        rate = playback_rate if playback_rate and playback_rate > 0 else 1.0
        max_wait = duration / rate + 30
        start_time = time.time()
        last_progress = 0

        while time.time() - start_time < max_wait:
            try:
                if self.stop_requested.is_set() or self.stop_monitoring.is_set():
                    break

                current = self.driver.execute_script("return arguments[0].currentTime;", video)
                ended = self.driver.execute_script("return arguments[0].ended;", video)

                if ended or current >= duration - 1:
                    print(f"       视频播放完成")
                    return True

                elapsed = int(time.time() - start_time)
                if elapsed - last_progress >= 5:
                    print(f"      播放进度: {int(current)}/{int(duration)} 秒")
                    last_progress = elapsed

                if self.stop_requested.wait(0.5):
                    break

            except:
                break
        # 超时或被停止时明确说出来，避免「以为播完了其实没有」
        if self.stop_requested.is_set() or self.stop_monitoring.is_set():
            print("       视频播放被中止")
        else:
            print(f"       视频未播完（超时 {int(max_wait)} 秒），可能需要调整倍速或时长")
        return False

    def _check_video_completed(self) -> bool:
        try:
            indicators = [
                '.video-completed', '.watched', '.finished',
                '[class*="completed"]', '[class*="finished"]'
            ]
            for indicator in indicators:
                if self.driver.find_elements(By.CSS_SELECTOR, indicator):
                    return True
            return False
        except:
            return False


class FlashcardHandler(ContentHandler):
    """单词闪卡处理器 """

    def __init__(self, driver, stop_requested: threading.Event):
        self.driver = driver
        self.stop_requested = stop_requested

    def can_handle(self, question: Question) -> bool:
        return question.q_type == QuestionType.VOCABULARY_FLASHCARD

    def handle(self, question: Question) -> bool:
        print("     处理单词闪卡...")
        max_cards = 100
        clicked = 0
        if self.stop_requested.wait(2):
            return False
        for i in range(max_cards):
            if self.stop_requested.is_set():
                return False
            try:
                next_btn = self._find_next_button()
                if not next_btn:
                    print(f"      未找到下一个按钮，可能已完成（已点击{clicked}个）")
                    break
                if not next_btn.is_displayed() or not next_btn.is_enabled():
                    print(f"      按钮不可用，完成")
                    break
                try:
                    disabled_next_button = self.driver.find_element(By.CSS_SELECTOR, '.action.next.disabled')
                    if disabled_next_button:
                        break
                except:
                    pass
                self.driver.execute_script(
                    SCROLL_CENTER_SMOOTH_JS,
                    next_btn
                )
                if self.stop_requested.wait(0.5):
                    return False
                try:
                    next_btn.click()
                except:
                    self.driver.execute_script("arguments[0].click();", next_btn)
                clicked += 1
                if self.stop_requested.wait(0.5):
                    return False
                current_word = self.driver.find_element(By.XPATH,
                                                        '//*[@id="question-vocabulary-base-id"]/div/div[2]/div')
                print(f" 学习{current_word.text}")
            except Exception as e:
                error_msg = str(e)
                print(f"      处理闪卡失败: {error_msg[:50]}")
                logger.error(f"详细错误: {error_msg}", exc_info=True)
                if self.stop_requested.wait(1):
                    return False
                continue

        print(f"     单词闪卡完成，共 {clicked} 个")
        return True

    def _find_next_button(self):
        selectors = [
            '.vocActions .next',
            '.action.next',
            '.next-btn',
            '.vocabulary-actions .next',
            'button.next',
            '.flashcard-next',
            '[class*="next"]:not([class*="disabled"])',
        ]

        for selector in selectors:
            try:
                elems = self.driver.find_elements(By.CSS_SELECTOR, selector)
                for elem in elems:
                    if elem.is_displayed():
                        return elem
            except:
                continue
        return None


class DurationBooster:
    """自动刷时长：把页面上的音视频按配置倍速播满，并给纯阅读页做保活。

    只累积学习时间，不填答案、不点提交、不读题目——任何一步失败都只打印，
    绝不中断批量任务。平台按哪种口径计时未确定，所以默认 1.0 倍速。
    """

    # 0 目标分钟数时，纯阅读页按这个默认时长保活
    DEFAULT_READING_MINUTES = 3.0
    SCROLL_INTERVAL = (20, 30)   # 阅读页轻微滚动的间隔区间（秒）
    # 刷课时遇到「没有音视频」「有音视频但一秒都播不出来」时，在这一个**小分支**
    # （= 一个任务页，例如 Get ideas / Task、Learning objectives）里保活多久。
    # 注意口径：是「每个分支各保活一段」，不是「一个单元保活一段」——每个分支
    # 都由 boost_selected_tabs 单独调一次 boost_current_page，各自计时各自停。
    # 平台既按页面停留记学时，保活本身也防「挂机判定」：期间每 20~30 秒轻滚一下页面。
    # 保活够了直接跳下一分支，不再叠加阅读页保活。
    IDLE_STAY_MINUTES = 1.5          # 90 秒
    # 平台是懒加载（preload="none"）：不主动 load() 就永远读不到 duration。
    # 唤醒元数据后最多等这么久，等到了就正常播，等不到才判「播不动」。
    MEDIA_WAKE_TIMEOUT = 3.0
    POLL_INTERVAL = 0.5

    def __init__(self, driver, config: "Config", stop_requested: threading.Event):
        self.driver = driver
        self.config = config
        self.stop_requested = stop_requested
        speed = _as_float(getattr(config, 'boost_speed', 1.0), 1.0)
        self.speed = speed if speed > 0 else 1.0
        self.target_seconds = max(0.0, _as_float(
            getattr(config, 'boost_target_minutes', 0.0), 0.0) * 60)
        rounds = int(_as_float(getattr(config, 'boost_max_rounds', 2), 2))
        self.max_rounds = max(1, rounds)
        # 刷不出时长时在这个小分支里原地停留多久。做成实例属性，自检里可以调短
        self.idle_stay_seconds = max(0.0, self.IDLE_STAY_MINUTES * 60)
        # 唤醒懒加载元数据最多等几秒，同样做成实例属性方便自检压到 0
        self.media_wake_timeout = max(0.0, self.MEDIA_WAKE_TIMEOUT)
        # 最近一次 boost_current_page 的结果，供「刷课时」判断这一趟怎么记
        self.last_had_media = False       # 页面上有没有音视频元素
        self.last_skipped = False         # 没刷出时长、只保活了（刷课时据此走「跳过」分支）

    # ---- 对外入口 --------------------------------------------------------
    def boost_current_page(self, label: str = '', only_media: bool = False) -> float:
        """刷当前页面：先播完音视频，再按目标时长保活。返回实际累计秒数。

        新版播放器把内容放在 iframe 里，必须先切进内容层，
        否则顶层的 find_elements 一个 video 都看不到。

        only_media=True 是「刷课时」按钮用的，两种收尾：
        - 有音视频且真播出去了 → 播完立刻返回，不补保活，直接跳下一分支；
        - 唤醒懒加载元数据后仍然一秒都刷不出时长（没有音视频 / 有元素但播
          不动）→ 在这一个分支里保活 IDLE_STAY_MINUTES（默认 90 秒，期间
          每 20~30 秒轻滚一下页面）再返回。保活是逐分支算的：每个分支各停
          自己那一段，不是一个单元只停一次。平台按「页面停留」记学时，
          保活也避免被判挂机，这一趟才不白跑。
        """
        self.last_had_media = False
        self.last_skipped = False
        if self.stop_requested.is_set():
            return 0.0
        if PublishPlayer.has_content_frame(self.driver):
            with PublishFrameContext(self.driver) as context:
                if context.entered:
                    return self._boost_in_document(label, only_media)
            print("      未能进入内容 iframe，按顶层文档处理")
        return self._boost_in_document(label, only_media)

    def _boost_in_document(self, label: str = '', only_media: bool = False) -> float:
        """在「已就位的文档」（顶层或内容 iframe）里刷时长。"""
        if self.stop_requested.is_set():
            return 0.0
        rounds_text = '只播一遍' if self.max_rounds <= 1 else f'要播 {self.max_rounds} 轮'
        print(f"      【刷时长】{' ' + label if label else ''}"
              f"倍速 {self.speed:g}，{rounds_text}")
        watched = 0.0
        media = self._media_elements()
        if not media:
            # 视频页有时懒加载，等几秒再判一次，避免把视频页当成阅读页。
            # 刷课时（only_media）是批量跳过型任务，只多等一轮，省掉累计时间。
            retries = 1 if only_media else 3
            for _ in range(retries):
                if self.stop_requested.wait(2):
                    return watched
                media = self._media_elements()
                if media:
                    break
        self.last_had_media = bool(media)
        if media:
            print(f"      页面上找到 {len(media)} 个音视频元素")
            # 先唤醒懒加载元数据，否则 duration 全是 null，整页会被误判成「播不动」
            ready = self._wake_media(media)
            if ready:
                print(f"      已读到 {ready}/{len(media)} 个音视频的时长"
                      f"（懒加载元数据已唤醒）")
            else:
                print(f"      已唤醒 {len(media)} 个音视频元素，但都没读到时长")
            for index, element in enumerate(media, 1):
                if self.stop_requested.is_set():
                    break
                watched += self._boost_media(element, index, len(media))
            if only_media and watched > 0:
                # 刷课时：有音视频而且播出去了 → 播完就走，不再补保活，直接跳下一分支。
                # 只有 only_media 这样收；答题后统一刷时长（_boost_durations）
                # 仍按目标分钟数补保活，行为不变。
                print(f"      【刷时长】本页共累计约 {watched / 60:.1f} 分钟")
                return watched
        if only_media and watched <= 0:
            # 刷课时遇到两种「刷不出时长」都走同一条兜底：页面上根本没有音视频，
            # 或者有音视频元素却一秒都没播出去（加载失败、格式不支持、要手动点才起播）。
            # 这一个分支保活 IDLE_STAY_MINUTES：期间每 20~30 秒轻滚一下页面，
            # 平台既按页面停留记时长，也不会把这段当成挂机。够了就跳下一分支。
            reason = '音视频播不动' if media else '没有音视频'
            print(f"      {reason}，本分支保活 {self._stay_text()} 后"
                  "跳到下一分支")
            self.last_skipped = True
            watched += self._keepalive(self.idle_stay_seconds, f"{reason}保活")
            print(f"      【刷时长】本页共累计约 {watched / 60:.1f} 分钟")
            return watched
        if media:
            target = self.target_seconds or watched
        else:
            print("      页面上没有音视频，按阅读页保活处理")
            target = self.target_seconds or self.DEFAULT_READING_MINUTES * 60
        if self.stop_requested.is_set():
            return watched
        remain = max(0.0, target - watched)
        if remain > 0:
            watched += self._keepalive(remain, label or '阅读页')
        print(f"      【刷时长】本页共累计约 {watched / 60:.1f} 分钟")
        return watched

    # ---- 音视频 ----------------------------------------------------------
    def _media_elements(self) -> List:
        """当前页真正看得见的 video/audio。

        这里只认 is_displayed()，不再用 src 兜底：上一题 / 上一单元留下的
        回放器是 display:none 的，src 照样有值，收进来只会白跑一遍「读不到
        时长」，还会把「播不动」判错。
        """
        try:
            elements = self.driver.find_elements(By.CSS_SELECTOR, 'video, audio')
        except Exception:
            return []
        found = []
        for element in elements:
            try:
                if element.is_displayed():
                    found.append(element)
            except Exception:
                continue
        return found

    def _stay_text(self) -> str:
        """保活时长的中文写法：90 秒整就写「90 秒」，否则写「1.5 分钟」。"""
        seconds = int(round(self.idle_stay_seconds))
        if seconds and seconds % 60 == 0:
            return f"{seconds / 60:g} 分钟"
        return f"{seconds} 秒"

    _WAKE_JS = """
        const media = arguments[0];
        try {
            if (media.readyState > 0 && media.duration) return 'ready';
            media.preload = 'metadata';
            if (media.load) media.load();
            return 'waking';
        } catch (e) { return 'error'; }
    """

    def _wake_media(self, elements) -> int:
        """唤醒懒加载元数据，返回唤醒后能读到时长的个数。

        平台把 20 多个音视频全设成 preload="none"，静卧时 readyState=0、
        duration=null。不主动 load() 永远读不到时长，旧实现就一路「读不到
        时长，跳过」，真时长一秒都没记上。这里对整批统一唤醒，再最多等
        media_wake_timeout 秒回读（实测 25 个元素 1.5 秒内全部到位）。
        """
        if not elements or self.media_wake_timeout <= 0:
            return 0
        for element in elements:
            try:
                self.driver.execute_script(self._WAKE_JS, element)
            except Exception:
                continue
        deadline = time.monotonic() + self.media_wake_timeout
        ready = 0
        while True:
            ready = 0
            for element in elements:
                if self._duration_of(element) > 0:
                    ready += 1
            if ready >= len(elements) or time.monotonic() >= deadline:
                return ready
            if self.stop_requested.wait(self.POLL_INTERVAL):
                return ready

    def _duration_of(self, element) -> float:
        try:
            return float(self.driver.execute_script(
                'return arguments[0].duration || 0;', element) or 0)
        except Exception:
            return 0.0

    def _boost_media(self, element, index: int, total: int) -> float:
        duration = self._duration_of(element)
        if duration <= 0:
            print(f"      [{index}/{total}] 唤醒元数据后仍读不到时长，跳过")
            return 0.0
        rounds_text = '播一遍' if self.max_rounds <= 1 else f'要播 {self.max_rounds} 轮'
        print(f"      [{index}/{total}] 时长 {int(duration)} 秒，{rounds_text}")
        watched = 0.0
        for round_index in range(1, self.max_rounds + 1):
            if self.stop_requested.is_set():
                break
            if self.max_rounds > 1:
                print(f"      正在进行第 {round_index}/{self.max_rounds} 轮")
            played = self._play_once(element, duration, round_index)
            watched += played
            if played <= 0:
                if self.max_rounds <= 1:
                    print("      没有推进，停止播放")
                else:
                    print(f"      第 {round_index} 轮没有推进，停止重播")
                break
            if self.target_seconds and watched >= self.target_seconds:
                print(f"      已达目标时长 {self.target_seconds / 60:.1f} 分钟，停止重播")
                break
        return watched

    def _play_once(self, element, duration: float, round_index: int) -> float:
        """从头播一遍；返回实际播放到的秒数。"""
        try:
            self.driver.execute_script("""
                const media = arguments[0], rate = arguments[1];
                try { media.pause(); } catch (e) {}
                media.currentTime = 0;
                media.muted = true;
                try { media.playbackRate = rate; } catch (e) {}
                const playing = media.play();
                if (playing && playing.catch) playing.catch(() => {});
            """, element, self.speed)
        except Exception as exc:
            print(f"      媒体播放失败: {str(exc)[:60]}")
            return 0.0

        # 预留 30 秒缓冲；倍速越高等待越短
        budget = duration / self.speed + 30
        deadline = time.monotonic() + budget
        current = 0.0
        last_report = 0.0
        while time.monotonic() < deadline and not self.stop_requested.is_set():
            try:
                state = self.driver.execute_script("""
                    const media = arguments[0];
                    return {
                        time: media.currentTime || 0,
                        ended: !!media.ended,
                        error: !!media.error,
                        paused: !!media.paused
                    };
                """, element) or {}
            except Exception:
                break
            current = float(state.get('time') or 0)
            if state.get('ended'):
                if self.max_rounds <= 1:
                    print(f"      播完（{int(current)} 秒）")
                else:
                    print(f"      第 {round_index} 轮播完（{int(current)} 秒）")
                return current
            if state.get('error'):
                print("      媒体元素报错，停止本个媒体")
                return current
            if state.get('paused') and current < 1:
                print("      播放未启动，停止本个媒体")
                return 0.0
            if current - last_report >= 30:
                if self.max_rounds <= 1:
                    print(f"      播放进度 {int(current)}/{int(duration)} 秒")
                else:
                    print(f"      第 {round_index} 轮播放进度 {int(current)}/{int(duration)} 秒")
                last_report = current
            if self.stop_requested.wait(self.POLL_INTERVAL):
                break
        if not self.stop_requested.is_set():
            if self.max_rounds <= 1:
                print(f"      超时未播完（{int(current)}/{int(duration)} 秒）")
            else:
                print(f"      第 {round_index} 轮超时未播完（{int(current)}/{int(duration)} 秒）")
        return current

    # ---- 阅读页保活 ------------------------------------------------------
    def _keepalive(self, seconds: float, label: str = '阅读页') -> float:
        print(f"      {label}：保活 {seconds / 60:.1f} 分钟")
        elapsed = 0.0
        next_nudge = random.uniform(*self.SCROLL_INTERVAL)
        while elapsed < seconds and not self.stop_requested.is_set():
            step = min(self.POLL_INTERVAL, seconds - elapsed)
            if self.stop_requested.wait(step):
                break
            elapsed += step
            if elapsed >= next_nudge:
                self._nudge()
                next_nudge = elapsed + random.uniform(*self.SCROLL_INTERVAL)
                print(f"      已保活 {elapsed / 60:.1f} / {seconds / 60:.1f} 分钟")
        return elapsed

    def _nudge(self) -> None:
        """轻微滚动 + 移动鼠标，避免平台按「无操作」停表。"""
        try:
            self.driver.execute_script(
                'window.scrollBy(0, arguments[0]);',
                random.choice((120, -120)))
        except Exception:
            pass
        try:
            size = self.driver.execute_script(
                'return {w: window.innerWidth, h: window.innerHeight};') or {}
            x = int((size.get('w') or 800) / 2) + random.randint(-6, 6)
            y = int((size.get('h') or 600) / 2) + random.randint(-6, 6)
            self.driver.execute_cdp_cmd(
                'Input.dispatchMouseEvent', {'type': 'mouseMoved', 'x': x, 'y': y})
        except Exception:
            pass
        try:
            if self.driver.execute_script('return document.visibilityState;') != 'visible':
                print("      页面不在前台，平台可能不计时")
        except Exception:
            pass


PAGE_SCORE_JS = r"""
    const clean = t => (t || '').replace(/\s+/g, ' ').trim();
    const visible = e => !!(e && e.getClientRects().length);
    const body = clean(document.body ? document.body.innerText : '');
    // 提交后一般会落到答题小结，先认总分/得分，再按行取分数
    const summary = body.match(/(?:得分|成绩|分数|总分)\s*[:：]?\s*(\d{1,3}(?:\.\d+)?)/)
                 || body.match(/(\d{1,3}(?:\.\d+)?)\s*分/);
    if (summary) return parseFloat(summary[1]);
    const scores = [];
    for (const el of document.querySelectorAll('.score_layout')) {
        if (!visible(el)) continue;
        const hit = clean(el.innerText).match(/(\d{1,3}(?:\.\d+)?)/);
        if (hit) scores.push(parseFloat(hit[1]));
    }
    if (!scores.length) return null;
    if (scores.length === 1) return scores[0];
    // 一页多行（逐句跟读等）取平均，平台按整题算一个分
    return Math.round(scores.reduce((a, b) => a + b, 0) / scores.length * 10) / 10;
"""


class AISolver:
    """AI答题器 - 协调解析、构建、执行流程"""

    def __init__(self, driver, config: Config, config_path: str = ""):
        self.driver = driver
        self.config = config
        # 配置组目录要用来放「认教材映射」和「错题表」。默认空 = 用当前工作目录下的
        # config.json 同级目录，行为与之前一致；正式流程由 UCampusBot 传真实路径。
        self.config_path = str(config_path or '') or 'config.json'
        self.stop_requested = threading.Event()
        self.ai_client = OpenAICompatibleClient(self.config)
        self.parser = QuestionParser(driver)
        # Vocabulary 页收来的中英对照：Exercise 1 的填空、Exercise 2 的口语稿都吃它
        self.vocab_store = VocabularyStore()
        self.tts_engine = TTSEngine(
            getattr(config, 'tts_engine', 'auto') or 'auto',
            getattr(config, 'tts_voice', '') or '',
            getattr(config, 'tts_proxy', '') or '',
        )
        self.prompt_builder = PromptBuilder(self.ai_client, vocab_store=self.vocab_store)
        self.executor = AnswerExecutor(driver, tts=self.tts_engine,
                                     stop_requested=self.stop_requested,
                                     corpus_provider=self.material_corpus)
        self.publish_parser = PublishQuestionParser(driver)
        self.publish_executor = PublishAnswerExecutor(
            driver, tts=self.tts_engine, stop_requested=self.stop_requested,
            corpus_provider=self.material_corpus)
        self.video_handler = VideoHandler(driver, self.config, self.stop_requested)
        # 自动刷时长：开关在 config 里，默认关闭，关闭时完全不参与流程
        self.duration_booster = DurationBooster(driver, self.config, self.stop_requested)
        self.content_handlers: List[ContentHandler] = [
            self.video_handler,
            FlashcardHandler(driver, self.stop_requested),
            SelfCheckHandler(driver, self.stop_requested),
            DiscussionBoardHandler(driver, self.ai_client, self.stop_requested),
        ]
        self.processed_hashes: set = set()
        self._processed_video_tabs: set = set()
        self._processed_audio_tabs: set = set()
        # 本轮未能完成的任务，批量结束后统一报告，便于人工补做
        self.failed_tasks: List[Dict] = []
        # 当前任务「跑完了但没全做完」的原因；空串表示真的做完了
        self._task_incomplete_reason = ''
        self._publish_processed_groups: set = set()
        # 题目组级失败预算：key -> 已尝试次数。达到上限后不再重试，转入待办清单。
        self._publish_group_attempts: Dict[str, int] = {}
        # key -> {'type','reason','attempts','node' }，供结束时导出「待人工处理清单」
        self._publish_failed_groups: Dict[str, Dict] = {}
        # 本轮已跳过、准备下一轮再试的题目组 key
        self._publish_pass_skipped: set = set()
        # 纯音频页：本任务内已经播完的音频（key），重扫一遍不重播
        self._publish_audio_played: set = set()
        self._publish_audio_pending: bool = False
        # 整个批量会话累积的待人工处理题目组（跨任务），结束时统一导出
        self._manual_todo_all: List[Dict] = []
        self._publish_scope: Optional[PublishTaskScope] = None
        # 最近一个任务页里出现过的题型：分数判定的阈值跟题型走
        # （录音/口语/文字作答类题由平台异步评分，100 分不现实）
        self._last_question_types: set = set()
        # ---- 题库（用户 m01594）----
        # 一次批量里题库要么一直用、要么被打上「不可靠」整体退回 AI，
        # 所以计数器都放在实例上，跨任务累计。
        self._active_tab: Dict = {}
        self.answer_bank = None
        self._answer_bank_failed = False
        self._answer_bank_disabled = ''   # 非空 = 本次运行已退回 AI，值即原因
        self._answer_bank_strikes = 0     # 连续低分的组数
        self.answer_bank_stats = {'hit': 0, 'miss': 0, 'strike': 0}
        # 上一组查题库时的题目签名：判分低分时用它把「这道题」记进错题表
        self._bank_last_signature = ''
        self._bank_wrong = None
        # 同一组题的题库查询结论（用户 m02469）：预取起跑前与主线程作答前各查一次，
        # 题库是本地文件、两次结论必然相同，第二次直接复用，不再重跑 candidates。
        self._bank_peek_cache = {}
        # P1-9：题组媒体转写线程的把手。上一个组的转写还没收完就再起一个，
        # whisper 会两个线程抢同一份 CPU，收益为负；新组开头先等它收尾。
        self._pending_transcribe = None

    def material_corpus(self) -> str:
        """把当前章节所有材料原文拼成一段，供排序题校正定位用（P1-8）。

        只取 material_messages 里的 user 消息（材料本体），assistant 的「我已理解」
        回执没有内容价值。对话历史里有模型的问答，混进来会把原文位置带偏，所以不取。
        """
        try:
            parts = [msg.get("content", "") for msg in self.ai_client.material_messages
                     if msg.get("role") == "user"]
        except Exception:
            return ""
        return " ".join(part for part in parts if part)

    # ---- P1-9 后台答案预取 ------------------------------------------------
    # 媒体页原来的顺序是「转写 → 播放 → 问 AI」，三段等待排成一列。转写一到手
    # 题目就定下来了，于是让后台线程先把答案问回来，主线程接着播视频，播完
    # 直接取现成结果。预取只做网络请求，绝不碰 Selenium / Qt。
    ANSWER_PREFETCH = True
    PREFETCH_WAIT_SECONDS = 180.0

    @staticmethod
    def _prefetch_excluded_types() -> set:
        """这些题型不进预取：要么本身不需要问模型，要么走专用处理器。"""
        return {
            QuestionType.VIDEO,
            QuestionType.VOCABULARY_FLASHCARD,
            QuestionType.SELF_CHECK,
            QuestionType.DISCUSSION_BOARD,
            QuestionType.RECORD,
            QuestionType.EVALUATION,
        }

    def _prepare_answer_prefetch(self):
        """先解析当前页题目，决定这批题值不值得预取。

        返回 (questions, candidates, directions, signature)，不值得就返回 None。
        解析本身是只读的 DOM 读取，跑在主线程上，没有并发风险。
        """
        if not self.ANSWER_PREFETCH or self._should_stop():
            return None
        try:
            if not (self._has_video_on_page() or self._has_audio_on_page()):
                return None
        except Exception:
            return None
        try:
            questions, directions = self.parser.parse_all()
        except Exception as exc:
            print(f"    预取解析题目失败: {str(exc)[:60]}")
            return None
        if not questions:
            return None
        if any(q.q_type == QuestionType.RECORD for q in questions):
            # 录音题要写口语稿、要合成语音，一次预取覆盖不了，干脆不预取
            return None
        excluded = self._prefetch_excluded_types()
        candidates = [q for q in questions if q.q_type not in excluded]
        if not candidates:
            return None
        if any(q.q_type in (QuestionType.FILL_IN, QuestionType.BANKED_CLOZE)
               and len(q.inputs) > 8 for q in candidates):
            # 空位特别多的填空题本来就拆块问，一次性预取反而更容易空返回
            return None
        signature = self._generate_questions_signature(questions)
        return questions, candidates, directions, signature

    def _start_answer_prefetch(self, candidates, directions,
                               signature: str) -> Optional['AnswerPrefetch']:
        """按主线程将来会用的那份 prompt 起一个预取线程。"""
        if not candidates or self._should_stop():
            return None
        # 用户 m02469：题库能答的题不该再白问一次模型。预取是在「转写落地那一刻」
        # 起跑的，那时题目已经解析出来了 —— 先查一次题库（本地只读，无网络、无副作用），
        # 命中就干脆不建线程。以前是等主线程查完题库再 cancel()，cancel 只能让结果
        # 不落进 self.answer，请求早已飞出去：真机日志里「题库命中 → 逐空填写」之后
        # 4.2 秒照旧打印「【返回】AI 已返回 / AI回答: 1) palette shock …」，token 白烧。
        if self._bank_prefetch_hit(candidates, directions):
            return None
        try:
            prompt = self.prompt_builder.build(candidates, directions)
        except Exception as exc:
            print(f"    预取构造 prompt 失败: {str(exc)[:60]}")
            return None
        if not prompt:
            return None
        images = self.prompt_builder.sorting_images(candidates)
        if images:
            print(f"    后台预取答案（{len(candidates)} 题，含 {len(images)} 张配图，"
                  f"与媒体播放并行）...")
        else:
            print(f"    后台预取答案（{len(candidates)} 题，与媒体播放并行）...")
        return AnswerPrefetch(self.ai_client, prompt, self.stop_requested,
                              signature=signature, label='media', images=images)

    def _take_prefetch(self, prefetch, signature: str, prompt: str = '') -> Optional[str]:
        """取预取结果：题目签名、材料上下文、提问正文三项全对才采用。

        判定比上游多一条「提问正文逐字相同」：预取是在转写落地那一刻起跑的，
        之后主线程还可能补进 Vocabulary 对照表或阅读原文，那时同一个题目的
        prompt 已经不一样了，拿旧答案就是拿错答案。任何一项不满足都返回 None，
        主线程照旧同步问一次，正确性不受影响。
        """
        if prefetch is None:
            return None
        if not prefetch.matches(signature, self.ai_client.material_messages):
            print("    预取结果与当前题目/上下文不一致，丢弃后同步请求")
            if hasattr(prefetch, 'cancel'):
                prefetch.cancel()
            return None
        if prompt and prefetch.prompt and prompt != prefetch.prompt:
            print("    预取提问正文与当前不一致（上下文有更新），丢弃后同步请求")
            if hasattr(prefetch, 'cancel'):
                prefetch.cancel()
            return None
        print(f"    等待播放期间的 AI 预取答案（已运行 {prefetch.elapsed:.1f}s）...")
        answer = prefetch.wait(timeout=self.PREFETCH_WAIT_SECONDS)
        if answer:
            print(f"    预取答案已就绪（总耗时 {prefetch.elapsed:.1f}s）")
        else:
            print("    预取未返回，改为同步请求")
        return answer

    def request_stop(self):
        self.stop_requested.set()

    def clear_stop(self):
        self.stop_requested.clear()

    def _should_stop(self) -> bool:
        return self.stop_requested.is_set()

    def rebind_driver(self, driver):
        """换一台浏览器后，把内部持有 driver 的组件全部重建（P1-5 重启浏览器）。

        只重建「抓住 driver 的东西」，会话级状态（stop_requested、ai_client、
        tts_engine、prompt_builder、vocab_store、processed_hashes、待人工清单）
        一律保留：重启浏览器不该把这一轮的进度、勾选和待办一起洗掉。
        """
        self.driver = driver
        self.parser = QuestionParser(driver)
        self.executor = AnswerExecutor(driver, tts=self.tts_engine,
                                     stop_requested=self.stop_requested,
                                     corpus_provider=self.material_corpus)
        self.publish_parser = PublishQuestionParser(driver)
        self.publish_executor = PublishAnswerExecutor(
            driver, tts=self.tts_engine, stop_requested=self.stop_requested,
            corpus_provider=self.material_corpus)
        self.video_handler = VideoHandler(driver, self.config, self.stop_requested)
        self.duration_booster = DurationBooster(driver, self.config, self.stop_requested)
        # 顺序与原构造函数一致：VideoHandler 必须在最前，它是音视频页的主处理器
        self.content_handlers = [
            self.video_handler,
            FlashcardHandler(driver, self.stop_requested),
            SelfCheckHandler(driver, self.stop_requested),
            DiscussionBoardHandler(driver, self.ai_client, self.stop_requested),
        ]
        return self

    def process_selected_tabs(self, selected_tabs: List[Dict], chapter_name: str = "",
                              on_task_done: Optional[Callable[[Dict], None]] = None,
                              on_task_skipped: Optional[Callable[[Dict, str], None]] = None):
        """
        按用户勾选的 Tab 列表逐个处理（自动模式）。
        selected_tabs: 完整的 tab dict 列表（来自扫描结果）
        on_task_done: 题目全部提交成功时回调，GUI 用它取消勾选并标记「已完成」
        on_task_skipped: 跑完但有题没做掉时回调，GUI 用它取消勾选但标记「未完成」
        """
        if not chapter_name:
            chapter_name = "selected_chapter"

        print(f"\n{'=' * 60}")
        print(f"开始处理 {len(selected_tabs)} 个选中任务")
        print(f"{'=' * 60}")

        self.ai_client.start_new_chapter(chapter_name)
        self.processed_hashes.clear()
        self._manual_todo_all = []
        self.failed_tasks = []
        self._publish_processed_groups = set()
        consecutive_errors = 0
        max_consecutive_errors = 3
        # 本次批量里是否确认过「登录态已失效」——结束时用它给出明确指引，
        # 而不是让用户对着一堆「环境异常」猜。
        self._login_lost = False

        course_home_url = selected_tabs[0].get('_directory_url') if selected_tabs else ''
        course_home_url = course_home_url or self.driver.current_url

        # 开局先记一次「凭据读得到吗」。读不到就说明本机/本平台不适合用凭据
        # 信号判登录态（见 _probe_login_lost），整批退回地址 + 账号表单两种信号。
        try:
            self._auth_baseline_ok = has_live_auth(getattr(self, 'driver', None))
        except Exception:
            self._auth_baseline_ok = False
        if not self._auth_baseline_ok:
            logger.warning("开局读不到登录凭据，本次批量不使用凭据信号判断登录态")

        for task_idx, tab in enumerate(selected_tabs):
            if self._should_stop():
                print("  已请求停止，批量处理提前结束")
                break

            # 每个任务开头先确认登录态还在（3.9.20）：用户中途在浏览器里点
            # 「退出登录」时，后续任务大多走 skipped / partial 而不是 error，
            # 只在 error 分支判登录态会一路空跑到用户手动停。
            if self._probe_login_lost():
                self._login_lost = True
                print("\n  !! 登录态已失效：浏览器里已经退出登录，后续任务无法继续。")
                print("     请在弹出的浏览器里重新登录，再点「处理选中任务」接着跑"
                      "（任务勾选都还在，会从当前这个任务继续）。")
                break

            print(f"\n  [{task_idx + 1}/{len(selected_tabs)}] {tab.get('display') or tab.get('l1_title', '')}")
            try:
                status = self._process_selected_tab(tab, task_idx, len(selected_tabs), chapter_name, course_home_url)
            except Exception as exc:
                print(f"  该任务处理异常，已保留勾选，下次会从这里继续: {str(exc)[:120]}")
                logger.error(f"任务处理异常: {exc}", exc_info=True)
                status = 'error'

            if status == 'done':
                tab['status'] = 'done'
                tab['status_text'] = '已完成'
                consecutive_errors = 0
                # 读分并标记低分：只做「看得见」，不自动重做（重做会绕过
                # 失败预算与待处理清单，见 REA §6.2 冲突②）。
                self._apply_score_mark(tab)
                if on_task_done:
                    try:
                        on_task_done(tab)
                    except Exception as exc:
                        print(f"  完成回调异常: {str(exc)[:60]}")
            elif status == 'partial':
                # 跑完了但有题目没做掉：取消勾选（避免每轮重复），
                # 但状态明确写成「未完成」，不能冒充已完成。
                consecutive_errors = 0
                reason = self._task_incomplete_reason or '部分题目未完成'
                tab['status'] = 'partial'
                tab['status_text'] = '未完成'
                self._record_failed_task(tab, reason)
                # 把该任务里需要人工处理的题目组也收进总清单
                task_label = ' / '.join(
                    part for part in (tab.get('unit') or tab.get('_unit_name'),
                                      tab.get('section'),
                                      tab.get('display') or tab.get('l1_title'))
                    if part)
                for item in self._publish_manual_todo_items():
                    self._manual_todo_all.append({
                        'task': task_label,
                        'type': item.get('type'),
                        'reason': item.get('reason'),
                        'attempts': item.get('attempts'),
                        'permanent': item.get('permanent'),
                    })
                print(f"  该任务未全部完成（{reason}），跳过并继续下一个")
                if on_task_skipped:
                    try:
                        on_task_skipped(tab, reason)
                    except Exception as exc:
                        print(f"  跳过回调异常: {str(exc)[:60]}")
            elif status == 'error':
                # 单个任务失败不再中断整批：记下来、保留勾选、继续下一个任务。
                # 只有连续多个任务都失败时才停，避免浏览器/登录态已经坏掉还在空转。
                consecutive_errors += 1
                # 失败先看是不是「登录态没了」：页面退回 SSO / 重新出现账号表单时，
                # 后续每个任务都会以同样的方式失败，这时给出明确文案比报
                # 「环境异常」有用得多。只加提示，不改原有跳出条件。
                login_lost = False
                try:
                    login_lost = self._login_required(getattr(self, 'driver', None))
                except Exception:
                    login_lost = False
                if login_lost:
                    self._login_lost = True
                reason = '登录态已失效，请重新登录' if login_lost else '环境异常，任务中断'
                tab['status'] = 'failed'
                tab['status_text'] = '待人工处理'
                # 机上可读的标记，便于以后按原因筛选（失败原因仍是中文文案，
                # 三态机的 status / status_text 取值集合一个字都没动）。
                tab['reason'] = 'login_required' if login_lost else 'environment'
                self._record_failed_task(tab, reason)
                if login_lost:
                    print("  !! 登录态已失效：页面已经退回登录入口，后续任务会继续失败。")
                    print("    请在弹出的浏览器里重新登录，再点「处理选中任务」接着跑（勾选都还在）。")
                print(f"  该任务未能完成，已记录并继续下一个（连续失败 {consecutive_errors}/{max_consecutive_errors}）")
                if consecutive_errors >= max_consecutive_errors:
                    if login_lost:
                        print(f"  连续 {consecutive_errors} 个任务失败，原因是登录态已失效，停止批量处理")
                        print("  重新登录后可直接重跑，任务勾选未丢失。")
                    else:
                        print(f"  连续 {consecutive_errors} 个任务失败，判断为环境异常，停止批量处理")
                    break

            # 任务跑完但没成功时再确认一次登录态：只剩一个任务时，「下一个任务
            # 开头」的探针没有下一轮可用，这里补上，别让用户以为程序还在干活。
            if status != 'done' and not self._login_lost and self._probe_login_lost():
                self._login_lost = True
                tab['reason'] = 'login_required'
                print("\n  !! 登录态已失效：浏览器里已经退出登录，后续任务无法继续。")
                print("     请在弹出的浏览器里重新登录，再点「处理选中任务」接着跑"
                      "（任务勾选都还在）。")
                break

            if self.stop_requested.wait(0.5):
                break

        self._report_failed_tasks()
        self._report_low_scores(selected_tabs)
        self._boost_durations(selected_tabs, course_home_url)

        print(f"\n{'=' * 60}")
        if getattr(self, '_login_lost', False):
            # 因登录态失效提前退出，不能说成「全部处理完毕」
            print("批量处理已中断（登录态失效），后面的任务这次不再尝试")
        elif self._should_stop():
            print("批量处理已停止")
        else:
            print(f"全部 {len(selected_tabs)} 个任务处理完毕")
        print(f"{'=' * 60}")

    # ---- 刷课时（GUI 按钮直接调用，完全跳过答题）-------------------------
    def boost_selected_tabs(
        self,
        selected_tabs: List[Dict],
        on_task_status: Optional[Callable[[Dict, str, str], None]] = None,
    ) -> Dict[str, Any]:
        """「刷课时」入口：只刷选中任务的音视频时长。

        与作答流程完全解耦：不解析题目、不填答案、不点提交。
        有音视频的分支播完即跳；唤醒后仍刷不出时长（没有音视频 / 播不动）
        的分支各自先保活 IDLE_STAY_MINUTES（默认 90 秒）再跳，不白跑一趟。
        on_task_status(tab, status, reason)，status 取值 boost / skip / error。
        """
        summary = {'boosted': 0, 'skipped': 0, 'failed': 0, 'minutes': 0.0}
        self._login_lost = False
        if not selected_tabs:
            print("  没有选中任务，刷课时不做任何处理")
            return summary
        if self._should_stop():
            return summary

        course_home_url = ''
        for tab in selected_tabs:
            directory_url = tab.get('_directory_url') or ''
            if directory_url:
                course_home_url = directory_url
                break
        if not course_home_url:
            try:
                course_home_url = self.driver.current_url
            except Exception:
                course_home_url = ''

        # 与答题流程同一套基线：开局读不到凭据就不用凭据信号判登录态
        try:
            self._auth_baseline_ok = has_live_auth(getattr(self, 'driver', None))
        except Exception:
            self._auth_baseline_ok = False

        def notify(tab: Dict, status: str, reason: str) -> None:
            if not on_task_status:
                return
            try:
                on_task_status(tab, status, reason)
            except Exception as exc:
                print(f"    刷课时回调异常: {str(exc)[:60]}")

        print(f"\n{'=' * 60}")
        print(f"开始刷课时（{len(selected_tabs)} 个任务，倍速 {self.duration_booster.speed:g}）")
        rounds_hint = int(getattr(self.duration_booster, 'max_rounds', 2))
        print("只刷音视频时长，不做题、不提交；"
              f"有音视频的分支每段播 {rounds_hint} 轮，播完即跳；"
              f"没有音视频/播不动的分支各自保活 {DurationBooster.IDLE_STAY_MINUTES * 60:g} 秒"
              "后跳到下一分支")
        print(f"{'=' * 60}")

        total_seconds = 0.0
        for index, tab in enumerate(selected_tabs, 1):
            if self._should_stop():
                print("  已请求停止，刷课时提前结束")
                break
            label = tab.get('display') or tab.get('l1_title', '')
            print(f"\n  [{index}/{len(selected_tabs)}] {label}")
            try:
                if not self._open_tab_for_boost(tab, course_home_url):
                    print("    未能打开该任务，跳过")
                    summary['skipped'] += 1
                    notify(tab, 'skip', '未能打开该任务')
                    continue
                boiler = self.duration_booster
                boiler.last_had_media = False
                boiler.last_skipped = False
                seconds = boiler.boost_current_page(label, only_media=True)
                if boiler.last_skipped:
                    # 没有音视频 / 播不动：已经在页面里保活过了，时间照记，然后跳到下一分支
                    summary['skipped'] += 1
                    total_seconds += seconds
                    summary['minutes'] = round(total_seconds / 60.0, 1)
                    reason = ('音视频播不动' if boiler.last_had_media else '没有音视频')
                    # _stay_text 只是文案美化，取不到也不能把这一趟变成异常
                    try:
                        stay_text = boiler._stay_text()
                    except Exception:
                        stay_text = f'{int(DurationBooster.IDLE_STAY_MINUTES * 60)} 秒'
                    notify(tab, 'skip', f'{reason}，保活 {stay_text}')
                    continue
                total_seconds += seconds
                summary['boosted'] += 1
                summary['minutes'] = round(total_seconds / 60.0, 1)
                notify(tab, 'boost', f'{seconds / 60.0:.1f} 分钟')
            except Exception as exc:
                summary['failed'] += 1
                print(f"    刷课时异常，继续下一个: {str(exc)[:120]}")
                logger.error(f"刷课时异常: {exc}", exc_info=True)
                notify(tab, 'error', str(exc)[:60])

        summary['minutes'] = round(total_seconds / 60.0, 1)
        print(f"\n{'=' * 60}")
        print(f"刷课时结束：{summary['boosted']} 个分支播了音视频，"
              f"{summary['skipped']} 个只保活（无音视频/播不动），"
              f"累计约 {summary['minutes']} 分钟")
        print(f"{'=' * 60}")
        return summary

    # ---- 自动刷时长（答题全部结束后统一处理）-----------------------------
    def _boost_durations(self, selected_tabs: List[Dict], course_home_url: str) -> None:
        """批量答题全部结束后，按勾选顺序打开每个任务页，只刷时长不答题。

        与作答完全解耦：不解析题目、不填答案、不点提交。
        开关关闭时一句都不打印，行为与旧版逐字一致。
        """
        if not getattr(self.config, 'enable_duration_boost', False):
            return
        if self._should_stop() or not selected_tabs:
            return
        if getattr(self, '_login_lost', False):
            # 登录态都没了还去刷时长，只会把剩下的任务挨个「未能打开」一遍
            print("\n登录态已失效，跳过自动刷时长（重新登录后重跑即可）")
            return
        print(f"\n{'=' * 60}")
        print(f"开始自动刷时长（{len(selected_tabs)} 个任务，"
              f"倍速 {self.duration_booster.speed:g}）")
        print(f"{'=' * 60}")
        total = 0.0
        for index, tab in enumerate(selected_tabs, 1):
            if self._should_stop():
                print("  已请求停止，刷时长提前结束")
                break
            if self._probe_login_lost():
                self._login_lost = True
                print("\n  !! 登录态已失效：浏览器里已经退出登录，停止刷时长")
                print("     请在弹出的浏览器里重新登录后再刷（任务勾选都还在）。")
                break
            label = tab.get('display') or tab.get('l1_title', '')
            print(f"\n  [{index}/{len(selected_tabs)}] {label}")
            try:
                if not self._open_tab_for_boost(tab, course_home_url):
                    print("    未能打开该任务，跳过")
                    continue
                total += self.duration_booster.boost_current_page(label)
            except Exception as exc:
                print(f"    刷时长异常，继续下一个: {str(exc)[:120]}")
                logger.error(f"刷时长异常: {exc}", exc_info=True)
        print(f"\n{'=' * 60}")
        print(f"刷时长结束，累计约 {total / 60:.1f} 分钟")
        print(f"{'=' * 60}")

    def _open_tab_for_boost(self, tab: Dict, course_home_url: str) -> bool:
        """只做导航：回课程首页 → 切 Unit → 点章节名。不进入任何作答流程。"""
        if not course_home_url:
            return False
        try:
            if self.driver.current_url != course_home_url:
                self.driver.get(course_home_url)
                if self.stop_requested.wait(3):
                    return False
        except Exception as exc:
            print(f"    回课程首页失败: {str(exc)[:60]}")
            return False

        unit_idx = tab.get('_unit_idx')
        if unit_idx is not None:
            try:
                container = WebDriverWait(self.driver, 10).until(
                    EC.presence_of_element_located(
                        (By.CSS_SELECTOR, '[class*="unitTabScrollContainer"]')))
                unit_tabs = container.find_elements(By.CSS_SELECTOR, ':scope > *')
                if unit_idx >= len(unit_tabs):
                    return False
                self.driver.execute_script("arguments[0].click();", unit_tabs[unit_idx])
                if self.stop_requested.wait(1.2):
                    return False
            except Exception as exc:
                print(f"    切换Unit失败: {str(exc)[:60]}")
                return False

        tab_name = tab.get('l1_title', '')
        wanted = tab.get('_name_occurrence', 0)
        clicked = False
        try:
            chapters = self.driver.find_elements(
                By.CSS_SELECTOR,
                '[class*="taskItemInnerLayout"], [class*="nodeItemInnerLayout"]')
            seen = 0
            for chapter in chapters:
                if self._should_stop():
                    return False
                try:
                    if not chapter.is_displayed():
                        continue
                    name_elem = chapter.find_element(
                        By.CSS_SELECTOR, '[class*="taskTypeName"], [class*="nodeTypeName"]')
                    if name_elem.text.strip() != tab_name:
                        continue
                    if seen != wanted:
                        seen += 1
                        continue
                    self.driver.execute_script("arguments[0].click();", name_elem)
                    clicked = True
                    break
                except Exception:
                    continue
        except Exception as exc:
            print(f"    定位章节失败: {str(exc)[:60]}")
            return False
        if not clicked:
            print("    没能点中章节")
            return False
        return self._wait_boost_page_ready()

    def _wait_boost_page_ready(self, timeout: float = 25.0) -> bool:
        """等任务内容真正加载出来再开始计时：内容 iframe 就位或出现音视频。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.stop_requested.wait(0.5):
                return False
            try:
                if PublishPlayer.has_content_frame(self.driver):
                    print("    新版播放器已加载")
                    return True
                for element in self.driver.find_elements(By.CSS_SELECTOR, 'video, audio'):
                    if element.is_displayed():
                        print("    旧版页面已加载（检测到音视频）")
                        return True
                # 纯阅读任务没有音视频，用正文容器兜底
                if self.driver.find_elements(
                        By.CSS_SELECTOR,
                        '.question-common-abs-material, .text-material-wrapper,'
                        ' .reading-passage, [data-ipublish-question-group-type]'):
                    print("    页面正文已加载")
                    return True
            except Exception:
                pass
        print(f"    等待内容加载超时（{int(timeout)} 秒），仍尝试继续")
        return True

    def _report_failed_tasks(self) -> None:
        """批量结束后打印未能完成的任务清单，方便手工补做。"""
        if (not self.failed_tasks and not self._manual_todo_all
                and not getattr(self, '_login_lost', False)):
            # 没有失败也要汇报缓存成绩，否则用户不知道省没省下 token
            print(self._cache_report())
            return
        print(f"\n{'=' * 60}")
        if self.failed_tasks:
            print(f"以下 {len(self.failed_tasks)} 个任务未能自动完成：")
            for index, task in enumerate(self.failed_tasks, 1):
                parts = [part for part in (task.get('unit'), task.get('section')) if part]
                prefix = ' / '.join(parts)
                label = task.get('display') or task.get('name') or ''
                reason = task.get('reason') or ''
                suffix = f"（{reason}）" if reason else ''
                print(f"  {index}. {prefix + ' / ' if prefix else ''}{label}{suffix}")
        if self._manual_todo_all:
            print(f"\n待人工处理的题目组共 {len(self._manual_todo_all)} 个：")
            for index, item in enumerate(self._manual_todo_all, 1):
                kind = self._manual_todo_kind(item)
                print(f"  {index}. [{kind}] {item.get('task')} - {item.get('type')}"
                      f"：{item.get('reason')}（{item.get('attempts')} 次）")
        print("已跳过的任务已取消勾选、状态标为「未完成」，需要手动补做；")
        if getattr(self, '_login_lost', False):
            print("!! 本次批量出现过「登录态已失效」：请先在浏览器里重新登录，")
            print("  再点「处理选中任务」继续——这些任务的勾选都还保留着。")
        else:
            print("环境异常的任务仍保持勾选，处理完其它任务后再跑一次即可重试。")
        print(f"{'=' * 60}")
        self._export_manual_todo()
        print(self._cache_report())

    @staticmethod
    def _report_low_scores(tabs: List[Dict]) -> None:
        """批量结束后汇总「做完了但分数偏低」的任务，方便人工复核。"""
        low = [tab for tab in (tabs or []) if tab.get('low_score')]
        if not low:
            return
        print(f"\n以下 {len(low)} 个任务已完成但分数偏低，建议人工复核：")
        for index, tab in enumerate(low, 1):
            label = tab.get('display') or tab.get('l1_title') or ''
            score = tab.get('score')
            shown = f"{score:g}" if isinstance(score, (int, float)) else '未知'
            print(f"  {index}. {label}（得分 {shown}）")

    def _cache_report(self) -> str:
        """批量结束时汇报同题缓存省下的请求数，方便判断实际花费。"""
        try:
            return self.ai_client.cache_stats()
        except Exception:
            return ''

    @staticmethod
    def _login_required(driver=None, check_credentials: bool = True) -> bool:
        """登录态是否已失效——见模块级 detect_login_required。"""
        return detect_login_required(driver, check_credentials=check_credentials)

    def _probe_login_lost(self) -> bool:
        """任务边界上确认「浏览器里是不是已经退出登录了」（3.9.20）。

        为什么需要它：3.9.19 只在 status == 'error' 分支判登录态，可用户点
        「退出登录」之后，绝大多数任务走的其实是 skipped（切 Unit 失败、
        点章节失败）或 partial（页面还在、题目读不到），error 一次都不进，
        于是一路空跑到用户手动点停止——这正是 m00445 报的现象。

        连打两次、两次都判失效才算数：has_live_auth 读的是 cookie 与
        localStorage，页面正好在跳转时可能读空，单次判定容易误报，
        误报的代价是白停一整批。
        """
        driver = getattr(self, 'driver', None)
        if driver is None:
            return False
        # 凭据信号只在「开局时确实读得到凭据」的前提下才采信：万一平台改了
        # 存 token 的方式，has_live_auth 会恒为假，那时若还用它判断，一批任务
        # 会在开头就被误停。这种情况自动退回到只看地址与账号表单。
        trust_creds = getattr(self, '_auth_baseline_ok', True)
        for attempt in range(2):
            try:
                lost = self._login_required(driver, check_credentials=trust_creds)
            except Exception:
                return False
            if not lost:
                return False
            if attempt == 0:
                try:
                    if self.stop_requested.wait(0.6):
                        return False
                except Exception:
                    pass
        return True

    def _note_incomplete(self, reason: str) -> None:
        """记下当前任务没做全的原因；多次记录用「；」连接。"""
        reason = (reason or '').strip()
        if not reason:
            return
        if self._task_incomplete_reason:
            self._task_incomplete_reason = f'{self._task_incomplete_reason}；{reason}'
        else:
            self._task_incomplete_reason = reason

    def _read_task_score(self) -> Optional[float]:
        """页面上当前这次作答的分数；还没出分或认不出来时返回 None。

        只在任务收尾时读一次，任何异常都当作「读不到」，绝不影响任务状态判定。
        """
        driver = getattr(self, 'driver', None)
        if driver is None:
            return None
        try:
            value = driver.execute_script(PAGE_SCORE_JS)
        except Exception:
            return None
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)) and 0 <= value <= 100:
            return round(float(value), 1)
        return None

    def _score_is_abnormal(self, score: float) -> bool:
        """分数是否低得不正常。录音/口语/文字作答题阈值 80，其余 100。"""
        if score is None:
            return False
        types = getattr(self, '_last_question_types', set()) or set()
        record_types = {QuestionType.RECORD, QuestionType.MY_VOICE_TEXT}
        threshold = 80 if types & record_types else 100
        return score < threshold

    def _apply_score_mark(self, tab: Dict) -> Optional[float]:
        """读本次得分写进 tab，低分则打标记。

        只改 tab 里的附加字段，不动 status / status_text 取值集合，
        因此三态机、断点续跑、待办导出都不受影响。
        录音/口语类题的分是提交后异步出的，最多等 20 秒再判定「读不到」。
        """
        score = self._read_task_score()
        requires_wait = bool(getattr(self, '_last_question_types', set())
                             & {QuestionType.RECORD, QuestionType.MY_VOICE_TEXT})
        if score is None and requires_wait:
            for _ in range(10):
                if self._should_stop():
                    break
                if self.stop_requested.wait(2):
                    break
                score = self._read_task_score()
                if score is not None:
                    print(f"    朗读评分已返回: {score:g}")
                    break

        tab['session_score'] = score
        if score is None:
            tab['low_score'] = False
            return None

        tab['score'] = score
        print(f"    本次得分 {score:g}")
        abnormal = self._score_is_abnormal(score)
        tab['low_score'] = abnormal
        if abnormal:
            print(f"    分数偏低（{score:g}），已标记为「低分」，请人工复核")
            logger.warning("任务分数偏低 %s: %.1f", tab.get('display') or tab.get('l1_title'), score)
        return score

    # ---- 旧版（非 ipublish）答题流程开关 ----------------------------------
    # 3.9.37：平台早已全量切到新版 ipublish 播放器（course-v3），旧版
    # 「逐页翻页作答」路径（_process_current_tab_content 里 _is_publish_page()
    # 之后的整段 while 循环）实测再也走不到。但它是**成体系的一套能力**，
    # 不是一段死 if：牵连 _preprocess_video_if_needed / _preprocess_audio_if_needed /
    # _extract_passage / _answer_chunked_fill / _find_next_question_button /
    # _generate_content_hash / _get_level1_tabs / _get_level2_tabs 等十余个方法，
    # 其中若干还被新版链路和词汇缓存复用。整段删除属于大规模重构，风险不成比例。
    # 所以这里只留一个开关：默认 True = 与 3.9.36 行为完全一致。
    # 确认永不回滚时改成 False，旧版分支会直接打印一行提示后返回，
    # 不再执行旧版解析/预处理/翻页逻辑（代码仍在，随时改回来）。
    LEGACY_PAGE_FLOW = True

    # ---- 题目组级失败预算 / 待人工处理清单 --------------------------------
    PUBLISH_GROUP_MAX_ATTEMPTS = 3
    PUBLISH_MAX_PASSES = 3

    def _publish_reset_failure_budget(self) -> None:
        """每次开始一个新任务前清空失败预算与待办记录。"""
        self._publish_group_attempts = {}
        self._publish_failed_groups = {}
        self._publish_pass_skipped = set()
        self._publish_audio_played = set()
        self._publish_audio_pending = False

    def _publish_skip_group(self, key: str, group_type: str, reason: str,
                            permanent: bool = False) -> str:
        """登记一次题目组跳过，返回给调度循环的结果字符串。

        permanent=True  题型根本不支持、需要人工上传附件 —— 不重试，直接记账。
        permanent=False 暂时性失败（没渲染、填不满、AI 没返回）—— 本次运行内重试，
                        累计到 PUBLISH_GROUP_MAX_ATTEMPTS 次仍不行才转入待办清单。

        返回 'skipped' 让上层继续处理别的组，而不是中断整个任务。
        """
        attempts = self._publish_group_attempts.get(key, 0) + 1
        self._publish_group_attempts[key] = attempts

        if permanent or attempts >= self.PUBLISH_GROUP_MAX_ATTEMPTS:
            self._publish_processed_groups.add(key)
            self._publish_pass_skipped.discard(key)
            self._publish_failed_groups[key] = {
                'type': group_type or 'unknown',
                'reason': reason or '未知原因',
                'attempts': attempts,
                'permanent': bool(permanent),
            }
            self._note_incomplete(f'{group_type or "题目组"}：{reason}（已尝试 {attempts} 次，需人工处理）')
            print(f"    该组转入待人工处理清单（{reason}，累计 {attempts} 次）")
            return 'skipped'

        # 暂时性失败：本轮先放一边，等这一遍扫完再回头重试
        self._publish_pass_skipped.add(key)
        print(f"    该组稍后重试（{reason}，第 {attempts}/{self.PUBLISH_GROUP_MAX_ATTEMPTS} 次）")
        return 'skipped'

    @staticmethod
    def _manual_todo_kind(item: Dict) -> str:
        """待办条目的分类文案。"""
        if item.get('type') == 'no_group':
            return '任务段内无可自动作答题目'
        return '题型不支持/需手动上传' if item.get('permanent') else '多次重试未完成'

    def _publish_manual_todo_items(self) -> List[Dict]:
        """待人工处理的题目组列表，供结束报告和导出使用。"""
        return [
            {'key': key, **info}
            for key, info in self._publish_failed_groups.items()
        ]

    def _export_manual_todo(self, chapter_name: str = '') -> str:
        """把待人工处理的题目组写进 logs/manual_todo_*.txt，返回文件路径。"""
        items = self._manual_todo_all or self._publish_manual_todo_items()
        if not items:
            return ''
        try:
            todo_dir = os.path.join(BASE_DIR, 'logs')
            os.makedirs(todo_dir, exist_ok=True)
            stamp = time.strftime('%Y-%m-%d_%H-%M-%S')
            path = os.path.join(todo_dir, f'manual_todo_{stamp}.txt')
            lines = [
                f'生成时间: {stamp}',
                f'课程/章节: {chapter_name or "未指定"}',
                f'待人工处理题目组: {len(items)}',
                '',
            ]
            for index, item in enumerate(items, 1):
                kind = self._manual_todo_kind(item)
                lines.append(f"{index}. [{kind}] 类型={item.get('type')} 尝试={item.get('attempts')} 次")
                if item.get('task'):
                    lines.append(f"   任务: {item.get('task')}")
                lines.append(f"   原因: {item.get('reason')}")
                if item.get('key'):
                    lines.append(f"   标识: {item.get('key')}")
                lines.append('')
            with open(path, 'w', encoding='utf-8') as handle:
                handle.write('\n'.join(lines))
            print(f"    待人工处理清单已导出: {path}")
            return path
        except Exception as exc:
            logger.warning(f"待办清单导出失败: {str(exc)[:120]}")
            return ''

    def _finish_tab_status(self, success: bool) -> str:
        """把单个任务的执行结果归成三态。

        - done：题目全部提交成功
        - partial：跑完了，但有题目组被跳过/被平台拒绝 —— 不算完成，但不必重试
        - error：环境级失败（进不去 iframe、点击失败等），值得下一次重试
        """
        if self._should_stop():
            return 'stopped'
        if not success:
            return 'error'
        if self._task_incomplete_reason:
            return 'partial'
        return 'done'

    def _record_failed_task(self, tab: Dict, reason: str) -> None:
        """把未完成任务记进失败清单（两处调用的七个键必须完全一致）。"""
        self.failed_tasks.append({
            'display': tab.get('display') or tab.get('l1_title', ''),
            'unit': tab.get('unit') or tab.get('_unit_name') or '',
            'section': tab.get('section') or '',
            'name': tab.get('l1_title', ''),
            'l2_title': tab.get('l2_title', ''),
            'reason': reason,
        })

    def _process_selected_tab(self, tab: Dict, task_idx: int, total: int,
                              chapter_name: str, course_home_url: str) -> str:
        """处理单个选中任务，返回 done / partial / skipped / stopped / error。"""
        tab_name = tab.get('l1_title', 'unknown')
        # 题库按「教材 / 单元 / 小节」查，这里把当前任务整条留一份
        self._active_tab = tab
        self._task_incomplete_reason = ''
        self._last_question_types = set()

        if self._should_stop():
            return 'stopped'

        # 每个任务页都可能自带 Learning / Practicing 标签，逐个任务重新判断
        self._inline_learning_tried = False

        # Collocation（搭配填空）要求「从课文里找搭配」，先把同单元 Reading the text 当上下文
        section_text = ' '.join([
            str(tab.get('section') or ''),
            str(tab.get('l2_title') or ''),
            str(tab.get('display') or ''),
        ]).lower()
        if 'collocation' in section_text and tab.get('_unit_idx') is not None:
            self._load_reading_context(course_home_url, tab.get('_unit_idx'),
                                      section_filter=str(tab.get('section') or tab.get('l2_title') or ''))
            if self._should_stop():
                return 'stopped'

        if '_element' in tab and tab['_element'] is not None:
            if task_idx > 0 or self.driver.current_url != course_home_url:
                self.driver.get(course_home_url)
                if self.stop_requested.wait(3):
                    return 'stopped'
                self.ai_client.force_reset(f"{chapter_name}_{tab_name}")

            if '_unit_idx' in tab:
                try:
                    unit_container = WebDriverWait(self.driver, 10).until(
                        EC.presence_of_element_located(
                            (By.CSS_SELECTOR, '[class*="unitTabScrollContainer"]'))
                    )
                    unit_tabs = unit_container.find_elements(By.CSS_SELECTOR, ':scope > *')
                    if tab['_unit_idx'] >= len(unit_tabs):
                        print("    目标Unit不存在，跳过")
                        return 'skipped'
                    if self._should_stop():
                        return 'stopped'
                    self.driver.execute_script("arguments[0].click();", unit_tabs[tab['_unit_idx']])
                    if self.stop_requested.wait(1.2):
                        return 'stopped'
                except Exception as e:
                    print(f"    切换Unit失败: {str(e)[:50]}")
                    return 'skipped'

            chapter_clicked = False
            try:
                chapters = self.driver.find_elements(
                    By.CSS_SELECTOR, '[class*="taskItemInnerLayout"], [class*="nodeItemInnerLayout"]'
                )
                name_occurrence = 0
                for ch in chapters:
                    if self._should_stop():
                        return 'stopped'
                    try:
                        if not ch.is_displayed():
                            continue
                        name_elem = ch.find_element(
                            By.CSS_SELECTOR, '[class*="taskTypeName"], [class*="nodeTypeName"]')
                        if name_elem.text.strip() == tab_name:
                            if name_occurrence == tab.get('_name_occurrence', 0):
                                self.driver.execute_script("arguments[0].click();", name_elem)
                                chapter_clicked = True
                                break
                            name_occurrence += 1
                    except Exception:
                        continue
            except Exception as e:
                print(f"    重新定位章节失败: {str(e)[:50]}")

            if self._should_stop():
                return 'stopped'
            if not chapter_clicked:
                print("  点击章节失败，跳过")
                return 'skipped'
            if self.stop_requested.wait(3):
                return 'stopped'
            success = self._process_tab_with_accumulation(tab_name, task_idx, 0)
        return self._finish_tab_status(success)

    def _answer_chunked_fill(self, q: Question, directions: str = "", chunk_size: int = 8) -> bool:
        """空位很多的填空题拆成小块问模型，按「全局空号」写回，全部填上才算成功。"""
        total = len(q.inputs)
        if not total:
            return False
        filled = 0
        print(f"    空位较多（{total} 个），拆成每 {chunk_size} 空一批作答")

        pending = [(start, min(start + chunk_size, total)) for start in range(0, total, chunk_size)]
        # 从题面 + 课文上下文里给每个空列出「以已给字母开头的候选词」，
        # 模型在搭配填空里最容易错的就是挑同前缀的其它词，给候选能明显纠偏。
        corpus = q.text or ""
        try:
            corpus += " " + " ".join(m.get('content', '') for m in self.ai_client.material_messages)
        except Exception:
            pass
        corpus_words = re.findall(r"[A-Za-z][A-Za-z'-]{2,}", corpus)
        while pending:
            if self._should_stop():
                return False
            start, end = pending.pop(0)
            sub_blanks = [dict(b) for b in q.banked_blanks[start:end]]
            for item in sub_blanks:
                hint = (item.get('hint') or '').strip()
                if not hint:
                    continue
                seen = []
                for word in corpus_words:
                    if word.lower().startswith(hint.lower()) and len(word) > len(hint):
                        if word.lower() not in [w.lower() for w in seen]:
                            seen.append(word)
                    if len(seen) >= 8:
                        break
                item['candidates'] = seen
            sub = Question(
                number=q.number,
                text=q.text,
                q_type=q.q_type,
                element=q.element,
                inputs=q.inputs[start:end],
                banked_blanks=sub_blanks,
                banked_options=q.banked_options,
                directions=q.directions,
            )
            prompt = self.prompt_builder.build([sub], directions)
            if not prompt:
                continue
            prompt += (f"\n本批只包含第 {start + 1}-{end} 空，请按这些空号作答，"
                       f"格式：{start + 1}.答案 {start + 2}.答案 ...")
            response = self.ai_client.ask(prompt, stop_requested=self.stop_requested)
            if not response:
                # 推理型模型偶尔整批返回空（token 全烧在思考上），把这批再拆小重问
                if end - start > 2:
                    mid = (start + end) // 2
                    print(f"    第 {start + 1}-{end} 空无答案，拆成两批重试")
                    pending[0:0] = [(start, mid), (mid, end)]
                else:
                    # 只剩 1-2 个空还拿不到答案：换一种更短的问法再试一次
                    retry_prompt = (f"【填空】请只回答第 {start + 1}-{end} 空，"
                                    f"每空一个单词，格式：{start + 1}.答案\n"
                                    f"{q.text[:1200]}")
                    for item in sub_blanks:
                        retry_prompt += f"\n空{item['index'] + 1}: 提示 {item.get('hint', '') or '无'}；前文 {item.get('context', '')[-80:]}"
                    response = self.ai_client.ask(retry_prompt, retry_count=1,
                                                  stop_requested=self.stop_requested)
                if not response:
                    print(f"    第 {start + 1}-{end} 空未拿到答案，跳过")
                    continue

            mapping = self._parse_numbered_map(response)
            for offset, inp in enumerate(sub.inputs):
                global_no = start + offset + 1
                ans = mapping.get(global_no) or mapping.get(offset + 1) or ""
                if not ans:
                    continue
                hint = sub_blanks[offset].get('hint', '') if offset < len(sub_blanks) else ''
                ans = self.executor._strip_given_prefix(hint, ans)
                try:
                    if self.executor._fill_text_input_verified(inp, ans):
                        filled += 1
                except Exception as exc:
                    print(f"    空{global_no} 写入失败: {str(exc)[:50]}")
            print(f"    第 {start + 1}-{end} 空已处理（累计 {filled}/{total}）")

        return filled == total

    @staticmethod
    def _parse_numbered_map(text: str) -> Dict[int, str]:
        """把 "1.unhappy 2.labourer" 解析成 {1: 'unhappy', 2: 'labourer'}。"""
        result: Dict[int, str] = {}
        for num, value in re.findall(r'(?:^|[\s,;，；])(\d{1,2})\s*[.、:：)）]\s*([^\s,;，；]+)', text or ""):
            try:
                result.setdefault(int(num), value.strip(' .,;，。；'))
            except ValueError:
                continue
        if not result:
            words = [w for w in re.split(r'[\s,;，；]+', (text or '').strip()) if w]
            result = {i + 1: w for i, w in enumerate(words)}
        return result

    def _load_reading_context_for_current_page(self) -> bool:
        """快速模式用：先试当前页切 Learning；不行再从播放器页反推单元去目录找。"""
        if getattr(self, '_reading_ctx_tried', False):
            return False
        self._reading_ctx_tried = True

        if self._load_learning_inline():
            return True

        url = self.driver.current_url or ""
        resource_id = ""
        try:
            query = parse_qs(urlsplit(url).query)
            resource_id = (query.get('courseResourceId') or [""])[0]
        except Exception:
            resource_id = ""
        if not resource_id:
            print("    搭配学习页：当前页没有 courseResourceId，跳过")
            return False

        unit_label = self._unit_label_from_page()
        if not unit_label:
            print("    搭配学习页：认不出当前单元，跳过")
            return False

        directory_url = f"https://ucloud.unipus.cn/app/cmgt/resource-detail/{resource_id}"
        print(f"    搭配学习页：当前单元 {unit_label}，准备读取同单元 Learning 页")
        try:
            self._context_reference_text = self.driver.find_element(By.TAG_NAME, 'body').text or ""
        except Exception:
            self._context_reference_text = ""
        return self._load_reading_context(directory_url, unit_label=unit_label)

    def _unit_label_from_page(self) -> str:
        """从面包屑「课程 > 单元标题 > 板块」+ 侧栏「Unit N 单元标题」反推 Unit 编号。"""
        try:
            body = self.driver.find_element(By.TAG_NAME, 'body').text or ""
        except Exception:
            return ""
        first_line = next((line.strip() for line in body.splitlines() if line.strip()), "")
        head = body[:800] if body else ""
        breadcrumb = [part.strip() for part in head.split('>') if part.strip()]
        if not first_line or len(breadcrumb) < 2:
            breadcrumb = [part.strip() for part in first_line.split('>') if part.strip()]
        unit_title = breadcrumb[1] if len(breadcrumb) >= 2 else ""

        items = []
        try:
            items = self.driver.execute_script("""
                const out = [];
                for (const el of document.querySelectorAll('div, span, li, a')) {
                  const text = (el.innerText || '').replace(/\\s+/g, ' ').trim();
                  if (text.length > 80) continue;
                  if (!/^Unit\\s*\\d+\\b/i.test(text)) continue;
                  if (out.includes(text)) continue;
                  out.push(text);
                }
                return out;
            """) or []
        except Exception:
            items = []

        if unit_title:
            probe = re.sub(r'\W+', '', unit_title).lower()
            for item in items:
                match = re.match(r'(Unit\s*\d+)\s*(.*)', item, re.I)
                if not match:
                    continue
                title_part = re.sub(r'\W+', '', match.group(2) or '').lower()
                # 侧栏标题会被省略成 "When work is a pleasu..."，用前缀匹配
                if probe and title_part and (title_part.startswith(probe[:10])
                                             or probe.startswith(title_part[:10])):
                    return match.group(1)
        if items:
            print(f"    搭配学习页：侧栏单元标题没对上（{unit_title or '无面包屑'}），候选: {items[:6]}")
        return ""

    def _load_learning_inline(self) -> bool:
        """当前页顶部就有 Learning / Practicing 标签，直接切过去读答案页再切回来。

        比绕目录更准：Learning 一定是当前 Practicing 的同一分组，不会读错。
        """
        if getattr(self, '_inline_learning_tried', False):
            return False
        self._inline_learning_tried = True
        try:
            tabs = [t for t in self.driver.find_elements(By.CSS_SELECTOR, '[class*="pc-header-tab"]')
                    if t.is_displayed()]
        except Exception:
            return False

        learning = next((t for t in tabs if (t.text or '').strip().lower() == 'learning'), None)
        practicing = next((t for t in tabs if (t.text or '').strip().lower() == 'practicing'), None)
        if learning is None:
            return False

        try:
            self.driver.execute_script("arguments[0].click();", learning)
        except Exception:
            return False
        time.sleep(5)

        text = ""
        try:
            text = self.driver.execute_script(PAGE_TEXT_SNAPSHOT_JS) or ""
        except Exception:
            text = ""

        if practicing is not None:
            try:
                self.driver.execute_script("arguments[0].click();", practicing)
            except Exception:
                pass
            time.sleep(4)

        if len(text) < 120:
            print("    搭配学习页：Learning 页没抓到内容，跳过")
            return False

        self._inline_learning_chars = len(text)
        self.ai_client.add_passage_if_new(text)
        print(f"    搭配学习页：当前页切到 Learning 抓到 {len(text)} 字符，已加入上下文")
        return True

    def _load_reading_context(self, directory_url: str, unit_idx: Optional[int] = None,
                              unit_label: str = "", section_filter: str = "") -> bool:
        """把搭配答案页作为上下文：优先当前页切 Learning，失败再绕目录找。"""
        if self._load_learning_inline():
            # Learning 页就是「已填好的讲解版」，内容够充实就不用再拉课文
            if getattr(self, '_inline_learning_chars', 0) >= 400:
                return True
            print("    搭配学习页：Learning 内容太短，改用同单元 Reading the text 兜底")
        if not directory_url or (unit_idx is None and not unit_label):
            return False
        if getattr(self, '_loaded_reading_units', None) is None:
            self._loaded_reading_units = set()
        cache_key = (directory_url, unit_idx, (unit_label or '').lower(), section_filter.lower())
        if cache_key in self._loaded_reading_units:
            return True

        try:
            original = self.driver.current_window_handle
        except Exception:
            original = None

        try:
            self.driver.switch_to.new_window('tab')

            def open_unit():
                self.driver.get(directory_url)
                WebDriverWait(self.driver, 25).until(
                    EC.presence_of_element_located((By.CSS_SELECTOR, '[class*="unitTabScrollContainer"]')))
                time.sleep(1.5)
                tabs = self.driver.find_elements(By.CSS_SELECTOR, '[class*="unitTabScrollContainer"] > *')
                target = None
                if unit_label:
                    wanted = re.sub(r'\s+', '', unit_label).lower()
                    for tab in tabs:
                        if wanted and wanted in re.sub(r'\s+', '', (tab.text or '')).lower():
                            target = tab
                            break
                elif unit_idx is not None and unit_idx < len(tabs):
                    target = tabs[unit_idx]
                if target is None:
                    return False
                self.driver.execute_script("arguments[0].click();", target)
                time.sleep(1.5)
                return True

            if not open_unit():
                print(f"    搭配学习页：目录里找不到 {unit_label or unit_idx}，跳过")
                return False

            candidates = self.driver.execute_script("""
                const clean = t => (t || '').replace(/\\s+/g, ' ').trim();
                const all = [...document.querySelectorAll('[class*="taskItemInnerLayout"]')];
                const out = [];
                all.forEach((el, index) => {
                  if (!el.getClientRects().length) return;
                  const nameEl = el.querySelector('[class*="taskTypeName"]');
                  const name = clean(nameEl && nameEl.innerText).toLowerCase();
                  if (!name.includes('learning')) return;
                  const path = [];
                  let p = el;
                  while ((p = p.parentElement)) {
                    const head = p.querySelector(':scope > .ant-collapse-header');
                    if (head) path.unshift(clean(head.innerText));
                  }
                  if (!path.join(' / ').toLowerCase().includes('collocation')) return;
                  out.push({index, path: path.join(' / '), name});
                });
                return out;
            """) or []

            if section_filter:
                wanted = re.sub(r'\s+', '', section_filter).lower()
                filtered = [c for c in candidates
                            if wanted and wanted in re.sub(r'\s+', '', c.get('path', '')).lower()]
                if filtered:
                    candidates = filtered
                else:
                    print(f"    搭配学习页：没有 section 为「{section_filter}」的 Learning，改用全部候选")

            if not candidates:
                print("    搭配学习页：本单元没有 Collocation / Learning，跳过")
                return False
            print(f"    搭配学习页：本单元有 {len(candidates)} 个候选 Learning，按内容匹配挑一个")

            reference = self._context_reference_tokens()
            best_text, best_score, best_path = "", -1.0, ""
            for order, cand in enumerate(candidates[:3]):
                if order > 0 and not open_unit():
                    break
                clicked = self.driver.execute_script("""
                    const index = arguments[0];
                    const all = [...document.querySelectorAll('[class*="taskItemInnerLayout"]')];
                    const el = all[index];
                    if (!el) return false;
                    const nameEl = el.querySelector('[class*="taskTypeName"]');
                    let target = nameEl || el;
                    for (let i = 0; i < 3 && target; i++) { target.click(); target = target.parentElement; }
                    return true;
                """, cand['index'])
                if not clicked:
                    continue
                time.sleep(11)
                text = self.driver.execute_script(PAGE_TEXT_SNAPSHOT_JS) or ""
                if len(text) < 120:
                    continue
                score = self._text_overlap(reference, text)
                print(f"      候选 {cand['path']} → 重合度 {score:.2f}（{len(text)} 字符）")
                if score > best_score:
                    best_text, best_score, best_path = text, score, cand['path']
                if score >= 0.35:
                    break

            if not best_text:
                print("    搭配学习页：没抓到有效正文，跳过")
                return False

            self.ai_client.add_passage_if_new(best_text)
            print(f"    搭配学习页：采用 {best_path}（重合度 {best_score:.2f}，{len(best_text)} 字符）")
            self._loaded_reading_units.add(cache_key)
            return True
        except Exception as exc:
            print(f"    搭配学习页读取失败（不影响作答）: {str(exc)[:80]}")
            return False
        finally:
            try:
                if original:
                    self.driver.close()
                    self.driver.switch_to.window(original)
            except Exception:
                pass

    def _context_reference_tokens(self) -> set:
        """当前页面的词集合，用来判断哪一份 Learning 属于这道题。"""
        text = getattr(self, '_context_reference_text', "") or ""
        if not text:
            try:
                text = self.driver.find_element(By.TAG_NAME, 'body').text or ""
            except Exception:
                text = ""
        return {w for w in re.findall(r"[A-Za-z]{5,}", text.lower())}

    @staticmethod
    def _text_overlap(reference: set, text: str) -> float:
        if not reference:
            return 0.0
        tokens = {w for w in re.findall(r"[A-Za-z]{5,}", (text or '').lower())}
        if not tokens:
            return 0.0
        return len(reference & tokens) / max(1, len(reference))

    # ---- Vocabulary 复用与录音题稿件 -------------------------------------
    def _vocab(self) -> VocabularyStore:
        """拿词汇缓存（测试或半初始化的 solver 上也能安全用）。"""
        store = getattr(self, 'vocab_store', None)
        if store is None:
            store = VocabularyStore()
            self.vocab_store = store
        return store

    def _tts(self) -> TTSEngine:
        engine = getattr(self, 'tts_engine', None)
        if engine is None:
            engine = TTSEngine()
            self.tts_engine = engine
        return engine

    def _needs_vocabulary(self, questions: List[Question]) -> bool:
        """这些题要不要 Vocabulary 对照表（中文括注填空 / 无原声口语稿）。"""
        for q in questions or []:
            if getattr(q, 'needs_speech_script', False):
                return True
            if getattr(q, 'q_type', None) in (QuestionType.FILL_IN, QuestionType.BANKED_CLOZE,
                                              QuestionType.TEXT) and blank_cjk_hints(q):
                return True
        return False

    def _harvest_from_vocabulary_tab(self) -> int:
        """当前在 Exercise 子标签时，先切到同任务的 Vocabulary 抓一遍对照再回来。

        子步骤本来就是二级 Tab（`.pc-header-tasks-row > .pc-task`），批量处理时会
        依次走到；但「快速处理当前页」只停在一个 Tab 上，这时对照表还是空的，答案就
        只能靠模型猜。抓一次 Vocabulary 再切回来，Exercise 1 的填空能逐字对上。
        """
        if self._should_stop():
            return 0
        try:
            tabs = self._get_level2_tabs()
        except Exception:
            return 0
        if len(tabs) < 2:
            return 0

        def title_of(tab: Dict) -> str:
            return str(tab.get('title') or '').strip().lower()

        vocab_tab = next((tab for tab in tabs if title_of(tab) == 'vocabulary'), None)
        if vocab_tab is None:
            return 0
        current = next((tab for tab in tabs if tab.get('is_active')), None)
        if current is not None and title_of(current) == 'vocabulary':
            return 0

        print("    缓存里没有 Vocabulary 对照表，先切过去抓一遍...")
        if not WebDriverHelper.safe_click(self.driver, vocab_tab['element']):
            print("    切换 Vocabulary 失败，继续用模型作答")
            return 0
        if self.stop_requested.wait(2.5):
            return 0
        added = self._harvest_vocabulary()
        if current is not None:
            if not WebDriverHelper.safe_click(self.driver, current['element']):
                print("    切回原标签失败，请留意页面是否停在 Vocabulary")
            else:
                self.stop_requested.wait(2.0)
        return added

    def _harvest_vocabulary(self) -> int:
        """把当前页 Vocabulary 里的中英对照收进缓存（跨页、跨任务都保留）。"""
        if self._should_stop():
            return 0
        try:
            rows = self.driver.execute_script(VOCAB_PAIRS_JS) or []
        except Exception as exc:
            logger.debug(f"读取词汇对照失败: {str(exc)[:80]}")
            return 0
        if not isinstance(rows, (list, tuple)):
            return 0
        added = self._vocab().add_rows(rows)
        if added:
            print(f"    词汇表更新 {added} 条（累计 {len(self._vocab())} 条）")
        return added

    def _speaking_script_for(self, q: Question, directions: str = "") -> str:
        """主观录音题：让模型写一段可直接朗读的英文口语稿。"""
        if self._should_stop():
            return ""
        prompt = self.prompt_builder.build_speaking_script(
            q, directions, target_seconds=self.executor.RECORD_MAX_SECONDS * 0.85)
        response = self.ai_client.ask(prompt, stop_requested=self.stop_requested)
        if not response or self._should_stop():
            print(f"    题目 {q.number}: 没有拿到口语稿")
            return ""
        script = self._clean_speech_script(response)
        if not script:
            print(f"    题目 {q.number}: 口语稿清洗后为空")
        else:
            print(f"    题目 {q.number}: 口语稿 {len(script.split())} 词")
        return script

    @staticmethod
    def _clean_speech_script(text: str) -> str:
        value = (text or '').strip()
        value = re.sub(r'^```[a-zA-Z]*\s*|\s*```$', '', value).strip()
        value = re.sub(r'^(口语稿|参考答案|Answer|Script)\s*[:：]\s*', '', value, flags=re.I)
        value = re.sub(r'[*_`#>]+', ' ', value)
        return re.sub(r'\s+', ' ', value).strip()

    def _repair_questions(self, questions: List[Question], directions: str = "") -> int:
        """上一轮没填好的题，带着更严格的格式要求再答一次。"""
        if not questions or self._should_stop():
            return 0
        prompt = self.prompt_builder.build(questions, directions)
        prompt += ("\n\n【修正要求】上一轮这些题没有填好：答案格式不符合题型或没有写进输入框。"
                   "请严格按题型作答——选项/匹配题只输出字母（如 1.B），填空题每空一个答案，"
                   "文本题给完整段落，不要解释、不要重复题号之外的文字。")
        response = self.ai_client.ask(prompt, stop_requested=self.stop_requested)
        if not response or self._should_stop():
            return 0

        repaired = 0
        for q in questions:
            if self._should_stop():
                break
            if q.q_type in [QuestionType.SINGLE_CHOICE, QuestionType.LISTENING_CHOICE,
                            QuestionType.VIDEO_CHOICE, QuestionType.MULTIPLE_CHOICE,
                            QuestionType.MATCHING, QuestionType.VOCABULARY_TEST]:
                ans = self._extract_single_answer(response, q.number)
                if not ans:
                    ans = response
            else:
                ans = response
            try:
                if ans and self.executor.execute(q, ans):
                    repaired += 1
            except Exception as exc:
                print(f"    修正题目 {q.number} 失败: {str(exc)[:60]}")
        return repaired

    def _process_tab_with_accumulation(self, tab_name: str, l1_idx: int, l2_idx: int) -> bool:
        """处理Tab - 累积原文模式，包含视频/音频预处理"""

        if self._should_stop():
            return False
        if self._is_publish_page():
            print("    检测到新版 ipublish 播放器，跳过旧版音视频预处理")
            return self._process_current_tab_content(
                self.ai_client.current_chapter_id or "unknown", tab_name, l1_idx, l2_idx
            )
        if not self.LEGACY_PAGE_FLOW:
            # 旧版流程关闭：不再做音视频预处理（那条链路只服务旧页面）
            return self._process_current_tab_content(
                self.ai_client.current_chapter_id or "unknown", tab_name, l1_idx, l2_idx
            )

        # P1-9 后台答案预取：先看这一页值不值得预取，再在转写落地的瞬间起线程。
        # 预取与「播放/滚动」并行，轮到作答时直接取现成答案。
        prefetch = None
        prefetch_signature = ""
        prepared = self._prepare_answer_prefetch()

        def on_transcript(transcript):
            """转写先进上下文，再启动预取——顺序反了会预取到缺材料的答案。"""
            nonlocal prefetch, prefetch_signature, prepared
            if not transcript or self._should_stop() or prefetch is not None:
                return
            ready = prepared or self._prepare_answer_prefetch()
            if not ready:
                return
            prepared = ready
            _all, candidates, directions, signature = ready
            prefetch_signature = signature
            prefetch = self._start_answer_prefetch(candidates, directions, signature)

        self._preprocess_video_if_needed(tab_name, l1_idx, l2_idx, on_transcript=on_transcript)
        if self._should_stop():
            return False
        self._preprocess_audio_if_needed(tab_name, l1_idx, l2_idx, on_transcript=on_transcript)
        if self._should_stop():
            return False

        current_passage = self._extract_passage()
        if self._should_stop():
            return False
        if current_passage:
            self.ai_client.add_passage_if_new(current_passage)

        return self._process_current_tab_content(
            self.ai_client.current_chapter_id or "unknown", tab_name, l1_idx, l2_idx,
            prefetch=prefetch, prefetch_signature=prefetch_signature,
        )

    def _process_current_tab_content(self, chapter_name: str, tab_name: str, l1_idx: int, l2_idx: int,
                                     prefetch: Optional['AnswerPrefetch'] = None,
                                     prefetch_signature: str = "") -> bool:
        if self._should_stop():
            return False
        direction_part = self._generate_content_hash_from_direction()
        if direction_part == "empty":
            direction_part = "no_direction"

        content_hash = f"{chapter_name}|{tab_name}|{l1_idx}|{l2_idx}|{direction_part}"

        print(f"    内容标识: {hashlib.md5(content_hash.encode()).hexdigest()[:16]}...")

        if content_hash in self.processed_hashes:
            print(f"   【跳过】已处理过，跳过")
            return False

        self.processed_hashes.add(content_hash)

        if self._is_publish_page():
            success = self._process_publish_content(tab_name)
            if not success:
                self.processed_hashes.discard(content_hash)
            return success

        if not self.LEGACY_PAGE_FLOW:
            # 平台全量切新版后旧页面不存在；开关关掉时不再执行旧版逐页循环。
            print("    非 ipublish 页面，且旧版答题流程已关闭，跳过")
            self.processed_hashes.discard(content_hash)
            self._note_incomplete("非 ipublish 页面（旧版答题流程已关闭）")
            return False

        page_num = 1
        total_answered = 0
        last_questions_signature = ""
        page_bank_used = False

        while True:
            if self._should_stop():
                print("    已请求停止，当前任务提前结束")
                return False

            # 预取只对「第一页」有意义：翻页后题目换了，那份答案必须丢掉
            # （并且明确作废，别让它晚到的结果再被谁捡起来）。
            if page_num > 1 and prefetch is not None:
                if hasattr(prefetch, 'cancel'):
                    prefetch.cancel()
                prefetch = None
            self._preprocess_video_if_needed(tab_name, l1_idx, l2_idx)
            if self._should_stop():
                return False
            self._preprocess_audio_if_needed(tab_name, l1_idx, l2_idx)
            if self._should_stop():
                return False
            questions, directions = self.parser.parse_all()
            if self._should_stop():
                return False
            # 记下本页题型：任务收尾读分时用它决定「多少分算不正常」
            self._last_question_types.update(q.q_type for q in questions)
            # 先把 Vocabulary 的中英对照收进缓存，Exercise 1 填空题直接复用
            self._harvest_vocabulary()
            # 当前 Tab 是 Exercise、缓存还是空的（快速处理当前页时很常见）：
            # 借同任务的 Vocabulary 子标签抓一遍再切回来，答案就能逐字对上
            if page_num == 1 and not len(self._vocab()) and self._needs_vocabulary(questions):
                if self._harvest_from_vocabulary_tab():
                    questions, directions = self.parser.parse_all()
                    if self._should_stop():
                        return False
            print(f"\n    处理第 {page_num} 页题目...")
            page_bank_used = False
            print(f"    找到 {len(questions)} 个可见题目")

            if not questions and self._is_audio_only_page():
                # 纯音频页（P1-3）：整页只有听力材料，平台按「材料自然播放结束」记完成。
                outcome = self._play_page_audio()
                if outcome == 'done':
                    print("    纯音频页已播完，本任务完成")
                    return True
                if outcome == 'pending':
                    print("    纯音频页未能自然播完，判为未完成")
                    self._note_incomplete('纯音频页未能自然播完（报错/停滞）')
                    return False

            current_signature = self._generate_questions_signature(questions)

            if current_signature == last_questions_signature and page_num > 1:
                print(f"    题目内容与上次相同，可能已到达最后一页")
                break

            last_questions_signature = current_signature

            special_handled = False
            self_check_handled = False
            for q in questions:
                if self._should_stop():
                    return False
                for handler in self.content_handlers:
                    if self._should_stop():
                        return False
                    if handler.can_handle(q):
                        print(f"     使用 {handler.__class__.__name__} 处理")
                        handler.handle(q)
                        if self._should_stop():
                            return False
                        special_handled = True
                        if q.q_type == QuestionType.SELF_CHECK:
                            self_check_handled = True
                        if q.q_type in [QuestionType.VOCABULARY_FLASHCARD, QuestionType.VIDEO]:
                            print(f"    特殊内容处理完成")
                            return True
                        if q.q_type == QuestionType.DISCUSSION_BOARD:
                            print(f"    讨论区已处理")
                            return True
                        break

            normal_questions = [q for q in questions if q.q_type not in [
                QuestionType.VOCABULARY_FLASHCARD,
                QuestionType.VIDEO,
                QuestionType.SELF_CHECK,
                QuestionType.DISCUSSION_BOARD
            ]]

            total_questions = len(normal_questions)

            # 录音题：Vocabulary / Exercise 1 页面自带参考音频，直接把原声喂进麦克风；
            # Exercise 2 这类主观题没有原声，先让模型写口语稿再用 TTS 合成。
            # total_questions 保持原值（含录音题），否则「只有录音题」的页面不会触发提交。
            record_questions = [q for q in normal_questions if q.q_type == QuestionType.RECORD]
            record_answered = 0
            if record_questions:
                print(f"    本页 {len(record_questions)} 道录音题，开始逐条录音...")
                for q in record_questions:
                    if self._should_stop():
                        return False
                    script = ""
                    if q.needs_speech_script:
                        if not self._tts().enabled:
                            print("    录音题没有原声，TTS 已关闭，跳过该题")
                            continue
                        script = self._speaking_script_for(q, directions)
                        if not script:
                            continue
                    if self.executor.execute(q, script):
                        record_answered += 1
                print(f"    录音题完成 {record_answered}/{len(record_questions)}")
                normal_questions = [q for q in normal_questions
                                    if q.q_type != QuestionType.RECORD]
                if not normal_questions:
                    total_answered += record_answered
                    print(f"    本页成功填写 {record_answered}/{total_questions} 题")
                    if record_answered != total_questions:
                        print("    本页录音题未全部完成，跳过该任务继续下一个")
                        self._note_incomplete(f'录音题 {record_answered}/{total_questions} 未全部完成')
                        return True

            if normal_questions:
                print(f"    共 {total_questions} 道题目需要回答")
                success_count = record_answered
                ai_response = None

                # 3.9.60：先查题库（用户 m02316）。命中就用整理好的答案，
                # 不再问模型；题库没有这道题才走下面的 AI / 预取路径。
                #
                # 用户 m02469：这一步必须排在「多空填空分块问模型」之前 ——
                # 原来 large_fills（空位 > 8 的填空）在题库之前就被摘出去单独问
                # 模型了，那类题等于从来不查题库，明明题库里有答案也照样烧 token。
                # 题库答案是本地文件，不存在「空太多模型返回空」的问题，整串交给
                # 下面的填写循环按编号切分即可。
                if normal_questions:
                    bank_answer = self._bank_lookup_legacy(normal_questions, directions)
                    if bank_answer:
                        ai_response = bank_answer
                        page_bank_used = True
                        # 预取线程的结果用不上了：不光丢掉句柄，还得显式作废。
                        # 光置 None 的话线程照跑，答案晚到后会被下面某处的二次修正
                        # 当成「本轮 AI 答案」用（真机实证：题库 EBACD 已填好，
                        # 5 秒后 AI 的 6 个字母把它盖掉，本题 75 分）。
                        if prefetch is not None and hasattr(prefetch, 'cancel'):
                            prefetch.cancel()
                        prefetch = None

                # 空位特别多的填空题（如 28 空的首字母搭配）一次性问模型时，
                # 推理型模型容易把 token 全烧在思考上导致返回空；拆成小块逐段问更稳。
                # 题库已经答上来的题不再拆块（上面那块），只有题库没有时才走这里。
                chunked_questions = []
                if normal_questions and not page_bank_used:
                    chunked_questions = [q for q in normal_questions
                                         if q.q_type in (QuestionType.FILL_IN, QuestionType.BANKED_CLOZE)
                                         and len(q.inputs) > 8]
                    for q in chunked_questions:
                        if self._should_stop():
                            return False
                        if self._answer_chunked_fill(q, directions):
                            success_count += 1
                    normal_questions = [q for q in normal_questions if q not in chunked_questions]

                # 题库已经答上来时不必再拼一份 prompt（用户 m02469）：拼了也不会用，
                # 只会在日志里多一份「准备问 AI」的错觉。
                prompt = (self.prompt_builder.build(normal_questions, directions)
                          if normal_questions and not page_bank_used else "")
                if self._should_stop():
                    return False
                # P1-9：第一页且题目签名对得上，就用播放期间预取好的答案，
                # 不再串行等一次模型；对不上（翻过页、材料变过）就照旧同步问。
                if not ai_response and normal_questions and prefetch is not None and page_num == 1:
                    ai_response = self._take_prefetch(
                        prefetch, self._generate_questions_signature(questions), prompt)
                    prefetch = None
                # 分块问过的题已经从 normal_questions 里摘掉了（用户 m02469：那种题
                # 从来不查题库）；剩下的题目为空时别再问一次模型，否则同一页会打出
                # 一条没有任何题目可填的 AI 请求。
                if not ai_response and prompt:
                    ai_response = self.ai_client.ask(
                        prompt, stop_requested=self.stop_requested,
                        images=self.prompt_builder.sorting_images(normal_questions))
                if self._should_stop():
                    return False
                if ai_response:
                    failed_questions = []

                    for q in normal_questions:
                        if self._should_stop():
                            return False
                        if q.q_type in [QuestionType.SINGLE_CHOICE, QuestionType.LISTENING_CHOICE,
                                        QuestionType.VIDEO_CHOICE, QuestionType.MULTIPLE_CHOICE,
                                        QuestionType.VOCABULARY_TEST]:
                            ans = self._extract_single_answer(ai_response, q.number)
                        elif q.q_type in [QuestionType.BANKED_CLOZE, QuestionType.FILL_IN,
                                          QuestionType.DROPDOWN_SELECT]:
                            ans = ai_response
                        else:
                            ans = ai_response

                        if ans:
                            if self.executor.execute(q, ans):
                                success_count += 1
                            else:
                                failed_questions.append(q)
                        else:
                            print(f"    题目 {q.number} 无答案")
                            failed_questions.append(q)

                    if failed_questions and page_bank_used:
                        # 题库答案已经填过一遍了，只是有几道没落进输入框。再问一次模型
                        # 等于让它把题库答案改掉（真机实证：EHCBFADG 被改成 6 个字母，
                        # 本题 75 分）。题库这套答案要么整体可信、要么整体不可信，
                        # 没填进去就交给外面那套「未完整填写」流程去判，不在这里重答。
                        print(f"    题库答案有 {len(failed_questions)} 题没填进去，"
                              f"按题库答案处理，不再让 AI 改写")
                    elif failed_questions:
                        repaired = self._repair_questions(failed_questions, directions)
                        success_count += repaired
                        print(f"    二次修正成功 {repaired}/{len(failed_questions)} 题")

                    total_answered += success_count
                    print(f"    本页成功填写 {success_count}/{total_questions} 题")
                    if success_count != total_questions:
                        print("    本页未完整填写，跳过该任务继续下一个，请检查答案和选项状态")
                        self._note_incomplete(f'第 {page_num} 页 {success_count}/{total_questions} 题填写成功')
                        break
                elif normal_questions:
                    print("    AI 未返回答案，跳过该任务继续下一个")
                    self._note_incomplete(f'第 {page_num} 页 AI 未返回答案')
                    break
                else:
                    total_answered += success_count
                    print(f"    本页成功填写 {success_count}/{total_questions} 题")
                    if success_count != total_questions:
                        print("    本页未完整填写，跳过该任务继续下一个，请检查答案和选项状态")
                        self._note_incomplete(f'第 {page_num} 页 {success_count}/{total_questions} 题填写成功')
                        break

            if self._should_stop():
                return False
            if self_check_handled and not normal_questions and self.executor.submit():
                self._wait_for_submit_complete()
                if self._should_stop():
                    return False
                self._handle_confirm_dialog()
            next_btn = self._find_next_question_button()
            if next_btn:
                print(f"    点击下一题...")
                pre_click_signature = current_signature

                if self._should_stop():
                    return False
                if not WebDriverHelper.safe_click(self.driver, next_btn):
                    print(f"    点击下一题失败")
                    break

                # 录音题翻页慢：要等平台把音频传完、进度条重绘，5 秒经常不够，
                # 只会白等到超时然后误判成末页。其余题型保持原来的 5 秒。
                wait_timeout = 30 if record_questions else 5
                if not self._wait_for_content_change(pre_click_signature, timeout=wait_timeout):
                    if self._should_stop():
                        return False
                    print(f"    内容未变化，可能已到最后一页")
                    break

                page_num += 1

                if page_num > 50:
                    print(f"    达到最大页数限制，停止")
                    break
                continue

            if self._should_stop():
                return False
            # 注意：分批作答时 normal_questions 会被清空，是否提交要看 total_questions，
            # 否则「做完不交卷」，用户还得手动点提交。
            if total_questions and self.executor.submit():
                self._wait_for_submit_complete()
                if self._should_stop():
                    return False
                self._handle_confirm_dialog()
                print(f"    已自动提交")
                # 题库答的这页交上去以后看看批改：错太多就记一次，连续两次退回 AI
                if page_bank_used:
                    try:
                        self._bank_check_grade_body()
                    except Exception as exc:
                        print(f"    题库批改回读异常: {str(exc)[:60]}")
            elif total_questions:
                print(f"    没找到可点击的提交按钮，请手动提交")
            print(f"    没有更多题目了")
            break
        print(f"    总共回答 {total_answered} 题")
        return True

    # ---- 新版 ipublish 播放器（course-v3）---------------------------------
    def _is_publish_page(self) -> bool:
        """当前页面是否为新版 ipublish 播放器；无 driver 时安全返回 False。"""
        driver = getattr(self, 'driver', None)
        if driver is None:
            return False
        try:
            return PublishPlayer.is_publish_page(driver)
        except Exception:
            return False

    def _process_publish_content(self, task_name: str = '') -> bool:
        """只处理当前打开的目录任务；批量任务切换由勾选列表控制。

        多轮扫描：一遍扫完若还有「暂时性失败」的题目组，清空本轮的
        跳过名单再扫一遍，直到没有新进展或达到 PUBLISH_MAX_PASSES。
        累计失败 PUBLISH_GROUP_MAX_ATTEMPTS 次的组会被登记进待办清单，
        不再重试，由 _export_manual_todo 在结束时导出。
        """
        print("    检测到新版 ipublish 播放器（course-v3），启用专用适配流程")
        self.publish_executor.dismiss_rules_popup()
        if not self._publish_prepare_scope(task_name):
            return False

        self._publish_reset_failure_budget()

        handled = 0
        skipped = 0
        rejected = 0
        no_group_task = False
        for pass_index in range(1, self.PUBLISH_MAX_PASSES + 1):
            if self._should_stop():
                break
            if pass_index > 1:
                print(f"\n    第 {pass_index} 轮重试：本轮待重试的题目组 "
                      f"{len(self._publish_pass_skipped)} 个")
                self._publish_pass_skipped.clear()

            pass_handled = 0
            pass_skipped = 0
            pass_rejected = 0
            idle_reveals = 0
            while not self._should_stop():
                result = self._publish_process_next_group()
                if result == 'error':
                    # 环境级错误：本任务到此为止，但不要把已做的判成没做
                    print("    题目组处理遇到环境级错误，结束当前任务")
                    handled += pass_handled
                    skipped += pass_skipped
                    rejected += pass_rejected
                    self._report_pass(pass_index, pass_handled, pass_skipped, pass_rejected)
                    return False
                if result == 'no_group':
                    # 段内题组全是不需要自动作答的类型（或压根没有题组）：
                    # 平台侧这个任务仍是「进行中」，不能当成完成。
                    print("    当前任务段内没有可自动作答的题目组，判为未完成")
                    no_group_task = True
                    break
                if result == 'answered':
                    pass_handled += 1
                    idle_reveals = 0
                    if pass_handled >= 80:
                        print("    已处理 80 个题目组，停止当前任务")
                        break
                    continue
                if result == 'skipped':
                    pass_skipped += 1
                    idle_reveals = 0
                    continue
                if result == 'rejected':
                    pass_rejected += 1
                    idle_reveals = 0
                    continue

                # 只在当前任务边界内补充懒加载，不点击「下一节」进入未勾选任务。
                self.publish_executor.dismiss_rules_popup()
                if idle_reveals < 25 and self._publish_reveal_more_groups():
                    idle_reveals += 1
                    continue
                break

            handled += pass_handled
            skipped += pass_skipped
            rejected += pass_rejected
            self._report_pass(pass_index, pass_handled, pass_skipped, pass_rejected)

            if no_group_task:
                break
            if self._should_stop():
                break
            if not self._publish_pass_skipped:
                # 这一遍没有「稍后重试」的组，说明要么全做完、要么剩下的都进待办了
                break
            if pass_handled == 0 and pass_skipped == 0:
                # 一遍下来什么也没推进，再扫也没意义
                print("    本轮没有推进，停止重试")
                break

        if no_group_task:
            if getattr(self, '_publish_audio_pending', False):
                reason = '纯音频页未能自然播完（报错/停滞），需人工确认完成'
            else:
                reason = '本任务段内没有可自动作答的题目组（纯阅读/讨论说明区），需人工确认完成'
            self._note_incomplete(reason)
            self._publish_failed_groups[f'no_group:{task_name}'] = {
                'type': 'no_group',
                'reason': reason,
                'attempts': 1,
                'permanent': True,
            }
            print("    该任务转入待人工处理清单（没有可自动作答的题目组）")

        if handled:
            print(f"\n    新版播放器共提交 {handled} 个题目组")
        todo = self._publish_manual_todo_items()
        if todo:
            print(f"    待人工处理题目组 {len(todo)} 个：")
            for index, item in enumerate(todo, 1):
                kind = self._manual_todo_kind(item)
                print(f"      {index}. [{kind}] {item.get('type')} - {item.get('reason')}"
                      f"（{item.get('attempts')} 次）")
            self._task_incomplete_reason = '；'.join(
                f"{item.get('type')}:{item.get('reason')}" for item in todo[:5])
            if len(todo) > 5:
                self._task_incomplete_reason += f'；…共 {len(todo)} 组'
        elif not handled:
            print("    当前任务没有待自动作答的题目组（已完成或需人工处理），不进入其他任务")
        return not self._should_stop()

    @staticmethod
    def _report_pass(pass_index: int, handled: int, skipped: int, rejected: int) -> None:
        """打印单轮扫描结果。"""
        parts = []
        if handled:
            parts.append(f'提交 {handled}')
        if skipped:
            parts.append(f'跳过 {skipped}')
        if rejected:
            parts.append(f'被拒 {rejected}')
        summary = '，'.join(parts) if parts else '无进展'
        print(f"    第 {pass_index} 轮：{summary}")

    def _publish_prepare_scope(self, task_name: str = '', timeout: float = 30.0) -> bool:
        self._publish_scope = None
        deadline = time.monotonic() + timeout
        reason = '未能进入任务内容'
        while not self._should_stop() and time.monotonic() < deadline:
            try:
                route = self._publish_current_url()
                frame = PublishPlayer.find_frame(self.driver)
                if frame is None:
                    raise ValueError('无法定位内容 iframe')
                anchor = unquote(urlsplit(frame.get_attribute('src') or '').fragment)
                with PublishFrameContext(self.driver) as context:
                    if not context.entered:
                        raise ValueError('未能进入内容 iframe')
                    if task_name.startswith('quick_current_page_'):
                        scope = PublishTaskScope.capture_visible(self.driver)
                        if not scope.select(self.driver, self.publish_parser.collect_groups()):
                            raise ValueError('当前可见题块尚未加载出题目组')
                    else:
                        scope = PublishTaskScope.capture(self.driver, anchor)
                    if '/course-v3:' in route and not scope.start_anchor:
                        raise ValueError('新版任务没有明确的正文锚点')
                    if task_name and not task_name.startswith('quick_current_page_') and scope.title:
                        normalize = lambda text: re.sub(r'\s+', ' ', text).strip().casefold()
                        if normalize(task_name) != normalize(scope.title):
                            raise ValueError(f'打开的任务“{scope.title}”与勾选的“{task_name}”不一致')
                    if self._publish_current_url() != route:
                        raise ValueError('任务仍在切换中')
                    self._publish_scope = scope
                    print(f"    作答范围：{scope.title or '当前独立题目页'}，到本任务末尾即停止")
                    return True
            except Exception as exc:
                reason = str(exc)
            if self.stop_requested.wait(0.2):
                return False
        print(f"    无法确认当前任务范围：{reason}，停止当前任务")
        return False

    def _publish_scoped_groups(self, groups: List[Dict]) -> List[Dict]:
        scope = getattr(self, '_publish_scope', None)
        if scope is None:
            return groups
        # 播放器会随题块状态自动更新外壳路由，不能用它重新划定作答范围。
        # 始终使用最初的正文锚点；select 同时校验 iframe 文档和边界是否仍有效。
        return scope.select(self.driver, groups)

    def _publish_group_in_scope(self, group) -> bool:
        try:
            return bool(self._publish_scoped_groups([{'element': group}]))
        except Exception as exc:
            print(f"    题组范围校验失败：{exc}")
            return False

    def _publish_reveal_more_groups(self) -> bool:
        """仅滚动到本任务最后一个题块，检查范围内是否出现更多题组。"""
        with PublishFrameContext(self.driver) as context:
            if not context.entered:
                return False
            try:
                groups = self._publish_scoped_groups(self.publish_parser.collect_groups())
                before = len(groups)
                if not groups:
                    return False
                self.driver.execute_script(
                    SCROLL_END_NEAREST_JS,
                    groups[-1]['element'])
                if self.stop_requested.wait(1.2):
                    return False
                after = len(self._publish_scoped_groups(self.publish_parser.collect_groups()))
            except Exception:
                return False
            if after > before:
                print(f"    滚动加载出更多题目组: {before} -> {after}")
                return True
            return False

    def _publish_process_next_group(self) -> str:
        """在当前页处理下一个待作答题目组。

        返回 answered / done / no_group / skipped / rejected / error。
        本轮已跳过的组（_publish_pass_skipped）本次扫查里不再碰，
        等这一遍扫完由 _process_publish_content 决定是否开新一轮重试。
        """
        # 切单元后可能再次弹出「本单元学习规则」，每组开始前先顺手关掉
        self.publish_executor.dismiss_rules_popup()
        with PublishFrameContext(self.driver) as context:
            if not context.entered:
                print("    未能进入 ipublish 内容 iframe")
                return 'error'

            parser = self.publish_parser
            groups = parser.collect_groups()
            if not groups:
                # 懒渲染还没挂上时不能当成「没题」，先给 2 秒宽限再下结论
                for _ in range(4):
                    if self.stop_requested.wait(0.5):
                        return 'error'
                    groups = parser.collect_groups()
                    if groups:
                        break
            if not groups:
                # 纯音频页（P1-3）：整页一个题目组都没有时也可能只是听力材料，
                # 先按音频页判一次，播完了就不能再报「没有题目组」。
                if self._publish_audio_only_outcome() == 'done':
                    return 'done'
                print("    内容层没有找到任何题目组")
                return 'no_group'

            try:
                scoped_groups = self._publish_scoped_groups(groups)
            except ValueError as exc:
                print(f"    {exc}")
                return 'error'

            for passage in parser.collect_passages(groups):
                self.ai_client.add_passage_if_new(passage)

            pending = None
            answerable = 0
            for state in scoped_groups:
                if state['kind'] == 'skip':
                    continue
                answerable += 1
                if parser.group_submitted(state['element']):
                    continue
                key = parser.group_key(state['element'])
                if key in self._publish_processed_groups:
                    continue
                if key in self._publish_pass_skipped:
                    # 本轮已判过失败，等下一遍再试，先跳过
                    continue
                if state['kind'] == 'upload':
                    print(f"    需要手动上传附件的题目组: {state['type']}")
                    return self._publish_skip_group(
                        key, state['type'], '需要手动上传附件', permanent=True)
                pending = (state, key)
                break

            if pending is None:
                if not answerable:
                    # 纯音频页（P1-3）：整页只有听力材料、没有作答控件，
                    # 平台按「材料自然播放结束」记完成，所以先试着把它播完。
                    outcome = self._publish_audio_only_outcome()
                    if outcome == 'done':
                        return 'done'
                    if outcome == 'pending':
                        print("    纯音频页尚未播完，保留任务待下一轮")
                        return 'no_group'
                    # 这个任务段里一个可自动作答的题目组都没有：纯阅读/讨论说明区，
                    # 平台侧仍算「进行中」。报 done 会把假完成写进任务台，
                    # 所以单独返回 no_group，由上层记成「未完成 + 待人工」。
                    print("    本任务段内没有可自动作答的题目组")
                    return 'no_group'
                return 'done'

            state, key = pending
            outcome = self._publish_answer_group(state['element'], state['type'], key)
            if outcome == 'submitted':
                return 'answered'
            if outcome == 'rejected':
                return 'rejected'
            if outcome == 'skipped':
                return 'skipped'
            return 'error'

    # ---- 题库（用户 m01594）----------------------------------------------
    # 三条要求：先按题库做、题库没有才问模型、题库低分过多就整体退回 AI。
    # 命中判定比「能填上」更严：单元必须对上、答案个数必须与题目结构完全吻合。
    # 宁可多问一次模型，也不要拿半对的答案去提交 —— 提交错一次就是 0 分。
    BANK_MIN_WRONG_RATIO = 0.34   # 拿不到分数时的兜底：一组里错超过三分之一判不可靠
    # 用户 m00162：「连续有 70 分以下的题目 3 次」就回切 AI —— 所以判据是整组得分，
    # 不是「错了几道」。70 分是这个项目里「明显没答好」的既有口径（见 BANK_LOW_SCORE）。
    BANK_RETREAT_SCORE = 70.0
    BANK_GRADE_JS = r"""
        const el = arguments[0];
        if (!el) return null;
        const wrong = el.querySelectorAll('[class*="answer-wrong"], [class*="answer-error"]').length;
        const right = el.querySelectorAll('[class*="answer-right"], [class*="answer-correct"]').length;
        const text = (el.innerText || '').replace(/\s+/g, ' ');
        // 平台换皮时「得分/成绩」可能写成「总分」「本次得分 75 分」，多试几种写法；
        // 拿不到分数时由调用方退回整页分数（_read_task_score），不再直接放弃判分。
        const hit = text.match(/(?:总?得分|成绩|总分|分数)\s*[:：]?\s*(\d{1,3}(?:\.\d+)?)/)
            || text.match(/(\d{1,3}(?:\.\d+)?)\s*分/);
        return [right, wrong, hit ? parseFloat(hit[1]) : -1];
    """

    def _bank_directory(self) -> str:
        """真正读的题库目录：开关关着返回空；目录留空用内置的那份。"""
        if not bool(getattr(self.config, 'answer_bank_enabled', True)):
            return ''
        return answer_bank_mod.resolve_dir(
            BASE_DIR, getattr(self.config, 'answer_bank_dir', '') or '')

    def _ensure_answer_bank(self):
        """按需载入题库目录。关掉、目录不存在、载入失败都返回 None（直接走 AI）。"""
        if self.answer_bank is not None:
            return self.answer_bank
        if self._answer_bank_failed:
            return None
        if not bool(getattr(self.config, 'answer_bank_enabled', True)):
            print("    题库已关闭（设置页开关），全部问 AI")
            self._answer_bank_failed = True
            return None
        directory = self._bank_directory()
        if not directory:
            self._answer_bank_failed = True
            return None
        try:
            bank = answer_bank_mod.load_bank(
                directory,
                book_hint=getattr(self.config, 'answer_bank_book', '') or '',
                logger=lambda text: print(f"    {text}"))
        except Exception as exc:
            print(f"    题库载入失败（{str(exc)[:60]}），本次全部改用 AI")
            self._answer_bank_failed = True
            return None
        if not bank.entries:
            print(f"    题库目录里没有可用答案（{directory}），本次全部改用 AI")
            self._answer_bank_failed = True
            return None
        self.answer_bank = bank
        print(f"    {bank.describe()}")
        return bank

    _COURSE_NAME_ALIASES = ('U校园', '优学院', 'ucampus')

    def _course_name_score(self, name: str) -> int:
        """给候选课程名打分：越像完整书名分越高，认不出教材的返回 0。

        真机踩过的坑（2026-11-27）：扫描时先读到浏览器标签页标题 'U校园'，
        它被当课程名缓存下来先到先得，后面即使页面上出现了完整书名
        '新视野大学英语（第四版）视听说教程3' 也不会被采用，题库于是永远
        认不出教材。所以这里改成「按分数取最好的一条」，而不是先到先得。
        """
        text = str(name or '').strip()
        if not text or text.lower() in self._COURSE_NAME_ALIASES:
            return 0
        score = 0
        if any(kw in text for kw in ('教程', '视听说', '综合', '大学英语')):
            score += 2
        identity = answer_bank_mod.book_identity(text)
        if identity.get('volume') is not None:
            score += 2
        if identity.get('series'):
            score += 1
        return score

    def _bank_course_names(self) -> List[str]:
        """当前课程名的候选池，按「像不像完整书名」降序。

        漏洞 10（用户 m01616）：面包屑只给 '新视野大学英语3'（没有「教程」二字，
        拆不出册号），它分数够高会被当成唯一候选，但 set_course_book 因为册号
        缺失必然返回 False —— 页面明明写得出完整书名，却被这条半截标题挡住，
        资源 id 映射也就永远学不到，成了死循环。所以这里返回整池而不是一条，
        由 _bank_bind_course 挨个试到认得出来为止。
        """
        candidates = []
        tab = self._active_tab or {}
        candidates.append(tab.get('_course_name'))
        candidates.append(getattr(self, '_bank_course_name_cache', ''))
        driver = getattr(self, 'driver', None)
        if driver is not None:
            try:
                candidates.extend(driver.execute_script(scanner_mod.READ_COURSE_NAME_JS) or [])
            except Exception:
                pass
        scored, seen = [], set()
        for item in candidates:
            value = str(item or '').strip()
            if not value or value in seen:
                continue
            score = self._course_name_score(value)
            if score < 2:
                continue
            seen.add(value)
            scored.append((score, value))
        scored.sort(key=lambda pair: -pair[0])
        return [value for _, value in scored]

    def _bank_course_name(self) -> str:
        """当前课程名：候选池里最像书名的那一条；一条都没有返回空。

        认教材用（用户 m00166）：题库目录里可能同时放好几本教材，教程2 与
        教程3 的目录节点完全同构，只靠路径与空数分不出来。读不到返回空，
        _publish_bank_lookup 会据此直接不查题库（宁可问 AI 也不交错答案）。
        """
        names = self._bank_course_names()
        return names[0] if names else ''

    def _bank_current_unit(self):
        """当前单元号：先用扫描结果里的 unit_label，取不到再读页面面包屑。"""
        tab = self._active_tab or {}
        number = answer_bank_mod.unit_number(str(tab.get('unit_label') or ''))
        if number is not None:
            return number
        try:
            label = self._unit_label_from_page()
        except Exception:
            label = ''
        return answer_bank_mod.unit_number(label)

    def _bank_resource_id(self) -> str:
        """当前课程的 courseResourceId（平台上「这门课用哪套资源」的唯一标识）。

        用户 m00162：缓存可以共享，但绝不能串题库。课程名可能带年份 / 班级后缀
        而认不出，资源 id 不会 —— 同一个 id 永远是同一本教材。取不到返回空串。
        """
        cached = getattr(self, '_bank_resource_id_cache', '')
        if cached:
            return cached
        driver = getattr(self, 'driver', None)
        if driver is None:
            return ''
        try:
            url = driver.current_url or ''
        except Exception:
            url = ''
        rid = ''
        try:
            query = parse_qs(urlsplit(url).query)
            rid = str((query.get('courseResourceId') or [''])[0] or '').strip()
        except Exception:
            rid = ''
        if rid:
            self._bank_resource_id_cache = rid
        return rid

    def _bank_book_map(self):
        """resource_id -> 教材 的持久映射；配置组目录下 book_map.json。

        放在配置组目录而不是程序目录：同一台机器开多个配置组时，每组各自认自己
        的教材，但缓存（答案）仍然共享 —— 用户 m00162 要的就是这个组合。
        """
        path = getattr(self, '_bank_book_map_path', '')
        if not path:
            base = os.path.dirname(os.path.abspath(
                str(getattr(self, 'config_path', '') or 'config.json')))
            path = os.path.join(base, answer_bank_mod.BOOK_MAP_NAME)
            self._bank_book_map_path = path
        # 缓存属性必须换个名字（_bank_book_map_cache）：叫 _bank_book_map 会被同名的
        # 本方法遮蔽 —— getattr(self, '_bank_book_map') 拿到的永远是这个绑定方法、
        # 永远不是 None，于是这里返回方法本身，调用方 .lookup() 直接炸。
        cached = getattr(self, '_bank_book_map_cache', None)
        if cached is None:
            cached = answer_bank_mod.BookMap(path)
            self._bank_book_map_cache = cached
        return cached

    def _bank_bind_course(self, bank) -> bool:
        """把题库绑定到本次课程用的那本教材；认不出返回 False（不查题库）。

        两级判定（用户 m00162「一定不要串题库」）：
        1. 平台课程名整串认教材（AnswerBank.set_course_book，要求系列+册号对上）；
        2. 认不出来时用 courseResourceId 查持久映射 —— 上一次在这门课上认成了
           哪本，这次还是那本；资源 id 换了就是换了教材，映射自然失效。

        刻意不再用「配置里手填的书名」当当前课程的证据：那等于用用户的一句话
        盖过平台事实，教程2 的课程只要配置里填着教程2 就永远「认得」，换教材
        也不会失效。手填书名现在只做「限定本」（载入时粗筛），不做身份判定。
        """
        names = self._bank_course_names()
        for name in names:
            # 漏洞 10：候选池按分数降序挨个试。面包屑那条 '新视野大学英语3'
            # 拆不出册号、认不出来，不能因此挡住后面真正的完整书名。
            if not bank.set_course_book(name, '课程名'):
                continue
            raw = (getattr(bank, 'course_book', None) or {}).get('raw', '')
            if raw and getattr(self, '_bank_course_logged', '') != raw:
                self._bank_course_logged = raw
                print(f"    题库认教材：{raw}")
            rid = self._bank_resource_id()
            if rid:
                self._bank_book_map().remember(rid, raw)
            return True
        name = names[0] if names else ''
        rid = self._bank_resource_id()
        if rid:
            remembered = self._bank_book_map().lookup(rid)
            if remembered and bank.set_course_book(remembered, '资源 id'):
                if getattr(self, '_bank_course_logged', '') != remembered:
                    self._bank_course_logged = remembered
                    print(f"    题库认教材（资源 id {rid}）：{remembered}")
                return True
        # 两级都认不出：这门课的教材没进题库，直接走 AI，不要拿别的书去猜
        if name:
            print(f"    题库：课程「{name[:30]}」未收录教材，改用 AI")
        else:
            print("    题库：读不到课程名也没认过资源 id，未收录教材，改用 AI")
        return False

    # ---- 错题记忆（用户 m00162）------------------------------------------
    def _bank_wrong_store(self):
        """配置组目录下的错题签名表；算路径失败就退化成「不记忆」，不影响作答。"""
        store = getattr(self, '_bank_wrong', None)
        if store is not None:
            return store
        # 没传 config_path（离线自检 / 直接 new 出来的 solver）时只用内存版，
        # 别往当前工作目录写 bank_wrong.json。
        raw = str(getattr(self, 'config_path', '') or '')
        try:
            base = os.path.dirname(os.path.abspath(raw)) if raw else ''
        except Exception:
            base = ''
        path = os.path.join(base, answer_bank_mod.WRONG_NAME) if base else ''
        self._bank_wrong = answer_bank_mod.WrongStore(path)
        return self._bank_wrong

    def _bank_questions_signature(self, questions) -> str:
        """题目签名。复用 _generate_questions_signature，保证与预取/翻页判定同一份指纹。"""
        try:
            return self._generate_questions_signature(questions)
        except Exception:
            return ''

    def _bank_record_wrong(self, reason: str) -> None:
        """把刚被判低分的这一组记进错题表（不知道是哪组就什么都不记）。"""
        signature = getattr(self, '_bank_last_signature', '')
        if not signature:
            return
        store = self._bank_wrong_store()
        if store.add(signature, reason):
            # 结论缓存里可能还留着这组题的「命中」，留着会让下一次同题照样用题库
            self._bank_peek_cache = {}
            print(f"    题库：这组题记入错题表（下次同题直接问 AI，共 {len(store)} 组）")

    def _bank_page_texts(self, questions, direction: str = '') -> List[str]:
        """喂给题库做标题词比对的页面文字：题组标题、任务名、前几道题面。"""
        tab = self._active_tab or {}
        texts = [direction or '']
        for key in ('l1_title', 'l2_title', 'section', 'display'):
            value = str(tab.get(key) or '').strip()
            if value:
                texts.append(value)
        for question in questions[:3]:
            texts.append(question.text or '')
        return texts

    def _bank_page_path(self) -> str:
        """当前任务的节点路径（'Taking in / Viewing China / While you view'）。"""
        tab = self._active_tab or {}
        for key in ('section', 'l2_title'):
            value = str(tab.get(key) or '').strip()
            if value and '/' in value:
                return value
        for key in ('section', 'l2_title'):
            value = str(tab.get(key) or '').strip()
            if value:
                return value
        return ''

    def _bank_page_label(self) -> str:
        """当前任务的叶子名（Exercise 1 / News report 1 / Vocabulary）。

        只认 l1_title：display 是拼好的整行，末尾还挂着「已完成 · 计分」，
        切出来的是状态词而不是任务名。
        """
        tab = self._active_tab or {}
        return str(tab.get('l1_title') or '').strip()

    @staticmethod
    def _bank_shapes(questions) -> List[Dict]:
        return [{'type': (q.q_type.name if q.q_type else '').upper(),
                 'blanks': q.answer_count or 1} for q in questions]

    def _publish_bank_lookup(self, questions, group_type: str,
                             direction: str = '') -> str:
        """查题库，命中就返回模型格式的答案串；查不到返回空交给 AI。"""
        bank = self._ensure_answer_bank()
        if bank is None or self._answer_bank_disabled:
            return ''
        # 漏洞 3（用户 m01616）：录音题（RECORD / 口语）在题库里本来就没有答案
        # —— 平台那两个任务是现场录音，题库收录的是「原文/参考稿」，拿去当答案
        # 只会被判错。这里直接不用题库，避免白查一趟还撞上错答案。
        bankless = (QuestionType.RECORD, QuestionType.MY_VOICE_TEXT,
                    QuestionType.EVALUATION)
        if questions and all(q.q_type in bankless for q in questions):
            self.answer_bank_stats['miss'] += 1
            return ''
        # 先认教材（用户 m00166）：题库目录里可能同时放着好几本，教程2 与教程3
        # 的目录节点完全同构，只靠路径和空数分不出来。认不出就不查题库。
        if not self._bank_bind_course(bank):
            self.answer_bank_stats['miss'] += 1
            return ''
        unit_no = self._bank_current_unit()
        if unit_no is None:
            self.answer_bank_stats['miss'] += 1
            print("    题库：认不出当前单元号，改用 AI")
            return ''
        texts = self._bank_page_texts(questions, direction)
        exercise_no = self._bank_exercise_no(direction)
        shapes = self._bank_shapes(questions)
        # 3.9.61：命中改按课程目录节点路径逐段对齐（用户 m00045）。
        # 课程目录本身就是一棵路径树（Taking in / Viewing China / While you view），
        # 题库重排后同构，所以把整条路径和叶子任务名一起交给题库逐段对齐。
        page_path = self._bank_page_path()
        page_label = self._bank_page_label()
        # 错题记忆（用户 m00162）：这组题以前用题库作答被判过低分吗？判过就直接问 AI，
        # 不让同一道错题被同一份题库答案再答一次。
        signature = self._bank_questions_signature(questions)
        if signature and signature in self._bank_wrong_store():
            self.answer_bank_stats['miss'] += 1
            print("    题库：这组题以前用题库答错过，本次改用 AI")
            return ''
        self._bank_last_signature = signature
        candidates = bank.candidates(unit_no, texts, exercise_no=exercise_no,
                                     page_path=page_path, page_label=page_label)
        if not candidates and exercise_no is not None:
            # 平台的小节编号和题库里的 Exercise 号不一定对得上，退一步不带号再找
            candidates = bank.candidates(unit_no, texts,
                                         page_path=page_path, page_label=page_label)
        usable = []
        for entry in candidates:
            response = bank.build_response(shapes, entry)
            if response:
                usable.append((entry, response))
        if not usable:
            self.answer_bank_stats['miss'] += 1
            print(f"    题库：Unit {unit_no} 没有对得上的答案，改用 AI")
            return ''
        if len(usable) > 1:
            # 题库里同一块答案常被重排/重复收录（同一段答案出现两次），
            # 这种「多条候选但答案一字不差」的情况根本不算歧义，直接采纳。
            answers = {response for _, response in usable}
            if len(answers) == 1:
                entry, response = usable[0]
                self.answer_bank_stats['hit'] += 1
                print(f"    题库命中：{entry.location}（{len(usable)} 条同答案候选）")
                return response
            # 答案不一样才是真的区分度不够，交给模型更保险
            self.answer_bank_stats['miss'] += 1
            print(f"    题库：Unit {unit_no} 有 {len(usable)} 条候选都对得上，改用 AI")
            return ''
        entry, response = usable[0]
        self.answer_bank_stats['hit'] += 1
        print(f"    题库命中：{entry.location}")
        return response

    def _bank_exercise_no(self, direction: str = ''):
        """这一组是第几个 Exercise。

        course-v2 的题号常常只出现在任务标题里（tab['l1_title'] == 'Exercise 1'），
        页面的 directions 反而不带号 —— 只从 directions 找的话，同一单元里
        Exercise 1 / 2 / 3 的标题词完全一样，积分打平就被判成「多候选→放弃」，
        看起来就像题库没生效。
        """
        # 漏洞 7（用户 m01616）：只认 'exercise N' 时，平台的 News report 1/2、
        # Conversation、Passage、Lecture、Unit test 全都拿不到号，于是这些任务
        # 只能靠路径 + 叶子名硬碰（教程2 有 43 条、教程3 有 42 条属于这类）。
        # 这里把「任务名 + 编号」的几种常见写法一起收进来。
        pattern = (r'(?:exercise|news\s*report|conversation|passage|lecture|'
                   r'unit\s*test|role-?play|discussion)\s*(\d+)')
        match = re.search(pattern, direction or '', re.I)
        if match:
            return int(match.group(1))
        tab = self._active_tab or {}
        for key in ('l1_title', 'l2_title', 'section', 'display'):
            text = str(tab.get(key) or '')
            if not text:
                continue
            match = re.search(pattern, text, re.I)
            if match:
                return int(match.group(1))
        return None

    def _bank_lookup_legacy(self, questions, directions: str = '') -> str:
        """course-v2 逐页作答也查一次题库（用户 m02316）。

        3.9.57 只把题库接在 course-v3 的 _publish_answer_group 上，而平台现在
        大量页面还是 course-v2（_explorationpc_default），走的是
        _process_current_tab_content 里那条逐页循环 —— 那里从来没查过题库，
        所以日志里一行「题库」都不会出现。这里给它接上，命中就用题库答案，
        查不到再问模型，行为与 course-v3 一致。

        同一组题在一页里会被问两遍（预取起跑前一次、主线程作答前一次，用户
        m02469），第二次直接复用第一次的结论：题库是本地文件，两次不可能不同，
        重跑一遍 candidates/build_response 只是白费时间。
        """
        key = self._bank_peek_key(questions, directions)
        cache = getattr(self, '_bank_peek_cache', None)
        if key and cache and cache.get('key') == key:
            return cache.get('response') or ''
        try:
            response = self._publish_bank_lookup(questions, '', directions)
        except Exception as exc:
            print(f"    题库查询异常（改用 AI）: {str(exc)[:60]}")
            return ''
        if key:
            # 只缓存正常结论；异常不缓存，免得一次偶发错误把整页都推给 AI
            self._bank_peek_cache = {'key': key, 'response': response or ''}
        return response or ''

    def _bank_peek_key(self, questions, direction: str = '') -> str:
        """题库查询结论的缓存键：题目签名 + directions + 当前任务名 + 单元。

        带上任务名和单元，翻页/换单元后自然失效；签名本身已经涵盖题干与题型，
        所以同页里同一组题第二次来问必然命中。
        """
        if not questions:
            return ''
        try:
            signature = self._bank_questions_signature(questions)
        except Exception:
            return ''
        if not signature:
            return ''
        tab = self._active_tab or {}
        return '|'.join([signature, direction or '', self._bank_page_path(),
                         self._bank_page_label(), str(tab.get('unit_label') or '')])

    def _bank_prefetch_hit(self, candidates, directions: str = '') -> bool:
        """这组题题库能不能答？能答就返回 True，叫调用方别再问模型。

        用户 m02469：预取线程原来是「有音视频就起」，题库命不命中都要跑一趟，
        命中后只能 cancel 掉结果、请求早发出去了，日志里「题库命中」和
        「【返回】AI 已返回」并排出现。预取起跑时题目已经解析完了，这里花
        一次本地查询就能省掉整个请求。
        """
        if not candidates:
            return False
        try:
            response = self._bank_lookup_legacy(candidates, directions)
        except Exception:
            return False
        if response:
            print("    题库能答这组题，跳过 AI 预取（不再发请求）")
            return True
        return False

    def _bank_check_grade_body(self) -> None:
        """course-v2 提交后按整页批改标记判题库靠不靠得住。

        没有单个「题目组」容器可用，就把整个 body 当范围统计对错：错的比例
        超过阈值就记一次，连续两次把题库整体退回 AI。
        """
        driver = getattr(self, 'driver', None)
        if driver is None:
            return
        try:
            body = driver.find_element(By.TAG_NAME, 'body')
            stats = driver.execute_script(self.BANK_GRADE_JS, body)
        except Exception:
            return
        if not stats:
            stats = [0, 0, -1]
        try:
            right, wrong, score = int(stats[0]), int(stats[1]), float(stats[2])
        except Exception:
            return
        # 判分双源（用户 m01616）：BANK_GRADE_JS 认的是 answer-right/answer-wrong
        # 这类类名，平台换皮就一个都匹配不到，score 恒为 -1 -> 判定直接返回，
        # 「连续 3 次 <70 回切」永远触发不了。这里退回整页分数读取补一刀。
        if score < 0:
            page_score = self._read_task_score()
            if page_score is not None:
                score = float(page_score)
                print(f"    题库批改：页面没给对错标记，改用整页分数 {score:g}")
        self._bank_judge_grade(right, wrong, score, '本页')

    def _publish_fill_from_response(self, questions, ai_response: str) -> int:
        """按一条作答文本填满整组，返回填上的题数；-1 表示环境级中断。

        题库与 AI 共用这一条路径，所以题库答案的消费方式和模型输出完全一致，
        不会出现「题库走一套、AI 走另一套」的两份逻辑。
        """
        filled = 0
        blank_offset = 0
        for question in questions:
            if self._should_stop() or not self._publish_group_in_scope(question.group):
                return -1
            answer = self._publish_answer_text(question, ai_response, blank_offset)
            if question.q_type == QuestionType.FILL_IN:
                answer = self._normalize_fill_answer_capitalization(question, answer)
            if answer and self.publish_executor.execute(question, answer):
                filled += 1
            if question.q_type in (QuestionType.FILL_IN, QuestionType.DROPDOWN_SELECT):
                blank_offset += question.answer_count or 1
        return filled

    def _bank_check_grade(self, group) -> None:
        """题库作答的组提交后看批改结果：错得多记一次，连续错就整体退回 AI。"""
        try:
            stats = self.driver.execute_script(self.BANK_GRADE_JS, group)
        except Exception:
            stats = None
        if not stats:
            stats = [0, 0, -1]
        try:
            right, wrong, score = int(stats[0]), int(stats[1]), float(stats[2])
        except Exception:
            return
        # 同 _bank_check_grade_body：拿不到组内分数时用整页分数兜底
        if score < 0:
            page_score = self._read_task_score()
            if page_score is not None:
                score = float(page_score)
        self._bank_judge_grade(right, wrong, score, '本组')

    def _bank_judge_grade(self, right: int, wrong: int, score: float, scope: str) -> None:
        """一次判分该不该记 strike —— 一组（一页）只判一次。

        用户 m00162 的口径是「连续 3 次出现 70 分以下的题目」：主判据是整组得分。
        拿不到得分（平台没渲染分数）时才退回「错得太多」这个替代指标，两者不叠加
        —— 之前两个条件都满足会记两次 strike，3 次就变成 2 组回切，比用户要的紧。
        """
        total = right + wrong
        if not total and score < 0:
            return
        if total:
            print(f"    题库作答批改：对 {right} 错 {wrong}")
        if score >= 0:
            print(f"    题库作答得分 {score:g}")
        if score >= 0:
            bad = score < self.BANK_RETREAT_SCORE
        else:
            bad = bool(total) and wrong / float(total) >= self.BANK_MIN_WRONG_RATIO
        if not bad:
            if total and not wrong:
                self._bank_reset_strikes()
            return
        detail = f'{scope}对 {right} 错 {wrong}'
        if score >= 0:
            detail += f'，得分 {score:g}（低于 {self.BANK_RETREAT_SCORE:g}）'
        self._bank_record_wrong(detail)
        self._bank_strike(detail)

    def _bank_strike(self, reason: str) -> None:
        limit = int(getattr(self.config, 'answer_bank_low_score_limit', 3) or 0)
        self._answer_bank_strikes += 1
        self.answer_bank_stats['strike'] = self._answer_bank_strikes
        if limit <= 0:
            return
        if self._answer_bank_strikes < limit:
            print(f"    题库低分累计 {self._answer_bank_strikes}/{limit}（{reason}）")
            return
        self._bank_disable(reason)

    def _bank_reset_strikes(self) -> None:
        if self._answer_bank_strikes:
            print("    题库作答全对，低分计数清零")
        self._answer_bank_strikes = 0

    def _bank_disable(self, reason: str) -> None:
        if self._answer_bank_disabled:
            return
        self._answer_bank_disabled = reason
        print(f"    题库答案不可靠（{reason}），本次运行剩下的题目全部改用 AI")

    def _bank_summary_line(self) -> str:
        stats = self.answer_bank_stats
        if not (stats['hit'] or stats['miss']):
            return ''
        line = f"题库命中 {stats['hit']} 组，未命中 {stats['miss']} 组"
        if self._answer_bank_disabled:
            line += f"；已退回 AI（{self._answer_bank_disabled}）"
        return line

    def _publish_answer_group(self, group, group_type: str, key: str,
                              allow_bank: bool = True):
        """作答并提交一个题目组（调用前需已在内容 iframe 内）。

        返回 'submitted' / 'skipped' / 'rejected' / False。
        'skipped' 表示这一组做不了（题型不支持、渲染缺失、填不满等），
        跳过它继续后面的组，不要让整批任务陪葬。
        False 只留给环境级问题（iframe 进不去、会话已坏）。
        """
        parser = self.publish_parser
        if not self._publish_group_in_scope(group):
            print("    题目组不在当前勾选任务内，跳过该组")
            return self._publish_skip_group(key, group_type, '题目组不在当前任务范围内',
                                            permanent=True)
        if not self.publish_executor.reveal_group(group, self.stop_requested):
            print("    未能展开题目所在的折叠面板，跳过该组")
            return self._publish_skip_group(key, group_type, '折叠面板无法展开')
        try:
            self.driver.execute_script(
                SCROLL_CENTER_NEAREST_JS, group)
        except Exception:
            pass
        time.sleep(0.4)

        # 播放器是懒渲染：没滚到可视区时组内只有占位 DOM（innerText 为空）。
        # 必须先等它真正挂载，否则会对着空组填答案、提交也等不到已批改状态。
        if not self._publish_wait_group_rendered(group):
            print("    题目组滚动后仍未渲染，跳过该组（稍后重试）")
            return self._publish_skip_group(key, group_type, '题目组未渲染')

        direction = parser.group_direction(group)
        unsupported_before = len(parser.unsupported)
        questions = parser.parse_group(group, group_type, 1)
        if questions:
            self._last_question_types.update(q.q_type for q in questions)
        if len(parser.unsupported) > unsupported_before:
            print(f"    暂不支持自动作答的题型: {parser.unsupported[-1]}")

        print(f"\n    题目组 {group_type}：{len(questions)} 道题")
        if not questions:
            print("    该题目组没有可解析的题目，跳过")
            return self._publish_skip_group(key, group_type, '没有可解析的题目', permanent=True)
        nodes = parser._question_nodes(group)
        if nodes and len(questions) != len(nodes):
            print("    本组有小题未能解析，跳过该组")
            return self._publish_skip_group(key, group_type, '组内小题未能全部解析')

        if not self._publish_prepare_media(group):
            print("    题目组媒体预处理失败，跳过该组")
            return self._publish_skip_group(key, group_type, '媒体预处理失败')
        filled = 0
        bank_used = False
        if all(question.q_type == QuestionType.EVALUATION for question in questions):
            # 单元自评没有对错，平台按「已评分」记完成。固定满星，不问模型：
            # 问一次只会多花一轮 token，还可能拿到不满星的答案。
            for question in questions:
                if self._should_stop() or not self._publish_group_in_scope(group):
                    return False
                if self.publish_executor.execute(question, ''):
                    filled += 1
                else:
                    print(f"    第 {question.number} 个自评项未点满")
        elif all(question.q_type == QuestionType.RECORD for question in questions):
            for question in questions:
                if self._should_stop() or not self._publish_group_in_scope(group):
                    return False
                if not self._publish_select_record_question(group, question):
                    print("    无法切换到口语小题，跳过该组")
                    return self._publish_skip_group(key, group_type, '口语小题无法切换')
                if self.publish_executor.publish_record_uploaded(question):
                    print("    本题已有上传录音，保留现有结果")
                    filled += 1
                    continue
                answer = ''
                if question.needs_speech_script:
                    prompt = self.prompt_builder.build_speaking_script(question, direction)
                    answer = self.ai_client.ask(prompt, stop_requested=self.stop_requested)
                    if not answer or self._should_stop():
                        print("    AI 未返回口语稿，跳过该组")
                        return self._publish_skip_group(key, group_type, 'AI 未返回口语稿')
                if self.publish_executor.execute(question, answer):
                    filled += 1
        else:
            # 先问题库：命中就照抄，没命中（或已判题库不可靠）才问模型。
            bank_response = (self._publish_bank_lookup(questions, group_type, direction)
                             if allow_bank else '')
            if bank_response:
                filled = self._publish_fill_from_response(questions, bank_response)
                if filled < 0:
                    return False
                bank_used = filled > 0
                if filled != len(questions):
                    # 题目结构对上了但页面填不进去，多半是这组 DOM 与题库错位，
                    # 别硬凑半组答案，直接退回 AI 重填。
                    print(f"    题库答案只填上 {filled}/{len(questions)} 题，改用 AI 重填")
                    filled = 0
                    bank_used = False
            if not bank_used:
                prompt = self.prompt_builder.build(questions, direction)
                prompt += self._publish_fill_format_hint(questions)
                if group_type == 'fill_blanks_dropdown_group':
                    prompt += self._publish_dropdown_options_prompt(questions)
                ai_response = self.ai_client.ask(
                    prompt, stop_requested=self.stop_requested,
                    images=self.prompt_builder.sorting_images(questions))
                if self._should_stop():
                    return False
                if not ai_response:
                    print("    AI 未返回答案，跳过该组")
                    return self._publish_skip_group(key, group_type, 'AI 未返回答案')
                filled = self._publish_fill_from_response(questions, ai_response)
                if filled < 0:
                    return False
        print(f"    本组填写 {filled}/{len(questions)} 题")

        if filled != len(questions):
            print(f"    本组未完整填写（{filled}/{len(questions)}），整组跳过以免留下半成品")
            return self._publish_skip_group(
                key, group_type, f'填写 {filled}/{len(questions)} 题')

        if self._should_stop():
            return False

        # 提交前退出内容层：切单元后「本单元学习规则」弹窗可能再次出现，
        # 它会挡住提交按钮（它在外壳层，只有真实鼠标点击才有效）。
        PublishPlayer.reset(self.driver)
        popup_closed = self.publish_executor.dismiss_rules_popup()
        if popup_closed:
            print("    提交前已关闭「本单元学习规则」弹窗")

        bank_retry = False
        with PublishFrameContext(self.driver) as submit_context:
            if not submit_context.entered:
                print("    提交前未能重新进入内容 iframe")
                return False
            submit_group = group
            if popup_closed:
                # 关弹窗会重排外壳 DOM，重新定位一次更稳；定位不到就沿用原元素
                relocated = self._publish_find_group_by_key(key)
                if relocated is not None:
                    submit_group = relocated
            if not self._publish_wait_group_rendered(submit_group, timeout=6):
                print("    提交前题目组未渲染，跳过该组")
                return self._publish_skip_group(key, group_type, '提交前题目组未渲染')
            if not self._publish_group_in_scope(submit_group):
                print("    提交前任务边界校验失败，不提交")
                return False
            button = self.publish_executor.find_submit_button(submit_group)
            print(f"    提交按钮状态: text={PublishPlayer.button_text(button)!r} "
                  f"displayed={button.is_displayed() if button is not None else None}")
            submitted_before = self._publish_submitted_count()
            group_index = self._publish_group_index(key)
            if self._should_stop():
                return False
            submitted_ok = self.publish_executor.submit(
                submit_group,
                timeout=30.0,
                resolver=lambda: (self._publish_find_group_by_key(key)
                                  or self._publish_group_at(group_index)))
            if not submitted_ok:
                rejection = getattr(self.publish_executor, 'last_rejection', '')
                if rejection:
                    if bank_used and allow_bank:
                        # 题库答案被平台判为正确率不足：这是「题库不可靠」最硬的信号，
                        # 该组还没提交成功，退出 iframe 后用 AI 重做一次。
                        bank_retry = True
                    else:
                        print(f"    平台拒绝提交（{rejection}），该组保持未提交状态并继续后面题目")
                        # 正确率不足说明答案本身有问题，重试同样答不对，直接转待办
                        return self._publish_skip_group(
                            key, group_type, f'平台拒绝提交（{rejection}）', permanent=True)
                # 批改后组 id/key 可能变化，用「已批改组数量是否增加」兜底确认
                if self._publish_submitted_count() > submitted_before:
                    print("    已批改题目组数量增加，判定提交成功")
                    submitted_ok = True
            if not submitted_ok:
                # 主观题批改后播放器可能重载内容（iframe 文档换了），
                # 旧元素全部失效，这里退出重进后再确认一次。
                submitted_ok = self._publish_confirm_graded_after_reload(group_index, key)
                if submitted_ok:
                    print("    重新进入播放器后确认已批改")
            if not submitted_ok:
                print("    提交失败或未进入已批改状态，跳过该组")
                return self._publish_skip_group(key, group_type, '提交未确认成功')
            if bank_used:
                self._bank_check_grade(submit_group)

        if bank_retry:
            print("    题库答案被平台判为正确率不足，本次运行改用 AI 重做本组")
            self._bank_strike('平台拒绝提交')
            return self._publish_answer_group(group, group_type, key, allow_bank=False)

        self._publish_processed_groups.add(key)
        print("    本组已提交")
        return 'submitted'

    def _publish_confirm_graded_after_reload(self, index: int, key: str) -> bool:
        """退出并重新进入内容 iframe，再确认该组是否已批改。"""
        PublishPlayer.reset(self.driver)
        with PublishFrameContext(self.driver) as context:
            if not context.entered:
                return False
            fresh = self._publish_find_group_by_key(key) or self._publish_group_at(index)
            if fresh is None or not self._publish_group_in_scope(fresh):
                return False
            if self.publish_parser.group_submitted(fresh):
                return True
            try:
                text = fresh.text or ''
            except Exception:
                text = ''
            return '得分' in text and '重新作答' in text

    def _publish_find_group_by_key(self, key: str):
        parser = self.publish_parser
        for state in self._publish_scoped_groups(parser.collect_groups()):
            if parser.group_key(state['element']) == key:
                return state['element']
        return None

    def _publish_group_index(self, key: str) -> int:
        """题目组在当前页的顺序下标；批改后组 id 会变，用下标做兜底定位。"""
        parser = self.publish_parser
        try:
            for index, state in enumerate(parser.collect_groups()):
                if parser.group_key(state['element']) == key:
                    return index
        except Exception:
            pass
        return -1

    def _publish_group_at(self, index: int):
        if index < 0:
            return None
        try:
            groups = self.publish_parser.collect_groups()
        except Exception:
            return None
        if 0 <= index < len(groups):
            return groups[index]['element']
        return None

    def _publish_submitted_count(self) -> int:
        """当前页已批改（按钮为「重新作答」）的题目组数量。"""
        parser = self.publish_parser
        try:
            groups = self._publish_scoped_groups(parser.collect_groups())
        except Exception:
            return 0
        count = 0
        for state in groups:
            try:
                if parser.group_submitted(state['element']):
                    count += 1
            except Exception:
                continue
        return count

    def _publish_select_record_question(self, group, question: Question) -> bool:
        """按当前可见小题的位置操作上一题/下一题，不跨越题组。"""
        nodes = self.publish_parser._question_nodes(group)
        target = question.element.get_attribute('data-question-id')
        for _ in range(len(nodes) + 1):
            if self._should_stop():
                return False
            visible = [i for i, node in enumerate(nodes) if node.is_displayed()]
            desired = next((i for i, node in enumerate(nodes)
                            if node.get_attribute('data-question-id') == target), -1)
            if desired < 0:
                return False
            if desired in visible:
                return True
            if len(visible) != 1:
                return False
            label = '下一个' if visible[0] < desired else '上一个'
            buttons = group.find_elements(By.CSS_SELECTOR, '[class*="q-oral-header_handle-btn"]')
            button = next((item for item in buttons
                           if label in (item.text or '') and
                           'disabled' not in (item.get_attribute('class') or '').lower()), None)
            if not button or not WebDriverHelper.safe_click(self.driver, button):
                return False
            if self.stop_requested.wait(0.3):
                return False
        return False

    def _publish_audio_only_outcome(self) -> str:
        """纯音频页（P1-3）：把本任务范围内的音频真播一遍，全播完才算完成。

        返回 done / pending / none：
        - none    范围内没有音频，这页不是纯音频页，交回原判定；
        - done    范围内每段都自然播完，平台会按播放进度记完成；
        - pending 还有没播完的（报错 / 停滞 / 被停止），保留任务下一轮再试。
        """
        scope = getattr(self, '_publish_scope', None)
        if scope is None:
            return 'none'
        # 调用前已在内容 iframe 内（_publish_process_next_group），这里不再切帧：
        # 再套一层上下文会先退回顶层文档，把外面的 iframe 现场弄丢。
        try:
            audios = self.driver.execute_script(
                audio_page.AUDIO_SCOPE_JS, scope.document_url,
                scope.start_anchor, scope.end_anchor, scope.block_only)
        except Exception as exc:
            print(f"    纯音频页检测失败：{str(exc)[:60]}")
            return 'none'
        if audios is None:
            # 文档或边界已变：一段都不播，也不改判，交给上层按未完成处理
            print("    纯音频页检测：当前任务文档或边界已变化，不播放")
            return 'pending'
        if not audios:
            return 'none'
        print(f"    纯音频页：范围内 {len(audios)} 段音频，播放至自然结束")
        finished = 0
        for index, audio in enumerate(audios, 1):
            if self._should_stop():
                return 'pending'
            try:
                src = audio.get_attribute('src') or ''
            except Exception:
                src = ''
            key = audio_page.media_key(src, index)
            if key in self._publish_audio_played:
                finished += 1
                continue
            if self._publish_play_audio(audio, index, len(audios)):
                self._publish_audio_played.add(key)
                finished += 1
        if audio_page.audio_outcome(len(audios), finished) == 'done':
            print(f"    纯音频页：{finished}/{len(audios)} 段已播完，本任务完成")
            return 'done'
        print(f"    纯音频页：只播完 {finished}/{len(audios)} 段，保留任务待重试")
        self._publish_audio_pending = True
        return 'pending'

    def _publish_play_audio(self, audio, index: int, total: int) -> bool:
        """播一段音频直到自然结束。只有 ended 才算播完，暂停/报错都不算。"""
        try:
            duration = self.driver.execute_script(
                'return arguments[0].duration || 0;', audio) or 0
        except Exception:
            duration = 0
        budget, stall = audio_page.play_script(duration)
        print(f"      [{index}/{total}] 时长 {float(duration):.1f} 秒，"
              f"预算 {budget:.0f} 秒")
        try:
            self.driver.execute_script(audio_page.PLAY_AUDIO_JS, audio, False)
        except Exception as exc:
            print(f"      音频播放失败: {str(exc)[:60]}")
            return False
        deadline = time.monotonic() + budget
        last_time = 0.0
        progress_at = time.monotonic()
        finished = False
        try:
            while time.monotonic() < deadline:
                if self._should_stop():
                    return False
                state = self.driver.execute_script(
                    audio_page.AUDIO_STATE_JS, audio) or {}
                if audio_page.is_failed(state):
                    print("      音频播放报错，保留任务待重试")
                    return False
                if audio_page.is_finished(state):
                    finished = True
                    print(f"      第 {index} 段已自然播完"
                          f"（{float(state.get('time') or 0):.1f} 秒）")
                    break
                current = float(state.get('time') or 0)
                if current > last_time + 0.2:
                    last_time = current
                    progress_at = time.monotonic()
                elif time.monotonic() - progress_at > stall:
                    print("      音频播放停滞，保留任务待重试")
                    return False
                if self.stop_requested.wait(0.25):
                    return False
        finally:
            try:
                self.driver.execute_script('arguments[0].pause();', audio)
            except Exception:
                pass
        return finished

    def _publish_prepare_media(self, group) -> bool:
        """只处理当前题组中的音视频材料，转写成功后才允许作答。"""
        if self._should_stop():
            return False
        # 上一个题组的转写线程若还在跑（上一组播完但提交失败等情况），先等它收尾：
        # whisper 是本地 CPU 重活，两个线程同时跑只会互相拖慢，收益为负。
        pending = getattr(self, '_pending_transcribe', None)
        if pending is not None:
            pending.wait(timeout=60.0)
            self._pending_transcribe = None
        wrappers = group.find_elements(
            By.CSS_SELECTOR,
            '[data-lexical-node-type="insert-audio"], [data-lexical-node-type="insert-video"]')
        for wrapper in wrappers:
            kind = wrapper.get_attribute('data-lexical-node-type') or ''
            is_video = kind == 'insert-video'
            media = wrapper.find_elements(By.TAG_NAME, 'video' if is_video else 'audio')
            if not media:
                print("    音视频播放器未加载，不提交")
                return False
            url = (wrapper.get_attribute('data-video-url') if is_video
                   else media[0].get_attribute('src')) or ''
            if urlsplit(url).scheme not in ('http', 'https'):
                print("    未找到可下载的音视频材料，不提交")
                return False
            # P1-9：转写与播放并行。原来先播满三秒、再串行转写，两段白等
            # 叠在一起；转写只走网络和本地 CPU，不碰 Selenium，可以先起线程。
            transcription = BackgroundTranscribe(
                self.video_handler.transcriber, url.split('#')[0], language='en')
            self._pending_transcribe = transcription
            if not self.publish_executor.play_material(media[0]):
                print("    未能确认音视频播放，不提交")
                return False
            transcript = transcription.wait()
            self._pending_transcribe = None
            if not (transcript or '').strip() or self._should_stop():
                print("    音视频转写失败，不提交")
                return False
            if is_video:
                self.ai_client.add_video_transcript_if_new(transcript)
            else:
                self.ai_client.add_audio_transcript_if_new(transcript)
        return not self._should_stop()

    def _publish_dropdown_options_prompt(self, questions: List[Question]) -> str:
        """下拉填空：尽力抓取每个空位的候选列表，供模型按原样选择。"""
        if not questions:
            return ''
        lines = []
        offset = 0
        for question in questions:
            blanks = self.publish_executor._dropdown_blanks(question)
            for index, blank in enumerate(blanks, offset + 1):
                try:
                    options = self.publish_executor.collect_dropdown_options(blank)
                except Exception:
                    options = []
                print(f"    空{index} 候选抓取: {len(options)} 个")
                if options:
                    lines.append(f"   空{index} 候选: {' / '.join(options)}")
            offset += question.answer_count or len(blanks) or 1
        if not lines:
            return ''
        return ("\n【空位候选】每个空只能从下列候选中选择，尽量按原样（含大小写）作答：\n"
                + "\n".join(lines) + "\n")

    def _publish_fill_format_hint(self, questions: List[Question]) -> str:
        """一个题目组里有多道填空时，要求按整组空号连续编号，避免题号/空号混在一起。"""
        fill_questions = [q for q in questions
                          if q.q_type in (QuestionType.FILL_IN, QuestionType.DROPDOWN_SELECT)]
        total_blanks = sum(q.answer_count or 1 for q in fill_questions)
        if len(fill_questions) < 2 or total_blanks < 2:
            return ''
        ranges = []
        offset = 0
        for question in fill_questions:
            count = question.answer_count or 1
            ranges.append(f"小题{question.number} 的局部空号 1..{count} 对应整组空号 "
                          f"{offset + 1}..{offset + count}")
            offset += count
        return (
            "\n【本题组格式】\n"
            f"本题目组共 {len(fill_questions)} 道小题、{total_blanks} 个空，"
            f"请按空号 1..{total_blanks} 连续编号作答，"
            "不要按小题再分组，也不要在答案里加括号或额外题号，"
            "例如：1.answer1 2.answer2 3.answer3\n"
            + '\n'.join(ranges) + '\n'
        )

    def _publish_wait_group_rendered(self, group, timeout: float = 12.0) -> bool:
        """等题目组真正渲染：innerText 非空即视为已挂载。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._should_stop():
                return False
            try:
                length = self.driver.execute_script(
                    "return arguments[0] ? (arguments[0].innerText || '').length : 0;", group)
            except Exception:
                length = 0
            if length:
                return True
            if self.stop_requested.wait(0.5):
                return False
        return False

    def _publish_answer_text(self, question: Question, ai_response: str,
                             blank_offset: int = 0) -> str:
        if question.q_type in (QuestionType.SINGLE_CHOICE, QuestionType.MULTIPLE_CHOICE,
                               QuestionType.TRUE_FALSE):
            return self._extract_single_answer(ai_response, question.number)
        if question.q_type == QuestionType.LINK_MATCH:
            # 收紧为 {提示序号}.{选项字母}，解释文字里的残留交给 _parse_link_answer 去重
            pairs = re.findall(r'(?<![\d.])(\d{1,2})\s*[.\-:：)）]\s*([A-Za-z])(?![A-Za-z])',
                               ai_response or '')
            return ' '.join(f'{n}.{letter}' for n, letter in pairs)
        if question.q_type == QuestionType.EVALUATION:
            # 自评题的「答案」是星级档位，不来自模型输出
            return str(self.publish_executor.EVALUATION_STARS)
        answer = ai_response
        if question.q_type in (QuestionType.FILL_IN, QuestionType.DROPDOWN_SELECT):
            answer = self._sanitize_fill_answer(answer)
            if blank_offset:
                return self._shift_blank_answer(answer, blank_offset,
                                                question.answer_count or 1)
        return answer

    @staticmethod
    def _sanitize_fill_answer(answer: str) -> str:
        """去掉「1. (1) Iraq」这种题号后紧跟空号括号的重复编号。"""
        cleaned = re.sub(r'(?<=\d\.)\s*\(\s*\d+\s*\)', ' ', answer or '')
        return re.sub(r'[ \t]+', ' ', cleaned).strip()

    def _normalize_fill_answer_capitalization(self, question: Question, answer: str) -> str:
        """句首空自动补首字母大写（平台按正确率判分，大小写也算分）。"""
        count = question.answer_count or 1
        values = AnswerExecutor._parse_banked_answer(answer, count)
        if not values or not any(values):
            return answer
        values = self._capitalize_sentence_initial_answers(question.text, values)
        return ' '.join(f'{index + 1}.{value}'
                        for index, value in enumerate(values) if value)

    @staticmethod
    def _capitalize_sentence_initial_answers(text: str, values: List[str]) -> List[str]:
        result = []
        for index, value in enumerate(values, 1):
            marker = f'({index})'
            position = (text or '').find(marker)
            needs_capital = position == 0
            if position < 0:
                result.append(value)
                continue
            if not needs_capital:
                prefix = text[:position].rstrip()
                needs_capital = (not prefix) or prefix[-1] in '.!?;:。！？；：'
            if needs_capital and value and value[0].isalpha():
                value = value[0].upper() + value[1:]
            result.append(value)
        return result

    @staticmethod
    def _shift_blank_answer(answer: str, offset: int, count: int) -> str:
        """同组多道填空题：把第 offset+1..offset+count 个空映射回 1..count。

        course-v3 的题目组里可能有多道填空，AI 一次给的是整组空号；
        每道题只能拿自己那一段，否则第二题会重复第一题的答案。
        """
        parsed = AnswerExecutor._parse_banked_answer(answer, offset + count)
        values = parsed[offset:offset + count]
        return ' '.join(f'{index + 1}.{value}'
                        for index, value in enumerate(values) if value)

    def _publish_current_url(self) -> str:
        try:
            return self.driver.current_url or ''
        except Exception:
            return ''

    def _extract_single_answer(self, ai_response: str, question_number: int) -> str:
        # 选择题：最后一道题后面常跟一段「答案依据」，按题号切分会把它一起吞进去
        ai_response = AnswerExecutor._truncate_explanation(ai_response)
        answer = AnswerExecutor._extract_answer_by_number(ai_response, question_number)
        if answer:
            return answer
        if re.search(AnswerExecutor.NUMBER_PREFIX_PATTERN, ai_response, re.IGNORECASE):
            return ""
        lines = [l.strip() for l in ai_response.split('\n') if l.strip()]
        if 1 <= question_number <= len(lines):
            return lines[question_number - 1]
        return ""

    def _generate_questions_signature(self, questions: List[Question]) -> str:
        if not questions:
            return "empty"

        # 录音题的题干开头常是整任务共用的 directions，只取前 30 字会让相邻两题
        # 签名撞在一起：翻页后被判成「内容没变」，于是当作末页收工，剩下的录音题
        # 静默漏做且任务仍标已完成。这里对录音/口语题用完整题干，其余题型保持截断。
        progress = ""
        if any(q.q_type == QuestionType.RECORD for q in questions):
            progress = self._record_page_progress()

        parts = []
        for q in questions:
            q_type = q.q_type.name if q.q_type else "UNKNOWN"
            if q.q_type in (QuestionType.RECORD, QuestionType.MY_VOICE_TEXT):
                text_preview = self._stable_record_stem(q)
            else:
                text_preview = q.text[:30] if q.text else ""
            option_preview = "|".join(opt.text[:30] for opt in q.options[:4])
            if progress:
                parts.append(f"{q.number}:{q_type}:{text_preview}:{option_preview}:{progress}")
            else:
                parts.append(f"{q.number}:{q_type}:{text_preview}:{option_preview}")

        return hashlib.md5("|".join(parts).encode()).hexdigest()[:16]

    @staticmethod
    def _stable_record_stem(q: Question) -> str:
        """录音/口语题的稳定题干：逐条 prompt 优先，没有才退回完整题干。

        逐条 prompt 只含题目原文，不含播放器状态文案（name 的末位可能是
        「播放中/已上传」这类会自己变的值），所以比整段 text 更适合做签名。
        """
        values = []
        for item in (q.record_items or []):
            if not isinstance(item, dict):
                continue
            value = item.get('text') or item.get('prompt') or ''
            value = re.sub(r'\s+', ' ', str(value)).strip()
            if value:
                values.append(value)
        if values:
            return '|'.join(values)
        return re.sub(r'\s+', ' ', q.text or '').strip()

    def _record_page_progress(self) -> str:
        """录音题页码进度（如 "33.33%"）。换页它会立刻变，可当翻页的辅助信号。"""
        driver = getattr(self, 'driver', None)
        if driver is None:
            return ""
        try:
            return driver.execute_script(
                "const el = document.querySelector('.comp-question-progress .percent');"
                " return el ? (el.style.width || '') : '';") or ""
        except Exception:
            return ""

    def solve_current_page(self, chapter_name: str = "unknown") -> bool:
        print("\n" + "=" * 60)
        print(" 开始处理当前停留的页面")
        print("=" * 60)

        self._publish_processed_groups = set()
        self._publish_audio_played = set()
        # 每次快速处理都重新判断当前页有没有 Learning / Practicing 标签
        self._inline_learning_tried = False
        self._reading_ctx_tried = False

        quick_tab_name = f"quick_current_page_{int(time.time())}"
        self.ai_client.force_reset(f"{chapter_name}_{quick_tab_name}")

        state_key = self._generate_content_hash()

        if not state_key or state_key == "empty":
            state_key = f"{chapter_name}_{int(time.time())}"

        print(f"    内容标识: {state_key[:50]}...")

        if state_key in self.processed_hashes:
            print(f"   【继续】该页面的哈希已被记录，正在执行作答...")

        self.processed_hashes.add(state_key)

        # 快速模式也要能吃到课文上下文：从当前页的 courseResourceId + 面包屑单元名反推目录位置
        try:
            page_text = (self.driver.find_element(By.TAG_NAME, 'body').text or "").lower()
        except Exception:
            page_text = ""
        if 'collocation' in page_text or 'from the texts' in page_text:
            self._load_reading_context_for_current_page()

        success = self._process_current_tab_content(
            chapter_name,
            quick_tab_name,
            0,
            0
        )

        print(f"\n{'=' * 60}")
        print(" 当前页面处理已停止" if self._should_stop() else
              (" 当前页面处理完毕" if success else " 当前页面未处理完成"))
        print(f"{'=' * 60}")
        return success

    def _find_next_question_button(self) -> Optional[Any]:
        selectors = [
            '.next-question-btn:not(.disabled)',
            '.btn-next:not([disabled])',
            'button.next:not(.disabled)',
            '.pagination-next:not(.disabled)',
            '.question-next:not(.disabled)',
            '.action.next:not(.disabled)',
            '.submit-bar-pc--btn-next:not(.disabled)',
        '.next-btn:not(.disabled)',
            '[class*="next"]:not(.disabled)',
            '.question-common-course-page a.btn',
            '.question-common-course-page .btn',
            'a.btn',
            'a[class*="btn"]',
        ]

        for selector in selectors:
            try:
                btns = self.driver.find_elements(By.CSS_SELECTOR, selector)
                for btn in btns:
                    if btn.is_displayed() and btn.is_enabled():
                        text = btn.text.lower()
                        aria_label = (btn.get_attribute('aria-label') or '').lower()
                        if any(k in text or k in aria_label for k in ['下一题', 'next', '下一页', 'next question']):
                            return btn
            except Exception as e:
                error_msg = str(e)
                print(f"操作失败: {error_msg[:50]}")
                logger.error(f"详细错误: {error_msg}", exc_info=True)
                continue

        try:
            all_btns = self.driver.find_elements(By.CSS_SELECTOR, 'button, a')
            for btn in all_btns:
                if not btn.is_displayed():
                    continue
                text = btn.text.lower()
                if any(k in text for k in ['下一题', 'next question', '下一页', 'next']):
                    if 'submit' not in text and '提交' not in text:
                        return btn
        except:
            pass

        return None

    def _generate_content_hash_from_direction(self) -> str:
        if self._is_publish_page():
            # 新版路由包含教材/单元/任务，外壳没有旧版题干；不要白等 3 × 5 秒。
            return hashlib.md5(self._publish_current_url().encode()).hexdigest()[:16]
        try:
            direction_elem = WebDriverHelper.safe_find_element(
                self.driver,
                ['.abs-direction', '.layout-direction-container', '.direction-container']
            )
            if direction_elem:
                text = direction_elem.text.strip()
                if text:
                    return hashlib.md5(text.encode()).hexdigest()[:16]
        except:
            pass
        return "empty"

    def _generate_content_hash(self) -> str:
        if self._is_publish_page():
            return hashlib.md5(self._publish_current_url().encode()).hexdigest()[:16]
        try:
            direction_elem = WebDriverHelper.safe_find_element(
                self.driver,
                ['.abs-direction', '.layout-direction-container', '.discussion-title']
            )
            if direction_elem:
                text = direction_elem.text.strip()
                if text:
                    return hashlib.md5(text.encode()).hexdigest()[:16]

            questions, _ = self.parser.parse_all()
            if questions:
                content = "|".join([f"{q.number}:{q.text[:30]}" for q in questions[:3]])
                return hashlib.md5(content.encode()).hexdigest()[:16]

            body = self.driver.find_element(By.TAG_NAME, 'body').text[:300]
            return hashlib.md5(body.encode()).hexdigest()[:16]

        except Exception as e:
            error_msg = str(e)
            print(f"    生成哈希失败:{error_msg[:50]} ")
            logger.error(f"详细错误: {error_msg}", exc_info=True)
            return "empty"

    @staticmethod
    def _collect_tabs(elements, title_of) -> List[Dict]:
        """把元素列表收成 [{element, title, is_active}]，同名只留第一个、超长标题丢弃。

        title_of(elem) 决定标题怎么读——一级 Tab 先看 title 属性，二级 Tab 只能读文本，
        两条路径的区别只剩这一个函数，收集与去重规则共用同一份。
        """
        tabs = []
        seen = set()
        for elem in elements:
            try:
                title = title_of(elem)
                if title and title not in seen and len(title) < 50:
                    seen.add(title)
                    tabs.append({
                        'element': elem,
                        'title': title,
                        'is_active': 'activity' in (elem.get_attribute('class') or '').lower()
                    })
            except:
                continue
        return tabs

    def _get_level1_tabs(self) -> List[Dict]:
        elements = WebDriverHelper.safe_find_elements(self.driver, Selectors.LEVEL1_TABS)
        return self._collect_tabs(
            elements, lambda e: e.get_attribute('title') or e.text.strip().split('\n')[0])

    def _get_level2_tabs(self) -> List[Dict]:
        tabs = []
        container = WebDriverHelper.safe_find_element(
            self.driver,
            ['.pc-header-tasks-container', '.pc-header-tasks-layout']
        )
        if not container:
            return tabs
        elements = WebDriverHelper.safe_find_elements(
            self.driver,
            Selectors.LEVEL2_TABS,
            parent=container
        )
        return self._collect_tabs(elements, lambda e: e.text.strip().split('\n')[0])

    def _extract_passage(self) -> str:
        selectors = [
            '.question-common-abs-material',
            '.text-material-wrapper',
            '.reading-passage',
            '.passage-content',
        ]

        for selector in selectors:
            try:
                elems = self.driver.find_elements(By.CSS_SELECTOR, selector)
                for elem in elems:
                    if elem.find_elements(By.TAG_NAME, 'video'):
                        continue
                    text = elem.text.strip()
                    if len(text) > 200:
                        return text
            except:
                continue

        return ""

    def _handle_confirm_dialog(self):
        try:
            buttons = self.driver.find_elements(By.TAG_NAME, 'button')
            for btn in buttons:
                text = btn.text.strip()
                if self._should_stop():
                    return False
                if any(k in text for k in ['确认', '确定', '我知道了', '继续', 'OK']):
                    if btn.is_displayed():
                        btn.click()
                        if self.stop_requested.wait(1):
                            return False
                        return True
        except:
            pass
        return False


    def _preprocess_audio_if_needed(self, tab_name: str, l1_idx: int, l2_idx: int,
                                    on_transcript: Optional[Callable[[str], None]] = None):
        """检测并预处理音频：下载+转录，将转录文本注入 AI 上下文

        on_transcript 与视频侧同义（P1-9）：转写落地、上下文写好之后再回调，
        让调用方起后台答案预取。
        """
        if self._should_stop():
            return
        if self._has_video_on_page():
            return

        # 跟读录音题的原声就是题目本身，不需要转写进上下文
        if find_record_buttons(self.driver):
            return

        if not self._has_audio_on_page():
            return

        try:
            audio_url = self._extract_audio_url_from_page()
            if not audio_url:
                print("   未找到有效音频URL，跳过")
                return

            audio_key = audio_url.split('#')[0]
            if audio_key in self._processed_audio_tabs:
                return

            print("   检测到音频，开始预处理（下载+转录）...")
            transcript = self.video_handler.transcriber.transcribe(audio_url, language="en")

            if self._should_stop():
                return
            if transcript:
                self.ai_client.add_audio_transcript_if_new(transcript)
                print(f"   已将音频转录（{len(transcript)}字符）加入上下文")
                if on_transcript is not None:
                    try:
                        on_transcript(transcript)
                    except Exception as exc:
                        logger.debug('音频预取回调异常: %s', str(exc)[:120])
            else:
                print("   音频转录为空")

            self._processed_audio_tabs.add(audio_key)

        except Exception as e:
            print(f"   预处理失败: {str(e)[:80]}")
            logger.error(f"音频预处理异常: {e}", exc_info=True)

    def _is_audio_only_page(self) -> bool:
        """当前页是否「整页只有听力材料」。

        判定放在 core/audio_page.is_audio_only：要有音频、没有作答控件、没有录音按钮。
        任一项不满足就返回 False，交回原来的解析流程。
        """
        try:
            probe = self.driver.execute_script(
                audio_page.AUDIO_ONLY_PROBE_JS, audio_page.ANSWER_CONTROL_SELECTOR)
        except Exception:
            return False
        return audio_page.is_audio_only(probe)

    def _play_page_audio(self) -> str:
        """纯音频页（P1-3）：把当前文档里的音频逐段播到自然结束。

        只在「没有题目、没有视频」的页面上调用。返回 done / pending / none：
        none 表示这页没有可播的音频，交回原来的判定。
        """
        try:
            audios = self.driver.find_elements(By.CSS_SELECTOR, 'audio')
        except Exception:
            return 'none'
        playable = []
        for audio in audios:
            try:
                src = (audio.get_attribute('src') or '').strip()
                if not src and not audio.find_elements(By.CSS_SELECTOR, 'source[src]'):
                    continue
                playable.append((audio, src))
            except Exception:
                continue
        if not playable:
            return 'none'
        print(f"    纯音频页：共 {len(playable)} 段音频，播放至自然结束")
        finished = 0
        for index, (audio, src) in enumerate(playable, 1):
            if self._should_stop():
                return 'pending'
            key = audio_page.media_key(src, index)
            if key in self._publish_audio_played:
                finished += 1
                continue
            if self._publish_play_audio(audio, index, len(playable)):
                self._publish_audio_played.add(key)
                finished += 1
        return 'done' if audio_page.audio_outcome(len(playable), finished) == 'done' else 'pending'

    def _has_audio_on_page(self) -> bool:
        """检测页面是否包含音频元素或音频材料"""
        try:
            audios = self.driver.find_elements(By.TAG_NAME, 'audio')
            if any(a.is_displayed() or a.get_attribute('src') for a in audios):
                return True

            audio_containers = self.driver.find_elements(By.CSS_SELECTOR, '.audio-material-wrapper, .question-audio')
            if audio_containers:
                return True

            try:
                direction = self.driver.find_element(By.CSS_SELECTOR, '.layout-direction-container, .abs-direction')
                text = direction.text.lower()
                if any(kw in text for kw in ['listen', 'audio', 'hear', 'talk', 'conversation']):
                    if self._extract_audio_url_from_page():
                        return True
            except:
                pass

            return False
        except:
            return False

    def _extract_audio_url_from_page(self) -> Optional[str]:
        """从页面提取音频URL"""
        try:
            audio_elem = self.driver.find_element(By.CSS_SELECTOR, 'audio')
            src = audio_elem.get_attribute('src')
            if src:
                return src.split('#')[0]

            sources = self.driver.find_elements(By.CSS_SELECTOR, 'audio source')
            for source in sources:
                src = source.get_attribute('src')
                if src:
                    return src.split('#')[0]

            return None
        except:
            return None

    def _preprocess_video_if_needed(self, tab_name: str, l1_idx: int, l2_idx: int,
                                    on_transcript: Optional[Callable[[str], None]] = None):
        """检测并预处理视频：播放、转录、处理弹窗，将转录文本注入 AI 上下文

        on_transcript 是 P1-9 的接线口：转录一到手（播放之前）就先写进上下文，
        再交给回调启动答案预取。顺序不能反——预取若在转录进上下文之前发出，
        它会带着「没有视频内容」的上下文去问，答案后面还会被直接采用。
        """
        if self._should_stop():
            return
        if not self._has_video_on_page():
            return

        def _inject_then_notify(transcript):
            if transcript:
                self.ai_client.add_video_transcript_if_new(transcript)
                print(f"   已将视频转录（{len(transcript)}字符）加入上下文")
            if on_transcript is not None:
                try:
                    on_transcript(transcript)
                except Exception as exc:
                    logger.debug('视频预取回调异常: %s', str(exc)[:120])

        try:
            video_info = self.video_handler._get_video_info()
            video_url = (video_info or {}).get('url', '')
            video_key = video_url.split('#')[0] if video_url else f"{tab_name}|{l1_idx}|{l2_idx}"
            if video_key in self._processed_video_tabs:
                return

            print("   检测到视频，开始预处理（播放+转录）...")
            self.video_handler._play_video_and_handle_popups(on_transcript=_inject_then_notify)

            if self._should_stop():
                return
            transcript = self.video_handler.video_transcript
            if transcript:
                # 回调里已经加过一次；这里再调是幂等的（按内容哈希去重）
                if self.ai_client.add_video_transcript_if_new(transcript):
                    print(f"   已将视频转录（{len(transcript)}字符）加入上下文")
            else:
                print("   未获得视频转录，后续题目可能缺乏上下文")

            self._processed_video_tabs.add(video_key)

        except Exception as e:
            print(f"   预处理失败: {str(e)[:80]}")
            logger.error(f"视频预处理异常: {e}", exc_info=True)

    def _has_video_on_page(self) -> bool:
        """检测当前页面是否包含可见的视频元素"""
        try:
            videos = self.driver.find_elements(By.TAG_NAME, 'video')
            return any(v.is_displayed() for v in videos)
        except:
            return False

    def _wait_for_submit_complete(self, timeout: int = 8):
        """
        等待提交完成。策略：
          1. 等待提交按钮消失
          2. 或等待 '提交成功' / '保存成功' 等提示出现
          3. 最少睡眠 1.5 秒兜底
        """
        if self.stop_requested.wait(1.5):
            return
        start = time.time()

        while time.time() - start < timeout and not self._should_stop():
            try:
                submit_btn = self._find_visible_submit_button()
                if submit_btn is None:
                    print(f"   提交按钮已消失，提交完成")
                    return

                body_text = self.driver.find_element(By.TAG_NAME, 'body').text[:500].lower()
                if any(kw in body_text for kw in ['提交成功', '保存成功', 'success', '已提交', 'submitted']):
                    print(f"   检测到成功提示")
                    return

            except:
                pass

            if self.stop_requested.wait(0.5):
                return

        print(f"   等待超时（{timeout}s），继续执行")

    def _find_visible_submit_button(self) -> Optional[Any]:
        selectors = [
            '.submit-bar-pc--btn-1_Xvo',
            'button.submit-btn',
            'button[type="submit"]',
            '.question-common-course-page a.btn',
            '.question-common-course-page .btn',
            'a.btn',
            '.btn',
        ]

        for selector in selectors:
            try:
                elems = self.driver.find_elements(By.CSS_SELECTOR, selector)
                for elem in elems:
                    if elem.is_displayed() and AnswerExecutor._is_submit_button(elem):
                        return elem
            except:
                continue

        return None

    def _wait_for_content_change(self, previous_signature: str, timeout: int = 10) -> bool:
        start_time = time.time()
        check_interval = 0.5

        while time.time() - start_time < timeout and not self._should_stop():
            try:
                questions, _ = self.parser.parse_all()
                current_signature = self._generate_questions_signature(questions)

                if current_signature != previous_signature and current_signature != "empty":
                    print(f"         内容已变化: {previous_signature[:8]}... -> {current_signature[:8]}...")
                    return True

            except Exception as e:
                logger.debug(f"等待内容变化时出错: {e}")

            if self.stop_requested.wait(check_interval):
                return False

        print(f"         等待内容变化超时")
        return False


class UCampusBot:
    """U校园机器人 - 组装所有组件"""

    def __init__(self, config_path: str = 'config.json', skip_check: bool = False,
                 group_id: str = '', group_name: str = ''):
        self.config = Config.from_json(config_path)
        # 3.9.33（Moon）：这一进程用的是哪一组配置。多开时每组各跑一个进程，
        # 日志文件名、窗口标题、重启命令行都要带上它，否则分不清谁是谁。
        self.config_path = config_path
        self.group_id = group_id or ''
        self.driver = None
        # 退出时要把这次启动建的东西收干净：临时 profile 目录与缓存目录
        self._temp_dir = ''
        self._profile_dirs = []
        # 3.9.21：上一次登录失败的具体原因（密码错 / 验证码错 / 超时），
        # 给界面上的「重新检测登录」提示用，不然只能看到一句「未完成」。
        self._login_last_error = ''

        if not skip_check:
            self._ensure_environment()

        self.driver = self._create_driver()
        self.popup_watcher = PopupWatcher(self.driver)

    def _ensure_environment(self):
        checker = EnvironmentChecker()

        if not checker.check_all():
            # 打包成无控制台 exe 之后没有终端可以按键，交互式修复菜单
            # 会把人卡死在一个看不见的提示上。这时只把问题写进日志，
            # 让程序继续往下走（缺 FFmpeg 只影响语音转写，缺浏览器会
            # 在起驱动那一步报明确的错）。
            if getattr(sys, 'frozen', False):
                for _issue in checker.issues:
                    logger.warning('环境检查未通过: %s', _issue)
                print(' 环境检查有未通过项，已跳过交互式修复，继续启动')
                return
            while True:
                choice = checker.show_fix_guide()

                if choice == '1':
                    checker.auto_install_edge()
                    sys.exit(0)

                elif choice == '2':
                    if checker.auto_install_ffmpeg():
                        sys.exit(0)

                elif choice == '3':
                    if checker.add_ffmpeg_to_path():
                        sys.exit(0)

                elif choice == '4':
                    ffmpeg_path = checker.manual_specify_path()
                    if ffmpeg_path:
                        bin_dir = os.path.dirname(ffmpeg_path)
                        checker._add_to_system_path(bin_dir)
                        print(f" FFmpeg 已添加到 PATH: {bin_dir}")
                        print("请重新运行程序")
                        pause_before_exit("按回车键退出...")
                        sys.exit(0)

                elif choice == '5':
                    self._show_detailed_help()
                    pause_before_exit("\n按回车键退出...")
                    sys.exit(1)

                elif choice == 'Q':
                    sys.exit(1)

                else:
                    print("无效选项，请重新选择")

    def _show_detailed_help(self):
        print("""
    【问题诊断】

    1. Edge 浏览器问题
       原因：Edge 未安装
       解决：选择 [1] 自动安装，或访问 https://www.microsoft.com/edge

    2. FFmpeg 问题（语音识别必需）
       原因：未安装 FFmpeg 或未添加到系统 PATH
       解决：
          - 方法A（推荐）：选择 [2] 自动下载安装（约130MB）
          - 方法B：选择 [3] 将已安装的 FFmpeg 添加到 PATH
          - 方法C：手动下载 https://ffmpeg.org/download.html
            解压后将 bin 目录添加到系统环境变量 PATH

    3. 验证 FFmpeg 安装
       打开 CMD 输入: ffmpeg -version
       应显示版本信息，如 "ffmpeg version 6.0"

    【手动安装 FFmpeg 步骤】

    1. 访问 https://ffmpeg.org/download.html
    2. 点击 Windows 图标，选择 "Windows builds from gyan.dev"
    3. 下载 "ffmpeg-release-essentials.zip"
    4. 解压到 C:\ffmpeg
    5. 将 C:\ffmpeg\bin 添加到系统环境变量 PATH
    6. 重启终端，输入 ffmpeg -version 验证
    """)

    COMPAT_EDGE_ARGS = ('--no-sandbox', '--disable-gpu', '--disable-dev-shm-usage',
                        '--disable-extensions')
    # 3.9.44（P1-6）：驱动缓存里的子目录名与可执行文件名。
    # 两种后端共用同一个缓存根（SE_CACHE_PATH），只按子目录区分驱动，
    # 这样 _driver_cache_dirs 的三条候选与可写性探测逻辑完全不用改。
    DRIVER_CACHE_DIRS = {'edge': 'msedgedriver', 'chrome': 'chromedriver'}
    DRIVER_FILE_NAMES = {'edge': 'msedgedriver.exe', 'chrome': 'chromedriver.exe'}
    # 录音题需要：不再弹麦克风授权框 + AudioContext 无需用户手势即可启动
    MIC_EDGE_ARGS = ('--use-fake-ui-for-media-stream',
                     '--autoplay-policy=no-user-gesture-required')

    # 录音题在窄窗口下会退化成「需要原生插件的平板录音器」，WebDriver 点不动它，
    # 表现为整页录音全部失败。给一个足够宽的初始窗口，装不下再按屏幕降级。
    #
    # 3.9.27：用户 m01619 要求「浏览器打开的窗口调小一点」。原来 1600×1000 在
    # 2560 宽的屏幕上几乎铺满，遮住了软件自己的界面。这里降到 1400×900 ——
    # REA P5:54 给的退路就是这个尺寸（1600 有副作用时退 1400×900），仍然远高于
    # 平板录音器的触发阈值（MIN_BROWSER_WINDOW 1024×700 是绝对下限）。
    PREFERRED_WINDOW = (1400, 900)
    # 小屏降级时的绝对下限：比这更小的话，题目区会挤成一条，反而没法作答
    MIN_BROWSER_WINDOW = (1024, 700)

    @staticmethod
    def _screen_work_area() -> Tuple[int, int]:
        """屏幕可用区域（扣掉任务栏）。取不到就返回 (0, 0)。

        业务内核不许 import PyQt（R-1 约束），所以这里直接问 Win32；
        非 Windows 或调用失败时静默降级，由调用方决定用默认尺寸。
        """
        try:
            import ctypes
            from ctypes import wintypes

            class _RECT(ctypes.Structure):
                _fields_ = [('left', wintypes.LONG), ('top', wintypes.LONG),
                            ('right', wintypes.LONG), ('bottom', wintypes.LONG)]

            rect = _RECT()
            SPI_GETWORKAREA = 0x0030
            if ctypes.windll.user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rect), 0):
                width = int(rect.right - rect.left)
                height = int(rect.bottom - rect.top)
                if width > 0 and height > 0:
                    return width, height
            width = int(ctypes.windll.user32.GetSystemMetrics(0) or 0)
            height = int(ctypes.windll.user32.GetSystemMetrics(1) or 0)
            return max(width, 0), max(height, 0)
        except Exception:
            return 0, 0

    @classmethod
    def _browser_window_size(cls) -> Tuple[int, int]:
        """浏览器初始窗口尺寸：屏幕够大就用 1400×900，否则按屏幕缩。

        1366×768 这类小屏直接给 1600×1000 会被系统裁掉右半边，
        所以留 100×120 的边给任务栏和窗口边框，再兜一个最小可用尺寸。
        """
        preferred_w, preferred_h = cls.PREFERRED_WINDOW
        screen_w, screen_h = cls._screen_work_area()
        if screen_w <= 0 or screen_h <= 0:
            return preferred_w, preferred_h
        # 首选尺寸装得下（再留出任务栏与窗口边框的边）就直接用
        if screen_w >= preferred_w and screen_h >= preferred_h + 60:
            return preferred_w, preferred_h
        floor_w, floor_h = cls.MIN_BROWSER_WINDOW
        return (min(preferred_w, max(floor_w, screen_w - 100)),
                min(preferred_h, max(floor_h, screen_h - 120)))

    @staticmethod
    def _driver_cache_dirs() -> List[str]:
        """驱动缓存候选目录，按优先级排列。

        msedgedriver 落在「不可写 / 子目录不可删」的目录里时，Edge 在创建
        profile 阶段就会直接失败：

            session not created
            from unknown error: cannot create default profile directory

        触发这种状态的常见原因有：目录被写了 Deny DeleteSubdirectoriesAndFiles
        这类持久拒绝 ACE、被沙箱/杀软/同步盘接管、或程序目录本身只读。这类
        拒绝是记在目录上的，对所有进程生效，改名或挪目录都绕不过去。

        所以缓存优先放用户 AppData（一定可写），程序目录只当最后的兜底；
        三条候选依次探测，第一个能建目录+写探针文件的就是它。
        """
        candidates = []
        local_appdata = os.environ.get('LOCALAPPDATA')
        if local_appdata:
            candidates.append(os.path.join(local_appdata, 'UnipusAI-Helper', 'selenium_cache'))
        try:
            candidates.append(os.path.join(os.path.expanduser('~'), '.cache', 'selenium'))
        except Exception:
            pass
        candidates.append(os.path.join(BASE_DIR, 'logs', 'selenium_cache'))
        return candidates

    @staticmethod
    def _seed_driver_cache(target: str) -> None:
        """把程序目录里已有的驱动复制到新缓存目录，省掉一次联网下载。

        版本目录结构（msedgedriver/win64/<version>/msedgedriver.exe）原样搬过去，
        这样 _find_cached_driver 仍能按版本号挑选。Chrome 的 chromedriver 同构，
        两种后端各搬一次，缺哪个补哪个。
        """
        if not target or not os.path.isdir(target):
            return
        source_root = os.path.join(BASE_DIR, 'logs', 'selenium_cache')
        if not os.path.isdir(source_root):
            return
        for backend, folder in UCampusBot.DRIVER_CACHE_DIRS.items():
            if UCampusBot._find_cached_driver(target, backend):
                continue
            driver_file = UCampusBot.DRIVER_FILE_NAMES[backend]
            try:
                for path in glob(os.path.join(source_root, folder, '**', driver_file),
                                 recursive=True):
                    relative = os.path.relpath(path, source_root)
                    destination = os.path.join(target, relative)
                    if os.path.exists(destination):
                        continue
                    os.makedirs(os.path.dirname(destination), exist_ok=True)
                    shutil.copy2(path, destination)
            except Exception as exc:
                logger.warning(f"驱动缓存迁移失败({backend}): {str(exc)[:100]}")

    @staticmethod
    def _prepare_driver_cache() -> str:
        """挑一个真正可写的驱动缓存目录，并写回 SE_CACHE_PATH。"""
        for candidate in UCampusBot._driver_cache_dirs():
            try:
                os.makedirs(candidate, exist_ok=True)
                probe = os.path.join(candidate, f'.ucampus_cache_probe_{os.getpid()}')
                with open(probe, 'w', encoding='utf-8') as handle:
                    handle.write('ok')
                os.remove(probe)
            except Exception:
                continue
            UCampusBot._seed_driver_cache(candidate)
            os.environ['SE_CACHE_PATH'] = candidate
            return candidate
        return ''

    @staticmethod
    def _find_cached_driver(cache_dir: str, backend: str = 'edge') -> Optional[str]:
        """在缓存目录里挑版本号最大的驱动。

        backend='edge' 找 msedgedriver.exe，'chrome' 找 chromedriver.exe；
        目录结构两者一致（<cache>/<驱动名>/win64/<版本>/<可执行文件>）。
        """
        if not cache_dir:
            return None
        folder = UCampusBot.DRIVER_CACHE_DIRS.get(backend, 'msedgedriver')
        driver_file = UCampusBot.DRIVER_FILE_NAMES.get(backend, 'msedgedriver.exe')
        root = os.path.join(cache_dir, folder)
        best: Tuple[Tuple[int, ...], str] = ((), '')
        for path in glob(os.path.join(root, '**', driver_file), recursive=True):
            if not os.path.isfile(path):
                continue
            version = os.path.basename(os.path.dirname(path))
            parts = tuple(int(part) for part in re.findall(r'\d+', version))
            if parts and parts > best[0]:
                best = (parts, path)
        return best[1] or None

    @staticmethod
    def _options_class(backend: str):
        """后端标识 → selenium 的 Options 类。认不出按 Edge。"""
        if backend == 'chrome':
            return webdriver.ChromeOptions
        return webdriver.EdgeOptions

    def _build_browser_options(self, temp_dir: str, extra_args=(), backend: str = 'edge'):
        """组装 Options，并建本次会话的临时 profile 目录。

        3.9.44（P1-6）：原来只认 Edge，现在两种后端共用同一套参数——
        反检测、麦克风授权、窗口尺寸、临时 profile 都是 Chromium 系通用开关，
        只有缓存目录名与两三个「首次启动」开关按后端区分。
        """
        options = self._options_class(backend)()
        # 3.9.32：默认的 normal 策略要等所有子资源（广告、统计、字体）都落地才返回，
        # 冷启动时平台有一个子请求挂住，driver.get 就一直卡着 —— 用户看到的就是
        # 「初始化中」转九十秒。eager 在 DOMContentLoaded 就返回，后续该等的地方
        # （_find_login_form / _home_ready / wait_login_result）本来就是轮询的，
        # 不会因为提前返回而误判。实测同一条 SSO：2.53s -> 0.86s，首页 2.11s -> 1.67s。
        options.page_load_strategy = 'eager'
        options.add_argument('--disable-blink-features=AutomationControlled')
        options.add_experimental_option("excludeSwitches", ["enable-automation"])
        if backend == 'chrome':
            # Chrome 首次启动会弹「设为默认浏览器 / 欢迎页」，会盖住登录表单
            options.add_argument('--no-first-run')
            options.add_argument('--no-default-browser-check')
        for argument in self.MIC_EDGE_ARGS:
            options.add_argument(argument)
        for argument in extra_args:
            options.add_argument(argument)
        window_w, window_h = self._browser_window_size()
        options.add_argument(f'--window-size={window_w},{window_h}')

        try:
            user_data_dir = tempfile.mkdtemp(prefix='ucampus_', dir=temp_dir or None)
        except Exception:
            user_data_dir = tempfile.mkdtemp(prefix='ucampus_')
        options.add_argument(f'--user-data-dir={user_data_dir}')
        try:
            self._temp_dir = temp_dir or ''
            self._profile_dirs.append(user_data_dir)
        except Exception:
            pass
        if temp_dir:
            cache_name = 'chrome_cache' if backend == 'chrome' else 'edge_cache'
            options.add_argument(f'--disk-cache-dir={os.path.join(temp_dir, cache_name)}')
            options.add_argument(f'--crash-dumps-dir={temp_dir}')
        return options

    def _build_edge_options(self, temp_dir: str, extra_args=()):
        """Edge 专用入口（自检与老调用方用它，行为与 3.9.43 完全一致）。"""
        return self._build_browser_options(temp_dir, extra_args, backend='edge')

    def _make_browser_service(self, driver_path: Optional[str] = None,
                              backend: str = 'edge'):
        """建驱动的 Service；Windows 上让它脱离控制台进程组。

        CREATE_NEW_PROCESS_GROUP 让驱动进程不受本进程 Ctrl+C / 控制台关闭
        影响，避免主程序退出时把还在收尾的驱动一起带走（上游 12542 同款做法）。
        其他平台不传，行为与改造前一致。两种后端的 Service 参数完全同构。
        """
        flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == 'nt' else 0
        kwargs = {}
        if flags:
            kwargs['creation_flags'] = flags
        service_cls = ChromeService if backend == 'chrome' else Service
        if driver_path:
            service = service_cls(executable_path=driver_path, **kwargs)
        else:
            service = service_cls(**kwargs)
        if flags:
            # selenium 4.10 起 Service.__init__ 是
            #   self.creation_flags = self.popen_kw.pop("creation_flags", 0)
            # 顶层 kwargs 里的 creation_flags 会被 **kwargs 吞掉、属性恒为 0，
            # 真正传给 subprocess.Popen 的就是这个属性。这里直接落到属性上，
            # 不再依赖各版本对构造参数的解读方式。构造时仍传顶层参数是为了
            # 让 tests/_verify_driver_login.py 的 FakeService 观察得到。
            service.creation_flags = flags
        return service

    def _make_edge_service(self, driver_path: Optional[str] = None):
        """Edge 专用入口（自检用它验证 CREATE_NEW_PROCESS_GROUP）。"""
        return self._make_browser_service(driver_path, backend='edge')

    @staticmethod
    def _discard_driver(driver, service=None) -> None:
        """启动只成功了一半时，把浏览器与驱动进程一起收掉，别留孤儿进程。"""
        if driver is not None:
            try:
                driver.quit()
                return
            except Exception:
                pass
        if service is not None:
            try:
                service.stop()
            except Exception:
                pass

    @staticmethod
    def _driver_search_dirs() -> List[str]:
        """能找现成驱动的所有目录，按优先级排列。

        SE_CACHE_PATH 是本次启动挑定的可写缓存；_driver_cache_dirs() 里还有
        ~/.cache/selenium（Selenium Manager 的历史缓存）与程序目录兜底——
        用户机器上往往只有其中一处有驱动，全找一遍才不会白下载一次。
        """
        dirs = []
        for candidate in [os.environ.get('SE_CACHE_PATH', '')] + UCampusBot._driver_cache_dirs():
            if candidate and candidate not in dirs:
                dirs.append(candidate)
        return dirs

    def _resolve_driver_path(self, backend: str, allow_download: bool = True) -> str:
        """按浏览器版本挑驱动；缓存没有且允许下载时走镜像下载。找不到返回空串。

        结果按后端记在 self._driver_cache 里：三级降级会连着调三次，第一次
        该下载就下载，后两次直接复用（下载失败也复用失败，不重复等网络超时）。
        """
        memo_key = (backend, bool(allow_download))
        memo = getattr(self, '_driver_cache', None)
        if memo is None:
            memo = self._driver_cache = {}
        if memo_key in memo:
            return memo[memo_key]
        exe_path = browser_mod.find_executable(backend)
        version = driver_setup_mod.browser_version(backend, exe_path)
        search_dirs = self._driver_search_dirs()
        cache_dir = os.environ.get('SE_CACHE_PATH', '') or (search_dirs[0] if search_dirs else '')
        path = driver_setup_mod.resolve_driver(
            backend, search_dirs, cache_dir=cache_dir, browser_version_str=version,
            allow_download=allow_download,
            log=lambda text: print(text))
        if path:
            logger.info(driver_setup_mod.describe(backend, version, path))
        memo[memo_key] = path
        return path

    @staticmethod
    def _webdriver_class(backend: str):
        """后端标识 → selenium 的 WebDriver 类（每次调用时取，自检能替换）。"""
        if backend == 'chrome':
            return webdriver.Chrome
        return webdriver.Edge

    def _start_browser(self, temp_dir: str, extra_args=(), driver_path: Optional[str] = None,
                       use_cached_driver: bool = True, backend: str = 'edge'):
        """按指定临时目录启动浏览器，并注入反检测脚本。

        driver_path 显式给出时优先用它；否则按 use_cached_driver 决定
        是否读本地缓存（use_cached_driver=False 交给 Selenium Manager 自行解析）。
        任一步失败都会先关掉已起的浏览器与驱动进程，再把异常抛给调用方重试。

        3.9.44（P1-6）：后端参数化。Edge 与 Chrome 都是 Chromium 系，
        CDP 注入、页面超时、麦克风脚本三处完全同构，只有 Options / Service /
        WebDriver 三个类按后端切换。
        """
        options = self._build_browser_options(temp_dir, extra_args, backend)
        driver_cls = self._webdriver_class(backend)

        if driver_path is None:
            # 3.9.45（修 P1-6 Chrome 卡死）：**绝不把驱动解析交给 Selenium Manager**。
            # 它默认超时 300 秒，而这台机器连 storage.googleapis.com 直接挂死
            # （实测 60 秒零字节），界面就停在「浏览器后端: Google Chrome」不动。
            # 这里自己按主版本号在缓存里挑；use_cached_driver=False 时才允许下载，
            # 下载走国内镜像（实测 6 秒拿到 11 MB）。都没有就明确抛错。
            # 前两级只认缓存（快），第三级「自动匹配驱动」才允许联网下载。
            driver_path = self._resolve_driver_path(
                backend, allow_download=not use_cached_driver)

        service = None
        driver = None
        try:
            if not driver_path:
                # 3.9.45：没驱动就**当场报错**，不要给 selenium 一个没有路径的
                # Service —— 那会让它去跑 Selenium Manager，而它默认等 300 秒，
                # 就是用户看到的「选 Chrome 卡死」。这里的报错会被 _create_driver
                # 捕获成一条 attempts 错误，三级降级跑完立刻给出可读结论。
                raise NoSuchDriverException(
                    f"未找到 {driver_setup_mod.driver_file_name(backend)}"
                    f"（{browser_mod.display_name(backend)} 版本 "
                    f"{driver_setup_mod.browser_version(backend, browser_mod.find_executable(backend)) or '未知'}），"
                    "缓存目录里没有匹配版本，镜像下载也没成功")
            print(f"    使用驱动: {driver_path}")
            service = self._make_browser_service(driver_path, backend)
            driver = driver_cls(service=service, options=options)
            # 3.9.32：给页面加载/脚本执行装硬上限。默认页面加载超时是 300 秒，
            # 网络不好时 driver.get 会一路挂着不动，界面就锁在「初始化中」。
            # 30 秒到点抛 TimeoutException，页面其实已经渲染到哪算哪，后面的
            # 登录表单轮询照样能接上；脚本超时收紧到 30 秒同理。
            try:
                driver.set_page_load_timeout(PAGE_LOAD_TIMEOUT)
                driver.set_script_timeout(PAGE_LOAD_TIMEOUT)
            except Exception as exc:
                logger.debug("设置页面加载超时失败: %s", str(exc)[:80])
            driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
                "source": "Object.defineProperty(navigator, 'webdriver', {get: () => false});"
            })
            # 把麦克风轨道换成「页面自带原声」的载体，供跟读录音题使用
            try:
                driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
                    "source": RECORD_MIC_BOOTSTRAP_JS
                })
            except Exception as exc:
                logger.warning(f"录音注入脚本安装失败: {str(exc)[:100]}")
            return driver
        except Exception:
            self._discard_driver(driver, service)
            raise

    def _start_edge(self, temp_dir: str, extra_args=(), driver_path: Optional[str] = None,
                    use_cached_driver: bool = True):
        """Edge 专用入口（自检替换它观察三级降级，签名与 3.9.43 一致）。"""
        return self._start_browser(temp_dir, extra_args, driver_path,
                                   use_cached_driver, backend='edge')

    def _start_for_backend(self, temp_dir: str, backend: str, **kwargs):
        """按后端分派启动。

        Edge 仍然走 _start_edge：自检（tests/_verify_driver_login.py）把它换成
        桩函数来观察三级降级顺序，这条入口不能绕过，否则那几项会静默失效。
        """
        if backend == 'chrome':
            return self._start_browser(temp_dir, backend='chrome', **kwargs)
        return self._start_edge(temp_dir, **kwargs)

    def _create_driver(self):
        # 系统临时目录不可写时，Edge 会报
        # "cannot create temp dir for unpacking extensions"，这里统一换成可写目录
        temp_dir = ensure_writable_temp_dir()

        # 驱动缓存要放在真正可写的目录里：程序目录可能被沙箱/杀软/同步盘
        # 接管成「可读不可写」，那样 msedgedriver 起不来，Edge 报
        # cannot create default profile directory。_prepare_driver_cache()
        # 会依次探测三条候选，并把选中的目录写回 SE_CACHE_PATH。
        selenium_cache = self._prepare_driver_cache()
        if selenium_cache:
            print(f"    驱动缓存目录: {selenium_cache}")

        attempts = [
            ('默认参数', {'extra_args': ()}),
            ('兼容模式', {'extra_args': self.COMPAT_EDGE_ARGS}),
            # 本地缓存的 msedgedriver 与 Edge 主版本不匹配时（驱动版本过期），
            # 最后一步交给 Selenium Manager 自己解析并下载匹配驱动。
            ('自动匹配驱动', {'extra_args': self.COMPAT_EDGE_ARGS,
                              'use_cached_driver': False}),
        ]
        # 3.9.44（P1-6）：先按配置与本机实情定后端顺序。
        # auto 的语义是「Edge 优先，没装再退 Chrome」——Edge 是原来唯一支持的
        # 浏览器，保持优先才不会让老用户升级后被换一个浏览器重新登录。
        # 3.9.47（用户 m00719）：配置里写的后端如果本机没装（换机器 / 卸载了），
        # resolve_choice 会落到另一个装了的，不会硬起一个注定失败的驱动。
        choice = browser_mod.resolve_choice(
            getattr(getattr(self, 'config', None), 'browser', 'auto'))
        backends = browser_mod.installed_order(choice)
        names = [browser_mod.display_name(backend) for backend in backends]
        print(f"    浏览器后端: {' / '.join(names)}（{browser_mod.describe_installed()}）")

        errors = []
        for backend in backends:
            for index, (label, kwargs) in enumerate(attempts):
                try:
                    if index:
                        print(f" 启动 {browser_mod.display_name(backend)} 失败，"
                              f"改用{label}重试...")
                    return self._start_for_backend(temp_dir, backend, **kwargs)
                except (NoSuchDriverException, SessionNotCreatedException,
                        WebDriverException) as exc:
                    errors.append(f"{backend}/{label}: {str(exc)[:160]}")
                    continue
                except Exception as exc:
                    # 驱动握手超时（urllib3 ReadTimeoutError）等非 WebDriverException
                    errors.append(f"{backend}/{label}: {str(exc)[:160]}")
                    continue

        detail = '\n    '.join(errors)
        logger.error(f"浏览器启动连续失败 {len(errors)} 次:\n    {detail}")
        raise WebDriverException(
            f"浏览器启动失败（{' / '.join(names)} 共尝试 {len(errors)} 次）。请检查：\n"
            "  1. 是否安装了 Microsoft Edge（或 Google Chrome）；\n"
            "  2. 是否被安全软件拦住了 msedgedriver.exe / chromedriver.exe；\n"
            "  3. 网络能否访问驱动下载地址（自动匹配驱动需要联网）。\n"
            f"原始错误：\n    {detail}")

    def restart_browser(self, on_step=None):
        """关掉当前浏览器，用同一套参数重新起一台，并重新登录（P1-5）。

        顺序是硬要求（REA P5:44）：**先收旧 driver，再起新的**。旧 driver 不收就
        起新的，会多留一个 ucampus_* 临时 profile，还会让新会话继承上一台那套
        已经失效的 cookie。

        收尾只做「关浏览器 + 结束驱动 + 回收本次 profile 的残留进程 + 删本次
        profile 目录」，不走 SafeShutdown 的全量清扫：这条路径跑在界面里，
        用户还在用软件，不该顺手扫别人 5 分钟前的残留。

        返回 (ok, message)。任何一步失败都把失败原因带回界面，不抛给调用方——
        重启失败不该让软件崩掉。
        """
        step = on_step or (lambda text: None)
        old_driver = getattr(self, 'driver', None)
        old_profiles = list(getattr(self, '_profile_dirs', None) or [])

        # 3.9.32：整段重启都把弹窗监控按住。旧 driver 已经在关，监控线程还在
        # 每 0.8 秒对它 execute_script，用户日志里那条 port 65520 的 10061 就是这么
        # 刷出来的；新 driver 起来后也要等登录完再放它进来，否则又会抢连接。
        self._set_popup_paused(True)
        try:
            return self._restart_browser_locked(step, old_driver, old_profiles)
        finally:
            self._set_popup_paused(False)

    def _restart_browser_locked(self, step, old_driver, old_profiles):
        """restart_browser 的主体（3.9.32 抽出来，外面套暂停/恢复）。"""

        step("正在关闭浏览器…")
        closed = False
        try:
            if old_driver is not None:
                closed = shutdown_mod.quit_driver(old_driver)
        except Exception as exc:
            logger.warning(f"重启浏览器：关闭旧浏览器失败 {str(exc)[:120]}")

        try:
            if old_driver is not None:
                shutdown_mod.stop_service_process(old_driver)
        except Exception as exc:
            logger.warning(f"重启浏览器：结束旧驱动失败 {str(exc)[:120]}")

        # 旧 driver 已经关掉，此时任何还挂在本次 profile 上的浏览器/驱动进程都是孤儿，
        # 必须收干净，否则下一次 mkdtemp 会再建一个 ucampus_*，越积越多。
        step("正在回收残留浏览器进程…")
        try:
            shutdown_mod.reap_lingering(old_profiles)
        except Exception as exc:
            logger.warning(f"重启浏览器：回收残留进程失败 {str(exc)[:120]}")

        step("正在清理临时配置目录…")
        try:
            shutdown_mod.remove_paths(old_profiles)
        except Exception as exc:
            logger.warning(f"重启浏览器：清理临时目录失败 {str(exc)[:120]}")
        # 旧 profile 已经删了，从登记表里摘掉，免得退出时再删一次
        self._profile_dirs = [p for p in (getattr(self, '_profile_dirs', None) or [])
                              if p not in old_profiles]

        step("正在启动新的浏览器…")
        self.driver = None
        try:
            self.driver = self._create_driver()
        except Exception as exc:
            message = f"新浏览器没能起来：{str(exc)[:160]}"
            logger.error(f"重启浏览器失败: {message}")
            return False, message

        # 弹窗监控线程是长跑线程，换 driver 而不是再起一条，否则两条线程会抢着点
        watcher = getattr(self, 'popup_watcher', None)
        if watcher is not None and hasattr(watcher, 'set_driver'):
            watcher.set_driver(self.driver)
        else:
            self.popup_watcher = PopupWatcher(self.driver)

        step("正在重新登录…")
        try:
            logged_in = self._login()
        except Exception as exc:
            logged_in = False
            self._login_last_error = str(exc)[:120]
        if not logged_in:
            detail = (self._login_last_error or '').strip() or '登录未完成'
            return False, f"浏览器已重启，但登录没有完成：{detail}"

        tail = '（旧浏览器未能正常关闭，已按进程回收处理）' if not closed and old_driver else ''
        return True, "浏览器已重启并重新登录" + tail

    def start(self):
        # config_path 要传进去：题库的「认教材映射」与「错题表」都放在配置组目录下
        solver = AISolver(self.driver, self.config,
                          getattr(self, 'config_path', '') or 'config.json')

        self.gui = FluentModernGUI(self.driver, solver, self, globals())

        threading.Thread(target=self.popup_watcher.run, daemon=True).start()
        threading.Thread(target=self._background_login_flow, daemon=True).start()

        self.gui.mainloop()

        return True

    def _background_login_flow(self):
        gui_log_queue.put(" 正在与 U校园 建立连接，请稍候...")
        success = self._login()
        if success:
            self.gui.after(0, self.gui.enable_scan_button)
            return
        # 登录失败要把界面从「初始化中」拉出来：只留一行日志的话，用户看着
        # 一直转圈，不知道该去浏览器里手动登录。
        notice = getattr(self.gui, 'notify_login_failed', None)
        if notice is not None:
            detail = (self._login_last_error or "").strip() or "自动登录未完成"
            try:
                self.gui.after(0, lambda: notice(detail))
            except Exception:
                pass

    def _set_popup_paused(self, paused: bool) -> None:
        """暂停/恢复弹窗监控线程（3.9.32）。

        登录、重启浏览器这两段有严格的先后依赖（等跳转、填表、点登录），
        弹窗线程每 0.8 秒插一次 execute_script 会跟它们抢同一个 WebDriver：
        实测把一次 driver.get 从 2.69 秒拖到 3.33 秒，极端时直接撞出
        `HTTPConnectionPool(... WinError 10061)` —— 用户日志里那条「操作失败」
        就是它。这两段本来也不需要顺手点弹窗，暂停没损失。
        """
        # 用计数而不是布尔：restart_browser 会包住 _login，两层都暂停时
        # 内层恢复不能把外层也一起放开。
        depth = getattr(self, '_popup_pause_depth', 0)
        depth = depth + 1 if paused else max(0, depth - 1)
        self._popup_pause_depth = depth
        watcher = getattr(self, 'popup_watcher', None)
        if watcher is None:
            return
        try:
            if depth > 0:
                watcher.pause()
            else:
                watcher.resume()
        except Exception as exc:
            logger.debug("弹窗监控暂停/恢复失败: %s", str(exc)[:80])

    def _login(self) -> bool:
        """登录流程入口：登录期间先让弹窗监控让开（3.9.32），再走 _login_impl。

        顺带记一条耗时：用户反馈「登录太慢」时，日志里能直接看到这一次花了多少秒，
        不用再靠猜。超过 15 秒时界面上也提示一句，说明慢在网络而不是卡死。
        """
        started = time.time()
        self._set_popup_paused(True)
        try:
            ok = self._login_impl()
        finally:
            self._set_popup_paused(False)
        elapsed = time.time() - started
        logger.info("登录流程结束: %s，用时 %.2f 秒",
                    "成功" if ok else "未完成", elapsed)
        if elapsed >= 15.0:
            gui_log_queue.put(f"【慢】本次登录用了 {elapsed:.0f} 秒，"
                              "多半是网络慢；程序已经把能省掉的等待都省了。")
        return ok

    # 3.9.32：登录页上「直接点登录」用的按钮选择器。新版账号中心把表单放在
    # tab 面板里，老版 SSO 直接在 form 内，两套都要覆盖；顺序由新到旧。
    LOGIN_BUTTON_SELECTORS = (
        '[id^="rc-tabs-"][id$="-panel-1"] form button',
        '.usso-login-form button[type="submit"]',
        '.usso-form button[type="submit"]',
        'form button[type="submit"]',
        'button.usso-btn-primary',
    )

    def _find_login_button(self):
        """找当前页面上可点的「登录」按钮，没有就返回 None（3.9.32）。"""
        for selector in self.LOGIN_BUTTON_SELECTORS:
            try:
                for button in self.driver.find_elements(By.CSS_SELECTOR, selector):
                    try:
                        if button.is_displayed() and button.is_enabled():
                            return button
                    except Exception:
                        continue
            except Exception:
                continue
        return None

    def try_submit_login_form(self, timeout: float = 20.0) -> bool:
        """页面上已经有账号表单时，直接点「登录」并等结果（3.9.32，用户 m01172）。

        场景：用户在浏览器里自己把账号、密码、验证码都填好了，只是不想再点一次
        「登录」再回软件点「重新检测登录」。所以这里**不填字段、不导航**——填了
        反而会把用户手输的内容覆盖掉；点完就轮询登录态。

        返回 True 表示点完并且确实登上去了；返回 False 时调用方再退回原本按
        config 的登录流程（那条路会自己填账号密码）。
        """
        driver = getattr(self, 'driver', None)
        if driver is None:
            return False
        try:
            if not driver.find_elements(By.ID, 'username'):
                # 页面上没有账号表单：可能已经登好了，也可能在别的页，交给调用方判断。
                return False
        except Exception:
            return False
        button = self._find_login_button()
        if button is None:
            gui_log_queue.put(" 页面上有账号表单，但没找到可点的「登录」按钮。")
            return False

        paused = getattr(self, '_set_popup_paused', None)
        try:
            if paused is not None:
                paused(True)
            try:
                baseline = read_login_error(driver)
            except Exception:
                baseline = ''
            gui_log_queue.put(" 页面上已经有账号表单，直接替你点「登录」并等待结果...")
            try:
                button.click()
            except Exception as exc:
                logger.debug("点击登录按钮失败: %s", str(exc)[:100])
                gui_log_queue.put(" 点「登录」没成功，改用配置的账号密码重新登录。")
                return False

            def _tick(elapsed):
                gui_log_queue.put(f"【等待】已等待 {int(elapsed)} 秒，仍在等平台返回登录结果...")

            ok, reason = wait_login_result(driver, max(5.0, float(timeout)),
                                           on_tick=_tick, baseline=baseline)
            if not ok:
                self._login_last_error = reason
                gui_log_queue.put(f" 直接点登录没有成功（{reason}），"
                                  "改用配置的账号密码重新登录。")
                logger.info("重新检测：直接点登录未成功 %s", reason)
                return False

            logger.info("重新检测：直接点登录成功")
            try:
                self._ensure_home_rendered(timeout=15.0)
            except Exception:
                pass
            try:
                self.anti_anti_cheat()
            except Exception as exc:
                logger.debug("直接点登录后同步凭据失败: %s", str(exc)[:100])
            try:
                self._after_login_dialogs()
            except Exception:
                pass
            gui_log_queue.put(" 直接点登录成功，登录验证握手完成！")
            return True
        finally:
            if paused is not None:
                paused(False)

    def _login_impl(self) -> bool:
        """登录流程（3.9.21 按 m00809 重排顺序）。

        顺序改成「先探登录态，再决定要不要走配置登录」：
        - 浏览器里已经有可用会话 -> 直接复用，绝不 driver.get() 把它冲掉；
        - 页面已经在账号表单上（用户自己手输）-> 就地填表，不再导航；
        - 以上都没有 -> 才按 config.url / 默认入口走一次。
        提交之后改用 wait_login_result 轮询（0.2 秒一拍），
        密码错这类红字一出现就立刻判失败，不再干等满 120 秒。
        """
        self._login_last_error = ''
        try:
            login_url = self.config.url or DEFAULT_LOGIN_URL

            # ① 先探：已经在登录态就直接复用。原来这里第一句就 get(login_url)，
            #    用户刚在浏览器里登好、页面还没渲染完就被刷回登录页——这就是
            #    m00809 第 2 条说的「顺序反了」。
            if self._session_ready(wait=0.0):
                gui_log_queue.put(" 浏览器里已有有效登录会话，直接复用，不重新打开登录页。")
                self._ensure_home_rendered()
                self.anti_anti_cheat()
                self._after_login_dialogs()
                gui_log_queue.put(" 登录验证握手成功！")
                return True

            # ② 用户可能正停在登录表单上打字，就地填，别再导航一次。
            #    空白页（about:blank/data:）不可能有表单，直接跳过这 1 秒探测。
            try:
                cur_url = (self.driver.current_url or '')
            except Exception:
                cur_url = ''
            if cur_url.startswith('http'):
                username = self._find_login_form(timeout=1.0)
            else:
                username = None
            if username is not None:
                gui_log_queue.put(" 当前页面已经是账号表单，就地登录，不重新导航。")
            else:
                self._goto(login_url)
                username = self._find_login_form(timeout=8.0)

            # ③ SSO 直接把人送回 ucloud 首页时，会话其实还在（页面可能还在渲染）。
            #    只在已经停在 ucloud 域时才多等这几秒——停在登录页上等是白等。
            if username is None:
                try:
                    after_nav = self.driver.current_url or ''
                except Exception:
                    after_nav = ''
                if after_nav.startswith('https://ucloud.unipus.cn/') and \
                        self._session_ready(wait=8.0):
                    gui_log_queue.put(" 检测到已有 U校园 登录会话，继续使用当前会话。")
                    self._ensure_home_rendered()
                    self.anti_anti_cheat()
                    self._after_login_dialogs()
                    gui_log_queue.put(" 登录验证握手成功！")
                    return True

            # ④ 配置的是自定义入口且没出表单，退回兼容登录入口再试一次
            if username is None and login_url != DEFAULT_LOGIN_URL:
                gui_log_queue.put(" 登录地址未显示账号表单，正在使用兼容登录入口...")
                self._goto(DEFAULT_LOGIN_URL)
                username = self._find_login_form(timeout=8.0)

            if username is None:
                self._login_last_error = "登录页没有出现账号输入框"
                gui_log_queue.put("!! 登录页没有出现账号输入框：请检查网络，"
                                  "或在浏览器里手动登录后点「重新检测登录」。")
                return False

            if username is not None:
                password = WebDriverWait(self.driver, 20).until(
                    EC.element_to_be_clickable((By.ID, 'password')))
                agreement_check = self.driver.find_element(By.ID, 'agreement')
                # 「记住我」会把上次账号预填进输入框，而 clear() 对 React 受控
                # 输入框不生效，直接把账号追加成两遍导致登录失败，这里统一走
                # 原生 setter + input 事件写入，并回读校验。
                self._fill_login_input(username, self.config.username, '账号')
                self._fill_login_input(password, self.config.password, '密码')
                if not agreement_check.is_selected():
                    agreement_control = WebDriverWait(self.driver, 20).until(
                        EC.element_to_be_clickable((
                            By.CSS_SELECTOR,
                            'label.usso-agreements-checkbox .usso-checkbox'
                        )))
                    agreement_control.click()
                    # 新版账号中心点击协议会弹「服务协议与隐私政策」确认框，
                    # 必须再点一次「同意」，否则协议不会勾选、登录会被拦下。
                    try:
                        for agree_button in self.driver.find_elements(
                                By.CSS_SELECTOR, '.usso-modal-agreement .usso-btn-primary'):
                            if agree_button.is_displayed():
                                agree_button.click()
                                gui_log_queue.put(" 已确认服务协议与隐私政策")
                                break
                    except Exception:
                        pass

                login_btn = WebDriverWait(self.driver, 20).until(
                    EC.element_to_be_clickable((
                        By.CSS_SELECTOR,
                        '[id^="rc-tabs-"][id$="-panel-1"] form button'
                    )))
                # 点登录之前先把页面上已有的红字记下来，避免上次失败的残留
                # 让这次重试被立刻判死。
                stale_error = read_login_error(self.driver)
                login_btn.click()

                gui_log_queue.put(" 如果遇到验证码，请在弹出的浏览器中手动进行人机验证。")
                gui_log_queue.put("【等待】正在智能轮询登录状态...")

                def _tick(elapsed):
                    gui_log_queue.put(f"【等待】已等待 {int(elapsed)} 秒，仍在等平台返回登录结果...")

                # 3.9.21：0.2 秒一拍，并且盯着页面上的失败提示——密码错立刻收手，
                # 不再像原来那样只能等地址变化、干等满 120 秒。
                ok, reason = wait_login_result(self.driver, 120.0, on_tick=_tick,
                                               baseline=stale_error)
                if not ok:
                    self._login_last_error = reason
                    gui_log_queue.put(f"!! 登录未通过：{reason}")
                    if '超时' in reason:
                        gui_log_queue.put(" 如果验证码还没点完，请在浏览器里继续手动登录，"
                                          "成功后点「重新检测登录」。")
                    else:
                        gui_log_queue.put(" 请确认账号密码，或直接在浏览器里手动登录成功后"
                                          "点「重新检测登录」。")
                    logger.warning("登录未通过: %s", reason)
                    return False

            self.anti_anti_cheat()
            self._after_login_dialogs()

            gui_log_queue.put(" 登录验证握手成功！")
            return True

        except Exception as e:
            error_msg = str(e)
            self._login_last_error = error_msg[:120]
            gui_log_queue.put(f" 登录执行流阻断: {error_msg[:50]}")
            logger.error(f"详细错误: {error_msg}", exc_info=True)
            return False

    def _session_ready(self, wait: float = 3.0) -> bool:
        """浏览器里是不是已经有一个可用的登录会话（3.9.21）。

        「重新检测登录」和启动时的自动登录都先走这里：已经在登录态就绝不再
        driver.get()，否则会把用户刚登好的页面冲回登录页（m00809 第 2 条）。
        wait 秒内每一拍都查一次，页面刚好在渲染也能赶上。
        """
        deadline = time.time() + max(0.0, float(wait))
        while True:
            try:
                url = self.driver.current_url or ''
            except Exception:
                url = ''
            if url.startswith('https://ucloud.unipus.cn/'):
                try:
                    on_form = bool(self.driver.find_elements(By.ID, 'username'))
                except Exception:
                    on_form = False
                if not on_form:
                    try:
                        if self._has_live_auth(self.driver):
                            return True
                        if self._home_ready(self.driver):
                            return True
                    except Exception:
                        pass
            elif not url.startswith('http'):
                # about:blank / 导航中途：页面上没有会话可复用，别在这儿空转。
                return False
            if time.time() >= deadline:
                return False
            time.sleep(LOGIN_POLL_INTERVAL)

    def _ensure_home_rendered(self, timeout: float = 45.0) -> bool:
        """确认真的进到主画面了；卡在「加载中」骨架屏就去掉一次性 ticket 再进一次（3.9.22）。

        典型场景：SSO 把人送回 /home?ticket=ST-xxx，ticket 已经被消费掉，SPA 的
        骨架屏会一直转下去（body 里只有「加载中」三个字），换网络也没用。
        这时 cookie 里的 jwt 是好的，所以 _session_ready / _has_live_auth 都说
        「有登录态」——但页面根本没渲染，用户看到的就是浏览器一直在转。

        只在「已经落在 ucloud 域 + 凭据有效」时才动手，绝不把用户从登录页拽走。
        """
        try:
            if self._home_ready(self.driver):
                return True
        except Exception:
            pass
        try:
            cur = self.driver.current_url or ''
        except Exception:
            cur = ''
        if not cur.startswith('https://ucloud.unipus.cn/'):
            return False
        try:
            if not self._has_live_auth(self.driver):
                return False
        except Exception:
            return False
        gui_log_queue.put(" 页面停在「加载中」：去掉一次性 ticket，重新进首页等它渲染...")
        try:
            self._goto(UCLOUD_HOME_URL)
        except Exception:
            return False
        deadline = time.time() + max(1.0, float(timeout))
        while time.time() < deadline:
            try:
                if self._home_ready(self.driver):
                    gui_log_queue.put(" 首页渲染完成，可以正常操作了。")
                    return True
            except Exception:
                pass
            time.sleep(LOGIN_POLL_INTERVAL)
        gui_log_queue.put("!! 首页仍然没有渲染出来（可能是网络慢）：可以在浏览器里手动刷新一次，"
                          "或再点一次「重新检测登录」。")
        return False

    def _find_login_form(self, timeout: float = 8.0):
        """等账号输入框出现；出不来就返回 None（3.9.21）。"""
        try:
            return WebDriverWait(self.driver, max(0.1, float(timeout)),
                                 poll_frequency=LOGIN_POLL_INTERVAL).until(
                EC.element_to_be_clickable((By.ID, 'username')))
        except Exception:
            return None

    def _after_login_dialogs(self):
        """登录成功后点掉页面上的「知道了」与防作弊公告（3.9.21 抽出来复用）。

        3.9.32：原来是两段 `WebDriverWait(5).until(presence)`。这两个弹窗绝大多数
        时候根本不出现，于是每次登录都白等满 5+5=10 秒（实测恒定 5.10 秒，两段
        合起来把这套流程的固定开销抬得很高）。改成「先瞄一眼，有就点，没有就只
        等 0.8 秒」——弹窗真出现时它就在 DOM 里，第一眼就能抓到。
        """
        self._click_if_present(
            '/html/body/div[3]/div/div[2]/div/div[2]/div/div/div/div[4]/button', wait=0.8)
        self._click_if_present(
            '/html/body/div[4]/div/div/div/div[2]/div/div/div[4]/div[5]', wait=0.8)

    def _click_if_present(self, xpath: str, wait: float = 0.8) -> bool:
        """页面上有这个元素就点掉，没有就最多等 wait 秒（3.9.32）。"""
        try:
            found = self.driver.find_elements(By.XPATH, xpath)
            if not found:
                found = WebDriverWait(self.driver, max(0.1, float(wait)),
                                      poll_frequency=LOGIN_POLL_INTERVAL).until(
                    EC.presence_of_all_elements_located((By.XPATH, xpath)))
            if found:
                found[0].click()
                return True
        except Exception:
            return False
        return False

    def _sync_auth_state(self, legacy_token: Optional[str], configured_jwt: Optional[str]) -> Dict[str, Any]:
        """同步旧版存储、新版门户状态和共享 JWT cookie。"""
        cookie = self.driver.get_cookie("jwt") or {}
        cookie_jwt = cookie.get("value") or ""
        return self.driver.execute_script("""
            const configuredLegacy = arguments[0];
            const configuredJwt = arguments[1];
            const cookieJwt = arguments[2] || '';
            let legacy = null;
            const legacyRaw = localStorage.getItem('__token');
            if (legacyRaw) {
                try { legacy = JSON.parse(legacyRaw); }
                catch (_) { localStorage.removeItem('__token'); }
            }

            let portal = {};
            try { portal = JSON.parse(localStorage.getItem('PORTAL_STATE_PERSISTENT') || '{}') || {}; }
            catch (_) {}

            const liveJwt = legacy && legacy.jwt;
            const portalJwt = portal.Authorization || (portal.tokenInfo && portal.tokenInfo.jwt);
            const existingJwt = liveJwt || portalJwt || cookieJwt || '';
            let jwt = existingJwt || configuredJwt || '';
            let source = liveJwt ? 'legacy' : portalJwt ? 'portal' : cookieJwt ? 'cookie' : configuredJwt ? 'configured' : 'none';

            if (!existingJwt && configuredLegacy) {
                try {
                    legacy = JSON.parse(configuredLegacy);
                    jwt = legacy.jwt || jwt;
                    source = 'configured-legacy';
                    localStorage.setItem('__token', JSON.stringify(legacy));
                } catch (_) {}
            }

            if (jwt) {
                if (!portalJwt) {
                    portal.Authorization = jwt;
                    portal.tokenInfo = Object.assign({}, portal.tokenInfo || {}, {jwt});
                    localStorage.setItem('PORTAL_STATE_PERSISTENT', JSON.stringify(portal));
                }
                if (!cookieJwt) {
                    document.cookie = 'jwt=' + jwt + '; domain=.unipus.cn; path=/; Secure; SameSite=None';
                }
            }

            return {
                source,
                hasLegacy: !!(legacy && legacy.jwt),
                hasPortal: !!(portal.Authorization || (portal.tokenInfo && portal.tokenInfo.jwt))
            };
        """, legacy_token, configured_jwt, cookie_jwt)

    @staticmethod
    def _fill_login_input(element, value: str, label: str = '输入框') -> bool:
        """可靠写入登录表单：原生 setter + input/change 事件，最后回读校验。

        账号中心是 React 受控组件，「记住我」会预填旧账号，而 Selenium 的
        clear() 不一定能清掉受控状态（会变成把新值追加到旧值后面），
        所以这里先整体替换 value，再派发事件让框架同步 state。
        """
        script = """
            const el = arguments[0], value = arguments[1];
            el.focus();
            const proto = Object.getPrototypeOf(el);
            const desc = Object.getOwnPropertyDescriptor(proto, 'value');
            if (desc && desc.set) { desc.set.call(el, value); } else { el.value = value; }
            el.dispatchEvent(new Event('input', {bubbles: true}));
            el.dispatchEvent(new Event('change', {bubbles: true}));
            return el.value;
        """
        try:
            written = element.parent.execute_script(script, element, value)
        except Exception as exc:
            print(f"  {label}写入异常: {str(exc)[:60]}")
            written = None
        if written == value:
            return True

        # 兜底：聚焦后全选删除，再逐字符输入
        try:
            element.click()
            element.send_keys(Keys.CONTROL, 'a')
            element.send_keys(Keys.DELETE)
            element.send_keys(value)
            written = element.get_attribute('value') or ''
        except Exception as exc:
            print(f"  {label}键盘写入异常: {str(exc)[:60]}")
            return False
        if written != value:
            print(f"  {label}写入校验失败: 期望 {value!r}, 实际 {written!r}")
            return False
        return True

    @staticmethod
    def _login_required(driver=None, check_credentials: bool = True) -> bool:
        """页面是否已经退回登录流程——见模块级 detect_login_required。"""
        return detect_login_required(driver, check_credentials=check_credentials)

    @staticmethod
    def _has_live_auth(driver) -> bool:
        return has_live_auth(driver)

    @staticmethod
    def _home_ready(driver) -> bool:
        try:
            cookie = driver.get_cookie("jwt") or {}
            return bool(driver.execute_script("""
                if (location.hostname !== 'ucloud.unipus.cn') return false;
                let legacy = null;
                let portal = null;
                try { legacy = JSON.parse(localStorage.getItem('__token') || 'null'); } catch (_) {}
                try { portal = JSON.parse(localStorage.getItem('PORTAL_STATE_PERSISTENT') || 'null'); } catch (_) {}
                const loading = document.querySelector('#root-loading');
                const loadingVisible = loading && getComputedStyle(loading).display !== 'none';
                const root = document.querySelector('#root');
                const rendered = !!(root && (root.innerText || '').trim().length > 20);
                const authenticated = !!((legacy && legacy.jwt) ||
                    (portal && (portal.Authorization || (portal.tokenInfo && portal.tokenInfo.jwt))) || arguments[0]);
                return authenticated && rendered && !loadingVisible;
            """, cookie.get("value") or ""))
        except Exception:
            return False

    def anti_anti_cheat(self):
        """优先使用本次 SSO 会话，并兼容旧版完整 token 与新版 JWT。

        3.9.32：原来两处都是 `WebDriverWait(self.driver, 45)`，网络一慢就干等满 45
        秒（用户日志里那段 90 秒静默就是这两处各等满一次）。改成自己的轮询：
        - 凭据：最多 20 秒，命中就立刻往下走（正常时 1 秒内就有）；等不到且配置里
          没有 token 才抛错，行为与原来一致。
        - 首页渲染：最多 25 秒，等不到先走一次 `_ensure_home_rendered`（去掉一次性
          ticket 重进），还不行只提示不中断 —— jwt 已经在 localStorage/cookie 里了，
          后面的扫描自己会重试导航。
        """
        legacy_token, configured_jwt = _parse_auth_token(self.config.token_full)
        if self.config.token_full and not configured_jwt:
            print(" 配置的 token_full 格式无效，改用本次登录会话")

        if not self._wait_until(self._has_live_auth, WAIT_AUTH_SECONDS):
            if not configured_jwt:
                raise TimeoutException(
                    f"等待登录凭据超时（{WAIT_AUTH_SECONDS:.0f} 秒）")
            print(" 未检测到实时登录凭据，使用配置中的 token")

        state = self._sync_auth_state(legacy_token, configured_jwt)
        print(f" 登录认证来源: {state.get('source', 'unknown')}")

        # Remove the one-time ticket from the URL; a consumed ticket can leave the SPA loading forever.
        try:
            self._goto(UCLOUD_HOME_URL)
        except Exception as exc:
            logger.debug("进入首页失败（继续按凭据判定）: %s", str(exc)[:100])
        if not self._wait_until(self._home_ready, WAIT_HOME_SECONDS):
            print(" 首页渲染偏慢（可能是网络），先按已有凭据继续，扫描时会重试。")
            try:
                self._ensure_home_rendered(timeout=10.0)
            except Exception:
                pass
        self._sync_auth_state(legacy_token, configured_jwt)

    def _goto(self, url: str) -> bool:
        """导航到 url；页面加载超时不当失败（3.9.32）。

        3.9.32 给驱动设了 30 秒页面加载上限（原来默认 300 秒，网络卡住就一直挂着）。
        超时的意思是「等不到 load 事件」，页面往往已经能操作了，所以这里吞掉
        TimeoutException 继续往下走，由 _find_login_form / _home_ready 去判断。
        其它异常（连接被拒、会话丢了）照旧往上报。
        """
        try:
            self.driver.get(url)
            return True
        except TimeoutException as exc:
            logger.warning("页面加载超时（%s 秒），按当前已渲染内容继续: %s",
                           int(PAGE_LOAD_TIMEOUT), str(exc)[:80])
            gui_log_queue.put(f"【慢】页面 {int(PAGE_LOAD_TIMEOUT)} 秒还没加载完，"
                              "先按已渲染的部分继续。")
            return False

    def _wait_until(self, predicate, timeout: float, poll: float = None) -> bool:
        """轮询 predicate(driver) 直到为真（3.9.32）。

        用来替换 `WebDriverWait(driver, 45)`：命中就立刻返回，不必等满上限；
        顺便把驱动断连这类异常收成 False，别让一次网络抖动把整条登录链打断。
        """
        interval = LOGIN_POLL_INTERVAL if poll is None else max(0.05, float(poll))
        deadline = time.time() + max(0.0, float(timeout))
        while True:
            try:
                if predicate(self.driver):
                    return True
            except Exception:
                pass
            if time.time() >= deadline:
                return False
            time.sleep(interval)



class PopupWatcher:
    """弹窗监控器"""

    # 3.9.32：节拍从 0.5 秒放宽到 0.8 秒。实测一个每 0.5 秒发一次
    # execute_script 的线程会把同一 driver 上的 driver.get 从 2.69 秒拖到
    # 3.33 秒（+24%），单次 execute_script 被拖到 1.3~1.5 秒 —— 登录和扫描
    # 期间这个线程只是顺手点「知道了」，没必要占那么密的节拍。
    INTERVAL = 0.8

    def __init__(self, driver):
        self.driver = driver
        # P1-5 重启浏览器：这个线程是 while True 长跑，重启时必须能换到新 driver，
        # 否则它会一直对着已关闭的旧会话执行脚本，日志里刷一堆「no such session」。
        self._lock = threading.Lock()
        # 3.9.32：登录/重启期间要暂停。Selenium 的 WebDriver 不是线程安全的，
        # 这个线程插一脚会让等跳转、填表这些有先后依赖的命令变慢甚至撞死连接
        # （用户日志里的 HTTPConnectionPool(... WinError 10061) 就是这么来的）。
        self._paused = threading.Event()

    def set_driver(self, driver):
        with self._lock:
            self.driver = driver

    def pause(self):
        """登录/重启期间暂停踩点：别和主流程抢同一个 driver。"""
        self._paused.set()

    def resume(self):
        self._paused.clear()

    def run(self):
        while True:
            if self._paused.is_set():
                # 暂停期间连 execute_script 都不发（3.9.32）：这一拍睡过去就行。
                time.sleep(self.INTERVAL)
                continue
            try:
                self._click_known_buttons()
            except Exception as e:
                error_msg = str(e)
                if _is_driver_gone(error_msg):
                    # 浏览器已经关了（重启 / 退出过程中）：别每拍刷一条同样的堆栈，
                    # 用户日志里那条 10061 就是这样刷出来的 17 秒。
                    logger.debug('弹窗监控未连上浏览器: %s', error_msg[:80])
                else:
                    print(f"操作失败: {error_msg[:50]}")
                    logger.error(f"详细错误: {error_msg}", exc_info=True)
            time.sleep(self.INTERVAL)

    def _click_known_buttons(self):
        js = """
        function findBtn(w) {
            const selectors = [
                '.know-box .iKnow',
                '.ant-modal-confirm-btns .ant-btn-primary',
                '.system-info-cloud-ok-button'
            ];
            for (let sel of selectors) {
                const b = w.document.querySelector(sel);
                if (b) return b;
            }
            return null;
        }
        function clickBtn(btn) {
            ['mouseover','mousedown','mouseup','click'].forEach(ev => {
                btn.dispatchEvent(new MouseEvent(ev, {bubbles:true}));
            });
            btn.click();
        }
        let btn = findBtn(window);
        if (btn) { clickBtn(btn); return true; }
        for (let i=0; i<window.frames.length; i++) {
            try {
                btn = findBtn(window.frames[i]);
                if (btn) { clickBtn(btn); return true; }
            } catch(e) {}
        }
        return false;
        """
        # 取一眼当前 driver：重启浏览器的时候 set_driver 会把它换掉，
        # 这一拍还在跑的旧 driver 可能已经关了，异常由 run() 的 try 兜住。
        with self._lock:
            driver = self.driver
        if driver is None:
            return
        # 暂停检查放在取 driver 之后：pause() 刚设上时这一拍就不再发命令了。
        if self._paused.is_set():
            return
        driver.execute_script(js)

# 3.9.34：启动配置页建出来的 QApplication 必须留一个模块级引用。
# 只写在函数里的局部变量会在 resolve_startup_profile 返回后被回收，
# 而 qfluentwidgets 的 qconfig 挂在 QApplication 上 —— 一旦一起被销毁，
# 后面 FluentModernGUI 里的 setTheme() 会抛
# 「wrapped C/C++ object of type QConfig has been deleted」，
# 表现就是「浏览器开了、界面没出来、程序直接结束」。
_STARTUP_QT_APP = None


def parse_profile_arg(argv=None):
    """从命令行取 --profile 的值（组 id 或组名都认）。

    3.9.33（Moon）：重启和多开都靠它把「用哪一组配置」传下去 ——
    带了 --profile 就不再弹启动配置页，直接按这组登录。
    """
    items = list(sys.argv[1:] if argv is None else argv)
    found = ''
    for i, item in enumerate(items):
        if item == '--profile':
            if i + 1 < len(items):
                found = items[i + 1].strip()
        elif item.startswith('--profile='):
            found = item.split('=', 1)[1].strip()
    # 3.9.62（用户 m00500）：取**最后一个**。正常情况下命令行里只有一个
    # --profile（重启拼命令行时会先剔掉旧的），真出现多个时越靠后越新；
    # 取第一个会让用户在设置页换的组永远不生效。
    return found


def resolve_startup_profile(profile_key: str = ''):
    """决定这次用哪一组配置，返回 (组 id, 配置绝对路径, 组名)；取消启动返回 None。

    顺序（用户 m01296 / m01393 第 1 条）：
    1. 命令行 --profile 给了有效组：直接用，不弹框（重启 / 多开走这条）；
    2. 否则弹启动配置页：填完点「用这组启动」才返回，此时浏览器还没起；
    3. 弹不出来（没有图形环境、Qt 起不来）：退回项目根 config.json，不让程序起不来。
    """
    from ui import profiles as ui_profiles

    try:
        ui_profiles.ensure_layout()
    except Exception as exc:
        print(f" 配置组索引初始化失败（继续用根 config.json）: {str(exc)[:100]}")

    if profile_key:
        try:
            group = ui_profiles.find_group(profile_key)
        except Exception:
            group = None
        if group:
            try:
                ui_profiles.set_last_group(group['id'])
            except Exception:
                pass
            print(f" 使用命令行指定的配置组: {group['name']} ({group['id']})")
            return group['id'], group['path'], group['name']
        print(f" 命令行指定的配置组不存在: {profile_key}，改为弹出启动配置页")

    try:
        from PyQt5.QtGui import QColor
        from PyQt5.QtWidgets import QApplication
        from qfluentwidgets import Theme, setTheme, setThemeColor
        from ui import adaptive as ui_adaptive
        from ui import theme as ui_theme
        from ui.widgets.profile_dialog import ask_startup_profile
    except Exception as exc:
        print(f" 启动配置页不可用（继续用根 config.json）: {str(exc)[:100]}")
        return '', os.path.join(BASE_DIR, 'config.json'), ''

    global _STARTUP_QT_APP

    try:
        ui_adaptive.configure_high_dpi()
        app = QApplication.instance() or QApplication(sys.argv)
        # 3.9.34：这一句是本函数的命门，别改成局部变量。
        _STARTUP_QT_APP = app
        ui_adaptive.apply_app_font(app)
        setTheme(Theme.DARK)
        # 3.9.49：主题色必须显式设成琥珀，否则 PrimaryPushButton / 开关 /
        # 滚动条仍然是 qfluentwidgets 的默认蓝，启动页主按钮会一块蓝。
        try:
            setThemeColor(QColor(ui_theme.ACCENT))
        except Exception:
            pass
        app.setStyleSheet("")
        # 启动页也要吃到全局 QSS（字体栈、焦点环、滚动条），否则纯默认样式。
        try:
            app.setStyleSheet(ui_theme.build_qss(ui_adaptive.font_scale()))
        except Exception:
            pass
        picked = ask_startup_profile(scale=ui_adaptive.font_scale(), 
                                     group_id=ui_profiles.last_group_id())
    except Exception as exc:
        print(f" 启动配置页出错（继续用根 config.json）: {str(exc)[:100]}")
        return '', os.path.join(BASE_DIR, 'config.json'), ''

    if not picked:
        return None
    group_id, path = picked
    group = None
    try:
        group = ui_profiles.get_group(group_id)
    except Exception:
        group = None
    name = (group or {}).get('name', '')
    return group_id, path, name


if __name__ == '__main__':
    print('*' * 25 + "Unipus-Helper" + '*' * 25)

    # 先把临时目录换成可写的：受限环境下 Edge 启动会因为系统 TEMP 不可写而失败
    ensure_writable_temp_dir()

    skip_check = '--skip-check' in sys.argv

    if not skip_check:
        print("\n 提示：")
        print("   - 首次运行需要检查环境")
        print("   - 语音识别需要 FFmpeg（约130MB，可自动安装）")
        print("   - 如检查通过但无法启动，使用 --skip-check 跳过")

    # 3.9.33（Moon）：先让用户选配置组 / 填配置，再起浏览器。
    # 顺序不能反 —— 用户要的就是「不要先跳浏览器」。
    picked = resolve_startup_profile(parse_profile_arg())
    if picked is None:
        print("\n 已取消启动（没有选择配置组），浏览器没有打开。")
        sys.exit(0)
    group_id, config_path, group_name = picked

    logger = setup_logging(group_id, group_name)
    if group_id:
        logger.info("本次启动使用配置组: %s (%s)，配置文件: %s",
                    group_name or group_id, group_id, config_path)

    try:
        bot = UCampusBot(config_path, skip_check=skip_check,
                         group_id=group_id, group_name=group_name)
        bot.start()
    except Exception as e:
        error_msg = str(e)
        print(f"\n 程序运行失败: {error_msg[:100]}")
        logger.error(f"程序异常: {error_msg}", exc_info=True)
        pause_before_exit("\n按任意键退出...")






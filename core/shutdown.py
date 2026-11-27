# -*- coding: utf-8 -*-
"""安全退出：关浏览器 -> 收驱动进程 -> 清临时 profile。

设计约束（为什么单独抽一个模块）：
1. 不 import PyQt，纯 python，能被无界面脚本直接测。
2. 每一步都通过 on_step 回调把中文进度文案吐出去，GUI 拿它刷遮罩，
   所以「正在安全退出」的动画是真的在跟着步骤走，不是假装转圈。
3. 任何一步失败都不阻断后面步骤：浏览器关不掉也要去收驱动，
   驱动收不掉也要去删临时目录，最后一定要退出软件，不能把用户卡在遮罩里。

用户说的「插件」= msedgedriver 驱动进程（浏览器启动参数里没有任何扩展），
加上它派生出来的临时 profile 目录 ucampus_*，这三样要一起收干净。
"""
import json
import os
import shutil
import signal
import subprocess
import tempfile
import time

# 本项目给 Edge 建的临时 profile 前缀（UnipusAI_Helper.py 里 tempfile.mkdtemp 用的）
PROFILE_PREFIX = "ucampus_"
# 删除目录的尝试次数/间隔：浏览器刚退出时文件句柄可能还没释放
RMTREE_RETRIES = 6
RMTREE_DELAY = 0.2
# 别人实例的 profile 不动：只清 5 分钟以前的残留
STALE_AGE_SECONDS = 300.0


def quit_driver(driver) -> bool:
    """让浏览器自己关。返回是否没抛异常。"""
    if driver is None:
        return False
    try:
        driver.quit()
        return True
    except Exception:
        return False


def service_process(driver):
    """拿到驱动进程的 Popen 句柄（selenium Service.process），拿不到就 None。"""
    service = getattr(driver, "service", None)
    if service is None:
        return None
    return getattr(service, "process", None)


def stop_service_process(driver, timeout: float = 3.0) -> bool:
    """driver.quit() 卡住时兜底：直接 terminate / kill 驱动进程。"""
    process = service_process(driver)
    if process is None:
        return False
    try:
        if process.poll() is not None:
            return False
    except Exception:
        pass
    stopped = False
    try:
        process.terminate()
        stopped = True
    except Exception:
        pass
    try:
        process.wait(timeout=timeout)
    except Exception:
        try:
            process.kill()
            stopped = True
        except Exception:
            pass
    return stopped


# ---------------------------------------------------------------- 残留进程回收
# 用户实测：点完安全退出，任务管理器里仍留着 msedge，TEMP 下会多几个 ucampus_* 目录。
# 原因有三层：
#   1. driver.quit() 只让 WebDriver 会话结束，Edge 自己派生的渲染/GPU 子进程不一定跟着退；
#   2. 拿不到 service.process 句柄时连 msedgedriver 都收不掉（这就是「驱动」那一步
#      在日志里经常没有输出的原因）；
#   3. 进程还活着就占着 user-data-dir 里的文件，后面的 rmtree 只能静默失败。
# 所以清目录之前，先按「命令行里带本次 profile 目录」+「父进程就是我们」两条精确回收。
# 只认本次会话自己的东西：用户自己开的 Edge、另起的第二个实例都不动。
# 3.9.44（P1-6）：Chrome 后端一并纳入回收范围。
# 只按名字匹配还不够——下面一律再叠「命令行带本次 profile」或「父进程是我们」
# 两条精确条件，所以用户自己开的 Chrome 不会被误杀。
BROWSER_IMAGE_NAMES = ("msedge.exe", "msedgedriver.exe",
                       "chrome.exe", "chromedriver.exe")
DRIVER_IMAGE_NAMES = ("msedgedriver.exe", "chromedriver.exe")


def _profile_markers(profile_dirs=(), prefix: str = PROFILE_PREFIX):
    """要匹配的命令行片段。

    优先用本次会话真实建出来的 profile 目录（精确路径，不会误伤）。
    一个都没有（比如启动就失败）才退回 ucampus_ 前缀兜底。
    """
    markers = []
    for path in profile_dirs or ():
        path = (path or "").strip()
        if path:
            markers.append(os.path.normcase(path))
    if not markers and prefix:
        markers.append(os.path.normcase(prefix))
    return markers


def _decode(raw: bytes) -> str:
    """PowerShell / ps 的输出解码。中文路径下 GBK / UTF-8 都可能，逐级退。"""
    for codec in ("utf-8", "gbk", "mbcs", "latin-1"):
        try:
            return raw.decode(codec)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace")


def _list_processes_windows():
    """[(pid, ppid, 命令行)]。用 PowerShell CIM 查，不依赖 psutil / wmic。"""
    script = ("Get-CimInstance Win32_Process | "
              "Where-Object { $_.Name -in @('msedge.exe','msedgedriver.exe',"
              "'chrome.exe','chromedriver.exe') } | "
              "Select-Object ProcessId,ParentProcessId,CommandLine | "
              "ConvertTo-Json -Compress")
    try:
        completed = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, timeout=8,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        return []
    raw = (completed.stdout or b"").strip()
    if not raw:
        return []
    try:
        data = json.loads(_decode(raw))
    except Exception:
        return []
    if isinstance(data, dict):
        data = [data]
    rows = []
    for item in data or ():
        if not isinstance(item, dict):
            continue
        pid = item.get("ProcessId")
        if not pid:
            continue
        try:
            rows.append((int(pid), int(item.get("ParentProcessId") or 0),
                         item.get("CommandLine") or ""))
        except (TypeError, ValueError):
            continue
    return rows


def _list_processes_posix():
    """[(pid, ppid, 命令行)]。Linux / macOS 用 ps，不额外装依赖。"""
    try:
        completed = subprocess.run(["ps", "-ax", "-o", "pid=,ppid=,args="],
                                   capture_output=True, timeout=8)
    except Exception:
        return []
    rows = []
    for line in _decode(completed.stdout or b"").splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) != 3:
            continue
        pid_text, ppid_text, cmd = parts
        if not any(name.replace(".exe", "") in cmd for name in BROWSER_IMAGE_NAMES):
            continue
        try:
            rows.append((int(pid_text), int(ppid_text), cmd))
        except ValueError:
            continue
    return rows


def list_lingering_processes(profile_dirs=(), prefix: str = PROFILE_PREFIX,
                             parent_pid=None, rows=None):
    """还挂在我们自己身上的浏览器/驱动进程 [(pid, 命令行)]。

    命中任一条件就算：
    1. 命令行里出现本次 profile 目录（Edge 的 --user-data-dir 一定带它）；
    2. 父进程就是我们（msedgedriver 是主程序 spawn 的，命令行里未必带 profile 路径）。

    rows 只给测试注入用，正常调用传 None 走真实进程表。
    """
    markers = _profile_markers(profile_dirs, prefix)
    if parent_pid is None:
        parent_pid = os.getpid()
    if rows is None:
        rows = _list_processes_windows() if os.name == "nt" else _list_processes_posix()
    found = []
    for pid, ppid, cmd in rows:
        if pid == os.getpid():
            continue
        lowered = os.path.normcase(cmd)
        hit = any(marker and marker in lowered for marker in markers)
        if not hit and ppid == parent_pid:
            hit = any(name in lowered for name in DRIVER_IMAGE_NAMES)
        if hit:
            found.append((pid, cmd))
    return found


def kill_processes(pids, timeout: float = 3.0) -> int:
    """按 pid 结束进程，返回 taskkill / kill 报成功的个数。

    Windows 上把 pid 拼进一次 taskkill 调用：一个 Edge 有十几个子进程，
    逐个调用每个要 0.5 秒，一次调用能压到 0.5 秒总量，退出流程才不会被拖长。
    taskkill 里只要有一个 pid 已经不存在就会整条命令返回非 0，
    所以这里分批重试，最后以「复查还剩几个」的结果为准（见 reap_lingering）。
    """
    pids = [str(pid) for pid in (pids or ()) if str(pid).strip()]
    if not pids:
        return 0
    if os.name != "nt":
        killed = 0
        for pid in pids:
            try:
                os.kill(int(pid), signal.SIGKILL)
                killed += 1
            except Exception:
                continue
        return killed

    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    args = ["taskkill", "/F", "/T"]
    for pid in pids:
        args.extend(["/PID", pid])
    try:
        completed = subprocess.run(args, capture_output=True, text=True,
                                   timeout=max(timeout, 1.0 + 0.2 * len(pids)),
                                   creationflags=flags)
        if completed.returncode == 0:
            return len(pids)
    except Exception:
        pass
    # 整批失败（通常是有 pid 先退出了）就一个一个来，能收几个算几个
    killed = 0
    for pid in pids:
        try:
            completed = subprocess.run(["taskkill", "/F", "/T", "/PID", pid],
                                       capture_output=True, text=True, timeout=timeout,
                                       creationflags=flags)
            if completed.returncode == 0:
                killed += 1
        except Exception:
            continue
    return killed


def reap_lingering(profile_dirs=(), prefix: str = PROFILE_PREFIX) -> int:
    """收掉挂在我们 profile 上的残留进程（浏览器 + 驱动）。返回真正消失的个数。

    Windows 上 taskkill /T 会连子树一起带走，所以「杀成功的主进程数」远小于
    「实际清掉的进程数」。这里杀完再查一次，用「原有多少 - 还剩多少」做统计，
    日志里的数字才对得上任务管理器里少掉的进程数。还有剩下的再补一轮。
    """
    try:
        found = list_lingering_processes(profile_dirs, prefix)
    except Exception:
        return 0
    if not found:
        return 0
    total = len(found)
    kill_processes([pid for pid, _ in found])
    # 进程刚被杀时文件句柄还在操作系统侧释放，等一小会儿再复查
    time.sleep(0.4)
    try:
        remaining = list_lingering_processes(profile_dirs, prefix)
    except Exception:
        return 0
    if remaining:
        kill_processes([pid for pid, _ in remaining])
        time.sleep(0.3)
        try:
            remaining = list_lingering_processes(profile_dirs, prefix)
        except Exception:
            remaining = []
    return max(0, total - len(remaining))


def remove_paths(paths, retries: int = RMTREE_RETRIES,
                 delay: float = RMTREE_DELAY) -> int:
    """删目录/文件，删不掉的静默跳过。返回真正删掉的个数。"""
    removed = 0
    for path in paths or ():
        if not path or not os.path.exists(path):
            continue
        for _ in range(max(1, retries)):
            try:
                if os.path.isdir(path):
                    shutil.rmtree(path)
                else:
                    os.remove(path)
                removed += 1
                break
            except Exception:
                time.sleep(delay)
    return removed


def list_stale_profiles(root: str = "", prefix: str = PROFILE_PREFIX,
                        min_age: float = STALE_AGE_SECONDS):
    """列出上次没删干净的 ucampus_* 残留目录（按修改时间过滤，别误删别人正在用的）。"""
    root = root or tempfile.gettempdir()
    found = []
    try:
        names = os.listdir(root)
    except Exception:
        return found
    now = time.time()
    for name in names:
        if not name.startswith(prefix):
            continue
        path = os.path.join(root, name)
        if not os.path.isdir(path):
            continue
        try:
            if now - os.path.getmtime(path) < min_age:
                continue
        except Exception:
            continue
        found.append(path)
    return found


def cleanup_targets(driver=None, bot=None, sweep_stale: bool = True):
    """汇总这次要删的临时目录：本次会话建的 + 上次残留的。"""
    targets = []
    profile_dirs = list(getattr(bot, "_profile_dirs", None) or [])
    temp_dir = getattr(bot, "_temp_dir", "") or ""
    if temp_dir:
        # 两种后端各有一份缓存目录，删的时候都带上（不存在的会被 remove_paths 跳过）
        targets.append(os.path.join(temp_dir, "edge_cache"))
        targets.append(os.path.join(temp_dir, "chrome_cache"))
    # 驱动句柄里也可能带着 user-data-dir，取不到就算了
    for path in profile_dirs:
        targets.append(path)
    if sweep_stale:
        for path in list_stale_profiles(temp_dir or ""):
            if path not in targets:
                targets.append(path)
    return targets


class SafeShutdown:
    """按步骤收尾，每一步都往 on_step 上报文案。

    用法：
        SafeShutdown(driver=..., bot=..., on_step=print).run()
    返回值是 dict，给现场日志用：
        {'browser': bool, 'driver': bool, 'profiles': int, 'errors': [str]}
    """

    STEPS = ("正在关闭浏览器…", "正在结束驱动进程…",
             "正在回收残留浏览器进程…", "正在清理临时配置目录…")

    def __init__(self, driver=None, bot=None, on_step=None, sweep_stale: bool = True):
        self.driver = driver
        self.bot = bot
        self.on_step = on_step or (lambda text: None)
        self.sweep_stale = sweep_stale

    def _step(self, text: str):
        try:
            self.on_step(text)
        except Exception:
            pass

    def run(self) -> dict:
        result = {"browser": False, "driver": False, "reaped": 0,
                  "profiles": 0, "errors": []}

        self._step(self.STEPS[0])
        try:
            result["browser"] = quit_driver(self.driver)
            if self.driver is not None and not result["browser"]:
                # quit_driver 自己吞了异常，这里补一条记录，事后排查才知道是哪一步没成
                result["errors"].append("关闭浏览器: driver.quit() 未正常返回")
        except Exception as exc:
            result["errors"].append("关闭浏览器: %s" % (str(exc)[:120],))

        self._step(self.STEPS[1])
        try:
            result["driver"] = stop_service_process(self.driver)
        except Exception as exc:
            result["errors"].append("结束驱动: %s" % (str(exc)[:120],))

        # 第三步：driver.quit() 只管会话，Edge 的子进程 / 拿不到句柄的 msedgedriver
        # 还活着的话，下一步删目录一定失败。这里按命令行里的 profile 路径精确回收。
        self._step(self.STEPS[2])
        try:
            profile_dirs = list(getattr(self.bot, "_profile_dirs", None) or [])
            result["reaped"] = reap_lingering(profile_dirs)
        except Exception as exc:
            result["errors"].append("回收残留进程: %s" % (str(exc)[:120],))

        self._step(self.STEPS[3])
        try:
            targets = cleanup_targets(self.driver, self.bot, self.sweep_stale)
            result["profiles"] = remove_paths(targets)
        except Exception as exc:
            result["errors"].append("清理临时目录: %s" % (str(exc)[:120],))

        return result


def summarize(result: dict) -> str:
    """把 run() 的结果拼成一句中文日志。

    每类结果只在真的发生时出现：没清理任何目录就不报「清理 0 个」，
    没回收残留进程就不提，避免日志里堆一串零。
    """
    result = result or {}
    parts = []
    parts.append("浏览器已关闭" if result.get("browser") else "浏览器未能正常关闭")
    if result.get("driver"):
        parts.append("驱动进程已结束")
    if result.get("reaped"):
        parts.append("回收残留进程 %d 个" % result["reaped"])
    if result.get("profiles"):
        parts.append("清理临时目录 %d 个" % result["profiles"])
    errors = result.get("errors") or []
    if errors:
        parts.append("异常 %d 处" % len(errors))
    return "；".join(parts)

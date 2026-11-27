# -*- coding: utf-8 -*-
"""浏览器驱动解析与下载（3.9.45，修 P1-6 Chrome 卡死）。

**为什么需要这个模块**：3.9.44 让 Chrome 可用之后，用户选 Chrome 会卡死——
本地缓存里没有 chromedriver，selenium 就把活交给它自带的 Selenium Manager，
后者默认 timeout 是 300 秒，而这台机器连 storage.googleapis.com 直接挂死
（实测 60 秒零字节、manager 报 operation timed out）。界面就停在
「浏览器后端: Google Chrome」那一行不动。

**做法**：不再让 Selenium Manager 自己上网。这里自己做三件事：

1. 在缓存目录里按「主版本号匹配」挑驱动（原来只挑版本号最大的，浏览器升到
   158 而缓存里只有 157 时会被选中然后必然失败）；
2. 缓存里没有就用国内镜像下载（npmmirror 的 chrome-for-testing / edgedriver
   目录，实测 2.6 秒拿完 11 MB；官方源 60 秒零字节）；
3. 全部失败就明确报错，**绝不回落到会挂 300 秒的自动解析**。

纯 Python，不 import Qt，不 import selenium——自检可以直接跑，不需要浏览器。
"""
import io
import os
import re
import subprocess
import zipfile

# 驱动目录名与可执行文件名，与 UnipusAI_Helper.DRIVER_CACHE_DIRS 保持一致
DRIVER_FOLDERS = {'edge': 'msedgedriver', 'chrome': 'chromedriver'}
DRIVER_FILES = {'edge': 'msedgedriver.exe', 'chrome': 'chromedriver.exe'}
# macOS / Linux 下的可执行文件名（本项目主要跑 Windows，这里只做兼容）
DRIVER_FILES_POSIX = {'edge': 'msedgedriver', 'chrome': 'chromedriver'}

# 镜像：按顺序试，前一个不通再下一个
CHROME_MIRRORS = (
    'https://cdn.npmmirror.com/binaries/chrome-for-testing/',
    'https://storage.googleapis.com/chrome-for-testing-public/',
)
EDGE_MIRRORS = (
    'https://cdn.npmmirror.com/binaries/edgedriver/',
    'https://msedgedriver.microsoft.com/',
)
# 版本清单（只有 chrome 有这种 json；edge 用目录列表接口）
CHROME_LAST_GOOD = 'last-known-good-versions.json'
CHROME_ALL_VERSIONS = 'known-good-versions-with-downloads.json'
EDGE_VERSION_LIST = 'https://registry.npmmirror.com/-/binary/edgedriver/'

DOWNLOAD_TIMEOUT = 12       # 单次请求秒数
DOWNLOAD_BUDGET = 45        # 整个下载流程的总预算秒数
MAX_ARCHIVE_BYTES = 80 * 1024 * 1024


def driver_file_name(backend: str) -> str:
    """当前平台下驱动的可执行文件名。"""
    if os.name == 'nt':
        return DRIVER_FILES.get(backend, DRIVER_FILES['edge'])
    return DRIVER_FILES_POSIX.get(backend, DRIVER_FILES_POSIX['edge'])


def version_tuple(text: str):
    """'158.0.8127.36' -> (158, 0, 8127, 36)；取不到返回 ()。"""
    parts = re.findall(r'\d+', str(text or ''))
    return tuple(int(p) for p in parts[:4]) if parts else ()


def major_of(text: str) -> int:
    """取主版本号，取不到返回 0。"""
    parts = version_tuple(text)
    return parts[0] if parts else 0


# ---------------------------------------------------------------- 本机浏览器版本
def browser_version(backend: str, exe_path: str = '') -> str:
    """读浏览器版本。

    先看安装目录里的版本子目录（Chrome / Edge 都按 <Application>/<版本>/ 放），
    这样不用起进程；读不到再退回 `<exe> --version`。
    """
    if exe_path and os.path.isfile(exe_path):
        base = os.path.dirname(exe_path)
        try:
            candidates = []
            for name in os.listdir(base):
                if not os.path.isdir(os.path.join(base, name)):
                    continue
                parts = version_tuple(name)
                if len(parts) >= 3 and str(name).replace('.', '').isdigit():
                    candidates.append((parts, name))
            if candidates:
                return max(candidates)[1]
        except Exception:
            pass
        try:
            out = subprocess.run([exe_path, '--version'], capture_output=True,
                                 timeout=10, creationflags=(
                                     subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0))
            match = re.search(r'(\d+\.\d+\.\d+\.\d+)',
                              (out.stdout or b'').decode('utf-8', 'replace'))
            if match:
                return match.group(1)
        except Exception:
            pass
    return ''


# ---------------------------------------------------------------- 缓存查找
def find_cached_driver(cache_dirs, backend: str, browser_version_str: str = ''):
    """在若干缓存根目录里找驱动。

    优先返回「主版本号与浏览器一致」的最高版本；没有一致的再退回最高版本
    （让调用方还能试一次，报错也比直接说没有更有信息量）。
    """
    exe = driver_file_name(backend)
    folder = DRIVER_FOLDERS.get(backend, 'msedgedriver')
    want_major = major_of(browser_version_str)
    matched = []
    others = []
    for root in cache_dirs or ():
        if not root or not os.path.isdir(root):
            continue
        base = os.path.join(root, folder)
        if not os.path.isdir(base):
            continue
        for current, _dirs, files in os.walk(base):
            if exe not in files:
                continue
            path = os.path.join(current, exe)
            if not os.path.isfile(path):
                continue
            parts = version_tuple(os.path.basename(current))
            (matched if (want_major and parts and parts[0] == want_major) else others).append(
                (parts, path))
    for bucket in (matched, others):
        if bucket:
            return max(bucket)[1]
    return ''


# ---------------------------------------------------------------- 网络与解压
def _http_get(url: str, timeout: int = DOWNLOAD_TIMEOUT) -> bytes:
    """取一个 URL 的字节。独立成函数，自检可以整段替换掉。"""
    import urllib.request
    request = urllib.request.Request(url, headers={'User-Agent': 'UnipusAI-Helper'})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = response.read(MAX_ARCHIVE_BYTES)
    return data


def _http_get_json(url: str, timeout: int = DOWNLOAD_TIMEOUT):
    import json
    return json.loads(_http_get(url, timeout).decode('utf-8', 'replace'))


def _install_archive(data: bytes, backend: str, version: str, cache_dir: str) -> str:
    """把下载到的 zip 里的驱动解出来放到标准缓存结构，返回驱动路径。"""
    exe = driver_file_name(backend)
    folder = DRIVER_FOLDERS.get(backend, 'msedgedriver')
    target_dir = os.path.join(cache_dir, folder, 'win64' if os.name == 'nt' else 'linux64',
                              version)
    os.makedirs(target_dir, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        member = ''
        for name in archive.namelist():
            if os.path.basename(name) == exe:
                member = name
                break
        if not member:
            return ''
        target = os.path.join(target_dir, exe)
        with archive.open(member) as source, open(target, 'wb') as sink:
            sink.write(source.read())
    if os.name != 'nt':
        try:
            os.chmod(target, 0o755)
        except Exception:
            pass
    return target if os.path.isfile(target) else ''


def _chrome_candidates(browser_version_str: str):
    """Chrome 驱动版本候选，按「越贴近浏览器越好」排序。"""
    wanted = version_tuple(browser_version_str)
    major = wanted[0] if wanted else 0
    seen = []
    if wanted:
        seen.append(browser_version_str)
    # ① 官方 last-known-good（350 字节，最快）
    try:
        payload = _http_get_json(CHROME_MIRRORS[0] + CHROME_LAST_GOOD)
        stable = ((payload or {}).get('channels') or {}).get('Stable') or {}
        version = str(stable.get('version') or '')
        if version and (not major or major_of(version) == major) and version not in seen:
            seen.append(version)
    except Exception:
        pass
    # ② 全量清单里按主版本挑最高（5.4 MB，只有前两条都不成才会走到）
    if not seen:
        try:
            payload = _http_get_json(CHROME_MIRRORS[0] + CHROME_ALL_VERSIONS)
            versions = [str(item.get('version') or '')
                        for item in (payload or {}).get('versions') or []]
            versions = [v for v in versions if v and (not major or major_of(v) == major)]
            if versions:
                seen.append(max(versions, key=version_tuple))
        except Exception:
            pass
    return seen


def _edge_candidates(browser_version_str: str):
    """Edge 驱动版本候选：先按浏览器完整版本，再按主版本挑镜像里最高的。"""
    seen = []
    if browser_version_str:
        seen.append(browser_version_str)
    try:
        listing = _http_get_json(EDGE_VERSION_LIST)
        major = major_of(browser_version_str)
        versions = [str(item.get('name') or '').rstrip('/')
                    for item in (listing or []) if isinstance(item, dict)]
        versions = [v for v in versions if v and (not major or major_of(v) == major)]
        if versions:
            best = max(versions, key=version_tuple)
            if best not in seen:
                seen.append(best)
    except Exception:
        pass
    return seen


def _archive_url(backend: str, mirror: str, version: str) -> str:
    if backend == 'chrome':
        return '%s%s/win64/chromedriver-win64.zip' % (mirror, version)
    return '%s%s/edgedriver_win64.zip' % (mirror, version)


def download_driver(backend: str, cache_dir: str, browser_version_str: str = '',
                    log=None) -> str:
    """按浏览器版本下载匹配驱动并装进缓存，返回驱动路径；失败返回空串。

    每个镜像 × 每个候选版本都试一遍，总预算 DOWNLOAD_BUDGET 秒，超了就放弃
    （宁可报错让用户看到，也不要把界面挂在那里）。
    """
    import time
    if not cache_dir:
        return ''
    say = log or (lambda text: None)
    deadline = time.monotonic() + DOWNLOAD_BUDGET
    mirrors = CHROME_MIRRORS if backend == 'chrome' else EDGE_MIRRORS
    versions = (_chrome_candidates(browser_version_str) if backend == 'chrome'
                else _edge_candidates(browser_version_str))
    if not versions:
        say('    驱动版本清单取不到，跳过自动下载')
        return ''
    for mirror in mirrors:
        for version in versions:
            if time.monotonic() > deadline:
                say('    驱动下载超预算，放弃')
                return ''
            url = _archive_url(backend, mirror, version)
            try:
                say('    下载驱动: %s' % url)
                data = _http_get(url, DOWNLOAD_TIMEOUT)
                if not data:
                    continue
                path = _install_archive(data, backend, version, cache_dir)
                if path:
                    say('    驱动已就位: %s' % path)
                    return path
            except Exception as exc:
                say('    下载失败(%s): %s' % (version, str(exc)[:80]))
                continue
    return ''


# ---------------------------------------------------------------- 对外入口
def resolve_driver(backend: str, cache_dirs, cache_dir: str = '',
                   browser_version_str: str = '', allow_download: bool = True,
                   log=None):
    """解析驱动：缓存优先，其次下载。返回驱动路径或空串。

    cache_dirs 是「可以找现成驱动的所有目录」，cache_dir 是「下载要装进的目录」。
    """
    found = find_cached_driver(cache_dirs, backend, browser_version_str)
    if found:
        return found
    if not allow_download:
        return ''
    target = cache_dir or (cache_dirs[0] if cache_dirs else '')
    if not target:
        return ''
    return download_driver(backend, target, browser_version_str, log=log)


def describe(backend: str, browser_version_str: str, driver_path: str) -> str:
    """一行诊断文案，给启动日志用。"""
    if not driver_path:
        return '%s %s: 无可用驱动' % (backend, browser_version_str or '?')
    return '%s %s -> %s' % (backend, browser_version_str or '?', driver_path)

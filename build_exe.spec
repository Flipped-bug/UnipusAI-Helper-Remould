# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：UnipusAI-Helper 4.0.0

产物：dist/UnipusAI-Helper/UnipusAI-Helper.exe（onedir + 无控制台窗口）

为什么 onedir 而不是 onefile：
  · onefile 每次启动都要把几百 MB 解压到 %TEMP%，冷启动十几秒；
    解压目录是进程独占的，多开时每个实例各解一份，纯浪费。
  · onedir 下 sys.executable 就是 exe 本身、sys.frozen=True，
    多开直接再双击一次 exe 即可，互不干扰；配置组文件落在 exe 同级目录。

踩过的三个坑（都写在这里，别再犯）：
  1. selenium 4.x 的 webdriver/__init__.py 用 _LAZY_IMPORTS + __getattr__ 做懒加载，
     静态分析看不到 selenium.webdriver.edge.options / chrome.options 这些模块，
     打包后运行时报 No module named 'selenium.webdriver.edge.options'，
     浏览器一个都起不来。必须 collect_submodules("selenium") 全量收。
  2. 这台机器 site-packages 里同时装着 tensorflow 1.5G / keras / PySide6 /
     onnxruntime / transformers / litellm 等无关大件。torch 的官方 hook 会
     collect_submodules("torch")，顺带把 torch.utils.tensorboard → tensorboard →
     grpc → onnxruntime 拉进来，onnxruntime 在依赖分析阶段直接把子进程搞崩
     （exit code 3221225477），keras/tensorflow 那条链也一样 access violation。
  3. 反过来，torch / whisper 自己的运行时依赖不能乱排：排除 torch.distributed
     会让 import torch 直接 ModuleNotFoundError，排除 unittest 会让 torch 起不来。
     所以只排「跟本项目无关的第三方大件」，标准库和 torch 内部一律保留。
"""
import os
import shutil

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

APP_NAME = "UnipusAI-Helper"

datas = []
hiddenimports = []

# ---- selenium：selenium-manager.exe + 全部懒加载子模块 ----
datas += collect_data_files("selenium")
hiddenimports += collect_submodules("selenium")

# ---- whisper：模型权重不打包（首次使用会自己下），assets 必须带上 ----
datas += collect_data_files("whisper")
hiddenimports += [
    "whisper", "whisper.audio", "whisper.decoding", "whisper.model",
    "whisper.timing", "whisper.transcribe", "whisper.tokenizer", "whisper.utils",
    "tiktoken", "tiktoken_ext", "tiktoken_ext.openai_public",
]

# ---- 网络与语音 ----
hiddenimports += [
    "edge_tts", "edge_tts.communicate", "edge_tts.exceptions",
    "openai",
]

# ---- Qt / Fluent ----
hiddenimports += ["qfluentwidgets", "qframelesswindow"]
datas += collect_data_files("qfluentwidgets")

# ---- 项目自身（静态 import，列出来防止被误判为未使用）----
hiddenimports += [
    "ui", "ui.shell", "ui.theme", "ui.adaptive", "ui.config_store",
    "ui.profiles", "ui.state",
    "ui.pages", "ui.pages.boost_page", "ui.pages.settings_page",
    "ui.pages.workbench", "ui.pages.placeholder",
    "ui.widgets", "ui.widgets.dialogs", "ui.widgets.empty_state",
    "ui.widgets.log_view", "ui.widgets.profile_dialog", "ui.widgets.rail",
    "core", "core.answer_bank", "core.answer_cache", "core.audio_page", "core.browser",
    "core.driver_setup", "core.scanner", "core.shutdown",
    "core.sorting_correction", "core.task_grading",
    "controllers", "controllers.run_controller",
    "AudioRecognizer", "EnvironmentChecker", "fluent_ui", "config_editor",
]

EXCLUDES = [
    # 与本项目无关的大件（这台机器上装着，别被顺带打包）
    "tensorflow", "keras", "tf_keras", "optree", "transformers",
    "onnxruntime", "sklearn", "scipy", "pandas", "matplotlib",
    "statsmodels", "xgboost", "plotly", "pymupdf", "jieba", "av",
    "grpc", "tensorboard", "sympy", "litellm", "claude_agent_sdk",
    "anthropic", "google", "IPython", "notebook", "jupyter",
    "ipykernel", "sqlalchemy", "babel", "uvicorn", "opentelemetry",
    "jsonschema", "fsspec",
    # 其它 GUI 后端
    "PySide6", "PySide2", "PyQt6", "wx",
    # 明确用不到的 torch 附属（保留 torch 本体与 distributed）
    "torch.utils.tensorboard", "torchvision", "torchaudio",
]

a = Analysis(
    ["UnipusAI_Helper.py"],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=EXCLUDES,
    noarchive=False,
    optimize=1,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=APP_NAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=os.path.join(SPECPATH, "app.ico"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name=APP_NAME,
)

# ---- 内置题库（用户 m00146）：必须落在 exe 同级，不能进 _internal ----
# 主程序算内置题库目录用的是 BASE_DIR = os.path.dirname(sys.executable)
# （UnipusAI_Helper.py:26），frozen 后就是 exe 所在的这一层。若把 题库/ 塞进
# datas，PyInstaller 会把它放进 _internal/题库，路径对不上，用户看到「未找到内置题库」。
# 所以放在 COLLECT 之后手工复制，并且允许目标已存在（重复打包不报错）。
_bank_src = os.path.join(SPECPATH, "题库")
if os.path.isdir(_bank_src):
    _bank_dst = os.path.join(DISTPATH, APP_NAME, "题库")
    try:
        shutil.copytree(_bank_src, _bank_dst, dirs_exist_ok=True)
        print("[spec] 内置题库 -> %s" % _bank_dst)
    except Exception as exc:  # 复制失败不该让整个打包失败，但要说清楚
        print("[spec] 内置题库复制失败：%s" % exc)
else:
    print("[spec] 没找到 题库/ 目录，本次产物不带内置题库：%s" % _bank_src)

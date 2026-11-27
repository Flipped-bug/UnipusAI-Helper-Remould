# -*- coding: utf-8 -*-
"""config.json 的唯一读写入口（GUI 设置页用）。

三条硬约束（阶段 B 方案 §3.4）：
1. **不改 key 名**：字段集合与 config_editor.py 的 DEFAULT_CONFIG 完全一致（tests/_verify_stage_b.py 逐键比对）。
2. **不改文件位置**：默认仍是项目根目录下的 config.json，与 UnipusAI_Helper.py / config_editor.py 同一个文件。
3. **不改 Config.from_json**：这里只负责写盘，读配置仍由 UnipusAI_Helper.Config.from_json 完成。

写入格式与 config_editor.save_config 逐字节等价（indent=2 / ensure_ascii=False / token 去引号），
所以两个入口可以互相覆盖而不打架。
"""
import json
import os
import sys

# ---------------------------------------------------------------- 项目根目录
if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(sys.executable)
else:
    # 本文件在 <root>/ui/config_store.py，往上两级是项目根
    BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

CONFIG_NAME = "config.json"
UI_STATE_NAME = "ui_state.json"


def config_path(base_dir: str = "") -> str:
    """config.json 的绝对路径；base_dir 为空时用项目根目录。"""
    return os.path.join(base_dir or BASE_DIR, CONFIG_NAME)


def state_path(base_dir: str = "") -> str:
    return os.path.join(base_dir or BASE_DIR, UI_STATE_NAME)


# ---------------------------------------------------------------- 字段默认值
# 与 config_editor.DEFAULT_CONFIG 一一对应（tests/_verify_stage_b.py 比对）
DEFAULT_CONFIG = {
    "username": "",
    "password": "",
    "url": "https://uai.unipus.cn/sso/index.html?service=https%3A%2F%2Fucloud.unipus.cn%2Fhome",
    "token_full": "",
    "api_key": "",
    # 不留空串：UnipusAI_Helper.py 的 Config.from_json 用的是
    # data.get("base_url", 兜底值)，键存在但值为 "" 时兜底不生效，
    # 主程序会拿到空字符串。默认值必须与那边的兜底一致。
    "base_url": "https://api.moonshot.cn/v1",
    "model": "kimi-k2-turbo-preview",
    "max_tokens": 32768,
    "temperature": 0.3,
    "debug_mode": False,
    # 录音题（Exercise 2 这类主观题）没有原声，需要 TTS 生成语音
    "tts_engine": "auto",
    "tts_voice": "",
    "tts_proxy": "",
    # 自动刷时长（默认关闭）
    "enable_duration_boost": False,
    "boost_speed": 1.0,
    "boost_target_minutes": 0.0,
    "boost_max_rounds": 2,
    # P2（用户 m00597 第 2 条）：做题时视频播放倍速。纯视频页用慢档，平台按真实时长记
    # 学习时间；带题视频页（视频里会弹题）用快档，给转写和答题抢时间。
    # 判定发生在播放前（见 VideoHandler._resolve_playback_rate），不是先快后降。
    "answer_video_rate": 1.0,
    "answer_video_rate_with_question": 2.0,
    # 3.9.44（P1-6）：用哪个浏览器跑任务。auto = 按本机实际情况挑，Edge 优先
    # （Edge 是原来唯一支持的后端，保持优先才不会让老用户升级后换浏览器重登）。
    "browser": "auto",
    # 题库（用户 m01594 / m00146）：先用整理好的答案，题库里没有这道题才问模型。
    # 目录留空 = 用程序自带的内置题库（exe 同级的 题库/），填了 = 用指定的那份。
    "answer_bank_dir": "",
    "answer_bank_book": "",
    # 要不要用题库（用户 m00146）：关掉 = 全部问 AI，与没有题库时行为一致
    "answer_bank_enabled": True,
    # 题库连续几组低于 70 分就整体退回 AI（用户 m00162 定 3）；0 = 不降级
    "answer_bank_low_score_limit": 3,
}

# ---------------------------------------------------------------- 字段描述
# kind: text / password / multiline / int / float / bool
# advanced=True 的字段默认收在"显示高级选项"后面
FIELD_SPECS = [
    # ---- 账号
    {"key": "username", "group": "account", "label": "账号", "kind": "text",
     "placeholder": "输入 U校园AI版账号"},
    {"key": "password", "group": "account", "label": "密码", "kind": "password",
     "placeholder": "输入 U校园AI版密码"},
    {"key": "url", "group": "account", "label": "登录地址", "kind": "text",
     "placeholder": "https://uai.unipus.cn/sso/index.html",
     "hint": "留空则用内置的默认登录入口"},
    {"key": "token_full", "group": "account", "label": "Token（可选）", "kind": "multiline",
     "placeholder": "留空使用登录会话；也可粘贴 __token 或 5.0 Authorization",
     "hint": "填了就优先用它登录，不再走账号密码表单", "advanced": True},
    # ---- AI 模型
    {"key": "api_key", "group": "model", "label": "API Key", "kind": "text",
     "placeholder": "sk-..."},
    {"key": "base_url", "group": "model", "label": "API 地址", "kind": "text",
     "placeholder": "兼容 OpenAI 接口，如 https://api.deepseek.com",
     "hint": "末尾要不要 /v1 取决于服务商，本地代理一般写 http://127.0.0.1:端口/v1"},
    {"key": "model", "group": "model", "label": "模型名称", "kind": "text",
     "placeholder": "如 deepseek-chat"},
    {"key": "max_tokens", "group": "model", "label": "最大 Token 数", "kind": "int",
     "placeholder": "32768", "min": 256, "max": 131072, "step": 256},
    {"key": "temperature", "group": "model", "label": "温度 (0-2)", "kind": "float",
     "placeholder": "0.3", "min": 0.0, "max": 2.0, "step": 0.05, "decimals": 2},
    # ---- 语音
    {"key": "tts_engine", "group": "voice", "label": "录音题 TTS 引擎", "kind": "text",
     "placeholder": "auto / edge / sapi / off",
     "hint": "auto = 优先 edge，失败回落系统语音"},
    {"key": "tts_voice", "group": "voice", "label": "TTS 音色（可选）", "kind": "text",
     "placeholder": "留空用默认英语音色，如 en-US-AriaNeural"},
    {"key": "tts_proxy", "group": "voice", "label": "TTS 代理（可选）", "kind": "text",
     "placeholder": "走代理时填，如 http://127.0.0.1:7890", "advanced": True},
    # ---- 刷课时
    {"key": "enable_duration_boost", "group": "boost", "label": "答题结束后自动刷时长",
     "kind": "bool",
     "hint": "只累积学习时间，不碰作答与提交"},
    {"key": "boost_speed", "group": "boost", "label": "播放倍速", "kind": "float",
     "placeholder": "1.0", "min": 0.5, "max": 4.0, "step": 0.1, "decimals": 2,
     "hint": "1.0 = 真实耗时；平台按真实时间计时时不要调高", "boost_param": True},
    {"key": "boost_target_minutes", "group": "boost", "label": "目标分钟数", "kind": "float",
     "placeholder": "0", "min": 0.0, "max": 600.0, "step": 1.0, "decimals": 1,
     "hint": "0 = 按媒体实际时长；纯阅读页默认 3 分钟", "boost_param": True},
    {"key": "boost_max_rounds", "group": "boost", "label": "重播轮数", "kind": "int",
     "placeholder": "2", "min": 1, "max": 50, "step": 1,
     "hint": "每个音视频播几轮，默认 2 轮（1 轮记的时长偏短）", "boost_param": True},
    # ---- 做题视频倍速（做题流程里的视频，与上面刷课时无关）
    {"key": "answer_video_rate", "group": "video", "label": "纯视频页倍速",
     "kind": "float", "placeholder": "1.0", "min": 0.5, "max": 2.0,
     "step": 0.1, "decimals": 1,
     "hint": "页面上没有题目时用这一档；平台按真实播放时长计时，别调高"},
    {"key": "answer_video_rate_with_question", "group": "video",
     "label": "带题视频页倍速", "kind": "float", "placeholder": "2.0",
     "min": 0.5, "max": 2.0, "step": 0.1, "decimals": 1,
     "hint": "视频里会弹题时用这一档，给转写和答题抢时间"},
    # ---- 浏览器
    {"key": "browser", "group": "browser", "label": "浏览器", "kind": "choice",
     "hint": "只列本机装了的浏览器；两个都装时「自动」优先用 Edge"},
    # ---- 题库（用户 m01594 / m00146）
    {"key": "answer_bank_enabled", "group": "bank", "label": "使用内置题库",
     "kind": "bool",
     "hint": "关掉就是全部问 AI；开着也只在题库认得出当前教材时才会用题库答案"},
    {"key": "answer_bank_dir", "group": "bank", "label": "题库目录（可选）", "kind": "text",
     "browse": "md", "browse_text": "导入题库…",
     "browse_hint": "弹文件框挑一个题库 md，文件夹与书名自动填好；留空 = 用内置题库",
     "placeholder": "留空 = 用内置题库；也可点右侧按钮导入自己整理的 md",
     "hint": "留空就用程序自带的 题库/；想换成自己整理的那份，导入后这里会填上它的文件夹"},
    {"key": "answer_bank_book", "group": "bank", "label": "限定教材（可选）", "kind": "text",
     "placeholder": "留空 = 自动按课程名认教材",
     "hint": "只做限本：填了一部分书名就只在这本里找答案。当前课程用哪本教材由平台课程名"
             "和资源 id 决定，这一栏证明不了当前课程是谁"},
    {"key": "answer_bank_low_score_limit", "group": "bank",
     "label": "连续低分组数上限", "kind": "int",
     "placeholder": "3", "min": 0, "max": 20, "step": 1,
     "hint": "题库连续这么多组低于 70 分就整个退回 AI；0 = 不降级"},
    # ---- 调试
    {"key": "debug_mode", "group": "debug", "label": "调试输出", "kind": "bool",
     "hint": "开启后控制台会打印更详细的定位信息，仅排查问题时用"},
]

GROUP_SPECS = [
    {"key": "account", "title": "账号", "subtitle": "U校园 登录凭据，登录成功后即可扫描任务"},
    {"key": "model", "title": "AI 模型", "subtitle": "答题用的 OpenAI 兼容接口"},
    {"key": "voice", "title": "语音", "subtitle": "录音题（Exercise 2 这类）没有原声，需要现场合成语音"},
    {"key": "boost", "title": "刷课时", "subtitle": "只播放音视频、保活阅读页，不做题也不提交"},
    {"key": "video", "title": "做题视频", "subtitle": "做题流程里播放视频的倍速；纯视频页与带题视频页分开设"},
    {"key": "browser", "title": "浏览器", "subtitle": "用哪个浏览器打开 U 校园；这里只列本机装了的"},
    {"key": "bank", "title": "题库",
     "subtitle": "先用整理好的答案作答；题库没有的题才问 AI。"
                 "只有认得出当前课程用哪本教材时才会用题库答案，认不出就整组问 AI"},
    {"key": "debug", "title": "调试", "subtitle": "排查问题用，正常使用建议关闭"},
]

SPEC_BY_KEY = {spec["key"]: spec for spec in FIELD_SPECS}


# ---------------------------------------------------------------- 读写
def load_config(path: str = ""):
    """读 config.json；文件不存在或损坏时回落到默认值（与 config_editor 行为一致）。"""
    target = path or config_path()
    if os.path.exists(target):
        try:
            with open(target, "r", encoding="utf-8") as f:
                data = json.load(f)
            merged = dict(DEFAULT_CONFIG)
            merged.update(data)
            return merged
        except Exception:
            pass
    return dict(DEFAULT_CONFIG)


def normalize(path: str = "", data: dict = None) -> dict:
    """把界面上收到的东西收敛成 config.json 该有的类型。非法值回落默认值。"""
    data = dict(data or {})
    out = {}
    for key, default in DEFAULT_CONFIG.items():
        if key not in data:
            out[key] = default
            continue
        spec = SPEC_BY_KEY.get(key, {})
        kind = spec.get("kind", "text")
        value = data[key]
        if kind == "bool":
            out[key] = bool(value)
        elif kind == "int":
            try:
                out[key] = int(float(str(value).strip()))
            except (TypeError, ValueError):
                out[key] = default
        elif kind == "float":
            try:
                out[key] = float(str(value).strip())
            except (TypeError, ValueError):
                out[key] = default
        else:
            out[key] = "" if value is None else str(value).strip()
    # 与 config_editor 一致：token 若被引号包起来，去掉引号
    token = out.get("token_full", "")
    if token and isinstance(token, str):
        token = token.strip()
        if (token.startswith("'") and token.endswith("'")) or (
                token.startswith('"') and token.endswith('"')):
            token = token[1:-1].strip()
        out["token_full"] = token
    return out


def save_config(data: dict, path: str = "") -> str:
    """写回 config.json。返回实际写入的路径。"""
    target = path or config_path()
    payload = normalize(path=target, data=data)
    with open(target, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
    return target


# ---------------------------------------------------------------- UI 偏好
def load_state(path: str = "") -> dict:
    target = path or state_path()
    try:
        with open(target, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_state(state: dict, path: str = "") -> None:
    target = path or state_path()
    try:
        with open(target, "w", encoding="utf-8") as f:
            json.dump(dict(state or {}), f, indent=2, ensure_ascii=False)
    except Exception:
        pass

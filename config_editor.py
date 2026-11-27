# -*- coding: utf-8 -*-
"""配置入口（兼容壳）。

配置项已经全部搬进主程序：启动 UnipusAI_Helper.py，左下角进「设置」页改参数，
点「保存配置」或「保存并重启」即可，写的是同一个 config.json。
这个文件不再维护第二套表单和第二份默认值，只保留一个引导窗口，
告诉从旧入口（config.sh / README 里的旧命令）过来的用户该去哪里改。

保留的公共名字（tests/_verify_stage_b.py 用）：
    DEFAULT_CONFIG / CONFIG_PATH / load_config() / save_config(data)
都直接委托给 ui/config_store.py，只有一份实现。
"""
import os
import sys

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QApplication, QHBoxLayout, QLabel, QVBoxLayout, QWidget
from qfluentwidgets import (
    BodyLabel,
    FluentIcon as FIF,
    PrimaryPushButton,
    PushButton,
    Theme,
    setTheme,
)

if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(sys.executable)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))

CONFIG_PATH = os.path.join(BASE_DIR, "config.json")

# 正常情况直接复用主程序那套实现（唯一真相）
try:
    if BASE_DIR not in sys.path:
        sys.path.insert(0, BASE_DIR)
    from ui import adaptive as _adaptive
    from ui import config_store as _store

    FONT_UI = _adaptive.FONT_UI
    IS_MACOS = _adaptive.IS_MACOS
    DEFAULT_CONFIG = dict(_store.DEFAULT_CONFIG)

    def load_config():
        return _store.load_config(CONFIG_PATH)

    def save_config(data):
        _store.save_config(data, CONFIG_PATH)
        return True

except Exception:  # 单文件拷走运行时没有 ui 包，退回一份最小实现
    FONT_UI = "'Segoe UI', 'Microsoft YaHei UI', 'Microsoft YaHei'"  # font-fallback:
    IS_MACOS = sys.platform == "darwin"
    import json

    DEFAULT_CONFIG = {
        "username": "",
        "password": "",
        "url": "https://uai.unipus.cn/sso/index.html?service=%3A%2F%2Fhome",
        "token_full": "",
        "api_key": "",
        "base_url": "https://api.moonshot.cn/v1",
        "model": "kimi-k2-turbo-preview",
        "max_tokens": 32768,
        "temperature": 0.3,
        "debug_mode": False,
        "tts_engine": "auto",
        "tts_voice": "",
        "tts_proxy": "",
        "enable_duration_boost": False,
        "boost_speed": 1.0,
        "boost_target_minutes": 0.0,
        "boost_max_rounds": 2,
        # 做题流程里的视频倍速（纯视频页 / 带题视频页分开设）
        "answer_video_rate": 1.0,
        "answer_video_rate_with_question": 2.0,
        "browser": "auto",
        # 题库（用户 m01594 / m00146）：目录留空 = 用内置题库；关题库用开关
        "answer_bank_enabled": True,
        "answer_bank_dir": "",
        "answer_bank_book": "",
        "answer_bank_low_score_limit": 3,
    }

    def load_config():
        if os.path.exists(CONFIG_PATH):
            try:
                with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                    merged = dict(DEFAULT_CONFIG)
                    merged.update(json.load(f))
                    return merged
            except Exception:
                pass
        return dict(DEFAULT_CONFIG)

    def save_config(data):
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(dict(data), f, indent=2, ensure_ascii=False)
        return True


TITLE_TEXT = "配置已经搬进主程序了"
BODY_LINES = [
    "打开 UnipusAI_Helper.py，左下角进「设置」页，账号、AI 模型、语音、"
    "刷课时和调试选项都在那里改。",
    "改完点「保存配置」当场生效，点「保存并重启」会自动重开主程序——"
    "两个入口写的是同一个 config.json，跟以前完全一致。",
    "设置页带类型校验，填错的值会自动回落默认值，比手改 JSON 稳。",
]


class ConfigEditor(QWidget):
    """只读引导窗口：告诉用户去主程序设置页改参数。"""

    def __init__(self):
        self._qt_app = QApplication.instance() or QApplication(sys.argv)
        setTheme(Theme.DARK)
        super().__init__()
        self._init_window()
        self._build_ui()
        self._apply_theme()

    def _init_window(self):
        self.setObjectName("windowRoot")
        self.setWindowTitle("UnipusAI Helper 配置入口")
        self.resize(560, 320)
        self.setMinimumSize(480, 280)
        self.setWindowFlags(Qt.Window | Qt.FramelessWindowHint)

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(28, 22, 28, 22)
        root.setSpacing(12)

        title = QLabel(TITLE_TEXT, self)
        title.setObjectName("pageTitle")
        root.addWidget(title)

        for line in BODY_LINES:
            label = BodyLabel(line, self)
            label.setWordWrap(True)
            root.addWidget(label)

        root.addStretch(1)

        hint = BodyLabel("配置目录：%s" % CONFIG_PATH, self)
        hint.setObjectName("pathHint")
        hint.setWordWrap(True)
        root.addWidget(hint)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.open_btn = PrimaryPushButton("打开主程序", self)
        self.open_btn.setIcon(FIF.PLAY)
        self.open_btn.clicked.connect(self._on_open_main)
        buttons.addWidget(self.open_btn)
        self.close_btn = PushButton("关闭", self)
        self.close_btn.clicked.connect(self.close)
        buttons.addWidget(self.close_btn)
        root.addLayout(buttons)

    def _on_open_main(self):
        """拉起主程序；成功就关掉这个引导窗。"""
        import subprocess

        script = os.path.join(BASE_DIR, "UnipusAI_Helper.py")
        if not os.path.exists(script):
            self.open_btn.setText("没找到 UnipusAI_Helper.py")
            return
        try:
            subprocess.Popen([sys.executable, script], cwd=BASE_DIR)
        except Exception:
            self.open_btn.setText("启动失败，请手动运行主程序")
            return
        self.close()

    def _apply_theme(self):
        self.setStyleSheet(
            """
            QWidget#windowRoot {
                background: #1b1e23;
            }
            QWidget {
                font-family: @FONT@;
                color: #f4f7fb;
            }
            QLabel#pageTitle {
                font-size: 22px;
                font-weight: 800;
                color: #f4f7fb;
            }
            QLabel#pathHint {
                color: #8b95a3;
                font-size: 12px;
            }
            """.replace("@FONT@", FONT_UI)
        )

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Escape, Qt.Key_Return):
            self.close()
            return
        super().keyPressEvent(event)

    def run(self):
        self.show()
        return self._qt_app.exec_()


if __name__ == "__main__":
    ConfigEditor().run()

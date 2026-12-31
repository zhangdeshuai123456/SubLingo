"""应用元信息：名称、版本、应用标识、图标与安装路径。

所有桌面入口（启动器、托盘、悬浮窗、快捷方式安装脚本）统一从这里读取，
避免各处硬编码应用名或图标路径。
"""
import os

from . import config as _config

APP_NAME = "SubLingo"
APP_TITLE = "SubLingo · 实时字幕"
APP_VERSION = "0.6.0"
APP_ID = "SubLingo.Desktop"
# Windows 单实例互斥量名称（Local\ 限定当前登录会话）
SINGLETON_NAME = r"Local\SubLingo.Desktop.SingleInstance"

# 项目根目录：<root>/sublingo/appinfo.py -> <root>
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))
ASSETS_DIR = os.path.join(PACKAGE_DIR, "assets")
ICON_PATH = os.path.join(ASSETS_DIR, "sublingo.ico")

# 日志/状态目录由 config.py 统一定义；兜底日志路径与之一致
FALLBACK_LOG_DIR = _config.LOG_DIR

SHORTCUT_NAME = "SubLingo"
SHORTCUT_DESCRIPTION = "SubLingo · 离线实时字幕（托盘 + 悬浮字幕）"

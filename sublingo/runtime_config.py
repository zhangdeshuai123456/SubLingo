"""运行时配置：可编辑、持久化、可订阅，替代静态 config.py 常量。

配置持久化到 config.DATA_DIR/config.json。
修改后通过订阅回调通知引擎/翻译器/悬浮窗实时生效，无需重启。
"""
import copy
import json
import logging
import os
import re
import threading

from . import config as C

log = logging.getLogger("sublingo.runtime_config")

# 旧默认翻译模型名：HY-MT1.5-1.8B Q4_K_M（hy-mt:1.8b）。
# 仅用于配置迁移识别：仍停留在旧默认值的配置自动升级为 C.TRANSLATE_MODEL（Hy-MT3-1.8B Q8_0）。
LEGACY_TRANSLATE_MODEL = "hy-mt:1.8b"

# 配置/悬浮窗版本：
# v2 内置控制条/拖拽缩放；v3 深空蓝玻璃主题；v4 单窗口离屏渲染（浅色圆角卡片 + 悬停控制条）；
# v5 Silero VAD 切句 + 延迟参数回归合理区间 + 翻译模型可配置；
# v6 句间不显示聆听占位（保留上一句）+ 100ms 采集块/静音计时修正，延迟下限进一步放开；
# v7 滚动字幕栈（保留 2 句历史）+ 悬浮窗不透明度最低 1%
OVERLAY_UI_VERSION = 7

# v2 的默认配色（用于判断用户是沿用旧默认值还是主动自定义过）
_LEGACY_COLORS = {
    "bg_color": "#000000",
    "text_color": "#FFFFFF",
    "source_color": "#888888",
}
# v3 主题配色（深空蓝玻璃）
_THEME_COLORS = {
    "bg_color": "#0B1320",
    "text_color": "#F4F8FE",
    "source_color": "#9AAEC8",
}
# v4 主题配色（浅色圆角卡片，字体规范：主文字 #1F2329 / 次级 #646A73 / 强调 #245BDB）
_THEME_COLORS_V4 = {
    "bg_color": "#FFFFFF",
    "text_color": "#1F2329",
    "source_color": "#646A73",
}
_V3_HEADER_H = 35  # v3 顶栏常驻占位高度（逻辑 px），v4 顶栏悬停展开不占字幕区高度

# 可运行时修改的配置项与默认值
DEFAULTS = {
    # 采集
    "capture_device": "",                 # 空 = 自动跟随系统默认输出回环；否则为设备端点 id
    # 翻译
    "source_lang": "en",
    "target_lang": "简体中文",
    "translate_enabled": True,
    "translate_model": C.TRANSLATE_MODEL,  # Ollama 模型名（如 hy-mt3:1.8b-q8 / qwen2.5:7b），可随时切换并自动预热
    # 延迟调校（服务端时序，显示契约不变）
    # 默认值取自 config.py 静态常量，保证未保存过时与旧行为一致
    "vad_silence_ms": C.VAD_SILENCE_MS,   # 静音多久切句；下限防切句碎片化
    "asr_step_ms": C.ASR_STEP_MS,         # ASR 轮询步进；下限防线程过载
    # 悬浮窗样式
    "font_size": 32,                      # 逻辑 px（v4 起直接是像素；旧版 points 在迁移时 ×4/3）
    "font_family": "MiSans",              # 字体族（字体规范栈首选，Windows 命中 MiSans）
    "font_bold": True,                    # 译文是否半粗（600）
    "opacity": 0.88,                      # 背景不透明度，范围 0.01–1.0（最低 1%，文字始终不透明）
    "bg_color": "#FFFFFF",                # v4 浅色卡片
    "text_color": "#1F2329",
    "source_color": "#646A73",
    "show_source": True,
    "passthrough": False,                 # 默认关闭穿透，保证悬浮窗可直接交互与缩放
    "window_width": 900,
    "window_height": 120,                 # 字幕区基准高度（不含悬停才出现的控制条）
    "auto_height": True,                  # 根据文本行数自动增高，避免长句被截断
    "caption_anim": True,                 # 译文淡入 + 轻微上浮动效（0.24秒，可关闭）
    "ui_version": OVERLAY_UI_VERSION,
}

# 延迟参数边界：v6 起 Silero + 100ms 采集块 + 静音起算修正后，下限可进一步放开，
# 满足更低延迟调校；上限保留给超长延迟容忍场景。
LATENCY_LIMITS = {
    "vad_silence_ms": (100, 2000),
    "asr_step_ms": (50, 1000),
}

# 可选字体族（Windows 常见中英文字体；字体规范栈首选在前）
FONT_FAMILIES = [
    "MiSans",            # 小米 MiSans（字体规范栈在 Windows 的首选命中）
    "Noto Sans SC",      # 思源黑体（Noto，可变字重）
    "Microsoft YaHei",   # 微软雅黑
    "SimHei",            # 黑体
    "SimSun",            # 宋体
    "KaiTi",             # 楷体
    "DengXian",          # 等线
    "Arial",
    "Consolas",
]

# 选项范围（供 UI 与校验使用）
LANGUAGES = [
    {"value": "en", "label": "英语"},
    {"value": "ko", "label": "韩语"},
    {"value": "ja", "label": "日语"},
    {"value": "zh", "label": "中文"},
    {"value": "de", "label": "德语"},
    {"value": "fr", "label": "法语"},
    {"value": "es", "label": "西班牙语"},
    {"value": "ru", "label": "俄语"},
    {"value": "it", "label": "意大利语"},
    {"value": "pt", "label": "葡萄牙语"},
]
TARGETS = ["简体中文", "繁體中文", "英语", "韩语", "日语"]


class RuntimeConfig:
    """线程安全的运行时配置，带持久化与变更订阅。"""

    def __init__(self, path=None):
        self.path = path or os.path.join(C.DATA_DIR, "config.json")
        self._lock = threading.RLock()
        self._data = copy.deepcopy(DEFAULTS)
        self._subscribers = []
        self._load()

    def _load(self):
        if not os.path.isfile(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                saved = json.load(f)
            for k, v in saved.items():
                if k in self._data:
                    self._data[k] = v
            log.info("运行时配置已加载: %s", self.path)

            # 默认翻译模型迁移（2026-12-31）：仍停留在旧默认 HY-MT1.5（hy-mt:1.8b）的配置
            # 自动切到新默认 Hy-MT3（hy-mt3:1.8b-q8）；用户自己选过的其它模型不动，
            # 旧模型仍保留在本地 Ollama，可随时在控制台切回。
            if str(self._data.get("translate_model", "")).strip() == LEGACY_TRANSLATE_MODEL:
                self._data["translate_model"] = C.TRANSLATE_MODEL
                try:
                    self._save()
                    log.info("默认翻译模型迁移: %s → %s", LEGACY_TRANSLATE_MODEL, C.TRANSLATE_MODEL)
                except Exception as se:
                    log.warning("翻译模型迁移写盘失败（将在下次更新时写入）: %s", se)

            # 旧版配置迁移：旧悬浮窗没有内置控件，默认穿透会让控件无法点击。
            # 升级为可交互模式，并保证保存的透明度不是 0（否则启动即不可见）。
            try:
                saved_ver = int(saved.get("ui_version", 1))
            except Exception:
                saved_ver = 1
            if saved_ver < OVERLAY_UI_VERSION:
                # v2→v3：沿用旧默认配色的用户升级到新主题；自定义色保留
                if saved_ver < 3:
                    for key, legacy in _LEGACY_COLORS.items():
                        cur = str(self._data.get(key, "")).upper()
                        if cur == legacy.upper():
                            self._data[key] = _THEME_COLORS[key]
                # v3→v4：深空蓝玻璃 → 浅色圆角卡片；字号 points → px；顶栏从常驻改为悬停展开
                if saved_ver < 4:
                    for key, v3_def in _THEME_COLORS.items():
                        cur = str(self._data.get(key, "")).upper()
                        if cur == v3_def.upper():
                            self._data[key] = _THEME_COLORS_V4[key]
                    try:
                        fs_old = int(self._data.get("font_size", 24))
                        self._data["font_size"] = max(12, min(72, int(round(fs_old * 4 / 3))))
                    except Exception:
                        self._data["font_size"] = DEFAULTS["font_size"]
                    if str(self._data.get("font_family", "")).strip() == "Microsoft YaHei":
                        # 字体规范栈在 Windows 的首选命中是 MiSans；当前系统缺失时渲染层会自动回退
                        self._data["font_family"] = DEFAULTS["font_family"]
                    try:
                        h_old = int(self._data.get("window_height", 160))
                        # v3 的 window_height 含 35px 常驻顶栏；v4 只表示字幕区高度
                        self._data["window_height"] = max(60, min(800, h_old - _V3_HEADER_H))
                    except Exception:
                        self._data["window_height"] = DEFAULTS["window_height"]
                # v4→v5：修正被调到极限档的切句/步进 → 回到默认值；保证翻译模型键存在
                if saved_ver < 5:
                    try:
                        if int(self._data.get("vad_silence_ms", DEFAULTS["vad_silence_ms"])) < 250:
                            self._data["vad_silence_ms"] = DEFAULTS["vad_silence_ms"]
                        if int(self._data.get("asr_step_ms", DEFAULTS["asr_step_ms"])) < 150:
                            self._data["asr_step_ms"] = DEFAULTS["asr_step_ms"]
                    except Exception:
                        self._data["vad_silence_ms"] = DEFAULTS["vad_silence_ms"]
                        self._data["asr_step_ms"] = DEFAULTS["asr_step_ms"]
                    if not str(self._data.get("translate_model", "") or "").strip():
                        self._data["translate_model"] = DEFAULTS["translate_model"]
                # v5→v6：仅把越界值钳回新区间；用户已选的有效值（如 250/150）原样保留
                if saved_ver < 6:
                    for k, (lo, hi) in LATENCY_LIMITS.items():
                        try:
                            self._data[k] = max(lo, min(hi, int(self._data.get(k, DEFAULTS[k]))))
                        except Exception:
                            self._data[k] = DEFAULTS[k]
                # v6→v7：不透明度最低 1%（旧 0% 迁移为 1%）
                if saved_ver < 7:
                    try:
                        op = float(self._data.get("opacity", DEFAULTS["opacity"]))
                    except Exception:
                        op = DEFAULTS["opacity"]
                    self._data["opacity"] = round(max(0.01, min(1.0, op)), 2)
                # v1→v2：旧悬浮窗无内置控件，默认穿透会让控件无法点击
                if saved_ver < 2:
                    self._data["passthrough"] = False
                self._data["ui_version"] = OVERLAY_UI_VERSION
                try:
                    op = float(self._data.get("opacity", DEFAULTS["opacity"]))
                    self._data["opacity"] = round(max(0.01, min(1.0, op)), 2)
                except Exception:
                    self._data["opacity"] = DEFAULTS["opacity"]
                try:
                    self._save()
                    log.info("旧版悬浮窗配置已迁移: ui_version=%d", OVERLAY_UI_VERSION)
                except Exception as se:
                    log.warning("配置迁移写盘失败（将在下次更新时写入）: %s", se)
        except Exception as e:
            log.warning("配置加载失败，使用默认值: %s", e)

    def _save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self._data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    def get(self, key, default=None):
        with self._lock:
            return self._data.get(key, default)

    def all(self):
        with self._lock:
            return copy.deepcopy(self._data)

    def update(self, changes: dict, notify=True) -> dict:
        """增量更新配置，返回更新后的完整配置。"""
        with self._lock:
            changed = {}
            for k, v in changes.items():
                if k not in self._data:
                    continue
                # 类型基本校验
                if k == "capture_device":
                    # 允许空值（自动）；设备可能热插拔，不在此处校验是否存在
                    if v is None:
                        v = ""
                    if not isinstance(v, str):
                        continue
                    v = v.strip()
                    if len(v) > 512:
                        continue
                elif k == "font_size":
                    v = max(12, min(72, int(v)))
                elif k == "opacity":
                    v = round(max(0.01, min(1.0, float(v))), 2)
                elif k == "window_width":
                    v = max(320, min(2560, int(v)))
                elif k == "window_height":
                    v = max(60, min(800, int(v)))
                elif k == "font_family":
                    v = str(v)[:64]
                elif k == "translate_model":
                    # Ollama 模型名：字母/数字/._:-/@+ ，最长 128；留空恢复默认
                    v = str(v or "").strip()[:128] or C.TRANSLATE_MODEL
                    if not re.fullmatch(r"[A-Za-z0-9_.:/@+-]{1,128}", v):
                        continue
                elif k in LATENCY_LIMITS:
                    lo, hi = LATENCY_LIMITS[k]
                    v = max(lo, min(hi, int(v)))
                elif k in ("font_bold", "auto_height", "show_source", "passthrough", "translate_enabled", "caption_anim"):
                    v = bool(v)
                elif isinstance(v, str) and len(v) > 100:
                    continue
                if self._data[k] != v:
                    self._data[k] = v
                    changed[k] = v
            if changed:
                self._save()
            result = copy.deepcopy(self._data)
        if changed and notify:
            for cb in list(self._subscribers):
                try:
                    cb(changed, result)
                except Exception as e:
                    log.warning("配置订阅回调失败: %s", e)
        return result

    def subscribe(self, cb):
        self._subscribers.append(cb)

    def unsubscribe(self, cb):
        if cb in self._subscribers:
            self._subscribers.remove(cb)

    def options(self):
        return {
            "languages": LANGUAGES,
            "targets": TARGETS,
            "fonts": FONT_FAMILIES,
            "defaults": copy.deepcopy(DEFAULTS),
            "latency_limits": copy.deepcopy(LATENCY_LIMITS),
            "translate_model_default": C.TRANSLATE_MODEL,
        }


# 全局单例（各进程内独立，通过文件或 WS 同步）
_instance = None


def get_config():
    global _instance
    if _instance is None:
        _instance = RuntimeConfig()
    return _instance

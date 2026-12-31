"""SubLingo 全局配置：路径、音频、ASR、VAD、WebSocket 参数。

设计约束：
  - 运行时数据（日志/配置/状态/术语表/模型缓存）统一放在用户数据目录，不写入项目代码目录
  - 数据目录可用环境变量 SUBLINGO_HOME 指定；Windows 默认 %LOCALAPPDATA%\\SubLingo
  - 全程离线：模型从本地缓存加载，不触发联网（首次下载模型见 tools/fetch_model.py）
"""
import os


def _default_work_root():
    """运行时数据根目录：环境变量 SUBLINGO_HOME > 各平台用户数据目录。"""
    env = os.environ.get("SUBLINGO_HOME", "").strip()
    if env:
        return os.path.abspath(os.path.expanduser(env))
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    else:
        base = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return os.path.join(base, "SubLingo")


def _default_whisper_cache(work_root):
    """Whisper 模型缓存目录：环境变量 SUBLINGO_WHISPER_CACHE > 数据目录下的 cache。"""
    env = os.environ.get("SUBLINGO_WHISPER_CACHE", "").strip()
    if env:
        return os.path.abspath(os.path.expanduser(env))
    return os.path.join(work_root, "cache", "faster-whisper")


# ============ 路径 ============
WORK_ROOT = _default_work_root()
LOG_DIR = os.path.join(WORK_ROOT, "logs")
DATA_DIR = os.path.join(WORK_ROOT, "data")
TERMS_FILE = os.path.join(DATA_DIR, "terms.txt")
STATE_FILE = os.path.join(DATA_DIR, "state.json")

# Whisper 模型缓存（faster-whisper 格式）
WHISPER_CACHE = _default_whisper_cache(WORK_ROOT)

for _d in (LOG_DIR, DATA_DIR):
    os.makedirs(_d, exist_ok=True)

# ============ 音频采集 ============
SAMPLE_RATE = 16000          # Whisper 标准输入采样率
CHANNELS = 1                 # 单声道
FRAME_MS = 20                # 每帧 20ms
FRAME_SAMPLES = int(SAMPLE_RATE * FRAME_MS / 1000)  # 320
AUDIO_CHUNK_MS = 100         # 采集回调粒度（v6：200→100ms，使 VAD 切句/延迟下限更细、更快）
AUDIO_CHUNK_SAMPLES = int(SAMPLE_RATE * AUDIO_CHUNK_MS / 1000)  # 1600

# ============ VAD 切句 ============
# 默认用 Silero 神经网络 VAD（复用 faster-whisper 自带 ONNX 资产，无需新依赖）：
# 能把背景音乐/底噪判为非语音，避免误触发 Whisper 幻觉。加载失败时才回退能量门限。
VAD_BACKEND = "silero"       # silero / energy
VAD_SILERO_THRESHOLD = 0.5       # 语音概率 ≥ 此值 → 进入人声
VAD_SILERO_NEG_THRESHOLD = 0.35  # 语音概率 < 此值 → 退出人声（中间迟滞保持）
VAD_ENERGY_GATE = 0.008      # 仅能量兜底时使用的 RMS 门限
VAD_SILENCE_MS = 300         # 默认句尾静音等待（按 100ms 采集块计时，实际约 0.3~0.4s 切句；可调低至 100ms）
VAD_MAX_SENTENCE_S = 8.0     # 单句最长 8 秒强制切（有声期间同样生效）
VAD_MIN_SENTENCE_S = 0.3     # 有声时长短于此值的片段直接丢弃，不送识别（避免误杀 “Yes / Thank you” 等短句）
VAD_LOOKBACK_MS = 120        # 静音确认回看窗口（保留兼容）

# ============ CUDA 运行库路径 ============
# ctranslate2/faster-whisper 在 Windows 上需要 cuBLAS/cuDNN 的 DLL。
# 这些 DLL 随 nvidia-*-cu12 pip 包安装在当前 Python 环境的 site-packages/nvidia/*/bin 下，
# 默认不在 PATH 中，必须显式注册，否则 GPU 模式会报 "cublas64_12.dll not found"。
_DLL_HANDLES = []   # 保持句柄引用，避免被回收后目录失效


def _register_nvidia_dlls():
    if os.name != "nt":
        return
    import glob as _glob
    import site
    import sys

    site_dirs = []
    try:
        site_dirs.extend(site.getsitepackages())
    except Exception:
        pass
    site_dirs.append(os.path.join(sys.prefix, "Lib", "site-packages"))
    seen = set()
    for sp in site_dirs:
        nv_dir = os.path.join(sp, "nvidia")
        if nv_dir in seen or not os.path.isdir(nv_dir):
            continue
        seen.add(nv_dir)
        for _bin in _glob.glob(os.path.join(nv_dir, "*", "bin")):
            try:
                _DLL_HANDLES.append(os.add_dll_directory(_bin))
            except Exception:
                pass
            os.environ["PATH"] = _bin + os.pathsep + os.environ.get("PATH", "")


_register_nvidia_dlls()

# ============ ASR ============
ASR_MODEL = "small"          # 默认 faster-whisper 模型
# GPU（CUDA float16）识别速度远快于 CPU int8；若 GPU 不可用，asr.py 会自动回退 CPU int8。
ASR_DEVICE = "cuda"
ASR_COMPUTE = "float16"
# 解码分档：草稿是灰色预览、会被句尾定稿覆盖，用贪心最快路径；
# 定稿才是真正上屏并送翻译的结果，用 beam=3 提升准确率（beam 过大显著变慢）。
ASR_DRAFT_BEAM = 1           # 草稿贪心解码（最低延迟）
ASR_FINAL_BEAM = 3           # 句尾整句定稿 beam
ASR_WINDOW_S = 2.0           # 滑动识别窗口（越短延迟越低，过短会丢上下文）
ASR_STEP_MS = 200            # 默认每 200ms 触发一次增量识别（可调低至 50ms）

# 重复幻觉抑制（Whisper 在掌声/尾音/静音上会陷入 "Bye. Bye. ..." 解码循环）
# temperature 必须是列表：faster-whisper 的 compression_ratio 回退只在有多个
# 候选 temperature 时才会重试替换超阈值的重复结果；传单一 0.0 时回退形同虚设。
# 分档：正常音频两档都只跑第 1 个 temperature，延迟无差别；但触发回退时草稿
# 最多解码 2 次、定稿最多 6 次。草稿是会被覆盖的预览，无需为它付 6 次解码的代价。
ASR_DRAFT_TEMPERATURES = [0.0, 0.2]
ASR_TEMPERATURES = [0.0, 0.2, 0.4, 0.6, 0.8, 1.0]   # 定稿：完整梯度，幻觉防护最强
ASR_NO_REPEAT_NGRAM = 3       # 禁止 3-gram 重复（解码层直接掐断循环）
ASR_REPETITION_PENALTY = 1.05 # 对已生成 token 施加轻微惩罚，进一步抑制复读
# 固定源语言：自动检测在短窗口+静音下极不稳定（会误判为 nn 等），
# 必须由用户/配置指定。None 仅在对长音频时可用。
ASR_LANG = "en"              # 默认英语；可设 ko/ja/zh/de/fr/es/ru

# 幻觉抑制：识别结果中"非常规字符"（非中日韩/拉丁/数字/常用标点）占比超阈值则丢弃
MAX_GIBBERISH_RATIO = 0.25

# ============ 翻译（P2）============
TRANSLATE_ENABLED = True
TRANSLATE_MODEL = "hy-mt3:1.8b-q8"      # 默认 Ollama 翻译模型：Hy-MT3-1.8B Q8_0（本地 GGUF 导入，可在控制台/配置里改）
TARGET_LANG = "简体中文"
OLLAMA_URL = "http://127.0.0.1:11434/api/chat"
OLLAMA_TAGS_URL = "http://127.0.0.1:11434/api/tags"   # 列出本地已安装模型，供控制台下拉
TRANSLATE_TIMEOUT = 8                   # 秒（冷启动可能需 3 秒）
TRANSLATE_MAX_QUEUE = 3                 # 有界队列，满了丢最旧，防延迟累积

# ============ WebSocket ============
WS_HOST = "127.0.0.1"
WS_PORT = 8761               # WebSocket / HTTP 控制台端口
WS_PATH = "/captions"

# ============ 环境变量：强制离线 ============
OFFLINE_ENV = {
    "HF_HUB_OFFLINE": "1",
    "HF_HUB_DISABLE_TELEMETRY": "1",
    "DO_NOT_TRACK": "1",
}
# 默认强制离线：模型只从本地缓存加载。
# 首次安装且本地还没有语音模型时，用 `python tools/fetch_model.py` 下载一次即可（只下载模型，不上传任何数据）。
if os.environ.get("SUBLINGO_ALLOW_DOWNLOAD", "").strip().lower() not in ("1", "true", "yes"):
    for _k, _v in OFFLINE_ENV.items():
        os.environ[_k] = _v

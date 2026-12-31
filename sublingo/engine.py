"""SubLingo 主编排：采集 → VAD → 增量识别 → WebSocket 推送。

架构（解耦）：
  - VAD 在采集回调里实时运行（20ms 粒度），负责切句与"是否有人声"判断
  - ASR 在独立循环里做增量识别（每 ASR_STEP_MS 一次），识别阻塞不影响 VAD
  - 只有检测到人声后才触发 ASR，静音时跳过，避免空识别污染 LocalAgreement

事件协议（JSON over WebSocket）：
  {"type": "draft",  "text": "...", "lang": "...", "at": ...}
  {"type": "final",  "text": "...", "lang": "...", "at": ...}
  {"type": "sentence_end", "at": ...}
  {"type": "status", "running": bool, "device": "...", ...}
  {"type": "error",  "message": "..."}
"""
import logging
import os
import threading
import time
from collections import deque

import numpy as np

from . import config as C
from .audio import LoopbackCapture
from .vad import SentenceSplitter
from .asr import StreamingASR
from .translator import Translator
from .runtime_config import get_config

log = logging.getLogger("sublingo.engine")


def setup_logging():
    """配置日志：文件 + 控制台，日志文件落在 config.LOG_DIR。"""
    os.makedirs(C.LOG_DIR, exist_ok=True)
    logfile = os.path.join(C.LOG_DIR, f"sublingo_{time.strftime('%Y%m%d')}.log")
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.FileHandler(logfile, encoding="utf-8"),
            logging.StreamHandler(),
        ],
    )
    return logfile


class SubLingoEngine:
    """实时字幕引擎：VAD 实时切句 + ASR 独立增量识别。"""

    def __init__(self, emit=None):
        self.emit = emit or (lambda ev: None)
        self.cfg = get_config()
        self.capture = LoopbackCapture(
            buffer_seconds=max(C.ASR_WINDOW_S + 2, 12),
            device_id=self.cfg.get("capture_device", ""),
        )
        self.capture.on_state = self._on_capture_state
        self.vad = SentenceSplitter()
        self.asr = None
        self._translate_enabled = self.cfg.get("translate_enabled", True)
        self.translator = Translator(emit=self.emit) if self._translate_enabled else None
        self.cfg.subscribe(self._apply_config)
        self.running = False
        self.asr_thread = None
        # VAD 侧状态（采集线程写，ASR 线程读）
        self._voice_active = False
        self._voice_lock = threading.Lock()
        self._sentence_event = threading.Event()
        self._diag_ticks = 0
        # 整句 PCM 累积（采集线程逐块写，句尾交 ASR 线程完整识别）
        self._sentence_pcm: list[float] = []
        self._pcm_lock = threading.Lock()
        self._pending_full: np.ndarray | None = None
        # 句尾整句队列：连续多句边界时也不互相覆盖
        self._pending_queue: deque = deque(maxlen=16)
        # 翻译关闭时草稿直接上屏：要求同一文本连续稳定出现才推送，避免闪烁乱句
        self._draft_candidate = ""
        self._draft_streak = 0

    def start(self):
        if self.running:
            return
        self.running = True
        # VAD 挂到采集回调（20ms 粒度实时）
        self.capture.on_chunk = self._on_audio_chunk
        self.capture.start()
        self.asr_thread = threading.Thread(target=self._asr_loop, daemon=True, name="sublingo-asr")
        self.asr_thread.start()
        if self.translator:
            self.translator.start()

    def stop(self):
        self.running = False
        self.capture.on_chunk = None
        self.capture.stop()
        with self._pcm_lock:
            self._sentence_pcm = []
            self._pending_queue.clear()
            self._pending_full = None
        self._sentence_event.clear()
        if self.asr_thread and self.asr_thread.is_alive():
            self.asr_thread.join(timeout=8)
        if self.translator:
            self.translator.stop()

    def _emit(self, ev: dict):
        ev.setdefault("at", time.time())
        try:
            self.emit(ev)
        except Exception as e:
            log.warning("推送事件失败: %s", str(e)[:100])

    def _on_capture_state(self, state: dict):
        """采集设备解析成功/失效时广播状态，控制台据此刷新设备提示。"""
        state = state or {}
        self._emit({
            "type": "status",
            "running": bool(self.running),
            "device": state.get("device"),
            "device_error": state.get("error"),
        })

    def _apply_config(self, changed: dict, full: dict):
        """运行时配置变更：采集设备、源语言、翻译开关。"""
        # 采集设备 → 仅重启采集线程，不重载 ASR 模型
        if "capture_device" in changed:
            new_device = full.get("capture_device", "")
            if new_device != self.capture.device_id:
                self._switch_capture_device(new_device)

        # 源语言 → 更新 ASR
        new_lang = full.get("source_lang", "en")
        if self.asr and self.asr.lang != new_lang:
            log.info("识别语言切换: %s → %s", self.asr.lang, new_lang)
            self.asr.lang = new_lang

        # 翻译开关
        new_enabled = full.get("translate_enabled", True)
        if new_enabled != self._translate_enabled:
            if new_enabled and not self.translator:
                self.translator = Translator(emit=self.emit)
                if self.running:
                    self.translator.start()
                log.info("翻译已启用")
            elif not new_enabled and self.translator:
                self.translator.stop()
                self.translator = None
                log.info("翻译已停用")
            self._translate_enabled = new_enabled

        if self.translator:
            self.translator.apply_config(full)

    def _switch_capture_device(self, device_id: str):
        """热切换采集设备：停旧线程 → 清空句内状态 → 用同一 ASR 重启采集。"""
        device_id = (device_id or "").strip()
        old = self.capture.device_name or self.capture.device_id or "自动"
        log.info("切换采集设备: %s → %s", old, device_id or "自动（系统默认输出）")
        was_running = bool(self.running)
        if was_running:
            self.capture.stop()

        # 旧设备的半句音频/句尾标记全部作废，避免跨设备拼接
        with self._pcm_lock:
            self._sentence_pcm = []
            self._pending_full = None
            self._pending_queue.clear()
        with self._voice_lock:
            self._voice_active = False
        self._sentence_event.clear()
        self._draft_candidate = ""
        self._draft_streak = 0
        self.vad = SentenceSplitter()
        if self.asr:
            try:
                self.asr.reset_sentence()
            except Exception:
                pass

        self.capture.set_device(device_id)
        if was_running:
            self.capture.on_chunk = self._on_audio_chunk
            self.capture.start()
        else:
            self._on_capture_state(self.capture.state_snapshot())

    def _emit_final(self, text: str):
        """定稿：翻译开启时只提交翻译、不推英文原文，避免悬浮窗闪现原文。

        译文事件由 translator 推送（type=translation），悬浮窗据此显示中文；
        仅当翻译关闭时才直接推送 final 原文。
        """
        lang = self.asr.lang if (self.asr and self.asr.lang) else "auto"
        log.info("定稿: %s", text)
        if self.translator:
            # 翻译开启：原文仅作为译文的 source 字段携带，不单独上屏
            self.translator.submit(text, src_lang=lang)
        else:
            self._emit({"type": "final", "text": text, "lang": lang})

    def _on_audio_chunk(self, chunk: np.ndarray):
        """采集回调：实时 VAD 切句（100ms 粒度，Silero）→ 累积整句 PCM → 句尾入队。

        只累积 VAD 判定为「人声」的块（不含句尾静音），句尾静音不会混进待识别音频。
        """
        now = time.monotonic()
        boundary = self.vad.feed(chunk, now)
        # 句尾静音期间 last_voiced=False：不再触发草稿识别，避免静音窗口产生 "you" 之类幻觉
        active_now = bool(self.vad.has_voice() and getattr(self.vad, "last_voiced", True))
        with self._voice_lock:
            self._voice_active = active_now

        with self._pcm_lock:
            if getattr(self.vad, "last_voiced", active_now):
                self._sentence_pcm.extend(np.asarray(chunk, dtype=np.float32).tolist())
            if boundary == "sentence":
                if self._sentence_pcm:
                    self._pending_queue.append(np.array(self._sentence_pcm, dtype=np.float32))
                    self._sentence_pcm = []
            elif boundary == "discard":
                # 过短的非语音片段（< VAD_MIN_SENTENCE_S）：丢弃，避免污染下一句
                self._sentence_pcm = []

        if boundary == "sentence":
            self._sentence_event.set()
            log.debug("VAD 检测到句子边界")

    def _asr_loop(self):
        """ASR 独立循环：检测到人声时才识别。"""
        try:
            init_lang = self.cfg.get("source_lang", "en")
            self.asr = StreamingASR(lang=init_lang)
        except Exception as e:
            log.error("ASR 模型加载失败: %s", e)
            self._emit({"type": "error", "message": f"ASR 加载失败: {e}"})
            self.running = False
            return

        self._emit({"type": "status", "running": True,
                    "device": self.capture.device_name, "model": self.asr.model_name,
                    "audio": self.capture.state_snapshot()})
        log.info("引擎就绪，开始实时识别")

        last_tick = 0.0
        last_pushed = ""       # 最近一次推送的文本（避免重复）
        voice_was_active = False

        while self.running:
            # 每轮读取步进，控制台改动可热生效；缺省回退静态常量
            step_s = self.cfg.get("asr_step_ms", C.ASR_STEP_MS) / 1000.0
            now = time.monotonic()
            remain = step_s - (now - last_tick)
            if remain > 0:
                time.sleep(min(0.02, remain))
                continue

            with self._voice_lock:
                voice_active = self._voice_active

            # 静音且无待处理句尾 → 跳过识别
            boundary_pending = self._sentence_event.is_set()
            if not voice_active and not boundary_pending:
                # 静音时若之前有人声，重置 LocalAgreement 状态
                if voice_was_active:
                    self.asr.reset_sentence()
                    log.debug("静音，重置识别状态")
                voice_was_active = False
                # 20ms 轮询：比 100ms 更早接住 VAD 刚触发的句尾事件，缩短定稿等待
                time.sleep(0.02)
                continue

            voice_was_active = voice_active
            last_tick = now

            # 取识别窗口
            audio = self.capture.read(C.ASR_WINDOW_S)
            rms = float(np.sqrt((audio ** 2).mean())) if len(audio) else 0.0
            self._diag_ticks += 1
            if self._diag_ticks % 5 == 1:
                log.debug("识别触发: RMS=%.4f, voice=%s, 窗口=%.0fms",
                          rms, voice_active, len(audio) / C.SAMPLE_RATE * 1000)

            draft, finals = "", []
            try:
                # 句尾已到：跳过草稿，直接做整句定稿，省一次 2s 窗口识别延迟
                if not boundary_pending:
                    draft, finals = self.asr.transcribe(audio)
            except Exception as e:
                log.warning("识别异常: %s", str(e)[:150])
                continue

            # 定稿推送（兼容保留：当前 transcribe 不产生 finals）
            for _s, _e, txt in finals:
                txt = txt.strip()
                if txt and txt != last_pushed:
                    self._emit_final(txt)
                    last_pushed = txt

            # 草稿推送（与定稿不同才推）
            d = draft.strip()
            if not d:
                self._draft_candidate = ""
                self._draft_streak = 0
            elif d != last_pushed:
                if self.translator:
                    # 翻译开启：悬浮窗只用 draft 做“聆听脉冲”，原文不上屏
                    self._emit({"type": "draft", "text": d, "lang": "auto"})
                else:
                    # 翻译关闭：草稿直接上屏，要求连续两次一致才推，过滤闪烁与半截幻觉
                    if d == self._draft_candidate:
                        self._draft_streak += 1
                    else:
                        self._draft_candidate = d
                        self._draft_streak = 1
                    if self._draft_streak >= 2:
                        self._emit({"type": "draft", "text": d, "lang": "auto"})

            # 句子结束：对整句 PCM 做完整识别（避免只拿到最后窗口片段）
            if boundary_pending:
                self._sentence_event.clear()
                with self._pcm_lock:
                    batch = list(self._pending_queue)
                    self._pending_queue.clear()
                for full_audio in batch:
                    full_text = ""
                    if full_audio is not None and len(full_audio):
                        try:
                            full_text = self.asr.transcribe_full(full_audio).strip()
                        except Exception as e:
                            log.warning("整句识别失败: %s", str(e)[:120])
                    # 整句识别成功则以其为准（覆盖前面滑动窗口可能已推的碎片）
                    if full_text:
                        self._emit_final(full_text)
                        log.info("整句定稿: %s", full_text)
                    self._emit({"type": "sentence_end"})
                self.asr.reset_sentence()
                self._draft_candidate = ""
                self._draft_streak = 0
                last_pushed = ""

        self._emit({"type": "status", "running": False})
        log.info("引擎已停止")

"""VAD 实时切句（Silero 神经网络 VAD，能量门限仅作兜底）。

设计要点：
  - 采集回调每 100ms 喂入一块音频，默认用 faster-whisper 自带的 Silero VAD ONNX 模型
    判断这块音频里是否「有人声」。它能把背景音乐、环境底噪、键盘声等判为非语音，
    避免纯音乐/噪底被当成人声送进 Whisper 产生 "Thank you for watching!" 之类幻觉。
  - 每个 100ms 块只把 64 样本上文 + 当前块喂给模型（4 帧 512），CPU 开销约 1ms。
  - 静音从最后一个有声块的结束时刻起算（silence_since = now - 块时长），
    因此配置的 vad_silence_ms 就是真实等待的静音时长，下限可到 100ms。
  - 迟滞判定：概率 ≥ threshold 进入语音，< neg_threshold 才退出，中间保持上一状态，
    避免句中轻微停顿把语音切碎。
  - 句长超过 VAD_MAX_SENTENCE_S 时在有声分支也会强制切句（修复旧版只在静音分支检查、
    连续有声时永不触发的问题）。
  - 过短的非语音片段（有声样本 < VAD_MIN_SENTENCE_S）直接返回 "discard"，不送 ASR。
  - 对外接口保持：feed(chunk, now) -> None | "sentence" | "discard"，has_voice()，
    last_rms，last_voiced。
"""
import logging

import numpy as np

from . import config as C
from .runtime_config import get_config

log = logging.getLogger("sublingo.vad")

_SILERO_FRAME = 512
_SILERO_CONTEXT = 64


class _SileroDetector:
    """轻量流式 Silero VAD 包装：用 faster-whisper 自带的 ONNX 资产，不引入新依赖。"""

    def __init__(self):
        from faster_whisper.utils import get_assets_path
        from faster_whisper.vad import SileroVADModel
        import os

        path = os.path.join(get_assets_path(), "silero_vad_v6.onnx")
        self._model = SileroVADModel(path)
        self._prev_ctx = np.zeros(_SILERO_CONTEXT, dtype=np.float32)
        self._threshold = float(getattr(C, "VAD_SILERO_THRESHOLD", 0.5))
        self._neg_threshold = float(getattr(C, "VAD_SILERO_NEG_THRESHOLD", 0.35))
        self._active = False
        self.last_prob = 0.0

    def is_speech(self, chunk: np.ndarray) -> bool:
        audio = np.asarray(chunk, dtype=np.float32).reshape(-1)
        if not len(audio):
            return False
        # 只带 64 样本上文 + 当前块，pad 到 512 的整数倍（真实采集块 1600 → 4 帧）
        data = np.concatenate([self._prev_ctx, audio])
        pad = (-len(data)) % _SILERO_FRAME
        if pad:
            data = np.concatenate([data, np.zeros(pad, dtype=np.float32)])
        try:
            probs = np.asarray(self._model(data), dtype=np.float32).reshape(-1)
        except Exception as e:  # 模型异常：不阻断采集线程，按“非语音”处理
            log.warning("Silero VAD 推理异常: %s", str(e)[:120])
            return False
        n_frames = max(1, min(len(probs), int(np.ceil(len(audio) / float(_SILERO_FRAME)))))
        recent = probs[-n_frames:]
        prob = float(np.max(recent)) if len(recent) else 0.0
        self.last_prob = prob

        # 更新 64 样本上文（不足 64 时左侧补零）
        if len(audio) >= _SILERO_CONTEXT:
            self._prev_ctx = audio[-_SILERO_CONTEXT:].copy()
        else:
            self._prev_ctx = np.pad(audio, (0, _SILERO_CONTEXT - len(audio)))

        if prob >= self._threshold:
            self._active = True
        elif prob < self._neg_threshold:
            self._active = False
        return self._active


class SentenceSplitter:
    """基于 Silero VAD 的流式切句器（能量门限兜底），返回句边界信号。"""

    def __init__(self):
        self.sentence_start = None   # 句子起始时间戳（monotonic）
        self.silence_since = None
        self.voice_seen = False
        self.last_rms = 0.0
        self.last_voiced = False     # 当前块是否属于人声（引擎据此累积 PCM）
        self.last_prob = None
        self._voiced_samples = 0
        self._detector = None
        backend = str(getattr(C, "VAD_BACKEND", "silero")).lower()
        if backend == "silero":
            try:
                self._detector = _SileroDetector()
                log.info("VAD 后端: Silero ONNX（threshold=%.2f, neg=%.2f）",
                         C.VAD_SILERO_THRESHOLD, C.VAD_SILERO_NEG_THRESHOLD)
            except Exception as e:
                log.warning("Silero VAD 加载失败，回退能量门限: %s", str(e)[:140])
        if self._detector is None:
            log.info("VAD 后端: 能量门限（gate=%.3f，仅兜底）", C.VAD_ENERGY_GATE)

    def feed(self, chunk: np.ndarray, now: float | None = None) -> str | None:
        """喂入一个音频块，返回 'sentence'（切句）、'discard'（丢弃过短片段）或 None。"""
        if now is None:
            import time
            now = time.monotonic()
        if not len(chunk):
            self.last_voiced = False
            return None

        rms = float(np.sqrt((chunk ** 2).mean()))
        self.last_rms = rms
        if self._detector is not None:
            voiced = self._detector.is_speech(chunk)
            self.last_prob = self._detector.last_prob
        else:
            voiced = rms >= C.VAD_ENERGY_GATE
        self.last_voiced = bool(voiced)

        if voiced:
            if self.sentence_start is None:
                self.sentence_start = now
                self._voiced_samples = 0
            self.silence_since = None
            self.voice_seen = True
            self._voiced_samples += len(chunk)
            # 强制切句：有声期间也检查（旧版只在静音分支检查，连续有声时永不触发）
            sentence_s = now - self.sentence_start
            voiced_s = self._voiced_samples / float(C.SAMPLE_RATE)
            if sentence_s >= C.VAD_MAX_SENTENCE_S or voiced_s >= C.VAD_MAX_SENTENCE_S:
                log.debug("强制切句: 句长 %.1fs", max(sentence_s, voiced_s))
                self._reset()
                return "sentence"
            return None

        # 非语音块
        if self.sentence_start is None:
            return None
        if self.silence_since is None:
            # 静音从最后一个有声块的结束时刻起算，避免把首个静音块整段算作“免费等待”
            self.silence_since = now - len(chunk) / float(C.SAMPLE_RATE)
        silence_ms = (now - self.silence_since) * 1000
        sentence_s = now - self.sentence_start
        silence_ms_limit = get_config().get("vad_silence_ms", C.VAD_SILENCE_MS)
        if silence_ms >= silence_ms_limit:
            voiced_s = self._voiced_samples / float(C.SAMPLE_RATE)
            self._reset()
            if voiced_s >= C.VAD_MIN_SENTENCE_S:
                log.debug("静音切句: 句长 %.1fs, 静音 %.0fms, 有声 %.2fs",
                          sentence_s, silence_ms, voiced_s)
                return "sentence"
            if voiced_s > 0:
                log.debug("丢弃短促非语音片段: 有声 %.2fs", voiced_s)
                return "discard"
        return None

    def _reset(self):
        self.sentence_start = None
        self.silence_since = None
        self.voice_seen = False
        self._voiced_samples = 0

    def has_voice(self) -> bool:
        return self.voice_seen
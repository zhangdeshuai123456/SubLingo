"""增量流式 ASR：faster-whisper 滑动窗口草稿 + 句尾整句定稿。

设计要点（2026-12-16 模型层优化后）：
  - 每 ASR_STEP_MS 对最近 ASR_WINDOW_S 秒音频做一次识别，仅作灰色草稿预览；
  - VAD 句尾时对整句 PCM 用更高 beam 重识别，产生唯一真正上屏/送译的定稿；
  - 草稿与定稿走不同解码档位（beam / temperature 梯度）：
      草稿用贪心 + 2 档温度，正常音频与定稿延迟无差别，
      但幻觉回退最坏情况从 6 次解码降到 2 次（草稿是会被覆盖的预览，不值得付 6 次代价）；
      定稿保留完整 6 档与 beam=3，保证幻觉防护与上屏质量。
  - 早先的 LocalAgreement 词级 LCP 定稿机制已废弃：短窗口会把句子切成碎片，
    定稿现在统一由句尾 transcribe_full() 对整句完整识别产生。
    随之失效的 tokenize / join_tokens / lcp_len / 句级 token 状态已从热路径移除。
"""
import logging

import numpy as np

from . import config as C
from .textguard import collapse_repetition

log = logging.getLogger("sublingo.asr")


def is_gibberish(text: str) -> bool:
    """检测 Whisper 幻觉：非常规字符占比过高。"""
    if not text:
        return False
    allowed = 0
    for ch in text:
        cp = ord(ch)
        if (0x4E00 <= cp <= 0x9FFF or
            0x3040 <= cp <= 0x30FF or
            0xAC00 <= cp <= 0xD7AF or
            0x41 <= cp <= 0x5A or 0x61 <= cp <= 0x7A or
            0x30 <= cp <= 0x39 or
            ch in " .,!?;:'\"-()[]{}<>/\n\t°，。！？；：、（）【】“”‘’—…%"):
            allowed += 1
    ratio = 1.0 - allowed / len(text)
    return ratio > C.MAX_GIBBERISH_RATIO


class StreamingASR:
    """增量识别器，输出草稿文本与整句定稿文本。"""

    def __init__(self, model_name=None, lang=None):
        self.model_name = model_name or C.ASR_MODEL
        self.lang = lang if lang is not None else C.ASR_LANG
        self.model = None
        self._load()

    def _load(self):
        from faster_whisper import WhisperModel
        device, compute = C.ASR_DEVICE, C.ASR_COMPUTE
        log.info("加载 ASR 模型 %s (device=%s, compute=%s)", self.model_name, device, compute)
        try:
            self.model = WhisperModel(
                self.model_name, device=device, compute_type=compute,
                download_root=C.WHISPER_CACHE,
            )
        except Exception as e:
            # GPU 不可用（缺 DLL / 显存不足）时自动回退 CPU，保证可用
            log.warning("GPU 加载失败(%s)，回退 CPU int8", str(e)[:120])
            device, compute = "cpu", "int8"
            try:
                self.model = WhisperModel(
                    self.model_name, device=device, compute_type=compute,
                    download_root=C.WHISPER_CACHE,
                )
            except Exception as e2:
                raise RuntimeError(
                    f"无法加载语音识别模型 {self.model_name!r}：{e2}。"
                    "若为首次运行且本地没有模型缓存，请先执行 `python tools/fetch_model.py` 下载模型"
                    f"（缓存目录：{C.WHISPER_CACHE}），之后即可离线使用。"
                ) from e2
        self.actual_device = device
        self.actual_compute = compute
        log.info("ASR 模型加载完成: %s/%s", device, compute)

    def reset_sentence(self):
        """兼容接口：当前实现无句级累积状态，静音/句尾重置无需额外动作。"""
        return None

    def _recognize(self, audio: np.ndarray, *, beam_size: int, temperatures: list[float]):
        """底层识别，返回 (text, info)。

        重复幻觉防护（三层）：
          1) 解码层：temperature 梯度 + no_repeat_ngram_size + repetition_penalty，
             让 faster-whisper 的 compression_ratio 回退真正生效；
          2) 文本层：is_gibberish 拦乱码，collapse_repetition 折叠“合法字符重复循环”；
          3) 兜底：折叠后仍为空则丢弃。
        beam_size 与 temperatures 由调用方按草稿/定稿档位显式传入。
        """
        segments, info = self.model.transcribe(
            audio,
            language=self.lang,
            beam_size=beam_size,
            vad_filter=False,
            condition_on_previous_text=False,
            # 关键：传梯度列表而非单一 0.0，触发 compression_ratio 回退机制，
            # 否则超阈值的重复结果无法被重试替换（见 faster-whisper generate_segments）。
            temperature=temperatures,
            no_repeat_ngram_size=C.ASR_NO_REPEAT_NGRAM,
            repetition_penalty=C.ASR_REPETITION_PENALTY,
        )
        text = "".join(s.text for s in segments).strip()
        if not text:
            return "", info
        if is_gibberish(text):
            log.warning("丢弃疑似乱码幻觉文本: %r", text[:60])
            return "", info
        # 文本层兜底：折叠掌声/尾音触发的“Bye. Bye. ... / 再见再见”重复循环
        folded, changed = collapse_repetition(text)
        if changed:
            log.warning("折叠重复幻觉文本: %r → %r", text[:80], folded[:80])
            text = folded.strip()
        if not text:
            return "", info
        return text, info

    @staticmethod
    def _has_voice(audio: np.ndarray) -> bool:
        return bool(len(audio)) and float(np.sqrt((audio ** 2).mean())) >= C.VAD_ENERGY_GATE

    def transcribe(self, audio: np.ndarray) -> tuple[str, list[tuple]]:
        """对滑动窗口做一次识别，仅用于句中草稿预览（贪心 + 短温度梯度）。

        不在此推送定稿：定稿统一由句尾 transcribe_full() 对整句完整识别产生，
        避免滑动窗口把句子切碎导致语义割裂。返回 (draft_text, [])。
        """
        if not self._has_voice(audio):
            return "", []
        text, _ = self._recognize(
            audio,
            beam_size=C.ASR_DRAFT_BEAM,
            temperatures=C.ASR_DRAFT_TEMPERATURES,
        )
        if not text:
            return "", []
        return text, []

    def transcribe_full(self, audio: np.ndarray) -> str:
        """对整句音频做完整识别（句尾定稿用，beam=3 + 完整温度梯度）。"""
        if not self._has_voice(audio):
            return ""
        text, _ = self._recognize(
            audio,
            beam_size=C.ASR_FINAL_BEAM,
            temperatures=C.ASR_TEMPERATURES,
        )
        return text

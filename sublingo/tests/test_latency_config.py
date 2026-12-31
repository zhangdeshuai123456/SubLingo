"""回归测试：2026-12-16 延迟参数可配置化。

覆盖：
  1) 运行时配置包含两个新键，默认值与静态常量一致；
  2) update() 范围钳制生效（防止调到 v0.6 问题区间）；
  3) options() 下发边界，供控制台滑块使用；
  4) VAD 静音切句阈值热读运行时配置（改值后立即生效）；
  5) engine 的 ASR 步进每轮动态读取（改值后下一轮生效）；
  6) 显示事件协议零变化：仍只有 draft/final/sentence_end/status，
     未引入任何句中译文或滚动相关事件。

运行：python -m sublingo.tests.test_latency_config
"""
import inspect
import os
import tempfile
import unittest
from unittest import mock

import numpy as np

from sublingo import config as C
from sublingo import runtime_config as RC
from sublingo import vad as VAD_MOD
from sublingo.vad import SentenceSplitter

_WORK = tempfile.mkdtemp(prefix="sublingo_latency_test_")


def _fresh_config():
    """用隔离的临时文件创建新 RuntimeConfig，不碰全局单例。"""
    path = os.path.join(_WORK, f"cfg_{len(os.listdir(_WORK))}.json")
    return RC.RuntimeConfig(path=path)


class LatencyConfigTest(unittest.TestCase):

    def test_defaults_match_static_constants(self):
        cfg = _fresh_config()
        self.assertEqual(cfg.get("vad_silence_ms"), C.VAD_SILENCE_MS)
        self.assertEqual(cfg.get("asr_step_ms"), C.ASR_STEP_MS)
        print("  [ok] 默认值与静态常量一致")

    def test_range_clamp(self):
        cfg = _fresh_config()
        lo_v, hi_v = RC.LATENCY_LIMITS["vad_silence_ms"]
        lo_s, hi_s = RC.LATENCY_LIMITS["asr_step_ms"]
        cfg.update({"vad_silence_ms": 1, "asr_step_ms": 1})
        self.assertEqual(cfg.get("vad_silence_ms"), lo_v)
        self.assertEqual(cfg.get("asr_step_ms"), lo_s)
        cfg.update({"vad_silence_ms": 99999, "asr_step_ms": 99999})
        self.assertEqual(cfg.get("vad_silence_ms"), hi_v)
        self.assertEqual(cfg.get("asr_step_ms"), hi_s)
        cfg.update({"vad_silence_ms": 500, "asr_step_ms": 200})
        self.assertEqual(cfg.get("vad_silence_ms"), 500)
        self.assertEqual(cfg.get("asr_step_ms"), 200)
        print("  [ok] 范围钳制生效（下限/上限/区间内）")

    def test_options_expose_limits(self):
        cfg = _fresh_config()
        lim = cfg.options()["latency_limits"]
        self.assertEqual(lim, RC.LATENCY_LIMITS)
        self.assertEqual(lim["vad_silence_ms"], (100, 2000))
        self.assertEqual(lim["asr_step_ms"], (50, 1000))
        print("  [ok] options() 下发滑块边界")

    def test_vad_hot_reads_threshold(self):
        """改配置后，VAD 用新阈值切句，无需重建实例（能量兜底后端，避免 Silero 依赖）。"""
        cfg = _fresh_config()
        cfg.update({"vad_silence_ms": 300})
        with mock.patch.object(VAD_MOD.C, "VAD_BACKEND", "energy"), \
             mock.patch.object(VAD_MOD, "get_config", return_value=cfg):
            v = SentenceSplitter()
            voiced = np.full(3200, 0.1, dtype=np.float32)
            silent = np.zeros(3200, dtype=np.float32)
            # 先喂满 VAD_MIN_SENTENCE_S(0.6s) 的真正有声样本
            t = 100.0
            for _ in range(3):
                self.assertIsNone(v.feed(voiced, t))
                t += 0.2
            # 静音从上一有声块结束（t）起算：第一块静音后已 200ms，第二块后 400ms ≥ 300ms → 切句
            self.assertIsNone(v.feed(silent, t))
            self.assertEqual(v.feed(silent, t + 0.2), "sentence")
        print("  [ok] VAD 热读阈值（300ms 档位生效）")

    def test_engine_step_dynamic(self):
        """engine 循环每轮读取 step；用假引擎验证读取调用发生。"""
        from sublingo.engine import SubLingoEngine

        cfg = _fresh_config()
        cfg.update({"asr_step_ms": 50})  # v6 起下限 50ms，支持更低延迟调校
        # engine 在模块导入时已绑定 get_config，需 patch engine 命名空间
        with mock.patch("sublingo.engine.get_config", return_value=cfg), \
             mock.patch("sublingo.engine.LoopbackCapture"):
            eng = SubLingoEngine(emit=lambda ev: None)
        self.assertIs(eng.cfg, cfg)
        self.assertEqual(cfg.get("asr_step_ms"), 50)
        # 关键：确认 step 读取位于 while 循环内（热生效的结构前提）
        src = inspect.getsource(SubLingoEngine._asr_loop)
        loop_pos = src.index("while self.running")
        read_pos = src.index('get("asr_step_ms"')
        self.assertGreater(read_pos, loop_pos, "step 读取必须在循环内")
        print("  [ok] engine step 读取位于循环内，50ms 下限档生效")

    def test_display_protocol_unchanged(self):
        """显示事件类型集合未变，无句中译文/滚动事件泄漏。"""
        from sublingo.engine import SubLingoEngine
        import inspect
        src = inspect.getsource(SubLingoEngine)
        allowed = {"draft", "final", "sentence_end", "status", "error"}
        emitted = set()
        import re
        for m in re.finditer(r'"type"\s*:\s*"([a-z_]+)"', src):
            emitted.add(m.group(1))
        extra = emitted - allowed
        self.assertFalse(extra, f"出现新显示事件: {extra}")
        print(f"  [ok] 显示事件协议未变: {sorted(emitted)}")


if __name__ == "__main__":
    unittest.main(verbosity=2)

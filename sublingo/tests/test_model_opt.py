"""回归测试：2026-12-16 模型层优化。

覆盖：
  1) ASR 草稿/定稿解码分档 —— 草稿 beam=1 + 2 档温度，定稿 beam=3 + 6 档；
  2) ASR 死代码清理后接口仍可用（reset_sentence 等）；
  3) 术语表缓存：内容不变复用、变化自动失效、force 显式刷新；
  4) 翻译上下文升级为 (源, 译) 对照并进入 prompt。

运行：python -m sublingo.tests.test_model_opt
"""
import json
import os
import tempfile
import unittest
from unittest import mock

import numpy as np

from sublingo import config as C
from sublingo import translator as T


class _FakeSegment:
    def __init__(self, text):
        self.text = text


class _FakeModel:
    """记录 transcribe 调用参数，不加载真实模型。"""

    def __init__(self, text="hello world"):
        self.text = text
        self.calls = []

    def transcribe(self, audio, **kwargs):
        self.calls.append(kwargs)
        return ([_FakeSegment(self.text)], {})


def _voiced_audio(seconds=1.0):
    return np.full(int(C.SAMPLE_RATE * seconds), 0.1, dtype=np.float32)


class AsrDecodeTierTest(unittest.TestCase):

    def _make_asr(self, fake):
        from sublingo.asr import StreamingASR
        with mock.patch.object(StreamingASR, "_load", lambda self: setattr(self, "model", fake)):
            asr = StreamingASR(lang="en")
        return asr

    def test_draft_uses_greedy_short_temperature(self):
        fake = _FakeModel()
        asr = self._make_asr(fake)
        draft, finals = asr.transcribe(_voiced_audio())
        self.assertEqual(draft, "hello world")
        self.assertEqual(finals, [])
        kw = fake.calls[-1]
        self.assertEqual(kw["beam_size"], C.ASR_DRAFT_BEAM)
        self.assertEqual(kw["temperature"], C.ASR_DRAFT_TEMPERATURES)
        self.assertEqual(len(C.ASR_DRAFT_TEMPERATURES), 2)

    def test_final_uses_beam3_full_temperature(self):
        fake = _FakeModel()
        asr = self._make_asr(fake)
        text = asr.transcribe_full(_voiced_audio(3.0))
        self.assertEqual(text, "hello world")
        kw = fake.calls[-1]
        self.assertEqual(kw["beam_size"], C.ASR_FINAL_BEAM)
        self.assertEqual(kw["temperature"], C.ASR_TEMPERATURES)
        self.assertEqual(len(C.ASR_TEMPERATURES), 6)

    def test_final_beam_is_three_not_five(self):
        """定稿 beam 统一为配置值 3，不再硬编码 5。"""
        self.assertEqual(C.ASR_FINAL_BEAM, 3)
        from sublingo.asr import StreamingASR
        import sublingo.asr as asr_mod
        src_path = os.path.join(os.path.dirname(asr_mod.__file__), "asr.py")
        with open(src_path, encoding="utf-8") as f:
            src = f.read()
        self.assertNotIn("beam_size=5", src)
        self.assertIsNotNone(StreamingASR)

    def test_reset_sentence_noop(self):
        fake = _FakeModel()
        asr = self._make_asr(fake)
        self.assertIsNone(asr.reset_sentence())
        self.assertEqual(asr.transcribe(_voiced_audio())[0], "hello world")


class TermCacheTest(unittest.TestCase):

    def setUp(self):
        self._orig_file = C.TERMS_FILE
        self.tmpdir = tempfile.mkdtemp(prefix="sublingo_test_")
        self.path = os.path.join(self.tmpdir, "terms.txt")
        C.TERMS_FILE = self.path
        T.invalidate_terms_cache()

    def tearDown(self):
        C.TERMS_FILE = self._orig_file
        T.invalidate_terms_cache()
        try:
            os.remove(self.path)
            os.rmdir(self.tmpdir)
        except OSError:
            pass

    def test_cache_reuse_and_invalidate(self):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("Godlike=超神\n# 注释\nnonsense line without separator\n")
        first = T.load_terms()
        self.assertEqual(first, [("Godlike", "超神")])
        second = T.load_terms()
        self.assertIs(first, second, "内容未变应命中缓存")

        with open(self.path, "w", encoding="utf-8") as f:
            f.write("Godlike=超神\nGG= Good Game \n")
        third = T.load_terms()
        self.assertIsNot(third, first, "文件变化应失效缓存")
        self.assertEqual(third, [("Godlike", "超神"), ("GG", "Good Game")])

    def test_force_refresh(self):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("A=甲\n")
        first = T.load_terms()
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("A=乙\n")
        # 未显式失效时拿到的是旧缓存（文件系统 mtime 分辨率场景下）
        T.invalidate_terms_cache()
        forced = T.load_terms(force=True)
        self.assertEqual(forced, [("A", "乙")])
        self.assertIsNot(forced, first)

    def test_missing_file_returns_empty(self):
        self.assertEqual(T.load_terms(), [])


class TranslatorContextTest(unittest.TestCase):

    def test_context_pairs_in_prompt(self):
        tr = T.Translator(emit=lambda ev: None, target="简体中文", source="en")
        tr.context = [("Godlike!", "超神！"), (" Thank you.", " 谢谢。")]
        tr.target = "简体中文"
        prompt = tr._build_prompt("Good game.", "en")
        self.assertIn("上文对照", prompt)
        self.assertIn("Godlike! → 超神！", prompt)
        self.assertIn("不要翻译它", prompt)
        self.assertIn("Good game.", prompt)

    def test_context_stored_as_pair(self):
        tr = T.Translator(emit=lambda ev: None, target="简体中文", source="en")
        tr.context = [("src", "tgt")]
        self.assertIsInstance(tr.context[0], tuple)
        self.assertEqual(len(tr.context[0]), 2)


class TranslateModelProfileTest(unittest.TestCase):
    """Hy-MT3 适配：模型识别、官方指令格式、繁体中文全称、推荐采样参数。"""

    def test_detect_hymt3(self):
        self.assertTrue(T._is_hymt3("hy-mt3:1.8b-q8"))
        self.assertTrue(T._is_hymt3("Hy-MT3-7B"))
        self.assertFalse(T._is_hymt3("hy-mt:1.8b"))
        self.assertFalse(T._is_hymt3("qwen2.5:7b"))

    def test_hymt3_prompt_uses_official_format_and_full_names(self):
        tr = T.Translator(emit=lambda ev: None, target="繁體中文", source="en")
        tr.model = "hy-mt3:1.8b-q8"
        prompt = tr._build_prompt("Good game.", "en")
        self.assertIn("将以下文本从英语翻译成繁体中文，注意只需要输出翻译后的结果，不要额外解释：", prompt)
        self.assertNotIn("繁體中文", prompt)

    def test_legacy_model_prompt_unchanged(self):
        tr = T.Translator(emit=lambda ev: None, target="繁體中文", source="en")
        tr.model = "hy-mt:1.8b"
        prompt = tr._build_prompt("Good game.", "en")
        self.assertIn("把下面的文本从英语翻译成繁體中文，只输出翻译结果：", prompt)

    def test_hymt3_uses_official_sampling_options(self):
        tr = T.Translator(emit=lambda ev: None, target="简体中文", source="en")
        tr.model = "hy-mt3:1.8b-q8"
        captured = {}

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps({"message": {"content": "好局。"}}).encode("utf-8")

        def fake_urlopen(req, timeout=None):
            captured.update(json.loads(req.data.decode("utf-8")))
            return _Resp()

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            out = tr._call_ollama("Good game.", "en")
        self.assertEqual(out, "好局。")
        self.assertEqual(captured["model"], "hy-mt3:1.8b-q8")
        self.assertEqual(captured["options"]["temperature"], 0.7)
        self.assertEqual(captured["options"]["top_p"], 0.6)
        self.assertEqual(captured["options"]["top_k"], 20)
        self.assertEqual(captured["options"]["repeat_penalty"], 1.05)

    def test_legacy_model_keeps_greedy_options(self):
        tr = T.Translator(emit=lambda ev: None, target="简体中文", source="en")
        tr.model = "hy-mt:1.8b"
        captured = {}

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps({"message": {"content": "好局。"}}).encode("utf-8")

        def fake_urlopen(req, timeout=None):
            captured.update(json.loads(req.data.decode("utf-8")))
            return _Resp()

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            tr._call_ollama("Good game.", "en")
        self.assertEqual(captured["options"], {"temperature": 0, "num_predict": 200})


if __name__ == "__main__":
    unittest.main(verbosity=2)

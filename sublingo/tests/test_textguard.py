"""回归测试：重复幻觉文本防护（textguard）。

覆盖真实日志里出现过的重复串 + 边界场景，确保：
  1) 掌声/尾音触发的 "Bye. Bye. ..." / "再见。再见。..." 能被折叠；
  2) 自然语言中的合理重复不被误杀；
  3) 折叠操作幂等。

运行：python -m sublingo.tests.test_textguard
"""
import unittest

from sublingo.textguard import collapse_repetition, find_repeat, has_repetition_loop


class RepeatGuardTest(unittest.TestCase):

    def test_real_log_english_bye(self):
        """真实日志 15:31:56 的定稿：Shockingly... Bye. Bye. ×27"""
        text = "Shockingly, everybody dies. Thank you. " + "Bye. " * 27
        self.assertTrue(has_repetition_loop(text))
        folded, changed = collapse_repetition(text)
        self.assertTrue(changed)
        self.assertNotIn("Bye. Bye. Bye.", folded)
        self.assertIn("Shockingly", folded)

    def test_real_log_bye_only(self):
        """真实日志 15:30:43：To answer this... Thank you. Bye. ×N"""
        text = "To answer this, I had to build a machine. Thank you. " + "Bye. " * 20
        folded, changed = collapse_repetition(text)
        self.assertTrue(changed)
        self.assertIn("build a machine", folded)
        self.assertLess(len(folded), len(text))

    def test_chinese_repetition(self):
        """译文侧：谢谢。再见。再见。再见。..."""
        text = "令人震惊的是，每个人最终都会死去。谢谢。" + "再见。" * 30
        self.assertTrue(has_repetition_loop(text))
        folded, changed = collapse_repetition(text)
        self.assertTrue(changed)
        self.assertIn("令人震惊", folded)
        self.assertLess(folded.count("再见"), 5)

    def test_pure_repeat(self):
        """纯重复串：Thank you. ×30"""
        text = "Thank you. " * 30
        folded, changed = collapse_repetition(text)
        self.assertTrue(changed)
        self.assertLess(len(folded), 30)

    def test_no_false_positive_normal_sentence(self):
        """正常句子不误杀。"""
        normals = [
            "I'm honored to be with you today.",
            "The quick brown fox jumps over the lazy dog.",
            "数据被捕获，就像权力的游戏中红色婚礼的最终场景。",
            "Thank you for watching.",
            "Let me give you an example.",
        ]
        for s in normals:
            with self.subTest(s=s):
                self.assertFalse(has_repetition_loop(s), s)
                folded, changed = collapse_repetition(s)
                self.assertFalse(changed, f"{s} → {folded}")
                self.assertEqual(folded, s)

    def test_natural_mild_repeat_not_touched(self):
        """自然语言的轻度重复（< 4 次）不应被判为幻觉。"""
        for s in ["No no.", "very very good", "谢谢谢谢", "Bye. Bye."]:
            with self.subTest(s=s):
                self.assertFalse(has_repetition_loop(s), s)

    def test_idempotent(self):
        """折叠是幂等的：对结果再折叠不再变化。"""
        text = "Hello there. " + "Bye. " * 20
        folded1, changed1 = collapse_repetition(text)
        self.assertTrue(changed1)
        folded2, changed2 = collapse_repetition(folded1)
        self.assertFalse(changed2, f"非幂等: {folded1} → {folded2}")
        self.assertEqual(folded1, folded2)

    def test_find_repeat_details(self):
        """find_repeat 返回结构正确。"""
        info = find_repeat("A B " * 10)
        self.assertIsNotNone(info)
        self.assertGreaterEqual(info["count"], 4)
        self.assertAlmostEqual(info["ratio"], 1.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)

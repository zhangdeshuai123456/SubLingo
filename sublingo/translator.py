"""翻译模块（P2）：HY-MT3-1.8B via Ollama，把识别定稿句译为目标语言。

设计要点：
  1. 只翻译 final 定稿句，不译草稿——避免中间结果疯狂闪烁
  2. 有界队列（TRANSLATE_MAX_QUEUE），满了丢最旧句，防延迟累积
  3. 术语表：从 terms.txt 读取，注入提示词强制统一译法
  4. 上下文：保留最近 N 句译文作为上下文，提升指代一致性
  5. 独立线程运行，不阻塞 ASR 与 WebSocket 推送

模型适配（2026-12-31 起默认 Hy-MT3-1.8B Q8_0，Ollama 名 hy-mt3:1.8b-q8）：
  - Hy-MT3 官方推荐采样：temperature 0.7 / top_p 0.6 / top_k 20 / repetition_penalty 1.05，
    无默认 system prompt；语种写全称（「英语」「繁体中文」，不写 en / zh-TR）
  - Hy-MT3 指令格式：「将以下文本从X翻译成Y，注意只需要输出翻译后的结果，不要额外解释：」
  - 其它模型（含旧 HY-MT1.5 / 通用模型）保持原贪心解码（temperature 0）与旧指令格式
"""
import json
import logging
import os
import queue
import threading
import time
import urllib.error
import urllib.request

from . import config as C
from .runtime_config import get_config
from .textguard import collapse_repetition, has_repetition_loop

log = logging.getLogger("sublingo.translator")

LANG_NAMES = {
    "en": "英语", "ko": "韩语", "ja": "日语", "zh": "中文", "de": "德语",
    "fr": "法语", "es": "西班牙语", "ru": "俄语", "it": "意大利语",
    "pt": "葡萄牙语", "ar": "阿拉伯语", "th": "泰语", "vi": "越南语",
}

# Hy-MT3 官方要求语种写全称；控制台目标语言里的「繁體中文」按官方语种名写「繁体中文」
TARGET_PROMPT_NAMES = {"繁體中文": "繁体中文"}

# Hy-MT3 系列（1.8B / 7B）官方推荐推理参数（model card），无默认 system prompt
HYMT3_OPTIONS = {
    "temperature": 0.7, "top_p": 0.6, "top_k": 20,
    "repeat_penalty": 1.05, "num_predict": 200,
}
# 其它模型（旧 HY-MT1.5 / 通用模型）沿用贪心解码，字幕译文更稳定
LEGACY_OPTIONS = {"temperature": 0, "num_predict": 200}


def _is_hymt3(model: str) -> bool:
    """判断 Ollama 模型名是否属于 Hy-MT3 系列（hy-mt3:* / hy_mt3 / hy-mt-3）。"""
    m = (model or "").lower()
    return "hy-mt3" in m or "hy_mt3" in m or "hy-mt-3" in m


# 术语表缓存：此前每翻一句都 open+读盘+逐行解析，而术语表更新频率极低。
# 以 (mtime, size) 为键缓存；文件变化时自动失效，另提供 force 供保存时显式刷新。
_terms_cache: list[tuple[str, str]] = []
_terms_key = None


def load_terms(force: bool = False):
    """读取术语表（每行：源词=目标词），带文件内容变化自动失效的缓存。"""
    global _terms_cache, _terms_key
    try:
        st = os.stat(C.TERMS_FILE)
        key = (st.st_mtime_ns, st.st_size)
    except OSError:
        key = None
    # 文件不存在：必须清空缓存，否则文件被删除/改名后会继续吐旧术语
    if key is None:
        if _terms_key is not None or _terms_cache:
            _terms_key = None
            _terms_cache = []
        return _terms_cache
    if not force and key == _terms_key:
        return _terms_cache
    terms = []
    try:
        with open(C.TERMS_FILE, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    src, dst = line.split("=", 1)
                    if src.strip() and dst.strip():
                        terms.append((src.strip(), dst.strip()))
    except Exception as e:
        log.warning("术语表读取失败: %s", e)
    _terms_cache = terms
    _terms_key = key
    return _terms_cache


def invalidate_terms_cache():
    """术语表保存后显式失效，避免部分文件系统 mtime 分辨率不足导致缓存未更新。"""
    global _terms_key
    _terms_key = None


class Translator:
    """异步翻译器：final 句入队，译文通过回调推送。"""

    def __init__(self, emit=None, target=None, source=None):
        self.emit = emit or (lambda ev: None)
        cfg = get_config()
        self.target = target or cfg.get("target_lang", C.TARGET_LANG)
        self.source = source or cfg.get("source_lang", "en")
        self.model = str(cfg.get("translate_model", C.TRANSLATE_MODEL) or "").strip() or C.TRANSLATE_MODEL
        self.q = queue.Queue(maxsize=C.TRANSLATE_MAX_QUEUE)
        self.running = False
        self.thread = None
        self.context: list[tuple[str, str]] = []   # 最近 (源句, 译文) 对照，供跨句术语/人称一致
        self.context_max = 3
        self._dropped = 0
        self.warm = False

    def apply_config(self, full: dict):
        """运行时应用配置变更（目标/源语言，以及翻译模型热切换）。"""
        new_target = full.get("target_lang", self.target)
        new_source = full.get("source_lang", self.source)
        if new_target != self.target or new_source != self.source:
            log.info("翻译配置更新: %s→%s, 目标 %s", self.source, new_source, new_target)
            self.source = new_source
            self.target = new_target
            self.context.clear()   # 语言切换后清空上下文

        new_model = str(full.get("translate_model", self.model) or "").strip() or C.TRANSLATE_MODEL
        if new_model != self.model:
            old_model = self.model
            self.model = new_model
            self.context.clear()   # 换模型后旧上文对照可能风格不一致
            self.warm = False
            log.info("翻译模型切换: %s → %s", old_model, new_model)
            if self.running:
                # 异步预热新模型，避免首次翻译等冷启动
                threading.Thread(
                    target=self._warmup, daemon=True, name="sublingo-translate-warmup",
                ).start()

    def start(self):
        if self.running:
            return
        self.running = True
        self.thread = threading.Thread(target=self._loop, daemon=True, name="sublingo-translator")
        self.thread.start()
        # 异步预热 Ollama 翻译模型：首次翻译冷启动约 2.9s，预热后仅 0.1-0.2s
        threading.Thread(target=self._warmup, daemon=True, name="sublingo-translate-warmup").start()

    def _warmup(self):
        model = self.model
        try:
            st = time.time()
            self._call_ollama("hello", self.source, model=model)
            if model == self.model:
                log.info("翻译模型预热完成[%s]: %.2fs", model, time.time() - st)
        except Exception as e:
            log.warning("翻译模型预热失败[%s]（不影响功能，请确认 Ollama 已安装该模型）: %s",
                        model, str(e)[:120])

    def stop(self):
        self.running = False
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=5)

    def submit(self, text: str, src_lang=None):
        """提交定稿句翻译（非阻塞）。

        入口做重复幻觉兜底：即使 ASR 层已折叠，这里再独立检查一次，
        防止重复串经任何路径进入翻译后被放大成“再见×N”刷屏。
        """
        text = text.strip()
        if not text:
            return
        if has_repetition_loop(text):
            folded, changed = collapse_repetition(text)
            log.warning("翻译入口拦截重复幻觉: %r → %r", text[:80], folded[:80])
            text = folded.strip()
            if not text:
                return
        try:
            self.q.put_nowait((text, src_lang or self.source, time.time()))
        except queue.Full:
            # 队列满：丢最旧，塞入最新（保证最新字幕优先翻译）
            try:
                self.q.get_nowait()
                self._dropped += 1
                self.q.put_nowait((text, src_lang or self.source, time.time()))
            except queue.Empty:
                pass

    def _instructions(self, src_lang: str, model: str | None = None) -> str:
        """生成翻译指令前缀（紧贴待译文本之前）。按模型选用官方验证过的格式。"""
        src_name = LANG_NAMES.get(src_lang, src_lang)
        if _is_hymt3(model or self.model):
            # Hy-MT3 官方示例格式：语种写全称 +「只输出结果，不要额外解释」
            target_name = TARGET_PROMPT_NAMES.get(self.target, self.target)
            return (f"将以下文本从{src_name}翻译成{target_name}，"
                    "注意只需要输出翻译后的结果，不要额外解释：")
        # 旧格式（HY-MT1.5 等）：最简指令；复杂角色设定会导致模型原样复述输入
        return f"把下面的文本从{src_name}翻译成{self.target}，只输出翻译结果："

    def _build_prompt(self, text: str, src_lang: str, model: str | None = None) -> str:
        # 结构关键：辅助信息（术语/上文）在前，翻译指令紧邻待译文本，
        # 避免模型把术语表本身误当成翻译对象。
        prefix = []
        terms = load_terms()
        if terms:
            rules = "\n".join(f"{s} → {d}" for s, d in terms[:20])
            prefix.append("术语对照（翻译时必须遵守）：\n" + rules)
        if self.context:
            # 源→译对照比"只有译文"更能帮助 HY-MT 保持一致的人称/术语/专名译法
            ctx = "\n".join(f"{s} → {t}" for s, t in self.context[-self.context_max:])
            prefix.append("上文对照（仅供保持人称与术语一致，不要翻译它）：\n" + ctx)

        head = ("\n\n".join(prefix) + "\n\n") if prefix else ""
        return f"{head}{self._instructions(src_lang, model)}\n\n{text}"

    def _call_ollama(self, text: str, src_lang: str, model: str | None = None) -> str:
        model_name = model or self.model
        prompt = self._build_prompt(text, src_lang, model_name)
        # Hy-MT3 用官方推荐采样参数；其它模型沿用贪心解码（temperature 0）
        options = dict(HYMT3_OPTIONS) if _is_hymt3(model_name) else dict(LEGACY_OPTIONS)
        payload = {
            "model": model_name,
            "messages": [{"role": "user", "content": prompt}],
            "stream": False,
            "options": options,
        }
        req = urllib.request.Request(
            C.OLLAMA_URL,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=C.TRANSLATE_TIMEOUT) as r:
            data = json.load(r)
        out = data.get("message", {}).get("content", "").strip()
        # 清洗：去掉可能的引号包裹与多余解释
        if out.startswith('"') and out.endswith('"'):
            out = out[1:-1].strip()

        # 若译文与原文几乎相同（HY-MT 偶发复述），用不含术语/上文的纯指令格式重试一次
        if out and self._too_similar(out, text, src_lang):
            pure = f"{self._instructions(src_lang, model_name)}\n\n{text}"
            payload["messages"] = [{"role": "user", "content": pure}]
            req = urllib.request.Request(
                C.OLLAMA_URL,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=C.TRANSLATE_TIMEOUT) as r:
                data = json.load(r)
            retry = data.get("message", {}).get("content", "").strip()
            if retry and not self._too_similar(retry, text, src_lang):
                log.debug("复述重试成功: %r → %r", text[:30], retry[:30])
                out = retry
        # 输出兜底：HY-MT 在极少数情况下也会复读，折叠后再上屏
        if out and has_repetition_loop(out):
            folded, changed = collapse_repetition(out)
            if changed:
                log.warning("折叠译文重复输出: %r → %r", out[:80], folded[:80])
                out = folded.strip()
        return out

    @staticmethod
    def _too_similar(translated: str, source: str, src_lang: str) -> bool:
        """检测译文是否原样复述了外文输入（未翻译）。"""
        if src_lang == "zh":
            return False
        a = "".join(ch for ch in translated.lower() if ch.isalnum())
        b = "".join(ch for ch in source.lower() if ch.isalnum())
        if not a or not b:
            return False
        return a == b

    def _loop(self):
        log.info("翻译线程启动，模型=%s，目标=%s", self.model, self.target)
        while self.running:
            try:
                text, src, enqueued_at = self.q.get(timeout=0.5)
            except queue.Empty:
                continue

            # 丢弃已过期的句（排队太久，译出来也没意义）
            if time.time() - enqueued_at > 6:
                log.debug("丢弃过期翻译句: %r", text[:30])
                continue

            try:
                t = time.time()
                translated = self._call_ollama(text, src)
                cost = time.time() - t
                self.warm = True
                if translated:
                    self.context.append((text, translated))
                    if len(self.context) > self.context_max * 2:
                        self.context.pop(0)
                    self.emit({
                        "type": "translation",
                        "text": translated,
                        "source": text,
                        "lang": src,
                        "target": self.target,
                        "cost": round(cost, 3),
                    })
                    log.info("翻译 %.2fs: %r → %r", cost, text[:30], translated[:40])
            except Exception as e:
                msg = str(e)[:120]
                if "404" in msg or "not found" in msg.lower():
                    log.warning("翻译失败（模型 %s 不可用，请确认已 ollama pull）: %s",
                                self.model, msg)
                    self.emit({"type": "error",
                               "message": f"翻译模型 {self.model} 不可用，请检查 Ollama 模型名或先 ollama pull"})
                else:
                    log.warning("翻译失败: %s", msg)
                    self.emit({"type": "error", "message": f"翻译失败: {msg[:80]}"})

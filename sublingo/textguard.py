"""文本层幻觉防护：检测并折叠“合法字符构成的重复循环”幻觉。

背景：Whisper 在掌声/尾音/静音等非语音音频上会陷入自回归重复循环，
输出 `Bye. Bye. Bye. ...` 这类文本。这类文本全部由合法字符构成，
`asr.is_gibberish()`（只查非常规字符占比）无法识别，因此需要在文本层
单独检测“短单元连续重复”模式并折叠，防止重复串穿透到翻译与上屏。

设计原则：
  - 保留原文：按“英文单词(含后附标点) / 中文单字 / 标点 / 数字”切成语义块，
    每块保留原始形态，折叠时直接拼接原块，不小写化、不丢标点。
  - 保守：只折叠明显的连续重复（>= MIN_REPEAT_UNIT 次、且重复占比高），
    单字中文单元（如“谢谢谢谢”里的“谢”）不计入，避免误伤自然口语。
  - 幂等：对已折叠文本再次调用不产生进一步变化。
"""
import re

# 连续重复的最小次数：低于此值视为自然重复，不动
MIN_REPEAT_UNIT = 4
# 折叠后保留的重复单元次数
KEEP_UNITS = 1
# 重复内容在整句中所占的最小比例，低于此值不动（避免误伤长句中的局部重复）
MIN_REPEAT_RATIO = 0.55
# 单个重复单元的最大块数量（超过则不算“短单元循环”）
MAX_UNIT_LEN = 8

# 语义块：英文单词可带后附标点；中文逐字；数字整体；其余单符号兜底
_SEG_RE = re.compile(
    r"[A-Za-z]+(?:['\u2019\u2018-][A-Za-z]+)*[.,!?;:'\")\]}]*"
    r"|[\u4e00-\u9fff]"
    r"|\d+(?:[.,]\d+)*"
    r"|[^\s]"
)


def _segments(text: str) -> list[tuple[str, str]]:
    """返回 [(原文块, 归一化块)]，归一化仅用于比较，原文块用于还原。"""
    return [(m.group(), m.group().lower()) for m in _SEG_RE.finditer(text)]


def _is_cjk_char(seg: str) -> bool:
    return len(seg) == 1 and "\u4e00" <= seg <= "\u9fff"


def find_repeat(text: str) -> dict | None:
    """检测连续重复的短单元。

    返回 dict(unit, unit_len, count, start, end, ratio) 或 None。
    `start`/`end` 是语义块下标（开区间），供折叠时定位。
    """
    segs = _segments(text)
    n = len(segs)
    if n < MIN_REPEAT_UNIT:
        return None
    norms = [s[1] for s in segs]

    best = None
    for start in range(0, n - 1):
        max_len = min(MAX_UNIT_LEN, (n - start) // MIN_REPEAT_UNIT)
        for unit_len in range(1, max_len + 1):
            unit = norms[start:start + unit_len]
            # 单个中文字符不算有效重复单元（“谢谢谢谢”“刚刚”是自然口语）
            if unit_len == 1 and _is_cjk_char(segs[start][0]):
                continue
            count = 1
            pos = start + unit_len
            while pos + unit_len <= n and norms[pos:pos + unit_len] == unit:
                count += 1
                pos += unit_len
            if count < MIN_REPEAT_UNIT:
                continue
            repeated_len = count * unit_len
            ratio = repeated_len / n
            if ratio < MIN_REPEAT_RATIO:
                continue
            cand = {
                "unit": unit,
                "unit_len": unit_len,
                "count": count,
                "start": start,
                "end": pos,
                "ratio": ratio,
                "repeated_len": repeated_len,
            }
            # 优先重复 token 最多的候选；并列时单元更短、起点更早
            key = (cand["repeated_len"], -cand["unit_len"], -cand["start"])
            best_key = (
                (best["repeated_len"], -best["unit_len"], -best["start"])
                if best else (-1, 0, 0)
            )
            if key > best_key:
                best = cand
    return best


def _is_punct(seg: str) -> bool:
    return bool(seg) and not (seg[0].isalnum() or "\u4e00" <= seg[0] <= "\u9fff")


def _needs_space(prev: str, cur: str) -> bool:
    """拼接两个原文块时是否需要空格。

    语义块里英文单词的尾随标点已随词一起切分（如 "Shockingly,"），
    因此 prev 以标点结尾、cur 以字母开头时，仍需补空格。
    """
    if not prev or not cur:
        return False
    if _is_cjk_char(prev) or _is_cjk_char(cur):
        return False
    # cur 是独立标点（如 "," "." "。"）——紧跟前块，不加空格
    if _is_punct(cur):
        return False
    # prev 是 CJK 字符且 cur 也是 CJK——连写
    if prev[-1].isalnum() or _is_punct(prev[-1]):
        # cur 以字母/数字开头：英文词之间或“标点 + 词”之间补空格
        if cur[0].isalnum():
            # 中文标点后接中文字由上面的 CJK 分支处理；此处仅处理拉丁/数字
            if not ("\u4e00" <= prev[-1] <= "\u9fff") or not ("\u4e00" <= cur[0] <= "\u9fff"):
                return True
    return False


def collapse_repetition(text: str) -> tuple[str, bool]:
    """折叠连续重复单元，返回 (处理后文本, 是否发生折叠)。

    保留策略：重复单元只留 KEEP_UNITS 次；重复段之后若有非重复尾巴则原样
    拼接。使用原文块重建，保留大小写与标点形态。
    """
    info = find_repeat(text)
    if not info:
        return text, False

    segs = _segments(text)
    unit_segs = segs[info["start"]:info["start"] + info["unit_len"]]
    chosen = segs[:info["start"]] + (unit_segs * KEEP_UNITS) + segs[info["end"]:]

    out = ""
    for raw, _norm in chosen:
        if _needs_space(out[-1:] if out else "", raw):
            out += " " + raw
        else:
            out += raw
    return out.strip(), True


def has_repetition_loop(text: str) -> bool:
    """是否含有明显重复循环（供过滤层直接丢弃或记录）。"""
    return find_repeat(text) is not None

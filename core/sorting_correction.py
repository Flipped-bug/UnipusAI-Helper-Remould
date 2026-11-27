"""排序题转录校正（P1-8）——纯函数，0 Qt / 0 selenium，可离线测。

背景：AI 给出的排序答案偶尔会把原文顺序搞错。材料（课文 / 听力转写 / 视频转写）
本来就在上下文里，只要拿每个选项去原文里找位置，就能把顺序纠正回来。

三层策略，逐层降级，任何一层拿不到完整答案就退回上一层：

1. **整句定位**：选项归一化后在原文里 find 字符位置。超过 8 个词只取前 8 个词
   做 needle（长句里后半段常被 AI 改写，原文对不上）。
2. **关键词定位**：整句找不到时，把原文切句，按「选项实词在句中的重合率 ≥ 0.34」
   挑最像的一句，用句子序号当位置。
3. **原样返回**：还有选项定位不到，或两个选项撞到同一位置 → 认为不可信，返回原顺序。

设计红线（对应 P5_冲突风险与许可证.md:21）：

- 只作用于 QuestionType.SORTING，调用方负责保证不会碰到连线题。
- 宁可不动，也不要改错：只要有一条定位不到就整体放弃，不做部分重排。
- 纯函数，不读全局、不写文件、不发请求，输入相同则输出必然相同。
"""

import re
from typing import Dict, List, Optional, Sequence, Tuple

__all__ = [
    "MIN_CORPUS_LEN",
    "MATCH_WORD_LIMIT",
    "KEYWORD_OVERLAP_THRESHOLD",
    "CORRECTION_MIN_OPTIONS",
    "normalize_for_match",
    "match_needle",
    "split_sentences",
    "keyword_tokens",
    "keyword_overlap",
    "locate_exact",
    "locate_by_keywords",
    "correct_order",
]

# 原文太短时整句定位基本都是偶然命中，不值得校正
MIN_CORPUS_LEN = 40

# 超过这个词数的选项只取前若干个词去原文找，长句后半段常被模型改写
MATCH_WORD_LIMIT = 8

# 关键词重合率门槛（上游实测值，低于此值说明只是零星撞词）
KEYWORD_OVERLAP_THRESHOLD = 0.34

# 少于两个选项没有排序可言
CORRECTION_MIN_OPTIONS = 2

# 归一化后长度小于它的词不参与关键词比对（a / of / the 这类没有区分度）
_MIN_TOKEN_LEN = 4

_STOPWORDS = frozenset(
    "a an the and or but if when while of to in on at for with by from into about than "
    "then so as is are was were be been being am do does did have has had will would "
    "should could may might must can not no more most very also such which who whom "
    "whose there here this that these those it its their his her our your my we you "
    "they he she i per all any some each every both other same own up down out off "
    "over under again further once only just too own now".split()
)

# 句末标点与常见分段符
_SENTENCE_END = re.compile(r"(?<=[.!?;])\s+|\n+")

# 归一化时抹掉的字符：标点、引号、破折号等一切非字母数字
_NON_WORD = re.compile(r"[^0-9a-z]+")


def normalize_for_match(text: str) -> str:
    """把文本压成只剩小写字母数字与单空格，用于位置比对。

    「AI 抄错的标点」「全角半角混用」「多余空格」都不该影响定位，所以一律抹平。
    """
    lowered = (text or "").lower()
    return _NON_WORD.sub(" ", lowered).strip()


def match_needle(text: str, word_limit: int = MATCH_WORD_LIMIT) -> str:
    """归一化后截取前 word_limit 个词，作为去原文里找的 needle。

    长句的后半段常被模型改写或省略，整句做 needle 会一直找不到；
    只取前半段既保留足够区分度，又容得住后面的差异。
    """
    tokens = normalize_for_match(text).split()
    if not tokens:
        return ""
    limit = max(1, int(word_limit or MATCH_WORD_LIMIT))
    return " ".join(tokens[:limit])


def split_sentences(corpus: str) -> List[Tuple[int, str]]:
    """把原文切成 (起始字符偏移, 归一化句子)，保留偏移供排序用。

    先在原文上切句（标点保留着才好切），再对每句做归一化；
    偏移取该句在该段里走过的字符数，用于跨句比较先后。
    """
    raw = corpus or ""
    if not raw.strip():
        return []
    result: List[Tuple[int, str]] = []
    cursor = 0
    for chunk in _SENTENCE_END.split(raw):
        normalized = normalize_for_match(chunk)
        if normalized:
            result.append((cursor, normalized))
        cursor += len(chunk) + 1
    if not result:
        normalized = normalize_for_match(raw)
        if normalized:
            result.append((0, normalized))
    return result


def keyword_tokens(text: str) -> List[str]:
    """取有区分度的实词：归一化后长度 ≥ 4 且不在功能词表里。"""
    tokens = []
    for token in normalize_for_match(text).split():
        if len(token) < _MIN_TOKEN_LEN or token in _STOPWORDS:
            continue
        if token not in tokens:
            tokens.append(token)
    return tokens


def keyword_overlap(option_text: str, sentence: str) -> float:
    """选项实词在候选句里的重合率；选项没有实词时返回 0.0。"""
    tokens = keyword_tokens(option_text)
    if not tokens:
        return 0.0
    haystack = set(normalize_for_match(sentence).split())
    if not haystack:
        return 0.0
    hits = sum(1 for token in tokens if token in haystack)
    return hits / float(len(tokens))


def locate_exact(needle: str, corpus_normalized: str) -> Optional[int]:
    """整句定位：返回 needle 在归一化全文里的字符位置，找不到返回 None。

    needle 前后各补一个空格再找，避免 art 命中 part 这种半截词。
    """
    if not needle or not corpus_normalized:
        return None
    haystack = " " + corpus_normalized + " "
    found = haystack.find(" " + needle + " ")
    if found < 0:
        return None
    return found


def locate_by_keywords(option_text: str, sentences: Sequence[Tuple[int, str]],
                       threshold: float = KEYWORD_OVERLAP_THRESHOLD) -> Optional[int]:
    """关键词定位：返回最像的那句的偏移，重合率不到门槛返回 None。

    重合率相同取靠前的句子——原文先出现的那句更可能是答案依据。
    """
    if not sentences:
        return None
    best_offset: Optional[int] = None
    best_score = 0.0
    for offset, sentence in sentences:
        score = keyword_overlap(option_text, sentence)
        if score > best_score:
            best_score = score
            best_offset = offset
    if best_offset is None or best_score < threshold:
        return None
    return best_offset


def correct_order(option_texts: Dict[str, str], corpus: str,
                  threshold: float = KEYWORD_OVERLAP_THRESHOLD,
                  word_limit: int = MATCH_WORD_LIMIT) -> Tuple[List[str], str]:
    """按原文出现位置重排选项字母。

    输入
        option_texts: {字母: 选项原文}，字母按页面当前顺序传入。
        corpus: 材料全文（课文 / 听力转写 / 视频转写，可多段拼起来）。

    输出 (order, reason)
        order: 校正后的字母顺序；不可信时原样返回传入顺序。
        reason: exact / keyword / skipped:* 之一，供日志与自检断言。

    什么时候不校正（一律返回原顺序）：
        - 选项少于 2 个；
        - 材料短于 MIN_CORPUS_LEN；
        - 有选项定位不到（宁可不动，不做部分重排）；
        - 两个选项撞到同一位置（原文有重复表述，无法判断谁在前）。
    """
    letters = list(option_texts.keys())
    if len(letters) < CORRECTION_MIN_OPTIONS:
        return letters, "skipped:too_few_options"
    if not (corpus or "").strip() or len((corpus or "").strip()) < MIN_CORPUS_LEN:
        return letters, "skipped:corpus_too_short"

    corpus_normalized = normalize_for_match(corpus)
    if not corpus_normalized:
        return letters, "skipped:corpus_empty"

    # 第一层：整句定位，全中就用字符位置直接排
    positions: Dict[str, int] = {}
    for letter in letters:
        pos = locate_exact(match_needle(option_texts.get(letter, ""), word_limit),
                           corpus_normalized)
        if pos is not None:
            positions[letter] = pos
    if len(positions) == len(letters):
        return _sorted_or_original(letters, positions, "exact")

    # 第二层：整句对不上的，再用实词重合率找最像的句子
    sentences = split_sentences(corpus)
    positions = {}
    for letter in letters:
        pos = locate_by_keywords(option_texts.get(letter, ""), sentences, threshold)
        if pos is not None:
            positions[letter] = pos
    if len(positions) == len(letters):
        return _sorted_or_original(letters, positions, "keyword")

    # 第三层：还有定位不到，整体放弃
    return letters, "skipped:not_located"


def _sorted_or_original(letters: List[str], positions: Dict[str, int],
                        reason: str) -> Tuple[List[str], str]:
    """按位置排序；位置有重复时认为不可信，退回原顺序。"""
    values = list(positions.values())
    if len(set(values)) != len(values):
        return letters, "skipped:ambiguous"
    ordered = sorted(letters, key=lambda letter: positions[letter])
    return ordered, reason

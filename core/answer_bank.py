# -*- coding: utf-8 -*-
"""题库（answer bank）：把整理好的答案 md 读成可查询的索引。

分工（用户 m01594 的三条要求）：
1. 做题先按题库做 —— 本模块负责「查得到、形状对得上」；
2. 题库里没有这道题就调 AI —— 查不到返回空，调用方走原来的 AI 流程；
3. 题库答案低分过多就切回 AI —— 本模块不管策略，只由调用方标记降级。

题库文件是人工整理的网络答案（''见 题库/新视野…md''），格式并不统一，
所以这里只做两件事：容错解析 + 严格形状校验。形状对不上就返回空，
宁可问 AI 也不要拿错的答案去提交（提交错一次就是 0 分）。
"""
import io
import json
import os
import re
import time

# 主观题的占位文案：命中这些说明题库本来就没给答案
SUBJECTIVE_MARKERS = ('主观略', '略', '主观题', '参考答案', '观点不限', '答案不唯一')

_UNIT_PATTERN = re.compile(r'^(?:unit|UNIT|Unit)\s*(\d+)', re.I)
_EXERCISE_PATTERN = re.compile(r'exercise\s*(\d+)', re.I)
_NUMBERED_PATTERN = re.compile(r'^(\d{1,2})\s*[:：.、]\s*(.+)$')
# 题库里的小节常带 '3/7 Taking in' 这种进度前缀，比对前要剥掉
_PATH_PREFIX_PATTERN = re.compile(r'^\d+\s*/\s*\d+\s*')
_LETTERS_PATTERN = re.compile(r'^[A-Z]{2,}$')
_TF_PATTERN = re.compile(r'^[TF]{2,}$')

# 教材身份：书名里带版本号（第四版）、册号（教程2）、系列名（新视野大学英语视听说）。
# 只有三样都对得上才算同一本教材 —— 只比书名会漏，只比册号会串（教程2/教程3）。
_EDITION_PATTERN = re.compile(
    r'[（(]\s*第\s*([0-9一二三四五六七八九十]+)\s*版\s*[)）]'
    r'|\b([0-9])(?:st|nd|rd|th)\s+edition\b'
    r'|\bedition\s*([0-9])\b', re.I)
_VOLUME_PATTERN = re.compile(r'(?:教程|册|book|volume|vol)\.?\s*([0-9]{1,2})', re.I)
_SERIES_NOISE = re.compile(r'[^0-9a-z\u4e00-\u9fff]+', re.I)
_CN_DIGITS = {'一': 1, '二': 2, '三': 3, '四': 4, '五': 5,
              '六': 6, '七': 7, '八': 8, '九': 9, '十': 10}

CHOICE_TYPES = ('SINGLE_CHOICE', 'MULTIPLE_CHOICE', 'TRUE_FALSE', 'VOCABULARY_TEST',
                'LISTENING_CHOICE', 'VIDEO_CHOICE')
BLANK_TYPES = ('FILL_IN', 'DROPDOWN_SELECT', 'BANKED_CLOZE', 'LISTENING_FILL_IN',
               'PARAGRAPH_MATCH', 'MATCHING', 'LINK_MATCH', 'MY_VOICE_TEXT', 'TEXT')
# 排序 / 配图配对题（用户 m00781）：平台上用拖拽组件渲染，题库里给的是一整串
# 字母（教程3 Unit 2 Opening up Exercise 1 就是 'EBACD'），形状上等同「整组
# 一个字母串」。不认它的话这类题永远命中不了题库，只能每次问模型。
SORTING_TYPES = ('SORTING',)


def normalize(text: str) -> str:
    """小写 + 非字母数字压成单空格，用于标题比对。"""
    return re.sub(r'[^0-9a-z]+', ' ', (text or '').lower()).strip()


def loose(text: str) -> str:
    """只去标点与空白，保留中文。书名比对不能用 normalize —— 它会把中文全删掉，
    '教程3' 会变成 '3'，跟任何带 3 的书名都撞上。"""
    return re.sub(r'[^0-9a-z\u4e00-\u9fff]+', '', (text or '').lower())


def book_identity(name: str) -> dict:
    """把书名拆成可比的身份证：(系列名, 册号, 版次)。

    用户 m00166 指出的漏洞：教程2 与教程3 的目录节点完全同构，光靠路径
    和空数对不上一条防线，平台换个教材就会被别的书的答案填进去。所以
    判定「是不是同一本教材」必须看这三样，缺一样都只能算「认不出」。

    '新视野大学英语（第四版）视听说教程3' -> {'series': '新视野大学英语视听说',
                                            'volume': 3, 'edition': 4}
    """
    raw = (name or '').strip()
    volume = None
    match = _VOLUME_PATTERN.search(raw)
    if match:
        try:
            volume = int(match.group(1))
        except (TypeError, ValueError):
            volume = None
    edition = None
    match = _EDITION_PATTERN.search(raw)
    if match:
        token = next((group for group in match.groups() if group), '')
        if token.isdigit():
            edition = int(token)
        else:
            edition = _CN_DIGITS.get(token)
    series = _SERIES_NOISE.sub('', _VOLUME_PATTERN.sub('', _EDITION_PATTERN.sub('', raw))).lower()
    return {'series': series, 'volume': volume, 'edition': edition, 'raw': raw}


# 系列名短到这个长度以下就没有区分度了（单字 / 双字的提示能同时包含在好几本书里）
_SERIES_MIN_CHARS = 3


def same_book(left, right, min_series_chars: int = _SERIES_MIN_CHARS) -> bool:
    """两本书是不是同一本教材。认不出（系列名空 / 册号空）一律返回 False。

    宁可认不出退回 AI，也不要拿另一本书的答案去提交 —— 交一次错就是 0 分。
    系列名按「字符集合互相包含」判定：平台课程名常带年份 / 班级后缀，书名的
    词序也不一定和题库一致（'视听说教程2 新视野大学英语'），按整串比会漏。
    册号必须相等；版次只在两边都写了的时候才要求相等。
    """
    if not left or not right:
        return False
    a_series, b_series = left.get('series') or '', right.get('series') or ''
    if not a_series or not b_series:
        return False
    a_set, b_set = set(a_series), set(b_series)
    shorter = a_set if len(a_set) <= len(b_set) else b_set
    if len(shorter) < min_series_chars:
        return False
    if not (shorter <= a_set and shorter <= b_set):
        return False
    a_volume, b_volume = left.get('volume'), right.get('volume')
    if a_volume is None or b_volume is None or a_volume != b_volume:
        return False
    a_edition, b_edition = left.get('edition'), right.get('edition')
    if a_edition is not None and b_edition is not None and a_edition != b_edition:
        return False
    return True


def path_segments(text) -> list:
    """把节点路径拆成规整的段，用来做逐段对齐。

    兼容三种写法：'Taking in / Viewing China'、['Taking in', 'Viewing China']、
    '3/7 Taking in / While you listen'。前缀进度号、末尾冒号、大小写都归一。
    """
    chunks = list(text) if isinstance(text, (list, tuple)) else [text]
    out = []
    for chunk in chunks:
        raw = _PATH_PREFIX_PATTERN.sub('', str(chunk or ''))
        for piece in raw.split('/'):
            segment = normalize(piece.strip().strip(':：').strip())
            if segment:
                out.append(segment)
    return out


# 路径比对里没有区分度的词：每一条路径都带 'unit'、'you'、'view'、'exercise'，
# 拿它们算重合会让「题库里根本没有的节点」也蹭到分，从而和多条候选打平。
_STOP_WORDS = frozenset((
    'unit', 'units', 'you', 'your', 'the', 'a', 'an', 'and', 'of', 'to', 'in',
    'on', 'for', 'with', 'view', 'viewing', 'listen', 'listening', 'watch',
    'watching', 'taking', 'while', 'after', 'before', 'exercise', 'exercises',
))


def _distinct_words(segment) -> set:
    return {word for word in str(segment or '').split() if word not in _STOP_WORDS}


def path_score(page_segments, entry_segments) -> int:
    """两串路径段的吻合度：整串相等最高，其次是互为前缀，再看末段。"""
    if not page_segments or not entry_segments:
        return 0
    if page_segments == entry_segments:
        return 40
    shorter = min(len(page_segments), len(entry_segments))
    if page_segments[:shorter] == entry_segments[:shorter]:
        # 一方是另一方的前缀：平台节点比题库块多一层（Before you view）或反过来
        return 20
    if page_segments[-1] == entry_segments[-1]:
        return 10
    if _distinct_words(page_segments[-1]) & _distinct_words(entry_segments[-1]):
        return 3
    return 0


def _label_number(text: str):
    """'Exercise 3' / 'News report 2' -> 3 / 2；没编号返回 None。"""
    match = re.search(r'(\d+)', text or '')
    return int(match.group(1)) if match else None


def label_score(page_name: str, entry_label: str) -> int:
    """叶子任务名（Exercise 1 / News report 1）的吻合度。

    编号不同的两条（Exercise 1 vs Exercise 2）是两道不同的题，哪怕词面都含
    'exercise' 也不能算命中 —— 拿 Ex1 的答案去填 Ex2 就是直接 0 分。
    """
    page = normalize(re.sub(r'\s*answer\s*[:：]?$', '', page_name or '', flags=re.I))
    entry = normalize(re.sub(r'\s*answer\s*[:：]?$', '', entry_label or '', flags=re.I))
    if not page or not entry:
        return 0
    if page == entry:
        return 20
    page_no = _label_number(page)
    entry_no = _label_number(entry)
    if page_no is not None and entry_no is not None and page_no != entry_no:
        return 0
    if _distinct_words(page) & _distinct_words(entry):
        return 6
    return 0


def _labels_compatible(page_label: str, entry_label: str) -> bool:
    """两个任务名是不是「同一道题的不同写法」（News report / News reports）。

    只在路径已经**唯一**钉死这一块时用来兜底，判定比 label_score 更保守：
    编号能拆出来且不相等就一律不认（News report 2 vs News report 1 是两道题），
    剩下的必须共享至少一个有意义的词 —— 平台的 Vocabulary 录音题与题库的
    Exercise 1 填空一个词都不共享，不能因为路径对上了就拿填空答案去回答录音。
    """
    page = normalize(page_label or '')
    entry = normalize(entry_label or '')
    if not page or not entry:
        return False
    if page == entry:
        return True
    page_no = _label_number(page)
    entry_no = _label_number(entry)
    if page_no is not None and entry_no is not None and page_no != entry_no:
        return False
    return bool(_distinct_words(page) & _distinct_words(entry))


def unit_number(label: str):
    """'Unit 9' / 'UNIT 03' / '第9单元' -> 9；认不出返回 None。"""
    text = (label or '').strip()
    if not text:
        return None
    match = _UNIT_PATTERN.search(text) or re.search(r'(?:第\s*)?(\d+)\s*(?:单元|课)', text)
    return int(match.group(1)) if match else None


class BankEntry(object):
    """题库里的一条 Exercise 答案。"""

    __slots__ = ('book', 'source', 'unit_no', 'unit_title', 'path',
                 'exercise_no', 'exercise_label', 'lines', 'line_no')

    def __init__(self, book, source, unit_no, unit_title, path,
                 exercise_no, exercise_label, lines, line_no=0):
        self.book = book
        self.source = source
        self.unit_no = unit_no
        self.unit_title = unit_title
        self.path = list(path)
        self.exercise_no = exercise_no
        self.exercise_label = exercise_label
        self.lines = list(lines)
        self.line_no = line_no

    def __repr__(self):
        return (f'<BankEntry {self.book} U{self.unit_no} '
                f'{" > ".join(self.path)} / {self.exercise_label}>')

    @property
    def location(self) -> str:
        parts = [self.book or '', f'Unit {self.unit_no}' if self.unit_no else '']
        parts.extend(self.path)
        parts.append(self.exercise_label)
        return ' / '.join(part for part in parts if part)

    def tokens(self) -> set:
        """标题词集合，用于和页面上的任务名做包含度打分。"""
        words = set()
        for chunk in (self.unit_title, ' '.join(self.path), self.exercise_label):
            words.update(word for word in normalize(chunk).split() if len(word) > 2)
        return words


def _is_subjective(lines) -> bool:
    joined = ' '.join(lines)
    if not joined.strip():
        return True
    return any(marker in joined for marker in SUBJECTIVE_MARKERS)


def parse_markdown(path: str):
    """解析一份题库 md，返回 {'book', 'source', 'entries'}。

    兼容两种整理格式：
      A) '### 3/7 Taking in' + '##### While you listen' + '###### Exercise 1 answer:' + '1:xxx'
      B) '### Taking in' + '#### While you listen' + '##### Exercise 1' + 裸行答案
    """
    with io.open(path, 'r', encoding='utf-8-sig') as handle:
        raw_lines = handle.read().splitlines()

    book = ''
    source = ''
    entries = []
    stack = []            # [(level, text)] 当前标题路径
    buffer = []           # 当前答案块的行
    buffer_head = None    # 该答案块对应的 (unit_no, unit_title, path, exercise_no, label, line_no)

    def flush():
        nonlocal buffer, buffer_head
        if buffer_head is None:
            buffer = []
            return
        lines = [line.strip() for line in buffer if line.strip()]
        if lines:
            unit_no, unit_title, path, exercise_no, label, line_no = buffer_head
            entries.append(BankEntry(book, source, unit_no, unit_title, path,
                                     exercise_no, label, lines, line_no))
        buffer = []
        buffer_head = None

    for line_no, raw in enumerate(raw_lines, 1):
        line = raw.strip()
        if not line or line == '---':
            continue
        if line.startswith('>'):
            if not source:
                quoted = line.lstrip('>').strip()
                for prefix in ('来源：', '来源:', 'Source:', 'source:'):
                    if quoted.startswith(prefix):
                        # 值本身就是 URL，别再按 ':' 切一次
                        source = quoted[len(prefix):].strip()
                        break
            continue
        heading = re.match(r'^(#{1,6})\s+(.*)$', line)
        if heading:
            level = len(heading.group(1))
            text = heading.group(2).strip()
            if level == 1:
                flush()
                book = book or text
                continue
            flush()
            stack = [(lv, tx) for lv, tx in stack if lv < level]
            stack.append((level, text))
            continue
        # 正文行：第一次出现时确定这一块属于哪个 Exercise
        if buffer_head is None:
            unit_no = None
            unit_title = ''
            path = []
            exercise_no = None
            label = ''
            for level, text in stack:
                number = unit_number(text) if level == 2 else None
                if number is not None:
                    unit_no, unit_title = number, text
                    continue
                match = _EXERCISE_PATTERN.search(text)
                if match:
                    exercise_no = int(match.group(1))
                    label = text
                    continue
                path.append(text)
            if not label:
                label = path[-1] if path else (unit_title or '')
                if path:
                    path = path[:-1]
            if unit_no is None:
                # 一级标题下面那些说明行（「适用教材：…」「来源：…」）也会被当成
                # 一块答案正文，但它没有单元号，candidates 永远查不到它 —— 留着
                # 只会让「N 条」这个计数虚高，还让别人误以为题库收录了这页。
                buffer_head = None
                buffer = []
                continue
            buffer_head = (unit_no, unit_title, path, exercise_no, label, line_no)
        buffer.append(line)
    flush()
    return {'book': book, 'source': source, 'entries': entries}


class AnswerBank(object):
    """题库索引：一次载入，按 (书/单元/小节/Exercise) 查。"""

    def __init__(self, directory: str = '', book_hint: str = '', logger=None):
        self.directory = directory or ''
        self.book_hint = (book_hint or '').strip()
        self.logger = logger or (lambda *a, **k: None)
        self.entries = []
        self.books = []
        self.loaded = False
        # 本次运行「当前课程」的身份（series/volume/edition）。None = 还没认出来，
        # 认不出就不查题库 —— 见 set_course_book 与 candidates 的注释。
        self.course_book = None
        self.course_source = ''

    # ---- 载入 -----------------------------------------------------------
    def load(self) -> bool:
        self.entries = []
        self.books = []
        self.loaded = True
        if not self.directory or not os.path.isdir(self.directory):
            return False
        names = sorted(name for name in os.listdir(self.directory)
                       if name.lower().endswith('.md'))
        for name in names:
            path = os.path.join(self.directory, name)
            try:
                parsed = parse_markdown(path)
            except Exception as exc:
                self.logger(f'题库读取失败: {name}（{str(exc)[:60]}）')
                continue
            book = parsed['book'] or os.path.splitext(name)[0]
            kept = []
            for entry in parsed['entries']:
                entry.book = book
                # 载入时只按「只认这本书」粗筛，免得同单元的两本书互相当成候选。
                # 课程身份（course_book）不在这里用 —— 它是运行中才认出来的，
                # 在 candidates 里实时判定，课程换了立刻生效。
                if self._book_hint_allowed(entry):
                    kept.append(entry)
            if not kept:
                continue
            self.entries.extend(kept)
            self.books.append({'name': book, 'file': name,
                               'source': parsed['source'],
                               'entries': len(kept)})
        return bool(self.entries)

    def describe(self) -> str:
        if not self.books:
            return '题库：未载入'
        parts = [f"{item['name']}（{item['entries']} 条）" for item in self.books]
        return '题库：' + '、'.join(parts)

    # ---- 课程身份（用户 m00166）------------------------------------------
    def set_course_book(self, course_name: str, source: str = '') -> bool:
        """记住本次运行的课程是哪本教材。认不出返回 False，调用方据此不查题库。

        course_name 可以是平台课程名、URL 里的课程标识，或者书名本身。
        source 只用于日志（'课程名' / 'URL' / '书名'），不进判定。
        """
        identity = book_identity(course_name)
        if not identity['series'] or identity['volume'] is None:
            self.course_book = None
            self.course_source = ''
            return False
        # 只认「题库里唯一对得上的那本」：手填的提示可能很短（'大学英语'），
        # 同时命中两本时认不出到底是哪一本，宁可当没认出来。
        matched = [item for item in self.books
                   if same_book(identity, book_identity(item['name']))]
        if len(matched) != 1:
            self.course_book = None
            self.course_source = ''
            return False
        self.course_book = identity
        self.course_source = source or ''
        return True

    def book_matches(self, book_name: str) -> bool:
        """这本书是不是当前课程用的那本。认不出当前课程就一律 False。"""
        if self.course_book is None:
            return False
        return same_book(self.course_book, book_identity(book_name))

    # ---- 查询 -----------------------------------------------------------
    def _book_hint_allowed(self, entry) -> bool:
        """载入期粗筛：只看用户填的「只认这本书」，不看运行时课程身份。

        用户手填的提示通常很短（'视听说教程3'、'教程3'），所以这一层按子串
        包含判定；但只要能拆出册号，就要求册号相等 —— 否则填 '视听说教程3'
        会把教程2 也留下来。
        """
        if not self.book_hint:
            return True
        hint_volume = book_identity(self.book_hint)['volume']
        book_volume = book_identity(entry.book)['volume']
        # 册号能拆出来就必须相等：填 '教程3' 不能把教程2 也留下来
        if hint_volume is not None and book_volume is not None and hint_volume != book_volume:
            return False
        return loose(self.book_hint) in loose(entry.book) or \
            loose(entry.book) in loose(self.book_hint)

    def _book_allowed(self, entry) -> bool:
        """这条答案所属的书，能不能用来回答当前课程。

        三档，从严到宽：
        1. 认出了当前课程（course_book）-> 必须是同一本教材，别的书一条都不留；
        2. 没认出课程但用户填了「只认这本书」-> 书名能拆出系列+册号就按身份比，
           拆不出（手填的短词）才退回互相包含的老行为；
        3. 都没有 -> 不拦（模块级兼容；主程序会先认课程，认不出就不查题库）。
        """
        if self.course_book is not None:
            return self.book_matches(entry.book)
        return self._book_hint_allowed(entry)

    def candidates(self, unit_no, page_texts, exercise_no=None,
                   page_path=None, page_label='') -> list:
        """按单元筛出候选，再按「节点路径 + 叶子任务名」排序。

        平台课程目录本身就是一棵路径树（Taking in / Viewing China / While you view），
        题库重排后也长成同一棵树，所以优先拿路径逐段对齐打分；老调用方只给
        page_texts 时退回原来的标题词重合度打分。

        page_path 可以是 'A / B / C' 也可以是 ['A', 'B', 'C']；
        page_label 是叶子任务名（Exercise 1 / News report 1）。
        """
        if not unit_no:
            return []
        if self.course_book is None and not self.book_hint and len(self.books) > 1:
            # 认不出当前是哪本教材，用户也没指定「只认这本书」，题库里又不止一本
            # —— 这时候任何一条命中都可能是别的书的答案（教程2 与教程3 的目录
            # 节点完全同构，空数还能巧合对上）。宁可问 AI，也不要交错答案。
            return []
        pool = [entry for entry in self.entries
                if entry.unit_no == unit_no and self._book_allowed(entry)]
        if not pool:
            return []
        if exercise_no is not None:
            # 平台上带 Exercise 号的任务先按号收窄；题库这一单元没有同号的块时
            # 保持全量，交给路径打分去分辨（平台小节号与题库编号不一定一致）。
            # 另外必须把「任务名本身就对得上」的块留在池子里：News report 1 /
            # Conversation 这类任务现在也会解析出编号 1，若照旧只看 exercise_no，
            # 同一单元里只要有一条 Exercise 1，News report 的答案就会被整条挤掉。
            numbered = [entry for entry in pool
                        if entry.exercise_no == exercise_no
                        or _labels_compatible(page_label, entry.exercise_label)]
            if numbered:
                pool = numbered
        if page_path:
            page_segments = path_segments(page_path)
            # 路径是主判据：先只留路径吻合度最高的那一档，再用叶子名分胜负。
            # 两者相加会让「叶子都叫 Exercise 1」的块靠 20 分打成一片 —— 题库里
            # 根本没有的节点（After you view / Before you view）就会乱命中。
            ranked = [(path_score(page_segments, path_segments(entry.path)), entry)
                      for entry in pool]
            best_path = max(score for score, _ in ranked)
            if best_path <= 0:
                # 整条路径一条都对不上，说明题库里压根没有这个节点
                # （平台 U1/U5 的 After you view、Before you view）。
                # 这时只按叶子名硬猜必错 —— Exercise 1 在这一单元里有六七个，
                # 猜错就是 0 分，直接交给 AI。
                return []
            ranked = [(score, entry) for score, entry in ranked if score == best_path]
            if page_label:
                # 叶子名也是一道闸：路径对上但任务名完全对不上（平台的 Vocabulary
                # 录音题 vs 题库的 Exercise 1 填空）不能算命中，宁可交给 AI。
                labelled = [(label_score(page_label, entry.exercise_label), entry)
                            for _, entry in ranked]
                best_label = max(score for score, _ in labelled)
                if best_label > 0:
                    ranked = [(score, entry) for score, entry in labelled
                              if score == best_label]
                else:
                    # 路径唯一钉死了这一块，只是任务名写法不同（News report vs
                    # News reports）。只有在「唯一 + 名字确实兼容」时才采纳：
                    # 平台 Vocabulary 录音题 vs 题库 Exercise 1 填空这类同名不同题
                    # 的情况仍然必须交给 AI（见 _labels_compatible）。
                    if len(ranked) == 1 and _labels_compatible(
                            page_label, ranked[0][1].exercise_label):
                        pass
                    else:
                        return []
            return [entry for _, entry in ranked]
        page_words = set()
        for text in page_texts or []:
            page_words.update(word for word in normalize(text).split() if len(word) > 2)
        scored = []
        for entry in pool:
            if exercise_no is not None and entry.exercise_no != exercise_no:
                # 老调用方给了号就按号严格收窄（旧行为），无号的命名块也排除
                continue
            if exercise_no is None and entry.exercise_no is None and entry.exercise_label:
                # 页面没给 Exercise 号时，只认「标题词对得上」的命名块
                if not (entry.tokens() & page_words):
                    continue
            overlap = len(entry.tokens() & page_words)
            scored.append((overlap, entry))
        scored.sort(key=lambda item: item[0], reverse=True)
        if not scored:
            return []
        best = scored[0][0]
        if best <= 0:
            # 一个词都对不上时只允许「唯一候选」通过，否则宁可不命中
            return [entry for _, entry in scored] if len(scored) == 1 else []
        return [entry for score, entry in scored if score == best]

    # ---- 形状转换 -------------------------------------------------------
    def build_response(self, shapes, entry) -> str:
        """把一条题库答案转成模型的作答格式（'1.xxx 2.xxx'）；对不上返回空。

        shapes: [{'type': 'FILL_IN', 'blanks': 2}, ...]，顺序即题号顺序。
        只做「数量完全对得上」的转换：多一个少一个都返回空，交给 AI。
        """
        if entry is None:
            return ''
        lines = [line for line in entry.lines if line]
        if _is_subjective(lines):
            return ''
        numbered = []
        bare = []
        for line in lines:
            match = _NUMBERED_PATTERN.match(line)
            if match:
                numbered.append((int(match.group(1)), match.group(2).strip()))
            else:
                bare.append(line.strip())
        if numbered and not bare:
            numbered.sort(key=lambda item: item[0])
            values = [value for _, value in numbered]
            if [index for index, _ in numbered] != list(range(1, len(values) + 1)):
                return ''
        elif bare and not numbered:
            values = bare
        else:
            return ''      # 两种混在一起，说明这份题库这一条本身就乱
        if not values:
            return ''

        types = [str(shape.get('type') or '').upper() for shape in shapes]
        blanks = [int(shape.get('blanks') or 1) for shape in shapes]
        total_blanks = sum(blanks)

        # 情形 1'：排序 / 配图配对题，答案是一整个字母串（'EBACD'）
        if (all(kind in SORTING_TYPES for kind in types) and len(values) == 1
                and _LETTERS_PATTERN.match(values[0])):
            if len(shapes) == 1:
                return values[0]
            if len(values[0]) != len(shapes):
                return ''
            return ' '.join(f'{index}.{letter}'
                            for index, letter in enumerate(values[0], 1))

        # 情形 1：整组都是选择题/判断题，答案是一串字母
        if all(kind in CHOICE_TYPES for kind in types) and len(values) == 1 \
                and (_LETTERS_PATTERN.match(values[0]) or _TF_PATTERN.match(values[0])):
            letters = values[0]
            single_choice_types = {'SINGLE_CHOICE', 'LISTENING_CHOICE', 'VIDEO_CHOICE',
                                   'VOCABULARY_TEST'}
            if len(shapes) == 1:
                if types[0] == 'TRUE_FALSE' or _TF_PATTERN.match(letters):
                    return letters[0]
                if types[0] in single_choice_types:
                    # 单选只可能有一个字母。course-v2 逐页作答时，一道三小问的选择题
                    # 在页面上只解析出 1 个 Question，拿 'BDF' 去填单选会直接错。
                    return letters if len(letters) == 1 else ''
                return letters          # 多选：整串就是答案
            if len(letters) != len(shapes):
                return ''
            return ' '.join(f'{index}.{letter}' for index, letter in enumerate(letters, 1))

        # 情形 2：整组都是选择题，答案逐题列出
        if all(kind in CHOICE_TYPES for kind in types):
            if len(values) != len(shapes):
                return ''
            return ' '.join(f'{index}.{value}' for index, value in enumerate(values, 1))

        # 情形 3：填空/下拉，按整组空号连续编号
        if all(kind in BLANK_TYPES for kind in types):
            # 'CCB' 这种纯大写串是选择题的答案串，被当成填空值填进空里必错，
            # 长度对得上也不能用。
            if len(values) == 1 and len(values[0]) >= 2 and \
                    _LETTERS_PATTERN.match(values[0]):
                return ''
            if len(values) != total_blanks:
                return ''
            return ' '.join(f'{index}.{value}' for index, value in enumerate(values, 1))

        return ''


# ---------------------------------------------------------------- 内置题库（步骤 1）
# 用户 m00146：题库要「内置」，装好就能用，而不是让每个人自己去挑目录。
# 题库放在程序目录下的 题库/（打包后就是 exe 同级），随安装包一起发出去；
# 用户在设置页留空目录 = 用内置这份，填了目录 = 用他指定的那份。
BUILTIN_DIR_NAME = '题库'
# 教材映射文件名（放配置组目录下）：{courseResourceId: 书名}
BOOK_MAP_NAME = 'book_map.json'
# 错题签名文件名（放配置组目录下）：{题目签名: {at, why}}
WRONG_NAME = 'bank_wrong.json'


def default_bank_dir(base_dir: str) -> str:
    """内置题库目录：<程序目录>/题库。base_dir 为空时返回空串（= 没有内置）。"""
    if not base_dir:
        return ''
    return os.path.join(base_dir, BUILTIN_DIR_NAME)


def resolve_dir(base_dir: str, configured: str = '') -> str:
    """真正要读的题库目录：用户填了就用用户的，留空就用内置的。

    历史语义是「留空 = 关掉题库」，现在关题库由 answer_bank_enabled 这个开关负责，
    目录留空改成「用内置」——老用户的 config.json 里目录本来就留空，
    升级后不用改任何东西就能用上内置题库。
    """
    chosen = (configured or '').strip()
    if chosen:
        return chosen
    return default_bank_dir(base_dir)


def summary(directory: str, book_hint: str = '') -> str:
    """一句话说明这个目录里有什么，给设置页做只读展示。

    载入失败要说清楚是哪一步失败（目录不存在 / 没有 md / 全是主观略），
    否则界面上只有「未载入」三个字，用户不知道该改什么。
    """
    directory = (directory or '').strip()
    if not directory:
        return '未找到内置题库'
    if not os.path.isdir(directory):
        return '目录不存在：%s' % directory
    names = sorted(name for name in os.listdir(directory)
                   if name.lower().endswith('.md'))
    if not names:
        return '目录里没有题库 md：%s' % directory
    try:
        bank = load_bank(directory, book_hint=book_hint)
    except Exception as exc:
        return '题库读取失败：%s' % str(exc)[:60]
    if not bank.entries:
        return '题库 md 读不出答案（检查标题层级）：%d 个文件' % len(names)
    books = '、'.join('%s（%d 条）' % (item['name'], item['entries'])
                     for item in bank.books)
    return '%d 本：%s' % (len(bank.books), books)


# ---------------------------------------------------------------- 教材映射（步骤 2）
class BookMap(object):
    """resource_id -> 教材书名 的持久映射，用来「认教材」而不靠猜。

    用户 m00162：缓存可以共享，但绝不能串题库。一级判定仍是课程名整串比对
    （AnswerBank.set_course_book）；二级判定用平台课程的 courseResourceId —— 
    同一个资源 id 永远对应同一本教材，换教材就换 id，不会把教程2 的答案
    填到教程3 里。

    文件就是一个 JSON：{resource_id: 书名}。读坏了当空表，写失败不抛
    —— 这只是加速认教材的旁路，丢了下次还能从课程名重新学。
    """

    def __init__(self, path: str = ''):
        self.path = path or ''
        self.items = self._read()

    def _read(self) -> dict:
        if not self.path or not os.path.isfile(self.path):
            return {}
        try:
            with io.open(self.path, 'r', encoding='utf-8-sig') as handle:
                data = json.load(handle)
        except Exception:
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(key): str(value) for key, value in data.items()
                if str(key).strip() and str(value).strip()}

    def lookup(self, resource_id) -> str:
        return self.items.get(str(resource_id or '').strip(), '')

    def remember(self, resource_id, book: str) -> bool:
        """记下「这个资源 id 是这本教材」。已经记过同样的值就什么都不写。"""
        rid = str(resource_id or '').strip()
        name = str(book or '').strip()
        if not rid or not name:
            return False
        if self.items.get(rid) == name:
            return True
        self.items[rid] = name
        return self.save()

    def save(self) -> bool:
        if not self.path:
            return False
        try:
            folder = os.path.dirname(self.path)
            if folder:
                os.makedirs(folder, exist_ok=True)
            with io.open(self.path, 'w', encoding='utf-8') as handle:
                json.dump(self.items, handle, indent=2, ensure_ascii=False,
                          sort_keys=True)
            return True
        except Exception:
            return False


# ---------------------------------------------------------------- 错题记忆（步骤 3）
class WrongStore(object):
    """题库答错过的题（按题目签名）。同一个签名下次直接走 AI。

    用户 m00162：连续 3 组 70 分以下就整体回切 AI。整体回切之前，先把「这一组
    具体是哪道题」记住更有价值 —— 一组里错一题的题，不该让整本题库背锅。

    只记签名，不记题干原文：签名本身是 md5（QuestionParser 的稳定指纹），
    文件里没有题目内容，随手就能删。上限 _LIMIT 条，超了从最早的开始丢。
    """

    _LIMIT = 800

    def __init__(self, path: str = ''):
        self.path = path or ''
        self.items = self._read()

    def _read(self) -> dict:
        if not self.path or not os.path.isfile(self.path):
            return {}
        try:
            with io.open(self.path, 'r', encoding='utf-8-sig') as handle:
                data = json.load(handle)
        except Exception:
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(key): value for key, value in data.items() if str(key).strip()}

    def __contains__(self, signature) -> bool:
        return str(signature or '') in self.items

    def __len__(self) -> int:
        return len(self.items)

    def add(self, signature, reason: str = '') -> bool:
        sig = str(signature or '').strip()
        if not sig:
            return False
        self.items[sig] = {'at': time.strftime('%Y-%m-%d %H:%M'),
                           'why': str(reason or '')[:60]}
        if len(self.items) > self._LIMIT:
            ordered = sorted(self.items.items(),
                             key=lambda kv: str((kv[1] or {}).get('at') or ''))
            for old, _ in ordered[:len(self.items) - self._LIMIT]:
                self.items.pop(old, None)
        return self.save()

    def save(self) -> bool:
        if not self.path:
            return False
        try:
            folder = os.path.dirname(self.path)
            if folder:
                os.makedirs(folder, exist_ok=True)
            with io.open(self.path, 'w', encoding='utf-8') as handle:
                json.dump(self.items, handle, indent=2, ensure_ascii=False,
                          sort_keys=True)
            return True
        except Exception:
            return False


def load_bank(directory: str = '', book_hint: str = '', logger=None) -> AnswerBank:
    bank = AnswerBank(directory, book_hint=book_hint, logger=logger)
    bank.load()
    return bank


if __name__ == '__main__':
    import sys
    target = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'banks')
    bank = load_bank(target, logger=print)
    print(bank.describe())
    for item in bank.books:
        print(f"  {item['file']}: {item['entries']} 条")
    for entry in bank.entries[:8]:
        print('  -', entry.location, '=>', entry.lines[:3])

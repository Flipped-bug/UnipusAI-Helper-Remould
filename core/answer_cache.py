# -*- coding: utf-8 -*-
"""同题答案的落盘缓存（步骤 4，用户 m00149「缓存共享」）。

原来是内存里一个 dict，进程一退就没了；同一个配置组再刷一遍课，同一批题还是要
重新问一次模型。用户的原话是「缓存可以共享，但一定不要串题库」——所以：

* 键是 md5(材料摘要 + 提问全文)，本来就与课程、配置组无关，同一道题不管在哪个
  组里问，答案都该是一样的一份；
* 值只有模型给的答案正文，不含任何题库内容，题库串不到这里来；
* 文件放程序目录（不是配置组目录），多个配置组共用一份；
* 只追加写（JSONL），启动时一次性读进内存；行数超上限时压缩重写一次。

写盘失败一律当「没有缓存」处理：缓存是省 token 的旁路，不能因为它把作答搞挂。
"""
import io
import json
import os
import threading
import time
from collections import OrderedDict

CACHE_NAME = 'answer_cache.jsonl'
# 上限按「够用一整学期」估：一门课一学期大概几百道题，几千条足够，再多就是脏数据了
DEFAULT_LIMIT = 4000
# 答案超过这个长度不落盘：正常答案几十到几百字，上千字的多半是模型跑偏了
MAX_ANSWER_CHARS = 4000


def cache_path(base_dir: str) -> str:
    """缓存文件路径：<程序目录>/answer_cache.jsonl（.gitignore 已挡）。"""
    if not base_dir:
        return ''
    return os.path.join(base_dir, CACHE_NAME)


class AnswerCache(object):
    """键 -> 答案 的落盘字典。接口尽量贴着原来的 dict 用（get/len/values/[]）。"""

    def __init__(self, path: str = '', limit: int = DEFAULT_LIMIT):
        self.path = path or ''
        self.limit = max(1, int(limit or DEFAULT_LIMIT))
        self._items = OrderedDict()
        self._lock = threading.Lock()
        self._dirty = 0
        self.loaded_from_disk = 0
        self._load()

    # ------------------------------------------------------------ 读
    def _load(self) -> None:
        if not self.path or not os.path.isfile(self.path):
            return
        try:
            with io.open(self.path, 'r', encoding='utf-8') as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        item = json.loads(line)
                    except Exception:
                        continue
                    key = str(item.get('k') or '')
                    answer = item.get('a')
                    if not key or not isinstance(answer, str) or not answer:
                        continue
                    # 同键后写的覆盖先写的（同一个 prompt 被重新问过一次）
                    self._items.pop(key, None)
                    self._items[key] = answer
                    self.loaded_from_disk += 1
        except Exception:
            self._items = OrderedDict()
        # 读进来就超限（上次异常退出后又攒了很多）：先按 LRU 砍到上限内
        self._trim()

    # ------------------------------------------------------------ 写
    def _trim(self) -> None:
        while len(self._items) > self.limit:
            self._items.popitem(last=False)

    def put(self, key: str, answer: str) -> bool:
        """记下一份答案。返回是否成功落盘（内存里一定记上了）。"""
        key = str(key or '')
        if not key or not isinstance(answer, str) or not answer.strip():
            return False
        if len(answer) > MAX_ANSWER_CHARS:
            return False
        with self._lock:
            self._items.pop(key, None)
            self._items[key] = answer
            self._trim()
        return self._append(key, answer)

    def _append(self, key: str, answer: str) -> bool:
        if not self.path:
            return False
        try:
            folder = os.path.dirname(self.path)
            if folder:
                os.makedirs(folder, exist_ok=True)
            line = json.dumps({'k': key, 'a': answer,
                               't': int(time.time())}, ensure_ascii=False)
            with io.open(self.path, 'a', encoding='utf-8') as handle:
                handle.write(line + '\n')
            self._dirty += 1
            # 追加行数涨到两倍上限时整体重写一次，避免文件无限长
            if self._dirty >= self.limit:
                self.compact()
            return True
        except Exception:
            return False

    def compact(self) -> bool:
        """把当前内容整体重写成一份（去重复、按上限截断）。"""
        if not self.path:
            return False
        try:
            folder = os.path.dirname(self.path)
            if folder:
                os.makedirs(folder, exist_ok=True)
            temp = self.path + '.tmp'
            with io.open(temp, 'w', encoding='utf-8') as handle:
                for key, answer in list(self._items.items()):
                    handle.write(json.dumps({'k': key, 'a': answer,
                                             't': int(time.time())},
                                            ensure_ascii=False) + '\n')
            os.replace(temp, self.path)
            self._dirty = 0
            return True
        except Exception:
            return False

    # ------------------------------------------------------------ dict 兼容
    def get(self, key, default=None):
        return self._items.get(str(key or ''), default)

    def __getitem__(self, key):
        return self._items[str(key or '')]

    def __setitem__(self, key, answer):
        self.put(key, answer)

    def __contains__(self, key) -> bool:
        return str(key or '') in self._items

    def __len__(self) -> int:
        return len(self._items)

    def values(self):
        return list(self._items.values())

    def items(self):
        return list(self._items.items())

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


def load_cache(base_dir: str, limit: int = DEFAULT_LIMIT) -> AnswerCache:
    return AnswerCache(cache_path(base_dir), limit=limit)

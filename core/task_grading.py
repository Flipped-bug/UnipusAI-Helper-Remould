# -*- coding: utf-8 -*-
"""读取平台学习记录里的「计分 / 不计分」标记（P1-4）。

只在浏览器里读用户自己已经登录的、自己教材的学习记录：
不打开任务、不点提交、不把 jwt 带回 Python 侧。
因此本模块只认识 dict / list，不认识 Qt，也不认识 Selenium。

两条硬规矩（来自上游注释，判错会影响成绩）：

1. **读不到标记时不能当成「不计分」**。scoreTaskFlag 缺失、接口改字段、
   网络失败，一律是 None（计分未知），由上层按「仍要处理」保守对待。
2. **同名任务不能只靠名字识别**。键里必须带单元 id、完整目录路径与任务名，
   同一路径出现多条记录时宁可返回 None，也不要挑一条猜。
"""

import re
from collections import Counter, defaultdict


# 凭据留在浏览器里：只有被请求的那几个单元的记录树离开浏览器。
READ_GRADING_JS = r"""
    const resource = arguments[0], units = arguments[1];
    const done = arguments[arguments.length - 1];
    if (location.origin !== 'https://ucloud.unipus.cn' || !/^\d+$/.test(resource)) {
        done({units: [], failed: units.length});
        return;
    }
    const read = key => {
        try { return JSON.parse(localStorage.getItem(key) || '{}') || {}; }
        catch (_) { return {}; }
    };
    const legacy = read('__token'), portal = read('PORTAL_STATE_PERSISTENT');
    const jwt = legacy.jwt || portal.Authorization || (portal.tokenInfo || {}).jwt;
    const headers = jwt ? {Authorization: jwt} : {};
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 12000);
    const get = async path => {
        const response = await fetch(path, {
            headers, credentials: 'same-origin', signal: controller.signal
        });
        if (!response.ok) throw new Error('records unavailable');
        const body = await response.json();
        if (body.code !== 1 || body.success === false || !body.value)
            throw new Error('records unavailable');
        return body.value;
    };
    (async () => {
        try {
            const {userInfo: user} = await get('/api/account/user/info');
            if (!user || !user.appUserId || !user.ssoId) throw new Error('no user');
            const results = await Promise.all(units.map(async unit => {
                try {
                    const query = new URLSearchParams({
                        id: resource, nodeId: unit,
                        appUserId: user.appUserId, ssoId: user.ssoId
                    });
                    const value = await get(
                        '/api/tla/learningDetail/studyRecord/unitTaskSituation?' + query);
                    if (!Array.isArray(value.list)) throw new Error('no tree');
                    return {unit_id: unit, tree: value.list};
                } catch (_) { return null; }
            }));
            done({units: results.filter(Boolean), failed: results.filter(x => !x).length});
        } catch (_) {
            done({units: [], failed: units.length});
        } finally { clearTimeout(timer); }
    })();
"""

RESOURCE_PATH_RE = r'/app/cmgt/resource-detail/(\d+)/?'


def _clean(text):
    """目录文本与小写规整：平台里的空白/大小写不稳定，比对前先抹平。"""
    return re.sub(r'\s+', ' ', str(text or '')).strip().casefold()


def _path(section):
    return tuple(_clean(part) for part in str(section or '').split('/') if _clean(part))


def host_of(url):
    """取地址里的主机名；解析不出来就返回空串（交给上层当作「不可读」）。"""
    text = str(url or '')
    mark = text.find('://')
    if mark < 0:
        return ''
    rest = text[mark + 3:]
    slash = rest.find('/')
    host = rest[:slash] if slash >= 0 else rest
    return host.split('?')[0].split('#')[0].split(':')[0].lower()


def url_path(url):
    """取地址里的路径部分，忽略查询串与锚点。"""
    text = str(url or '')
    mark = text.find('://')
    if mark >= 0:
        rest = text[mark + 3:]
        slash = rest.find('/')
        text = rest[slash:] if slash >= 0 else '/'
    for sep in ('?', '#'):
        cut = text.find(sep)
        if cut >= 0:
            text = text[:cut]
    return text or '/'


def resource_id(url):
    """从课程目录地址里取教材 id；不是目录页就返回空串。"""
    match = re.fullmatch(RESOURCE_PATH_RE, url_path(url))
    return match.group(1) if match else ''


def grading_units(tabs):
    """该去读哪些单元的记录：去重、保持原顺序、丢掉空 id。"""
    return list(dict.fromkeys(t.get('_unit_id') for t in (tabs or []) if t.get('_unit_id')))


def can_read(url, tabs):
    """目录页 + 教材 id + 至少一个单元 id 才发请求，别拿半截地址去撞接口。"""
    return (host_of(url) == 'ucloud.unipus.cn' and bool(resource_id(url))
            and bool(grading_units(tabs)))


def build_record_index(units):
    """把平台记录树拍平成「(单元, 目录路径, 任务名) -> 记录」的索引。

    路径重复（同名同层级出现多次）时无法确定是哪一条，值留 None，
    上层据此判断「计分未知」，而不是随手挑一条。
    """
    candidates = defaultdict(list)

    def visit(node, unit_id, parents):
        if not isinstance(node, dict):
            return
        name = ' '.join(str(node.get(k) or '').strip() for k in ('caption', 'name')).strip()
        children = node.get('children')
        if isinstance(children, list) and children:
            for child in children:
                visit(child, unit_id, parents + ([name] if name else []))
            return
        if node.get('role') in ('unit', 'section', 'node') or not name:
            return
        flag = node.get('scoreTaskFlag')
        score = node.get('score')
        progress = node.get('finishProgress')
        key = (unit_id, tuple(_clean(p) for p in parents), _clean(name))
        candidates[key].append({
            # 缺字段 / 字段类型变了都不是「不计分」，只能是「不知道」
            'scored': flag if type(flag) is bool else None,
            # 还没做过的任务接口里没有 score，这时保持 None，不要当成 0 分
            'score': round(float(score), 1)
            if type(score) in (int, float) and 0 <= score <= 100 else None,
            'progress': int(progress) if type(progress) in (int, float) else None,
        })

    for unit in units or []:
        if not isinstance(unit, dict):
            continue
        unit_id = unit.get('unit_id')
        if not unit_id:
            continue
        for root in unit.get('tree') or []:
            # 只认本单元的根，别的单元就算名字一样也不算
            if (isinstance(root, dict) and root.get('nodeId') == unit_id
                    and root.get('role') == 'unit'):
                for child in root.get('children') or []:
                    visit(child, unit_id, [])
    return {key: records[0] if len(records) == 1 else None
            for key, records in candidates.items()}


ALIAS_MAX_DEPTH = 2


def _leaf_flag(node):
    """叶子上的计分标记：缺字段 / 类型变了都不是「不计分」，只能是「不知道」。"""
    flag = node.get('scoreTaskFlag')
    return flag if type(flag) is bool else None


def _merge_flags(flags):
    """把一组叶子的标记合成一个：只要有一条计分就算计分（宁可多做，不可漏做）。"""
    if any(flag is True for flag in flags):
        return True
    if flags and all(flag is False for flag in flags):
        return False
    return None


def build_alias_index(units, max_depth=ALIAS_MAX_DEPTH):
    """叶子名不是任务名时，按「目录层级」兜底匹配的索引（《财经英语》这类教材）。

    新视野这类教材的叶子名就是任务名（Exercise 1 / Task 1 / Opening up），
    精确键直接对得上，这个兜底索引根本用不到。

    财经英语的叶子名是题型（单选题 / 填空题 / 多媒体上传），任务名挂在父节点上：
        目录页 Tasks：Taking in / A glimpse of China / While you listen + Task 1
        记录树叶子  ：... / While you listen / Task 1 / 判断并改错（scoreTaskFlag=true）
    精确键永远命中不了，于是把每个叶子沿途的每一层都注册成一个别名键
    (单元, 该层的父路径, 该层名字) —— 与 task_key() 同形，上层不用改调用方式。

    只往上找 max_depth 层（默认 2）：再往上就是章节名，任务名不会出现在那里。
    同一别名下所有叶子用 _merge_flags 合成一条，读不到就留 None。
    """
    buckets = defaultdict(list)

    def visit(node, unit_id, parents):
        if not isinstance(node, dict):
            return
        name = ' '.join(str(node.get(k) or '').strip() for k in ('caption', 'name')).strip()
        children = node.get('children')
        if isinstance(children, list) and children:
            for child in children:
                visit(child, unit_id, parents + ([name] if name else []))
            return
        if node.get('role') in ('unit', 'section', 'node') or not name:
            return
        if not parents:
            return
        flag = _leaf_flag(node)
        for depth in range(1, min(max_depth, len(parents)) + 1):
            cut = len(parents) - depth
            alias = (unit_id,
                     tuple(_clean(part) for part in parents[:cut]),
                     _clean(parents[cut]))
            buckets[alias].append(flag)

    for unit in units or []:
        if not isinstance(unit, dict):
            continue
        unit_id = unit.get('unit_id')
        if not unit_id:
            continue
        for root in unit.get('tree') or []:
            if (isinstance(root, dict) and root.get('nodeId') == unit_id
                    and root.get('role') == 'unit'):
                for child in root.get('children') or []:
                    visit(child, unit_id, [])
    return {alias: {'scored': _merge_flags(flags), 'score': None, 'progress': None}
            for alias, flags in buckets.items()}


def lookup_record(index, alias, unit_id, section, name):
    """先按精确键查，查不到再按层级别名查；两个表都没有就是「不知道」。"""
    key = (unit_id, _path(section), _clean(name))
    if index and key in index:
        return index[key]
    if alias:
        return (alias or {}).get(key)
    return None


def count_alias_hits(tasks, index):
    """有多少任务是靠层级别名才对上的（日志用：教材没给任务级记录时说明一下）。"""
    if not index:
        return 0
    hits = 0
    for task in tasks or []:
        key = task_key(task)
        if key[0] and key not in index:
            hits += 1
    return hits


def score_text(score):
    return '{:g}'.format(score) if isinstance(score, (int, float)) else ''


def grading_text(scored):
    if scored is True:
        return '计分'
    if scored is False:
        return '不计分'
    return '计分未知'


def task_key(task):
    return (task.get('_unit_id'),
            _path(task.get('section') or task.get('l2_title') or ''),
            _clean(task.get('l1_title')))


def task_scoring(index, unit_id, section, name, alias=None):
    return lookup_record(index, alias, unit_id, section, name)


def _task_keys(tasks):
    keys = [task_key(t) for t in tasks]
    return keys, Counter(keys)


def assign_task_records(tasks, index, alias=None):
    """把计分标记、已有分数、完成度写回任务 dict。

    只新增 is_scored / score / progress 三个附加键，不动
    l1_idx / l2_idx / l1_title / l2_title / display / is_l2 / is_compulsory /
    unit_label / unit_is_preview / section / status / status_text 这 12 个既有键，
    也不改 _tab_key 的组成，任务树的渲染与断点续跑因此不受影响。

    alias 是 build_alias_index() 的结果：精确键对不上时才用它（财经英语那类
    叶子名是题型的教材），对上了也不改键，任务树照旧。
    """
    keys, counts = _task_keys(tasks)
    for task, key in zip(tasks, keys):
        record = None
        if key[0] and counts[key] == 1:
            record = lookup_record(index, alias, task.get('_unit_id'),
                                   task.get('section') or task.get('l2_title') or '',
                                   task.get('l1_title'))
        task['is_scored'] = record['scored'] if record else None
        task['score'] = record['score'] if record else None
        task['progress'] = record['progress'] if record else None


def selectable_task(task, exclude_ungraded=False):
    """勾选/自动处理时是否该碰这个任务。

    「读不到」返回 True —— 宁可多做，也不要漏掉计分任务。
    """
    return not (exclude_ungraded and task.get('is_scored') is False)


def grading_summary(tasks):
    """(计分, 不计分, 未知, 已有分数) 四个计数，给日志用。"""
    tasks = list(tasks or [])
    ungraded = sum(1 for t in tasks if t.get('is_scored') is False)
    unknown = sum(1 for t in tasks if t.get('is_scored') is None)
    scored = len(tasks) - ungraded - unknown
    with_score = sum(1 for t in tasks if isinstance(t.get('score'), (int, float)))
    return scored, ungraded, unknown, with_score


def annotate_display(tabs):
    """把「· 计分 / · 不计分 / · 计分未知」与「· 已有 N 分」接到 display 尾部。

    只改 display 这一个展示字段。含 display 的 _tab_key 之所以不受影响：
    这三份自检的假任务都不带计分字段，读不到标记时 display 不会被改。
    """
    for tab in tabs or []:
        tab['display'] = '{} · {}'.format(tab.get('display') or '',
                                         grading_text(tab.get('is_scored')))
        if isinstance(tab.get('score'), (int, float)):
            tab['display'] += ' · 已有 {} 分'.format(score_text(tab.get('score')))
    return tabs

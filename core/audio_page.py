# -*- coding: utf-8 -*-
"""纯音频页判定与播放预算（P1-3）。

平台上有一种任务页：整段内容只有听力材料，没有任何需要作答的控件。
平台侧的「完成」标准是材料**自然播放结束**；本地旧逻辑只认题目组，
这类页会被判成「没有可自动作答的题目组」→ 未完成 → 进待人工清单。

本模块只放判定、键与时间预算这类纯逻辑；DOM 查询与真正的播放留给调用方，
所以既不认识 Qt，也不认识 selenium。
"""

# 读得到时长时，多等这么久再判「没播完」，避免刚好卡在结尾
DEFAULT_PLAY_GRACE_SECONDS = 15.0
# 读不到时长（还没加载 / 流式）时的保守上限
DEFAULT_UNKNOWN_BUDGET_SECONDS = 180.0
# 再短的音频也至少给这么长，免得十几个 0.5 秒的提示音把预算压没
MIN_BUDGET_SECONDS = 20.0
# 播放进度多久没动就判「停滞」，留给下一轮重试
DEFAULT_STALL_SECONDS = 30.0

# 在内容层里按「当前任务正文范围」取出范围内的 audio 元素。
# 边界判断与 PublishTaskScope.select 一致：文档变了或锚点没了就返回 null，
# 宁可什么都不播，也不要播到别的任务里去。
AUDIO_SCOPE_JS = r"""
    const [url, startId, endId, blockOnly] = arguments;
    if (location.href.split('#')[0] !== url) return null;
    const find = id => document.getElementById(id) ||
        [...document.querySelectorAll('[data-lexical-node-anchor]')]
            .find(el => el.dataset.lexicalNodeAnchor === id);
    const start = startId ? find(startId) : null;
    const end = endId ? find(endId) : null;
    if ((startId && !start) || (endId && !end)) return null;
    if (end && !(start.compareDocumentPosition(end) & Node.DOCUMENT_POSITION_FOLLOWING))
        return null;
    const audios = [...document.querySelectorAll('audio')].filter(a =>
        a.getAttribute('src') || a.querySelector('source[src]'));
    return audios.filter(a => {
        if (!start) return true;
        if (blockOnly) return start === a || start.contains(a);
        return (start === a || start.contains(a) ||
            !!(start.compareDocumentPosition(a) & Node.DOCUMENT_POSITION_FOLLOWING)) &&
            (!end || !!(a.compareDocumentPosition(end) & Node.DOCUMENT_POSITION_FOLLOWING));
    });
"""


def media_key(src, index):
    """同一段音频的稳定标识：先认 src，读不到 src 才退回序号。"""
    text = str(src or '').strip()
    if text:
        return 'audio:' + text.split('#')[0]
    return 'audio:#%d' % int(index)


def playback_budget(duration, override=0.0, grace=DEFAULT_PLAY_GRACE_SECONDS):
    """这一段音频最多等多久。override 给了就直接用。

    读得到时长按 1.2 倍加缓冲；读不到给保守上限，宁可多等一轮也不误判没播完。
    """
    if override and float(override) > 0:
        return float(override)
    try:
        seconds = float(duration or 0)
    except (TypeError, ValueError):
        seconds = 0.0
    if seconds <= 0:
        return DEFAULT_UNKNOWN_BUDGET_SECONDS
    return max(MIN_BUDGET_SECONDS, seconds * 1.2 + float(grace))


def is_finished(state):
    """播放器是否真的播完了。begin 之前 ended 也可能为真，所以要求时间 > 0。"""
    if not isinstance(state, dict) or not state.get('ended'):
        return False
    try:
        return float(state.get('time') or 0) > 0
    except (TypeError, ValueError):
        return False


def is_failed(state):
    """播放器报错：加载失败 / 解码失败，交给上层留待重试。"""
    return bool(isinstance(state, dict) and state.get('error'))


def audio_outcome(total, finished):
    """把「范围内几段、播完几段」归成三态。

    none  范围内没有音频 —— 不是纯音频页，交回原来的判定；
    done  范围内全都播完 —— 纯音频页到此算完成；
    retry 还有没播完的 —— 保留任务，下一轮重试。
    """
    total = int(total or 0)
    finished = int(finished or 0)
    if total <= 0:
        return 'none'
    return 'done' if finished >= total else 'retry'


# 真播一遍：不静音、原速，让它像用户点播放一样走完（平台按播放进度记完成）
PLAY_AUDIO_JS = r"""
    const audio = arguments[0], muted = !!arguments[1];
    try { audio.pause(); } catch (e) {}
    audio.loop = false;
    try { audio.playbackRate = 1; } catch (e) {}
    audio.muted = muted;
    audio.currentTime = 0;
    audio.__ucampusPlayError = '';
    const playing = audio.play();
    if (playing && playing.catch) playing.catch(err => {
        audio.__ucampusPlayError = String(err);
    });
"""

# 一次状态采样：当前时间、是否播完、是否报错
AUDIO_STATE_JS = r"""
    const audio = arguments[0];
    return {time: audio.currentTime || 0, ended: !!audio.ended,
            error: !!audio.error || !!audio.__ucampusPlayError};
"""


def play_script(duration, override=0.0):
    """返回 (预算秒数, 停滞秒数)：预算按 playback_budget 算，停滞固定 30 秒。"""
    return playback_budget(duration, override), DEFAULT_STALL_SECONDS


# 页面上「需要作答」的控件。纯音频页一个都不该有 —— 有任何一个就还是普通题页，
# 交给原来的解析流程，别在这里把题页当听力页播一遍。
ANSWER_CONTROL_SELECTOR = ', '.join([
    'video',
    'textarea',
    'input:not([type="hidden"])',
    '.fe-scoop',
    '.question-common-abs-choice',
    '.option',
    '.option-wrap',
    '.ant-radio-wrapper',
    '.ant-checkbox-wrapper',
    '.oral-paragraph-container',
    '.oral-study-sentence',
    '.sequence-view',
    '.sortable-list-wrapper',
    '.question-common-abs-fill',
    '.question-common-abs-dropdown',
])

# 一次采样当前文档：音频段数、作答控件数、是否有正在显示的录音按钮
AUDIO_ONLY_PROBE_JS = r"""
    const selector = arguments[0];
    const audios = [...document.querySelectorAll('audio')].filter(a =>
        a.getAttribute('src') || a.querySelector('source[src]'));
    const controls = [...document.querySelectorAll(selector)].filter(el => {
        const rect = el.getBoundingClientRect();
        return rect.width > 0 && rect.height > 0;
    });
    const records = [...document.querySelectorAll('.record-icon, .button-record')].filter(el => {
        const rect = el.getBoundingClientRect();
        return rect.width > 0 && rect.height > 0;
    });
    return {audios: audios.length, controls: controls.length, records: records.length};
"""


def is_audio_only(probe):
    """采样结果是否表示「整页只有听力材料」。

    要求：至少一段音频、没有任何作答控件、没有录音按钮。
    任何一项不满足都返回 False，交回原来的解析流程。
    """
    if not isinstance(probe, dict):
        return False
    try:
        audios = int(probe.get('audios') or 0)
        controls = int(probe.get('controls') or 0)
        records = int(probe.get('records') or 0)
    except (TypeError, ValueError):
        return False
    return audios > 0 and controls == 0 and records == 0

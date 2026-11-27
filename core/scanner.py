# -*- coding: utf-8 -*-
"""课程目录扫描（阶段 C 从 ui/shell.py 搬出来）。

只依赖 driver / solver / selenium 的 By、EC、WebDriverWait，不认识 Qt。
日志通过 emit 回调输出，中止通过 should_cancel 回调询问，方便单测替身。

3.10.0（P1-4）：目录扫完之后补读学习记录里的「计分 / 不计分」标记。
读取放在所有单元扫完之后一次做完（core/task_grading.READ_GRADING_JS 一次
拿全部单元），不塞进逐个单元的主循环，否则「扫描全部单元」会从几秒变成
几十秒；读取失败只是把任务标成「计分未知」，绝不阻断扫描。
"""
import re
import time
from urllib.parse import parse_qs, urlsplit

from core import task_grading

TASK_ITEM_SELECTOR = '[class*="taskItemInnerLayout"], [class*="nodeItemInnerLayout"]'

READ_TASKS_JS = """
    const clean = t => (t || '').replace(/\\s+/g, ' ').trim();
    const all = [...document.querySelectorAll(
        '[class*="taskItemInnerLayout"], [class*="nodeItemInnerLayout"]')];
    const out = [];
    all.forEach((el, index) => {
      // 切 Unit 后旧面板仍留在 DOM 里，只取当前可见的那一份，否则任务会成倍重复
      if (!el.getClientRects().length) return;
      const nameEl = el.querySelector('[class*="taskTypeName"], [class*="nodeTypeName"]');
      const statusEl = el.querySelector('[class*="nodePassStateTip"]');
      const requireEl = el.querySelector('[class*="taskRequireIcon"], [class*="nodeRequireIcon"]');
      const path = [];
      let p = el;
      while ((p = p.parentElement)) {
        const head = p.querySelector(':scope > .ant-collapse-header');
        if (head) {
          const text = clean(head.innerText).replace(/必修|选修/g, '').trim();
          if (text) path.unshift(text);
        }
      }
      out.push({
        index,
        name: clean(nameEl && nameEl.innerText),
        status: clean(statusEl && statusEl.innerText),
        compulsory: !!requireEl,
        section: path.join(' / ')
      });
    });
    return out;
"""

READ_COURSE_NAME_JS = """
    const clean = t => (t || '').replace(/\\s+/g, ' ').trim();
    const out = [];
    const push = t => {
      const text = clean(t);
      if (text && text.length <= 80 && !out.includes(text)) out.push(text);
    };
    // 课程详情页的信息栏是唯一一处完整书名 —— 真机实测 2026-11-27：
    // '新视野大学英语（第四版）视听说教程3'，而面包屑只给 '新视野大学英语3'。
    for (const el of document.querySelectorAll('[class*="courses-info_nameLabel"]')) {
      push(el.innerText || el.getAttribute('title'));
    }
    // 面包屑首段（'新视野大学英语（第四版）视听说教程2 > Unit 1 > ...'）
    for (const el of document.querySelectorAll('[class*="breadcrumb"], [class*="crumb"]')) {
      const parts = clean(el.innerText).split(/[>›»]/);
      if (parts.length >= 2) push(parts[0]);
    }
    // 目录页顶部的课程标题
    for (const el of document.querySelectorAll(
        '[class*="courseName"], [class*="course-name"], [class*="courseTitle"]')) {
      push(el.innerText || el.getAttribute('title'));
    }
    // 注意：不要再拿 document.title 兜底。它是 'U校园'（真机实测），既认不出
    // 是哪本书，还会被当成「课程名」缓存下来。宁可返回空，让调用方走 AI。
    // 顺序上把「像书名」的候选提到前面：含 教程/视听说/大学英语 且带册号。
    const LIKE_BOOK = /(教程|视听说|综合|大学英语)/;
    const VOLUME = /(?:第\\s*)?([1-9])\\s*(?:册|$)/;
    const scored = out.map((text, index) => {
      let score = 0;
      if (LIKE_BOOK.test(text)) score += 2;
      if (/[1-9]/.test(text)) score += 1;
      return { text, index, score };
    });
    scored.sort((a, b) => (b.score - a.score) || (a.index - b.index));
    return scored.map(item => item.text);
"""

UNIT_LABEL_JS = """
    const el = arguments[0];
    const node = el.querySelector('[class*="unitName"], [class*="richName"], [class*="name-item"]');
    const title = node && (node.getAttribute('title') || node.innerText);
    return (title || el.innerText || '').replace(/\\s+/g, ' ').trim();
"""

ACTIVE_UNIT_JS = """
    const el = arguments[0];
    if (el.getAttribute('aria-selected') === 'true') return true;
    const cls = String(el.className);
    // 目录 tab 的当前项带 tabActive，滑条带 sliderActive
    if (/tabactive|slideractive/i.test(cls)) return true;
    if (el.querySelector('[class*="sliderActive"]')) return true;
    return /active|selected|current/i.test(cls);
"""

def parse_unit_label(label: str):
    """把 Unit 标签解析成 (显示名, 是否预习单元)。预习单元不占 Unit 序号。"""
    text = (label or "").strip()
    match = re.search(r'unit\s*([0-9]+)', text, re.I)
    if match:
        return f"Unit {match.group(1)}", False
    if re.search(r'preview|intro|预备|预习|准备|starter|start\s*up', text, re.I):
        return f"预备单元 · {text}", True
    if not re.search(r'\d', text):
        return f"预备单元 · {text}", True
    return text or "其他单元", False


def status_key(text: str) -> str:
    value = (text or "").strip()
    if any(kw in value for kw in ("已完成", "完成", "通过", "满分")):
        return "done"
    if any(kw in value for kw in ("进行中", "未完成", "继续")):
        return "doing"
    if any(kw in value for kw in ("未开始", "未学习", "未做")):
        return "todo"
    return "unknown"


def format_task_display(compulsory, unit_name, section, name, status_text):
    prefix = "[必修]" if compulsory else "[选修]"
    # 目录里的折叠标题经常重复（Course preview / Course preview），去重后更易读
    section_parts = [part.strip() for part in (section or "").split("/") if part.strip()]
    section = " / ".join(dict.fromkeys(section_parts))
    if section.strip().lower() == (name or "").strip().lower():
        section = ""
    parts = [prefix, unit_name]
    if section:
        parts.append(section)
    parts.append(name)
    display = " · ".join(parts)
    if status_text:
        display += f" · {status_text}"
    return display


def is_active_unit(driver, element) -> bool:
    try:
        return bool(driver.execute_script(ACTIVE_UNIT_JS, element))
    except Exception:
        return False


class CourseScanner:
    """扫课程目录，返回任务列表（每项是一个 dict，字段与改造前一致）。

    emit          : 日志回调，签名 (message)
    should_cancel : 中止询问，返回 True 就尽快停下（已读到的任务仍返回）
    log_debug     : 写文件日志的回调（logger.debug），没接就是空操作
    """

    def __init__(self, driver, solver, by, wait_cls, ec, emit,
                 should_cancel=None, log_debug=None):
        self.driver = driver
        self.solver = solver
        self.By = by
        self.WebDriverWait = wait_cls
        self.EC = ec
        self.emit = emit or (lambda message: None)
        self.should_cancel = should_cancel or (lambda: False)
        self.log_debug = log_debug or (lambda message: None)

    # ---------------------------------------------------------------- 目录
    def read_course_name(self) -> str:
        """读当前页的课程名（面包屑首段 / 课程标题 / 标签页标题）。

        认教材用（用户 m00166）：题库里可能同时放着好几本教材，教程2 与教程3
        的目录节点又完全同构，只靠路径和空数分不出来。读不到就返回空，
        调用方据此判定「认不出课程」，直接不查题库。
        """
        try:
            candidates = self.driver.execute_script(READ_COURSE_NAME_JS) or []
        except Exception:
            candidates = []
        for text in candidates:
            value = str(text or '').strip()
            if value:
                return value
        return ''

    def scan_course_directory(self, current_unit_only: bool = False):
        tabs = []
        player_unit = ''
        course_name = ''
        try:
            if self.solver._is_publish_page():
                route = self.driver.current_url
                resource = parse_qs(urlsplit(route).query).get('courseResourceId', [''])[0]
                if not resource.isdigit():
                    raise ValueError('播放器地址缺少 courseResourceId，无法定位课程目录')
                match = re.search(r'/courseware/([^/]+)', urlsplit(route).fragment)
                player_unit = match.group(1) if match else ''
                if current_unit_only and not player_unit:
                    raise ValueError('播放器地址缺少单元标识，无法确认当前单元')
                self.emit('从播放器返回本教材课程目录，读取任务列表')
                self.driver.get(f'https://ucloud.unipus.cn/app/cmgt/resource-detail/{resource}')
            course_name = self.read_course_name()
            if course_name:
                self.emit(f'当前课程：{course_name}')
            unit_container = self.WebDriverWait(self.driver, 5).until(
                self.EC.presence_of_element_located((self.By.CSS_SELECTOR, '[class*="unitTabScrollContainer"]'))
            )
            unit_tabs = unit_container.find_elements(self.By.CSS_SELECTOR, ":scope > *")
            self.emit(f"课程目录页，找到 {len(unit_tabs)} 个 Unit")

            unit_infos = []
            for unit_idx, unit_tab in enumerate(unit_tabs):
                try:
                    label = self.driver.execute_script(UNIT_LABEL_JS, unit_tab) or ""
                except Exception:
                    label = (unit_tab.text or "").strip()
                display_name, is_preview = parse_unit_label(label)
                # 单元 tab 的 id 形如 id-<nodeId>-tab，读学习记录要用这个 nodeId
                unit_match = re.fullmatch(r'id-(.+)-tab', unit_tab.get_attribute('id') or '')
                unit_infos.append({
                    "index": unit_idx,
                    "label": label,
                    "display": display_name,
                    "is_preview": is_preview,
                    "element": unit_tab,
                    "unit_id": unit_match.group(1) if unit_match else "",
                })

            active_info = next((i for i in unit_infos if is_active_unit(self.driver, i["element"])), None)
            if current_unit_only and player_unit:
                active_info = next((i for i in unit_infos
                                    if i['element'].get_attribute('id') == f'id-{player_unit}-tab'), None)
                if active_info is None:
                    raise ValueError('课程目录中找不到播放器当前单元')
            directory_url = self.driver.current_url

            def collect_unit(info, click_tab: bool):
                name_counts = {}
                if click_tab:
                    try:
                        self.driver.execute_script("arguments[0].click();", info["element"])
                    except Exception:
                        try:
                            info["element"].click()
                        except Exception:
                            return
                    time.sleep(0.9)
                tasks = self.driver.execute_script(READ_TASKS_JS) or []
                elements = self.driver.find_elements(self.By.CSS_SELECTOR, TASK_ITEM_SELECTOR)
                for task in tasks:
                    name = (task.get("name") or "").strip()
                    if not name:
                        continue
                    element = None
                    dom_index = task.get("index")
                    if isinstance(dom_index, int) and 0 <= dom_index < len(elements):
                        try:
                            element = elements[dom_index].find_element(
                                self.By.CSS_SELECTOR,
                                '[class*="taskTypeName"], [class*="nodeTypeName"]')
                        except Exception:
                            element = elements[dom_index]
                    section_title = (task.get("section") or "").strip()
                    occurrence = name_counts.get(name, 0)
                    name_counts[name] = occurrence + 1
                    status_key_value = status_key(task.get("status", ""))
                    compulsory = bool(task.get("compulsory"))
                    tabs.append({
                        "l1_idx": len(tabs),
                        "l2_idx": -1,
                        "l1_title": name,
                        "l2_title": section_title,
                        "display": format_task_display(
                            compulsory, info["display"], section_title, name, task.get("status", "")),
                        "is_l2": False,
                        "is_compulsory": compulsory,
                        "unit_label": info["display"],
                        "unit_is_preview": info["is_preview"],
                        "section": section_title,
                        "status": status_key_value,
                        "status_text": (task.get("status") or "").strip(),
                        "_element": element,
                        "_unit_idx": info["index"],
                        "_unit_id": info.get("unit_id", ""),
                        "_section_title": section_title,
                        "_name_occurrence": occurrence,
                        "_directory_url": directory_url,
                        # 认教材用：题库里可能有好几本，教程2/教程3 节点完全同构，
                        # 只有课程名能把它们分开（用户 m00166）
                        "_course_name": course_name,
                    })

            if current_unit_only:
                # 只读「当前已经打开」的那个单元：不点任何 tab，直接抓现行 DOM
                info = active_info or {
                    "index": 0,
                    "label": "",
                    "display": "当前单元",
                    "is_preview": False,
                    "unit_id": "",
                }
                self.emit(f"仅扫描当前单元: {info['display']}（不切换其它单元）")
                collect_unit(info, click_tab=bool(player_unit))
            else:
                for info in unit_infos:
                    if self.should_cancel():
                        self.emit("扫描已中止，保留已读到的任务")
                        break
                    collect_unit(info, click_tab=True)
        except Exception as e:
            if player_unit:
                self.emit(f'播放器任务扫描失败: {str(e)[:100]}')
            self.log_debug(f"课程目录扫描未命中: {e}")
        # 计分标记在任何情况下都只是「附加信息」：读失败也照常返回任务
        if self.should_cancel():
            self.emit("扫描已中止，跳过计分标记读取（任务仍可用）")
        else:
            self.enrich_task_grading(tabs)
        return tabs

    # ------------------------------------------------------------ 计分标记
    def enrich_task_grading(self, tabs):
        """目录扫完后一次性补读学习记录里的计分标记 / 已有分数 / 完成度。

        单独一次调用（而不是每个单元各查一次）是 P5:29 的硬要求：一次接口
        能拿整本教材的记录，扫描耗时的增量就压在 5 秒以内。任何失败都只让
        任务是「计分未知」，既不抛异常，也不把响应体或地址写进日志。
        """
        if not tabs:
            return tabs
        index, alias = {}, {}
        try:
            url = self.driver.current_url
            if task_grading.can_read(url, tabs):
                self.emit("正在读取学习记录中的计分标记...")
                result = self.driver.execute_async_script(
                    task_grading.READ_GRADING_JS,
                    task_grading.resource_id(url),
                    task_grading.grading_units(tabs)) or {}
                units = result.get("units") or []
                index = task_grading.build_record_index(units)
                # 叶子名不是任务名时（财经英语把任务名挂在父节点、叶子只写题型）
                # 精确键对不上，用父路径别名兜底；对得上的教材这一层完全不生效。
                alias = task_grading.build_alias_index(units)
        except Exception:
            # 计数只报「读取失败」，不带地址参数也不带响应内容（P5:46）
            self.emit("学习记录计分标记读取失败，保留任务并标记为计分未知")
            self.log_debug("学习记录计分标记读取失败（已脱敏，详见任务状态）")
        task_grading.assign_task_records(tabs, index, alias)
        if index or alias:
            # 一条记录都没读到就什么都不加：否则界面上全是「计分未知」，
            # 看着像功能坏了，实际是平台侧没给数据。
            task_grading.annotate_display(tabs)
        scored, ungraded, unknown, with_score = task_grading.grading_summary(tabs)
        self.emit(f"计分标记：计分 {scored}，不计分 {ungraded}，未知 {unknown}")
        alias_hits = task_grading.count_alias_hits(tabs, alias)
        if alias_hits:
            self.emit(f"其中 {alias_hits} 个任务按目录层级匹配（该教材记录里只记到节点，没记到任务名）")
        if unknown:
            self.emit("未知计分的任务不会被排除，按计分任务照常处理")
        if with_score:
            self.emit(f"学习记录里已有 {with_score} 个任务带分数")
        return tabs

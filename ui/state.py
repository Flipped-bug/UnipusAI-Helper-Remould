# -*- coding: utf-8 -*-
"""任务状态（阶段 C）。

原来 _all_tabs / _selected_tab_keys / _tab_widget_items / _section_items 四个字段
散在窗口类里，选择变化要手工去刷按钮文字、计数、统计。现在统一由 TaskStore 持有，
变化时发信号，界面订阅即可。字段名与语义保持原样，老的调用点不用改。
"""
from PyQt5.QtCore import QObject, pyqtSignal


class TaskStore(QObject):
    """任务列表 + 勾选状态 + 树控件引用。

    signals:
      selectionChanged : 勾选集合变了（shell 用它刷「处理选中任务 (N)」与计数）
      treeRebuilt      : 任务树重建完成（控件引用已换新）
    """

    selectionChanged = pyqtSignal()
    treeRebuilt = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.all_tabs = []
        self.selected = set()
        self.widget_items = []
        self.section_items = []
        self.done_titles = set()
        self.last_done = None

    # ------------------------------------------------------------ 任务列表
    def set_tabs(self, tabs):
        self.all_tabs = list(tabs or [])
        self.treeRebuilt.emit()

    def tabs(self):
        return self.all_tabs

    # ------------------------------------------------------------ 勾选
    def set_selected(self, keys):
        self.selected = set(keys or ())
        self.selectionChanged.emit()

    def add_selected(self, key):
        if key not in self.selected:
            self.selected.add(key)
            self.selectionChanged.emit()

    def remove_selected(self, key):
        if key in self.selected:
            self.selected.discard(key)
            self.selectionChanged.emit()

    def selected_count(self):
        return len(self.selected)

    def selected_tabs(self, key_fn):
        """按 key 函数把勾选集合翻译回任务对象（顺序跟任务列表一致）。"""
        return [tab for i, tab in enumerate(self.all_tabs) if key_fn(i, tab) in self.selected]

    # ------------------------------------------------------------ 树控件引用

    # ------------------------------------------------------------ 统计
    def counts(self):
        total = len(self.all_tabs)
        compulsory = sum(1 for t in self.all_tabs if t.get("is_compulsory", False))
        done = sum(1 for t in self.all_tabs if t.get("status") == "done")
        pending_compulsory = [
            i for i, t in enumerate(self.all_tabs)
            if t.get("is_compulsory", False) and t.get("status") != "done"
        ]
        return {
            "total": total,
            "compulsory": compulsory,
            "elective": total - compulsory,
            "done": done,
            "pending_compulsory": pending_compulsory,
            "pending_count": len(pending_compulsory),
        }

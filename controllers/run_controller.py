# -*- coding: utf-8 -*-
"""运行控制器（阶段 C）。

原来「按钮点击 → 起线程 → 调 solver → 复位按钮」这套状态机长在窗口类里，182 行，
和界面搭建设在同一文件。这里把它单独拎出来：

- 业务仍然全部在 solver（process_selected_tabs / solve_current_page / boost_selected_tabs）
- 控制器只管：线程、按钮启用状态、状态胶囊文案、结束提示
- 界面通过 host 暴露的控件与方法协作，控制器不认识任何界面模块

日志文案、InfoBar 文案、按钮文案与改造前逐字一致（现有 log 排查习惯依赖它们）。
"""
import threading

try:
    import winsound
except ImportError:  # 非 Windows
    class _MockWinsound:
        @staticmethod
        def MessageBeep(*args, **kwargs):
            try:
                print('\a', end='', flush=True)
            except Exception:
                pass
    winsound = _MockWinsound()

from ui import theme
from ui.widgets.dialogs import toast


class RunController:
    """三个运行入口（自动 / 快速 / 刷课时）与停止按钮的状态机。"""

    def __init__(self, host):
        self.host = host
        self.auto_running = False
        self.quick_running = False
        self.boost_running = False
        # P1-5：重启浏览器也是「占着浏览器」的一种忙态，必须和上面三个互斥，
        # 否则用户能一边重启一边点「处理选中任务」。
        self.restart_running = False

    # ---------------------------------------------------------------- 公共状态
    def is_busy(self) -> bool:
        return bool(self.auto_running or self.quick_running or self.boost_running
                    or self.restart_running)

    # ---------------------------------------------------------------- 选中任务
    def _selected_tabs(self):
        host = self.host
        return [
            tab for i, tab in enumerate(host._all_tabs)
            if host._tab_key(i, tab) in host._selected_tab_keys
        ]

    def _warn_no_selection(self, tail=""):
        host = self.host
        toast(host, "warning", "没有选择任务", "请先在任务列表中勾选至少一项。")
        host._emit("没有勾选任何任务，请先勾选" + tail)

    # ---------------------------------------------------------------- 自动处理
    def on_auto_clicked(self):
        host = self.host
        if self.auto_running or not host.btn_auto.isEnabled():
            return
        selected = self._selected_tabs()
        if not selected:
            self._warn_no_selection()
            return
        host._emit(f"\n{'=' * 60}")
        host._emit(f"用户选择了 {len(selected)} 个任务，开始全自动处理...")
        host._emit(f"{'=' * 60}")
        self.auto_running = True
        host._start_auto_progress(len(selected))
        host.solver.clear_stop()
        host.btn_auto.setEnabled(False)
        host.btn_auto.setText("处理中...")
        host.btn_scan.setEnabled(False)
        host.btn_scan_unit.setEnabled(False)
        host.btn_quick.setEnabled(False)
        host.btn_stop.setEnabled(True)
        host.btn_stop.setText("停止")
        host._set_status("处理中", "正在处理选中任务，请勿操作浏览器。", theme.WARNING)
        threading.Thread(target=self.run_auto_task, args=(selected,), daemon=True).start()

    def run_auto_task(self, selected):
        host = self.host
        try:
            host.solver.process_selected_tabs(
                selected,
                on_task_done=lambda tab: host.after(0, lambda t=tab: host._on_task_done(t)),
                on_task_skipped=lambda tab, reason: host.after(
                    0, lambda t=tab, r=reason: host._on_task_skipped(t, r)))
            if getattr(host.solver, '_login_lost', False):
                # 3.9.20：登录态失效时 process_selected_tabs 会中途 break，
                # 这时既不是「已停止」也不能报「全部处理完成」。
                remaining = len(host._selected_tab_keys)
                host._emit(
                    f"\n批量处理已中断：登录态已失效。剩余 {remaining} 项仍保持勾选，"
                    f"在浏览器里重新登录后点“处理选中任务”即可接着跑。")
            elif host.solver._should_stop():
                remaining = len(host._selected_tab_keys)
                host._emit(
                    f"\n批量处理已停止。剩余 {remaining} 项仍保持勾选，"
                    f"下次点“处理选中任务”会从第一个未完成的任务继续。")
            else:
                host._emit("\n全部选中任务处理完成！")
            winsound.MessageBeep()
        except Exception as e:
            host._emit(f"\n自动处理异常: {str(e)}")
            if host.logger:
                host.logger.error(f"自动处理异常: {e}", exc_info=True)
        finally:
            self.auto_running = False
            host.after(0, self.reset_auto_button)

    def reset_auto_button(self):
        host = self.host
        host._finish_auto_progress()
        host.btn_auto.setEnabled(True)
        host.btn_auto.setText(f"处理选中任务 ({len(host._selected_tab_keys)})")
        host.btn_scan.setEnabled(True)
        host.btn_scan.setText("扫描任务列表")
        host.btn_scan_unit.setEnabled(True)
        host.btn_scan_unit.setText("扫描当前单元")
        host.btn_quick.setEnabled(True)
        host.btn_quick.setText("快速处理当前页")
        host.btn_stop.setEnabled(False)
        host.btn_stop.setText("停止")
        if getattr(host.solver, "_login_lost", False):
            # 登录态失效：这是唯一一种「再跑一遍也一定失败」的结束原因，
            # 必须显式告知并让用户先去浏览器重新登录（勾选不会丢）。
            host._set_status("登录已失效", "请在浏览器里重新登录后，再点「处理选中任务」。", theme.DANGER)
            toast(host, "error", "登录态已失效",
                  "浏览器已退回登录页，请重新登录后重跑；任务勾选都还在。", duration=6000)
            host._emit("!! 登录态已失效：请在浏览器里重新登录，再点「处理选中任务」继续。")
        elif host.solver._should_stop():
            host._set_status("已停止", "批量处理已停止。", theme.WARNING)
            toast(host, "info", "已停止", "批量处理已停止。")
        else:
            host._set_status("完成", "任务完成。", theme.SUCCESS)
            toast(host, "success", "任务完成", "选中的任务已经处理完毕。")
        try:
            winsound.MessageBeep()
        except Exception:
            pass

    # ---------------------------------------------------------------- 快速处理
    def on_quick_clicked(self):
        host = self.host
        if self.quick_running or not host.btn_quick.isEnabled():
            return
        host._emit("\n开始处理当前停留的页面...")
        self.quick_running = True
        host.solver.clear_stop()
        host.btn_quick.setEnabled(False)
        host.btn_quick.setText("处理中...")
        host.btn_scan.setEnabled(False)
        host.btn_scan_unit.setEnabled(False)
        if host.btn_auto.isVisible():
            host.btn_auto.setEnabled(False)
        host.btn_stop.setEnabled(True)
        host.btn_stop.setText("停止")
        host._set_status("处理中", "正在处理当前页面。", theme.WARNING)
        host._set_busy(True)
        threading.Thread(target=self.run_quick_task, daemon=True).start()

    def run_quick_task(self):
        host = self.host
        host.solver.processed_hashes.clear()
        host.solver._login_lost = False
        try:
            success = host.solver.solve_current_page()
            if host.solver._should_stop():
                host._emit("\n当前页面处理已停止。")
            elif success:
                host._emit("\n当前页面处理完成！")
            else:
                # 快速处理失败时也判一次登录态：页面退回登录入口时，
                # 「未处理完成」的真实原因就是该重新登录了。
                try:
                    if host.solver._login_required(getattr(host.solver, 'driver', None)):
                        host.solver._login_lost = True
                        host._emit("\n!! 登录态已失效：请在浏览器里重新登录后重试。")
                        return
                except Exception:
                    pass
                host._emit("\n当前页面未处理完成，请查看上方日志中的原因。")
        except Exception as e:
            host._emit(f"\n处理异常: {str(e)}")
            if host.logger:
                host.logger.error(f"快速处理异常: {e}", exc_info=True)
        finally:
            self.quick_running = False
            host.after(0, self.reset_quick_button)

    def reset_quick_button(self):
        host = self.host
        host._set_busy(False)
        host.btn_quick.setEnabled(True)
        host.btn_quick.setText("快速处理当前页")
        host.btn_scan.setEnabled(True)
        host.btn_scan.setText("扫描任务列表")
        host.btn_scan_unit.setEnabled(True)
        host.btn_scan_unit.setText("扫描当前单元")
        if host.btn_auto.isVisible():
            host.btn_auto.setEnabled(True)
        host.btn_stop.setEnabled(False)
        host.btn_stop.setText("停止")
        if getattr(host.solver, "_login_lost", False):
            host._set_status("登录已失效", "请在浏览器里重新登录后重试。", theme.DANGER)
            toast(host, "error", "登录态已失效", "浏览器已退回登录页，请重新登录后重试。",
                  duration=6000)
        elif host.solver._should_stop():
            host._set_status("已停止", "当前页面处理已停止。", theme.WARNING)
            toast(host, "info", "已停止", "当前页面处理已停止。")
        else:
            host._set_status("就绪", "当前页面处理结束。", theme.SUCCESS)
        try:
            winsound.MessageBeep()
        except Exception:
            pass

    # ---------------------------------------------------------------- 刷课时
    def on_boost_clicked(self):
        host = self.host
        if self.boost_running or self.auto_running or self.quick_running:
            return
        page = getattr(host, "boost_page", None)
        if page is not None and not page.btn_start.isEnabled():
            return
        selected = self._selected_tabs()
        if not selected:
            self._warn_no_selection("再刷课时")
            return
        host._emit(f"\n{'=' * 60}")
        host._emit(f"开始刷课时：{len(selected)} 个任务（只刷音视频，不做题不提交）")
        host._emit(f"{'=' * 60}")
        self.boost_running = True
        host.solver.clear_stop()
        if page is not None:
            page.begin_run(len(selected))
        host.btn_scan.setEnabled(False)
        host.btn_scan_unit.setEnabled(False)
        host.btn_quick.setEnabled(False)
        if host.btn_auto.isVisible():
            host.btn_auto.setEnabled(False)
        host.btn_stop.setEnabled(True)
        host.btn_stop.setText("停止")
        host._set_status("刷课时", "正在刷选中任务的音视频时长，请勿操作浏览器。", theme.WARNING)
        host._set_busy(True)
        threading.Thread(target=self.run_boost_task, args=(selected,), daemon=True).start()

    def run_boost_task(self, selected):
        host = self.host
        try:
            summary = host.solver.boost_selected_tabs(
                selected,
                on_task_status=lambda tab, status, reason: host.after(
                    0, lambda t=tab, s=status, r=reason: host._on_boost_task_status(t, s, r)))
            stopped = host.solver._should_stop()
            # 处理过的任务在 shell 里已经逐个取消勾选，剩下的勾选就是「还没刷的」：
            # 把这条数出来，用户再点一次开始就从中断处接着跑。
            remain = len(self._selected_tabs())
            tail = (f"还剩 {remain} 个已勾选任务，再点「开始刷课时」接着刷。" if remain
                    else "勾选里的任务都处理完了。")
            if getattr(host.solver, '_login_lost', False):
                # 3.9.20：登录态失效时刷课时也提前 break，不能报「刷课时完成」
                host._emit(f"\n刷课时已中断：登录态已失效。重新登录后接着刷。{tail}")
                text = f"登录态已失效，刷课时已中断。{tail}"
            elif stopped:
                host._emit(f"\n刷课时已停止。{tail}")
                text = f"刷课时已停止。{tail}"
            else:
                host._emit(
                    f"\n刷课时完成：{summary.get('boosted', 0)} 个分支播了音视频，"
                    f"{summary.get('skipped', 0)} 个没音视频/播不动"
                    f"（各自保活够时长后跳到下一分支），"
                    f"累计约 {summary.get('minutes', 0)} 分钟")
                text = (f"已刷完：{summary.get('boosted', 0)} 个分支播了音视频，"
                        f"{summary.get('skipped', 0)} 个没音视频/播不动"
                        f"（各自保活够时长后跳到下一分支），"
                        f"累计约 {summary.get('minutes', 0)} 分钟。{tail}")
            page = getattr(host, "boost_page", None)
            if page is not None:
                # 这一行以前是直接调的。它跑在刷课时线程里，而 end_run 第一件事
                # 就是停环形转圈动画——从工作线程停主线程驱动中的 QPropertyAnimation，
                # Qt5Core 会直接 0xc0000005 崩进程（用户看到的就是「点中止，窗口没了」）。
                # 统一改走 host.after(0, ...) 回主线程执行。
                interrupted = bool(stopped or getattr(host.solver, '_login_lost', False))
                host.after(0, lambda p=page, s=interrupted, x=text: p.end_run(s, x))
            winsound.MessageBeep()
        except Exception as e:
            host._emit(f"\n刷课时异常: {str(e)}")
            if host.logger:
                host.logger.error(f"刷课时异常: {e}", exc_info=True)
        finally:
            self.boost_running = False
            host.after(0, self.reset_boost_button)

    def reset_boost_button(self):
        host = self.host
        host._set_busy(False)
        host.btn_scan.setEnabled(True)
        host.btn_scan.setText("扫描任务列表")
        host.btn_scan_unit.setEnabled(True)
        host.btn_scan_unit.setText("扫描当前单元")
        host.btn_quick.setEnabled(True)
        host.btn_quick.setText("快速处理当前页")
        if host.btn_auto.isVisible():
            host.btn_auto.setEnabled(True)
        host.btn_stop.setEnabled(False)
        host.btn_stop.setText("停止")
        if getattr(host.solver, '_login_lost', False):
            # 3.9.20：登录态失效导致的中断，配色与文案都按「未完成」处理
            host._set_status("登录已失效", "重新登录后再刷剩余任务。", theme.DANGER)
            toast(host, "error", "登录态已失效", "浏览器已退出登录，刷课时已中断；重新登录后可接着刷。",
                  duration=6000)
            page = getattr(host, "boost_page", None)
            if page is not None and page.is_running():
                page.end_run(True, "登录态已失效，刷课时已中断。")
        elif host.solver._should_stop():
            host._set_status("已停止", "刷课时已停止。", theme.WARNING)
            toast(host, "info", "已停止", "刷课时已停止。")
        else:
            page = getattr(host, "boost_page", None)
            if page is not None and page.is_running():
                page.end_run(False, "刷课时结束。")
            host._set_status("完成", "刷课时结束。", theme.SUCCESS)
            toast(host, "success", "刷课时完成", "选中任务的音视频时长已刷完。")
        try:
            winsound.MessageBeep()
        except Exception:
            pass

    # ------------------------------------------------------------ 重启浏览器
    # P1-5 / REA C-6：做题过程中浏览器卡死、登出、内存涨起来时，不用退出软件，
    # 点一下换一台干净的浏览器并重新登录，勾选与任务进度都还在。
    def on_restart_browser_clicked(self):
        host = self.host
        if self.is_busy():
            toast(host, "warning", "有任务在跑", "先点「停止」或等它跑完，再重启浏览器。",
                  duration=2200)
            host._emit("还有任务在运行，暂不重启浏览器。")
            return
        button = getattr(host, "btn_restart_browser", None)
        if button is not None and not button.isEnabled():
            return
        scanning = getattr(host, "working", None) is not None and host.working.isVisible()
        if scanning:
            host._emit("正在扫描任务列表，暂不重启浏览器。")
            return
        bot = getattr(host, "bot", None)
        if bot is None or not hasattr(bot, "restart_browser"):
            host._emit("当前环境不支持重启浏览器。")
            return
        host._emit(f"\n{'=' * 60}")
        host._emit("开始重启浏览器：关闭旧的 -> 启动新的 -> 重新登录")
        host._emit(f"{'=' * 60}")
        self.restart_running = True
        if button is not None:
            button.setEnabled(False)
            button.setText("重启中...")
        for name in ("btn_scan", "btn_scan_unit", "btn_quick", "btn_auto"):
            control = getattr(host, name, None)
            if control is not None:
                control.setEnabled(False)
        stop = getattr(host, "btn_stop", None)
        if stop is not None:
            # 重启不可中断：这里不给「停止」按钮开口子，免得点下去两边打架
            stop.setEnabled(False)
            stop.setText("停止")
        host._set_status("重启浏览器", "正在关闭旧浏览器并启动新的浏览器，请勿操作。", theme.WARNING)
        host._set_busy(True)
        # 关闭旧浏览器 + 起新浏览器 + 重新登录要十几秒，状态胶囊上一行小字
        # 什么都看不出来（用户 m01540 反馈「点重启浏览器没有动画」）。
        # 这里复用扫描/退出那条遮罩：转圈 + 已用时 + 步骤副标题，不给中止按钮
        # （重启不可中断，半路停下会留一台半死的浏览器）。
        overlay = getattr(host, "working", None)
        if overlay is not None:
            try:
                overlay.start("正在重启浏览器",
                              "正在关闭旧浏览器…",
                              cancellable=False)
            except Exception as exc:
                host._emit(f"重启遮罩没能显示: {str(exc)[:80]}")
        threading.Thread(target=self.run_restart_browser_task, daemon=True).start()

    def run_restart_browser_task(self):
        host = self.host
        ok, message = False, ""
        try:
            def on_step(text):
                try:
                    host.after(0, lambda t=text: host._restart_browser_step(t))
                except Exception:
                    pass

            bot = getattr(host, "bot", None)
            if bot is None or not hasattr(bot, "restart_browser"):
                message = "当前环境不支持重启浏览器"
            else:
                ok, message = bot.restart_browser(on_step=on_step)
                if ok:
                    new_driver = getattr(bot, "driver", None)
                    host.driver = new_driver
                    # solver 里抓 driver 的组件要跟着换：parser / executor /
                    # publish_* / video_handler / duration_booster / content_handlers
                    rebind = getattr(host.solver, "rebind_driver", None)
                    if callable(rebind):
                        rebind(new_driver)
                    else:  # 替身 solver（自检用）没有这个方法，直接换属性即可
                        host.solver.driver = new_driver
        except Exception as e:
            ok = False
            message = f"重启浏览器异常: {str(e)[:120]}"
            if host.logger:
                host.logger.error(f"重启浏览器异常: {e}", exc_info=True)
        finally:
            self.restart_running = False
            host.after(0, lambda o=ok, m=message: self.reset_restart_browser_button(o, m))

    def reset_restart_browser_button(self, ok: bool, message: str = ""):
        host = self.host
        host._set_busy(False)
        # 先把遮罩收掉：失败时 notify_login_failed 会弹 InfoBar，压在遮罩底下看不见
        stop_working = getattr(host, "_stop_working", None)
        if callable(stop_working):
            try:
                stop_working()
            except Exception:
                pass
        else:
            overlay = getattr(host, "working", None)
            if overlay is not None:
                try:
                    overlay.finish()
                except Exception:
                    pass
        button = getattr(host, "btn_restart_browser", None)
        if button is not None:
            button.setEnabled(True)
            button.setText("重启浏览器")
        for name in ("btn_scan", "btn_scan_unit", "btn_quick", "btn_auto"):
            control = getattr(host, name, None)
            if control is not None:
                control.setEnabled(True)
        stop = getattr(host, "btn_stop", None)
        if stop is not None:
            stop.setEnabled(False)
            stop.setText("停止")
        if ok:
            host._emit("浏览器已重启并重新登录，可以继续扫描或处理任务。")
            host.enable_scan_button()
            toast(host, "success", "浏览器已重启", "新浏览器已启动并登录完成，勾选的任务都还在。",
                  duration=2600)
        else:
            text = (message or "重启未完成").strip()
            host._emit(f"浏览器重启未完成：{text}")
            notice = getattr(host, "notify_login_failed", None)
            if "登录" in text and callable(notice):
                # 浏览器起来了但没登上：走和其他登录失败同一条提示，
                # 让用户能点「重新检测登录」，而不是对着「就绪」发愣。
                notice(text)
            else:
                host._set_status("重启失败", text, theme.DANGER)
                toast(host, "error", "重启浏览器失败", text[:80], duration=6000)
        try:
            winsound.MessageBeep()
        except Exception:
            pass

    # ---------------------------------------------------------------- 停止
    def on_stop_clicked(self):
        host = self.host
        if not self.is_busy():
            # 任务其实已经收尾（线程先结束、按钮还没来得及复位），此时再点中止
            # 不能把页面永远钉在「正在中止…」上：直接把页面收回空闲态。
            page = getattr(host, "boost_page", None)
            if page is not None and page.is_running():
                page.end_run(True, "刷课时已停止。")
                host._set_status("已停止", "刷课时已停止。", theme.WARNING)
                host._emit("刷课时已停止。")
            return
        host.solver.request_stop()
        host.btn_stop.setEnabled(False)
        host.btn_stop.setText("正在停止...")
        if self.auto_running:
            host._set_status("正在停止", "正在中断处理；进行中的请求需等待返回。", theme.WARNING)
            host._emit("已请求停止批量处理，不再继续填写或提交。")
        elif self.boost_running:
            host._set_status("正在停止", "正在中断刷课时，当前音视频会尽快停下。", theme.WARNING)
            host._emit("已请求停止刷课时，当前视频播完后结束。")
        else:
            host._set_status("正在停止", "正在中断处理；进行中的请求需等待返回。", theme.WARNING)
            host._emit("已请求停止当前页处理，不再继续填写或提交。")

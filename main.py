"""继续教育自动学习工具 —— 统一桌面端 GUI（customtkinter，仅供学习交流）

五个独立模块合在一个界面里，顶部「使用模块」下拉选择，不同模块调用不同引擎（各自独立、可单独更新）：
- 公需课 / 专业课（ylxue 插件平台：昌邑 wfgyxx、坊子 fzqwdx 等）→ LearningEngine + YlxueSite（极速 / 正常模式）
- 教师教育网（qlteacher：yxjc.qlteacher.com）→ LearningEngine + QlteacherSite（考试处理）
- 暑期研修（国家中小学智慧教育平台 basic.smartedu.cn/training/...）→ core.smartedu.StudyEngine（按学时缺口学习）
- 灯塔党建（灯塔-党建在线 dtdjzx.gov.cn 在线班级）→ core.dangjian.DangjianEngine（按课程顺序自动学习）
- 淄博继续教育（yxlearning 平台：公需课 sdzb-gxk / 专业课 sdzb-zyk）→ LearningEngine + SdzbSite（按年度自动学习）
顶部「账号」下拉可切换多个账号：每个账号有自己的登录状态与学习进度，切换不删除任何数据。
所有模块都是手动登录（程序只检测登录态），运行日志自动写入 数据/logs/。
"""
import asyncio
import ctypes
import math
import os
import queue
import sys
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
import traceback
import webbrowser
from pathlib import Path
from tkinter import messagebox, simpledialog

import customtkinter as ctk

import core
APP_UPDATE_NOTICE = getattr(core, "APP_UPDATE_NOTICE", "")
from core import (APP_CONTACT, APP_DEV_NOTE, APP_DISCLAIMER, APP_EMAIL, APP_OPEN_SOURCE, APP_REPO_URL,
                  APP_OPEN_SOURCE_ALT, APP_TITLE, APP_TOOL_URL, APP_UPDATE_NOTICE, __version__, account as account_mod,
                  bugreport, config, features, paths, rules as rules_mod, updater)
from core.engine import LearningEngine, fmt_duration
from core.smartedu import discover as sm_discover
from core.smartedu import paths as sm_paths
from core.smartedu.engine import StudyEngine as SmStudyEngine

ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")

BG = "#0f141d"
CARD = "#182130"
CARD_2 = "#1e2a3c"
BORDER = "#263246"
TEXT = "#e5ecf5"
MUTED = "#93a4bb"
ACCENT = "#2f7cf6"
GREEN = "#16a34a"
RED = "#dc2626"
AMBER = "#d97706"

TOAST_COLORS = {"info": "#1d4ed8", "success": "#15803d", "warn": "#b45309",
                "error": "#b91c1c", "muted": "#243044"}
EXAM_OPTIONS = ["自动考试（推荐）", "人工完成（遇考试暂停）"]
EXAM_VALUES = {"自动考试（推荐）": "auto", "人工完成（遇考试暂停）": "manual"}
ALL_EXAM_VALUES = EXAM_VALUES
QL_STAGE_OPTIONS = ["按网址自动识别", "幼儿园（yey）", "小学（xx）", "初中（cz）", "高中（gz）"]
QL_STAGE_VALUES = {"按网址自动识别": "auto", "幼儿园（yey）": "yey", "小学（xx）": "xx", "初中（cz）": "cz", "高中（gz）": "gz"}
# 教师教育网项目编号 = 学段 + 年份（如 cz2026 / gz2027）；网址固定为该格式
QL_PROJECT_URL = "https://yxjc.qlteacher.com/project/{code}/lesson/learn"
QL_STAGE_CODES = {"yey": "幼儿园", "xx": "小学", "cz": "初中", "gz": "高中"}
# 淄博继续教育年度模式：系统年份（默认，自动跟随系统时间）/ 所有年度（全学）/ 指定年份
SDZB_MODE_AUTO = "系统年份（今年）"
SDZB_MODE_ALL = "所有年度（全学）"
SDZB_MODE_YEAR = "指定年份"
SDZB_MODE_OPTIONS = [SDZB_MODE_AUTO, SDZB_MODE_ALL, SDZB_MODE_YEAR]
SDZB_MODE_VALUES = {SDZB_MODE_AUTO: "auto", SDZB_MODE_ALL: "all", SDZB_MODE_YEAR: "year"}
# 公需课/专业课学习模式：默认正常原速；可选极速（直接拉到视频结尾，由网站确认是否记完成）
MODE_NORMAL = "正常模式（按时间原速看完）"
MODE_FAST = "极速模式（直接拉到视频结尾）"
MODE_OPTIONS = [MODE_NORMAL, MODE_FAST]
# 常用网站下拉里的「自己添加」入口（选它会弹出对话框，自己加一个常用网站到下拉里）
SITE_ADD_OPTION = "＋ 添加常用网站…"
SITE_ADD_VALUE = "__add_site__"


def font(size, weight="normal"):
    return ctk.CTkFont(family="Microsoft YaHei UI", size=size, weight=weight)


def _wrap_to_parent(label, margin=36):
    """Tk 事件用屏幕像素，CTk 的 wraplength 使用缩放前的逻辑宽度。"""
    def fit(event):
        if not isinstance(label.master, ctk.CTkFrame) and event.widget is not label.master:
            return
        width = max(60, int(label._reverse_widget_scaling(event.width)) - margin)
        if label.cget("wraplength") != width:
            label.configure(wraplength=width)

    label.configure(justify="left")
    label.master.bind("<Configure>", fit, add="+")


def _screen_size(win):
    scale = win._get_window_scaling()
    return int(win.winfo_screenwidth() / scale), int(win.winfo_screenheight() / scale)


# ============================================================
# 文字复制：只有「日志里的文字、网址、邮箱」能复制（其余说明文字/标题/数字/提示一律不可复制、不变手型）
# - 运行日志 / 说明文本框（tk.Text）、输入框（网址框等 tk.Entry / CTkEntry）：拖选 + Ctrl+C / Ctrl+A + 右键菜单
# - 顶部「项目地址」「workbuddy自动学习项目地址」「邮箱」单独的小标签：网址点一下用默认浏览器打开网页，
#   邮箱点一下只复制邮箱本身（在头部单独绑定，见 App._header_line）
# ============================================================
def _copy_text(widget, text: str) -> bool:
    """把文字复制到剪贴板（空文本或失败返回 False）。"""
    text = str(text or "").strip()
    if not text:
        return False
    try:
        widget.clipboard_clear()
        widget.clipboard_append(text)
        widget.update_idletasks()
        return True
    except Exception:
        return False


def _iter_widgets(root):
    try:
        kids = list(root.winfo_children())
    except Exception:
        kids = []
    for c in kids:
        yield c
        yield from _iter_widgets(c)


def _attach_text_menu(w, notify=None):
    """给 tk.Text / tk.Entry 挂右键菜单（复制所选/复制全部/全选[/粘贴]），并保证 Ctrl+C、Ctrl+A 可用。"""
    try:
        if w.bind("<Button-3>"):
            return
    except Exception:
        pass
    is_entry = isinstance(w, tk.Entry)
    menu = tk.Menu(w, tearoff=0)

    def _sel():
        try:
            if is_entry:
                # tk.Entry.get() 只接受一个参数，取选区要用 selection_get()（否则网址框里 Ctrl+C / 复制所选会复制不到）
                return w.selection_get() if w.selection_present() else ""
            return w.get("sel.first", "sel.last")
        except Exception:
            return ""

    def _copy_sel(_e=None):
        txt = _sel()
        if txt and _copy_text(w, txt) and notify:
            try:
                notify(txt)
            except Exception:
                pass
        return "break"

    def _copy_all(_e=None):
        try:
            txt = w.get() if is_entry else w.get("1.0", "end-1c")
        except Exception:
            txt = ""
        if txt and _copy_text(w, txt) and notify:
            try:
                notify(txt)
            except Exception:
                pass
        return "break"

    def _select_all(_e=None):
        try:
            if is_entry:
                w.selection_range(0, "end")
                w.icursor("end")
            else:
                w.tag_add("sel", "1.0", "end-1c")
        except Exception:
            pass
        return "break"

    def _paste(_e=None):
        if not is_entry:
            return "break"
        try:
            t = w.clipboard_get()
        except Exception:
            return "break"
        if not t:
            return "break"
        try:
            # 只有确实有选区才先删掉选区（没有选区时直接删会报错，导致粘贴失败）
            if w.selection_present():
                w.delete("sel.first", "sel.last")
        except Exception:
            pass
        try:
            w.insert("insert", t)
        except Exception:
            pass
        return "break"

    menu.add_command(label="复制所选", command=_copy_sel)
    menu.add_command(label="复制全部", command=_copy_all)
    if is_entry:
        menu.add_command(label="粘贴", command=_paste)
    menu.add_separator()
    menu.add_command(label="全选", command=_select_all)

    def _popup(e):
        try:
            w.focus_set()
            menu.tk_popup(e.x_root, e.y_root)
        except Exception:
            pass
        finally:
            try:
                menu.grab_release()
            except Exception:
                pass

    try:
        w.bind("<Button-3>", _popup, add="+")
        w.bind("<Control-c>", _copy_sel, add="+")
        w.bind("<Control-a>", _select_all, add="+")
    except Exception:
        pass


def make_text_selectable(top, notify=None):
    """只给「可以复制的内容」加上复制能力（幂等，可重复调用）：
    - 运行日志 / 说明文本框（tk.Text）→ 拖选 + Ctrl+C / Ctrl+A + 右键菜单（复制所选 / 复制全部 / 全选）；
    - 网址输入框等输入框（tk.Entry / CTkEntry）→ 拖选 + 右键菜单（含粘贴）；
    - 普通文字标签（说明小字、标题、统计数字、状态、提示等）一律不绑定、不变手型（不能复制）；
      顶部「项目地址」「workbuddy自动学习项目地址」「邮箱」小标签的点击行为在头部单独绑定（网址打开默认浏览器，邮箱复制邮箱本身）。
    """
    def _notify(txt):
        if notify is not None:
            try:
                notify(str(txt))
            except Exception:
                pass

    for w in _iter_widgets(top):
        try:
            if isinstance(w, (tk.Text, tk.Entry)):
                _attach_text_menu(w, _notify)
            elif isinstance(w, ctk.CTkEntry):
                ent = getattr(w, "_entry", None)
                if ent is not None:
                    _attach_text_menu(ent, _notify)
        except Exception:
            continue


# ============================================================
# 窗口底部浮层提示（主窗口 App 共用）
# ============================================================
def _cancel_after(win, *names):
    """取消 win 上指定属性的 after 定时器并置 None（窗口销毁/重启前调用，避免销毁后定时器触发报 bgerror）。"""
    for name in names:
        try:
            aid = getattr(win, name, None)
            if aid is not None:
                win.after_cancel(aid)
            setattr(win, name, None)
        except Exception:
            pass


def _cancel_all_pending_after(win):
    """在根窗口最终销毁前取消解释器内全部 Tcl after 回调。

    CustomTkinter 的缩放检查与 Windows 标题栏回调由其子控件注册，ID 不在 App 的
    显式字段中。Tk 销毁控件时会删除 Tcl command，但未必同步取消 after，之后就会
    报 invalid command name。根窗口销毁会连同全部子窗口销毁，因此此时清空同一
    Tcl 解释器的 after 队列不会影响仍存活的界面。
    """
    try:
        pending = win.tk.splitlist(win.tk.call("after", "info"))
    except Exception:
        return
    for aid in pending:
        try:
            win.tk.call("after", "cancel", aid)
        except Exception:
            pass


def _toast_show(win, text, fg_color="#1d4ed8", y=-16, ms=1500):
    """在窗口底部浮出一条提示，ms 毫秒后自动消失（win 需有 _toast_lbl / _toast_after_id 属性与 _hide_toast 方法）。"""
    try:
        lbl = getattr(win, "_toast_lbl", None)
        if lbl is None or not lbl.winfo_exists():
            lbl = ctk.CTkLabel(win, text="", corner_radius=16, height=30,
                               font=font(12, "bold"), fg_color=fg_color, text_color="#ffffff")
            win._toast_lbl = lbl
        lbl.configure(text=str(text), fg_color=fg_color)
        lbl.place(relx=0.5, rely=1.0, y=y, anchor="s")
        lbl.lift()
        aid = getattr(win, "_toast_after_id", None)
        if aid is not None:
            try:
                win.after_cancel(aid)
            except Exception:
                pass
        win._toast_after_id = win.after(int(ms), win._hide_toast)
    except Exception:
        pass


def _toast_hide(win):
    """隐藏浮层提示，并取消尚未触发的定时器（否则手动隐藏后窗口销毁会报 bgerror）。"""
    aid, win._toast_after_id = getattr(win, "_toast_after_id", None), None
    if aid is not None:
        try:
            win.after_cancel(aid)
        except Exception:
            pass
    try:
        lbl = getattr(win, "_toast_lbl", None)
        if lbl is not None and lbl.winfo_exists():
            lbl.place_forget()
    except Exception:
        pass


# ============================================================
# 与主界面同风格的深色弹窗（替代系统原生 messagebox / simpledialog）
# ============================================================
class _DialogWindow(ctk.CTkToplevel):
    """深色自定义弹窗：信息/警告/错误/确认/输入（外观与主界面一致），同步等待返回结果。

    - level: info / success / warn / error / question（决定左上图标与颜色）
    - inputs: None 或列表 [{"label": 标签, "initial": 初始值, "placeholder": 占位提示, "required": bool}]
      给了 inputs 时：点「确定」返回输入文字（单输入为 str，多输入为 list[str]），取消/关闭返回 None；
      否则：点「确定」返回 True，取消/关闭返回 False。
    """

    LEVEL_STYLE = {
        "info": ("#1d4ed8", "i"),
        "success": ("#15803d", "✓"),
        "warn": ("#b45309", "!"),
        "error": ("#b91c1c", "×"),
        "question": ("#1d4ed8", "?"),
    }

    def __init__(self, parent, title, message="", *, level="info", inputs=None,
                 ok_text="确定", cancel_text="取消", show_cancel=True, danger=False, width=480):
        super().__init__(parent)
        self._focus_after_id = None
        self._dialog_destroyed = False
        self.withdraw()
        self.title(title)
        self.configure(fg_color=BG)
        self.resizable(True, True)
        self._preferred_width = width
        self._parent = parent
        self._level = level if level in self.LEVEL_STYLE else "info"
        self._inputs = list(inputs or [])
        self._entries = []
        self._required = [bool(it.get("required", False)) for it in self._inputs]
        self.result = None
        self._done = False

        self.protocol("WM_DELETE_WINDOW", self._cancel)
        self.bind("<Escape>", lambda _e: self._cancel())

        card = ctk.CTkFrame(self, fg_color=CARD, corner_radius=14, border_width=1, border_color=BORDER)
        card.pack(fill="both", expand=True, padx=14, pady=14)
        card.grid_columnconfigure(0, weight=1)
        wrap = int(width) - 98

        color, icon = self.LEVEL_STYLE[self._level]
        top = ctk.CTkFrame(card, fg_color="transparent")
        top.grid(row=0, column=0, sticky="ew", padx=18, pady=(16, 2))
        top.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(top, text=icon, width=30, height=30, corner_radius=15, fg_color=color,
                     text_color="#ffffff", font=font(15, "bold")).grid(row=0, column=0, padx=(0, 10))
        heading = ctk.CTkLabel(top, text=title, font=font(15, "bold"), text_color=TEXT, anchor="w",
                               justify="left", wraplength=max(180, wrap - 52))
        heading.grid(row=0, column=1, sticky="w")
        _wrap_to_parent(heading, 48)

        row = 1
        if message:
            card.grid_rowconfigure(row, weight=1)
            msg = ctk.CTkScrollableFrame(card, fg_color=CARD, corner_radius=0, height=48, width=200)
            msg.grid(row=row, column=0, sticky="nsew", padx=16, pady=(8, 0))
            msg.grid_columnconfigure(0, weight=1)
            body = ctk.CTkLabel(msg, text=message, font=font(12), text_color="#cbd5e1", anchor="w",
                                justify="left", wraplength=max(200, wrap))
            body.grid(row=0, column=0, sticky="ew")
            _wrap_to_parent(body, 6)
            msg.configure(height=min(250, max(48, int(body._reverse_widget_scaling(body.winfo_reqheight())) + 10)))
            row += 1

        for it in self._inputs:
            label = str(it.get("label") or "")
            if label:
                ctk.CTkLabel(card, text=label, font=font(12), text_color=MUTED, anchor="w")\
                    .grid(row=row, column=0, sticky="w", padx=18, pady=(12, 2))
                row += 1
            ent = ctk.CTkEntry(card, height=38, corner_radius=8, font=font(13),
                               fg_color=CARD_2, border_color="#33455e", border_width=1,
                               text_color=TEXT, placeholder_text=str(it.get("placeholder") or ""))
            ent.grid(row=row, column=0, sticky="ew", padx=18, pady=(0 if label else 12, 0))
            if it.get("initial"):
                ent.insert(0, str(it.get("initial")))
            ent.bind("<Return>", lambda _e: self._ok())
            ent.bind("<Escape>", lambda _e: self._cancel())
            self._entries.append(ent)
            row += 1

        btns = ctk.CTkFrame(card, fg_color="transparent")
        btns.grid(row=row, column=0, sticky="ew", padx=18, pady=(16, 16))
        btns.grid_columnconfigure(0, weight=1)
        col = 1
        if show_cancel:
            ctk.CTkButton(btns, text=cancel_text, width=88, height=36, corner_radius=8,
                          font=font(13), fg_color="#243044", hover_color="#33455e",
                          text_color="#cbd5e1", command=self._cancel)\
                .grid(row=0, column=col, sticky="e", padx=(0, 8))
            col += 1
        ok_fg = RED if danger else ACCENT
        ok_hover = "#b91c1c" if danger else "#1d4ed8"
        ctk.CTkButton(btns, text=ok_text, width=104, height=36, corner_radius=8,
                      font=font(13, "bold"), fg_color=ok_fg, hover_color=ok_hover,
                      text_color="#ffffff", command=self._ok)\
            .grid(row=0, column=col, sticky="e")
        self.bind("<Return>", lambda _e: self._ok())

    def _center(self):
        try:
            self.update_idletasks()
            scale = self._get_window_scaling()
            sw, sh = _screen_size(self)
            width = min(sw - 32, max(340, self._preferred_width, math.ceil(self.winfo_reqwidth() / scale)))
            height = min(sh - 90, max(160, math.ceil(self.winfo_reqheight() / scale) + 8))
            self.minsize(min(width, 360), min(height, 180 + 86 * len(self._inputs)))
            w, h = round(width * scale), round(height * scale)
            pt = self._parent.winfo_toplevel() if self._parent is not None else None
            px = py = 0
            pw = ph = 0
            if pt is not None:
                px, py = pt.winfo_rootx(), pt.winfo_rooty()
                pw, ph = pt.winfo_width(), pt.winfo_height()
            if pw <= 1 or ph <= 1:
                sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
                x, y = (sw - w) // 2, (sh - h) // 3
            else:
                x, y = px + (pw - w) // 2, py + (ph - h) // 3
            sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
            x = max(0, min(x, sw - w - 8))
            y = max(0, min(y, sh - h - 48))
            self.geometry(f"{width}x{height}+{x}+{y}")
        except Exception:
            pass

    def run(self):
        try:
            self._center()
            self.deiconify()
            self.lift()
        except Exception:
            pass
        try:
            if not self._done and self.winfo_exists():
                self._focus_after_id = self.after(40, self._take_focus)
        except tk.TclError:
            self._focus_after_id = None
        try:
            self.wait_window(self)
        except tk.TclError:
            pass
        return self.result

    def _take_focus(self):
        self._focus_after_id = None
        try:
            if self._done or self._dialog_destroyed or not self.winfo_exists():
                return
            self.grab_set()
            self.focus_force()
            if self._entries:
                ent = self._entries[0]
                ent.focus_set()
                try:
                    ent._entry.select_range(0, "end")
                    ent._entry.icursor("end")
                except Exception:
                    pass
        except tk.TclError:
            # 窗口可能在焦点操作期间被父窗口销毁。
            return

    def destroy(self):
        """幂等取消待执行焦点回调，覆盖父窗口递归销毁子窗口的路径。"""
        if getattr(self, "_dialog_destroyed", False):
            return
        self._dialog_destroyed = True
        self._done = True
        aid, self._focus_after_id = getattr(self, "_focus_after_id", None), None
        if aid is not None:
            try:
                self.after_cancel(aid)
            except tk.TclError:
                pass
        # CustomTkinter and child widgets may register their own delayed callbacks
        # (titlebar restore, scaling). Cancel callbacks owned by this window/tree too.
        widgets = [self]
        for widget in widgets:
            try:
                widgets.extend(widget.winfo_children())
            except tk.TclError:
                pass
        commands = {
            str(command): widget
            for widget in widgets
            for command in (getattr(widget, "_tclCommands", None) or ())
        }
        try:
            pending = self.tk.splitlist(self.tk.call("after", "info"))
        except tk.TclError:
            pending = ()
        for pending_id in pending:
            try:
                script = str(self.tk.call("after", "info", pending_id)[0])
                command = script.split(maxsplit=1)[0]
                owner = commands.get(command)
                if owner is not None:
                    owner.after_cancel(pending_id)
            except tk.TclError:
                pass
        try:
            super().destroy()
        except tk.TclError:
            pass

    def _ok(self):
        if self._done:
            return
        if self._inputs:
            vals = []
            for ent, req in zip(self._entries, self._required):
                txt = str(ent.get() or "").strip()
                if req and not txt:
                    try:
                        ent.configure(border_color=RED)
                        ent.focus_set()
                    except Exception:
                        pass
                    return
                vals.append(txt)
            self.result = vals[0] if len(vals) == 1 else vals
        else:
            self.result = True
        self._finish()

    def _cancel(self):
        if self._done:
            return
        self.result = None if self._inputs else False
        self._finish()

    def _finish(self):
        self._done = True
        try:
            self.grab_release()
        except Exception:
            pass
        try:
            self.destroy()
        except Exception:
            pass


def ui_alert(parent, title, message="", level="info", ok_text="知道了"):
    """与界面同风格的深色提示框（信息/成功/警告/错误，单按钮）。"""
    try:
        dlg = _DialogWindow(parent, title, message, level=level, ok_text=ok_text, show_cancel=False)
        dlg.run()
        return True
    except Exception:
        # 极端情况下回退系统原生弹窗，保证提示不丢失
        try:
            if level == "error":
                messagebox.showerror(title, message, parent=parent)
            elif level == "warn":
                messagebox.showwarning(title, message, parent=parent)
            else:
                messagebox.showinfo(title, message, parent=parent)
        except Exception:
            pass
        return False


def ui_confirm(parent, title, message="", ok_text="确定", cancel_text="取消", danger=False, level="question"):
    """与界面同风格的深色确认框：确定返回 True，取消/关闭返回 False。"""
    try:
        dlg = _DialogWindow(parent, title, message, level=level, ok_text=ok_text,
                            cancel_text=cancel_text, show_cancel=True, danger=danger)
        return bool(dlg.run())
    except Exception:
        try:
            return bool(messagebox.askyesno(title, message, parent=parent))
        except Exception:
            return False


def ui_ask(parent, title, message="", initial="", placeholder="", ok_text="确定", required=True):
    """与界面同风格的深色输入框：确定返回文字，取消/关闭返回 None。"""
    try:
        dlg = _DialogWindow(parent, title, message, level="info",
                            inputs=[{"label": "", "initial": initial, "placeholder": placeholder,
                                     "required": required}],
                            ok_text=ok_text, show_cancel=True)
        val = dlg.run()
        if isinstance(val, list):
            val = val[0] if val else None
        return val
    except Exception:
        try:
            return simpledialog.askstring(title, message or "", initialvalue=initial, parent=parent)
        except Exception:
            return None


def ui_ask_fields(parent, title, message="", fields=None, ok_text="确定"):
    """与界面同风格的深色多输入框：fields=[{"label","initial","placeholder","required"}]；返回文字列表或 None。"""
    try:
        dlg = _DialogWindow(parent, title, message, level="info", inputs=list(fields or []),
                            ok_text=ok_text, show_cancel=True)
        return dlg.run()
    except Exception:
        return None


class Card(ctk.CTkFrame):
    def __init__(self, master, title):
        super().__init__(master, fg_color=CARD, corner_radius=12, border_width=1, border_color=BORDER)
        self.grid_columnconfigure(0, weight=1)
        self.title_label = ctk.CTkLabel(self, text=title, font=font(14, "bold"), text_color=TEXT, anchor="w")
        self.title_label.grid(row=0, column=0, sticky="ew", padx=16, pady=(12, 6))


class _DropPopup:
    """自定义深色下拉弹层（无边框小窗，贴在控件正下方/放不下时向上弹）：
    每行是「名称 + ✕」，点名称=选中该项，点 ✕=删除该项（删除动作由调用方传入的回调执行）。"""

    def __init__(self, parent, anchor, items, on_pick, on_delete=None, *, min_width=200,
                 row_h=34, max_height=340, on_close=None):
        self.parent = parent
        self.anchor = anchor
        self.items = list(items)
        self.on_pick = on_pick
        self.on_delete = on_delete
        self.on_close = on_close
        self.row_h = row_h
        self.closed = False
        self.win = tk.Toplevel(parent)
        self.win.withdraw()
        self.win.overrideredirect(True)
        self.win.configure(bg=BORDER)
        try:
            self.win.attributes("-topmost", True)
        except Exception:
            pass
        try:
            self.win.transient(parent)
        except Exception:
            pass
        n = max(1, len(self.items))
        content_h = n * row_h
        h = min(max_height, content_h) + 4
        sw, sh = self.win.winfo_screenwidth(), self.win.winfo_screenheight()
        self._font = tkfont.Font(family="Microsoft YaHei UI", size=10)
        widest = 0
        for it in self.items:
            t = str(it.get("label") or "")
            widest = max(widest, self._font.measure(t) + 24 + (48 if it.get("deletable") else 0))
        # 弹层宽度：至少 min_width/控件宽度，名字太长时适当加宽但不超过 460 与屏幕宽度
        w = max(int(min_width or 200), int(anchor.winfo_width()), 150, int(widest) + 4)
        w = min(w, 464, max(150, sw - 16))
        self._width = w
        x = anchor.winfo_rootx()
        y = anchor.winfo_rooty() + anchor.winfo_height() + 2
        if y + h > sh - 8:
            y = max(8, anchor.winfo_rooty() - h - 2)
        if x + w > sw - 8:
            x = max(8, sw - w - 8)
        self.win.geometry(f"{w}x{h}+{x}+{y}")

        outer = tk.Frame(self.win, bg=CARD_2, highlightthickness=1, highlightbackground=BORDER)
        outer.pack(fill="both", expand=True)
        self._canvas = tk.Canvas(outer, bg=CARD_2, highlightthickness=0, bd=0, height=h - 2, width=w - 2)
        self._canvas.pack(side="left", fill="both", expand=True)
        self.inner = tk.Frame(self._canvas, bg=CARD_2)
        self._canvas.create_window((0, 0), window=self.inner, anchor="nw", width=w - 2)
        self.inner.bind("<Configure>", self._sync_scroll)
        for it in self.items:
            self._add_row(it)
        self._canvas.bind("<MouseWheel>", self._on_wheel)
        self.win.bind("<MouseWheel>", self._on_wheel)
        self.win.bind("<Escape>", lambda _e: self.close())
        self.win.bind("<Button-1>", self._maybe_outside_click)
        self.win.deiconify()
        self.win.lift()
        try:
            self.win.focus_force()
        except Exception:
            pass
        self.win.after(10, self._grab)

    def alive(self) -> bool:
        try:
            return (not self.closed) and bool(self.win.winfo_exists())
        except Exception:
            return False

    def _sync_scroll(self, _e=None):
        try:
            self._canvas.configure(scrollregion=self._canvas.bbox("all"))
        except Exception:
            pass

    def _grab(self):
        try:
            if self.alive():
                self.win.grab_set()
        except Exception:
            pass

    def _on_wheel(self, event):
        try:
            bbox = self._canvas.bbox("all")
            if bbox and bbox[3] > self._canvas.winfo_height():
                step = -int(event.delta / 120) if event.delta else 0
                self._canvas.yview_scroll(step or (-1 if event.delta > 0 else 1), "units")
        except Exception:
            pass
        return "break"

    def _maybe_outside_click(self, event):
        try:
            if not self.alive():
                return
            wx, wy = self.win.winfo_rootx(), self.win.winfo_rooty()
            ww, wh = self.win.winfo_width(), self.win.winfo_height()
            if not (wx <= event.x_root <= wx + ww and wy <= event.y_root <= wy + wh):
                self.close()
        except Exception:
            pass

    def _row_hover(self, widgets, on):
        color = "#26354c" if on else CARD_2
        for w in widgets:
            try:
                w.configure(bg=color)
            except Exception:
                pass

    def _fit_text(self, text, max_px):
        """名字太长时截断加「…」，保证后面的 ✕ 不会被挤出弹层（否则点不到删除）。"""
        try:
            if max_px <= 0 or self._font.measure(text) <= max_px:
                return text
            s = text
            while len(s) > 1 and self._font.measure(s + "…") > max_px:
                s = s[:-1]
            return (s + "…") if s else "…"
        except Exception:
            return text

    def _add_row(self, it):
        label = str(it.get("label") or "")
        value = it.get("value", label)
        deletable = bool(it.get("deletable"))
        row = tk.Frame(self.inner, bg=CARD_2, height=self.row_h, cursor="hand2")
        row.pack(fill="x")
        row.pack_propagate(False)
        # 先把 ✕ 占好位置，再让名字占剩下的宽度；名字过长就截断加「…」
        xbtn = None
        if deletable:
            xbtn = tk.Label(row, text="✕", bg=CARD_2, fg="#f87171", font=("Microsoft YaHei UI", 11, "bold"),
                            padx=12, cursor="hand2")
            xbtn.pack(side="right", fill="y")
        avail = self._width - 2 - 26 - (46 if deletable else 0)
        lbl = tk.Label(row, text=self._fit_text(label, avail), bg=CARD_2, fg=TEXT, anchor="w",
                       font=("Microsoft YaHei UI", 10), padx=12, cursor="hand2")
        lbl.pack(side="left", fill="both", expand=True)
        parts = [row, lbl] + ([xbtn] if xbtn is not None else [])
        for w in parts:
            w.bind("<Enter>", lambda _e, ps=parts: self._row_hover(ps, True))
            w.bind("<Leave>", lambda _e, ps=parts: self._row_hover(ps, False))
        lbl.bind("<Button-1>", lambda _e, v=value: self._pick(v))
        if xbtn is not None:
            xbtn.bind("<Enter>", lambda _e, b=xbtn: b.configure(fg="#fecaca", bg="#7f1d1d"))
            xbtn.bind("<Leave>", lambda _e, b=xbtn: b.configure(fg="#f87171", bg=CARD_2))
            xbtn.bind("<Button-1>", lambda _e, v=value: self._del(v))

    def _report(self, exc_info):
        """回调里出错不要静默吞掉：交给主窗口的异常处理（写 数据/bug 问题记录）。"""
        try:
            reporter = getattr(self.parent, "report_callback_exception", None)
            if callable(reporter):
                reporter(*exc_info)
                return
        except Exception:
            pass
        try:
            traceback.print_exception(*exc_info)
        except Exception:
            pass

    def _pick(self, value):
        self.close()
        try:
            if self.on_pick:
                self.on_pick(value)
        except Exception:
            self._report(sys.exc_info())

    def _del(self, value):
        self.close()
        try:
            if self.on_delete:
                self.on_delete(value)
        except Exception:
            self._report(sys.exc_info())

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            self.win.grab_release()
        except Exception:
            pass
        try:
            self.win.destroy()
        except Exception:
            pass
        try:
            if self.on_close:
                self.on_close()
        except Exception:
            pass


class _ChoiceMenu(ctk.CTkOptionMenu):
    """和普通下拉一样显示当前值；点开后是自定义深色列表，每行后面带「✕」：
    点名称=选择该项，点 ✕=删除该项（由页面回调决定怎么删，比如常用网站/账号）。"""

    def __init__(self, master, **kwargs):
        super().__init__(master, **kwargs)
        self._popup = None
        self._items_provider = None
        self._pick_cb = None
        self._delete_cb = None
        self._popup_min_width = 200

    def set_items_provider(self, provider, on_pick, on_delete=None, min_width=200):
        self._items_provider = provider
        self._pick_cb = on_pick
        self._delete_cb = on_delete
        self._popup_min_width = min_width

    def _clicked(self, event=0):
        if self._popup is not None and self._popup.alive():
            self._popup.close()
            return
        if self._items_provider is None:
            return super()._clicked(event)
        try:
            if str(self._state) == "disabled":
                return
        except Exception:
            pass
        try:
            items = list(self._items_provider() or [])
        except Exception:
            items = []
        if not items:
            return
        self._popup = _DropPopup(self.winfo_toplevel(), self, items, self._picked, self._deleted,
                                 min_width=self._popup_min_width, on_close=self._popup_closed)

    def _popup_closed(self):
        self._popup = None

    def _report(self, exc_info):
        try:
            top = self.winfo_toplevel()
            reporter = getattr(top, "report_callback_exception", None)
            if callable(reporter):
                reporter(*exc_info)
                return
        except Exception:
            pass
        try:
            traceback.print_exception(*exc_info)
        except Exception:
            pass

    def _picked(self, value):
        try:
            if self._pick_cb:
                self._pick_cb(value)
        except Exception:
            self._report(sys.exc_info())

    def _deleted(self, value):
        try:
            if self._delete_cb:
                self._delete_cb(value)
        except Exception:
            self._report(sys.exc_info())


class App(ctk.CTk):
    def __init__(self):
        super().__init__()
        self._dev_tree = updater.is_development_tree()
        suffix = "（开发测试，更新已停用）" if self._dev_tree else ""
        try:
            _acc_name = str((account_mod.current_account() or {}).get("name") or "")
        except Exception:
            _acc_name = ""
        # 多开测试时在标题里显示当前账号，便于区分两个窗口
        if os.environ.get("JXJY_ACCOUNT", "").strip():
            suffix += f"｜{_acc_name}" if _acc_name else ""
        self.title(f"{APP_DISCLAIMER} · {APP_TITLE} {__version__}{suffix}")
        sw, sh = _screen_size(self)
        win_w, win_h = min(1180, max(560, sw - 40)), min(820, max(540, sh - 90))
        x = max(0, (self.winfo_screenwidth() - round(win_w * self._get_window_scaling())) // 2)
        self.geometry(f"{win_w}x{win_h}+{x}+10")
        self.resizable(True, True)
        self.minsize(560, 540)
        self.configure(fg_color=BG)

        self.settings = config.load_settings()
        self.msg_q = queue.Queue()
        self.engine = None
        self.worker_thread = None
        self.running = False
        self.paused = False
        self._closing = False
        self._sm_result = None
        self._dj_result = None
        self._active_module = None
        self._stop_requested = False
        self._exit_pending = False
        self._exit_timeout_id = None
        self._topic_request = None
        self._poll_after_id = None

        self.btn_update = None
        self._toast_lbl = None
        self._toast_after_id = None
        self._build_ui()
        self._apply_settings_to_ui()
        # 只有日志文字、网址、邮箱可复制：日志/输入框可拖选 + 右键菜单；头部网址/邮箱小标签单独绑定点击复制；其余说明文字不可复制
        try:
            make_text_selectable(self, notify=lambda _t: self._flash_status("已复制到剪贴板", "info"))
        except Exception:
            pass
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._poll_after_id = self.after(100, self._poll_queue)
        if self._account_error:
            self._set_status("账号清单不可用", "error")
            self._append_log("error", self._account_error + " 修复后请重新打开软件。")
            for button in (self.btn_start, self.btn_account, self.opt_account):
                button.configure(state="disabled")
        else:
            self._set_status("空闲")
        self._boot_ready = True
        self._boot_retries = 0
        self._install_error_hooks()

    # ============================================================
    # 问题记录（只在真正 bug 时生成，保存到 数据/bug/ 文件夹，老师把文件发给管理员即可）
    # ============================================================
    def _install_error_hooks(self):
        """未捕获异常（主线程 / 子线程）自动在 数据/bug/ 写一份问题记录（仅真正 bug 时）。"""
        try:
            prev_hook = sys.excepthook

            def _hook(exc_type, exc, tb):
                try:
                    self._report_bug("程序异常", f"{getattr(exc_type, '__name__', exc_type)}: {exc}",
                                     bugreport.format_exc(exc_type, exc, tb))
                except Exception:
                    pass
                try:
                    prev_hook(exc_type, exc, tb)
                except Exception:
                    pass

            sys.excepthook = _hook
        except Exception:
            pass
        try:
            prev_th = threading.excepthook

            def _th_hook(args):
                try:
                    self._report_bug("线程异常",
                                     f"{getattr(args.exc_type, '__name__', args.exc_type)}: {args.exc_value}",
                                     bugreport.format_exc(args.exc_type, args.exc_value, args.exc_traceback))
                except Exception:
                    pass
                try:
                    prev_th(args)
                except Exception:
                    pass

            threading.excepthook = _th_hook
        except Exception:
            pass

    def _report_bug(self, kind, detail="", exc_text=""):
        """写问题记录到 数据/bug/ 文件夹（仅真正 bug 时生成；同类 5 分钟/同错误 6 小时不重复），返回文件路径（失败为空）。"""
        extra = {}
        try:
            extra["当前模块"] = self._active_module or "-"
            extra["运行状态"] = "学习进行中" if self.running else "空闲"
        except Exception:
            pass
        path = ""
        try:
            path = bugreport.write_report(kind, detail=detail, exc_text=exc_text, extra=extra)
        except Exception:
            path = ""
        if path:
            msg = f"已保存问题记录：{path}（可发给作者协助排查）"
            try:
                if threading.current_thread() is threading.main_thread():
                    self._append_log("warn", msg)
                else:
                    self.msg_q.put(("log", "warn", msg))
            except Exception:
                pass
        return path

    def report_callback_exception(self, exc, val, tb):
        """Tk 界面回调里的异常也写问题记录（避免只弹默认报错）。"""
        try:
            self._report_bug("界面异常", f"{getattr(exc, '__name__', exc)}: {val}",
                             bugreport.format_exc(exc, val, tb))
        except Exception:
            pass
        try:
            super().report_callback_exception(exc, val, tb)
        except Exception:
            pass

    # ============================================================
    # UI
    # ============================================================
    def _header_line(self, parent, row, full_text, token, color, fnt, pady=(2, 0), on_click=None):
        """头部一行：说明文字（普通标签，不可复制、不变手型）＋ 末尾的网址/邮箱小标签（手型）。
        网址小标签点一下用默认浏览器打开网页，邮箱小标签点一下只复制邮箱本身。
        返回 (整行容器, 说明文字标签, 网址/邮箱标签)。"""
        line = ctk.CTkFrame(parent, fg_color="transparent")
        line.grid(row=row, column=0, sticky="ew", pady=pady)
        # 保持链接紧跟说明，按行的实际宽度预留其位置。
        full_text = str(full_text or "")
        token = str(token or "")
        idx = full_text.find(token) if token else -1
        if idx < 0:
            lbl = ctk.CTkLabel(line, text=full_text, font=fnt, text_color=color, anchor="w")
            lbl.pack(side="left")
            return line, lbl, None
        pre, post = full_text[:idx], full_text[idx + len(token):]
        lbl = ctk.CTkLabel(line, text=pre, font=fnt, text_color=color, anchor="w", justify="left", height=20)
        lbl.pack(side="left")
        l_tok = ctk.CTkLabel(line, text=token, font=fnt, text_color=color, anchor="w", height=20, cursor="hand2")
        l_tok.pack(side="left", anchor="s")

        def fit(event):
            available = event.width - l_tok.winfo_reqwidth()
            width = max(80, int(lbl._reverse_widget_scaling(available)) - 6)
            if lbl.cget("wraplength") != width:
                lbl.configure(wraplength=width)

        line.bind("<Configure>", fit, add="+")
        if on_click is not None:
            cb = on_click
        elif "://" in token:
            cb = lambda t=token: self._open_url(t)
        else:
            cb = lambda t=token: self._copy_text_part(t)
        l_tok.bind("<Button-1>", lambda _e, f=cb: f())
        if post:
            ctk.CTkLabel(line, text=post, font=fnt, text_color=color, anchor="w").pack(side="left")
        return line, lbl, l_tok

    def _build_ui(self):
        self.grid_rowconfigure(1, weight=1)
        self.grid_columnconfigure(0, weight=1)

        # ---------- 顶部（左上角：仅用于学习交流 / 开源说明+项目地址 / workbuddy自动学习项目地址 / 联系张老师 / 个人开发说明） ----------
        # 左上角原来的蓝色 ▶ 图标已去掉，文字直接从最左侧开始（左移对齐）；
        # 只有「项目地址」「workbuddy自动学习项目地址」「邮箱」这几个小标签可以点（网址打开默认浏览器，邮箱复制邮箱本身），其余说明文字不可复制
        header = ctk.CTkFrame(self, fg_color=BG, height=108)
        header.grid(row=0, column=0, sticky="ew", padx=22, pady=(14, 6))
        header.grid_columnconfigure(0, weight=1)
        title_row = ctk.CTkFrame(header, fg_color="transparent")
        title_row.grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(title_row, text=APP_DISCLAIMER, font=font(20, "bold"), text_color=TEXT, anchor="w")\
            .pack(side="left")
        ctk.CTkLabel(title_row, text=f"  {APP_TITLE} {__version__}", font=font(12), text_color=MUTED, anchor="w")\
            .pack(side="left", pady=(4, 0), padx=(6, 0))
        # 第 2 行：开源说明（不可复制）+ 项目地址（手型，点一下用默认浏览器打开网页）
        self.open_row, self.lbl_open_source, self.lbl_open_url = self._header_line(
            header, 1, APP_OPEN_SOURCE, APP_REPO_URL, "#5eead4", font(12, "bold"),
            pady=(2, 0), on_click=lambda u=APP_REPO_URL: self._open_url(u))
        # 第 3 行：workbuddy自动学习项目地址（手型，点一下用默认浏览器打开网页）
        self.open_alt_row, self.lbl_open_alt, self.lbl_open_alt_url = self._header_line(
            header, 2, APP_OPEN_SOURCE_ALT, APP_TOOL_URL, "#5eead4", font(12, "bold"),
            pady=(2, 0), on_click=lambda u=APP_TOOL_URL: self._open_url(u))
        # 第 4 行：联系说明（不可复制）+ 邮箱（手型，点一下复制邮箱）
        self.contact_row, self.lbl_contact, self.lbl_contact_email = self._header_line(
            header, 3, APP_CONTACT, APP_EMAIL, "#cbd5e1", font(12), pady=(2, 0))
        # 第 5 行：个人开发说明（不可复制）+ 邮箱（手型，点一下复制邮箱）
        # （原来的「基本功能 · 适配 v…」那一行已按要求删掉）
        self.dev_row, self.lbl_dev_note, self.lbl_dev_email = self._header_line(
            header, 4, APP_DEV_NOTE, APP_EMAIL, "#fbbf24", font(11), pady=(1, 0))

        # 宽屏将状态放在账号按钮上方，窄屏将整组工具移到说明下方。
        right_box = ctk.CTkFrame(header, fg_color="transparent")
        self._toolbar = right_box
        right_box.grid_columnconfigure(0, weight=1)
        right_box.grid(row=0, column=1, rowspan=5, sticky="e", padx=(12, 0))
        self.status_badge = ctk.CTkLabel(right_box, text="空闲", width=120, height=32, corner_radius=16,
                                         fg_color="#243044", text_color=TEXT, font=font(13, "bold"))
        self.status_badge.grid(row=0, column=0, padx=(0, 0))
        self._status_limit = 360

        # 账号下拉：多个账号互不影响（每个号有自己的登录状态与学习进度），切换不删除任何数据；
        # 点开后每行后面带「✕」，点 ✕ 直接删掉该账号
        self.opt_account = _ChoiceMenu(right_box, values=self._account_names(), width=132, height=32,
                                       corner_radius=8, font=font(12, "bold"),
                                       fg_color="#7c2d12", button_color="#9a3412",
                                       button_hover_color="#b45309", text_color="#fed7aa",
                                       dropdown_fg_color=CARD_2, command=self._on_account_change)
        self.opt_account.grid(row=0, column=1, padx=(10, 0))
        self._account_error = ""
        try:
            self.opt_account.set(account_mod.current_account().get("name") or paths.DEFAULT_ACCOUNT_NAME)
        except OSError as exc:
            self._account_error = str(exc)
            self.opt_account.set("账号不可用")
        self.opt_account.set_items_provider(self._account_dropdown_items, self._on_account_change,
                                            self._on_account_delete_clicked, min_width=196)
        try:
            self.opt_account.bind("<Button-3>", self._account_menu_popup)
        except Exception:
            pass

        self.btn_account = ctk.CTkButton(right_box, text="＋新账号", width=84, height=32, corner_radius=8,
                                         font=font(12, "bold"), fg_color="#7c2d12", hover_color="#9a3412",
                                         text_color="#fed7aa", command=self.new_account_clicked)
        self.btn_account.grid(row=0, column=2, padx=(8, 0))

        self.btn_update = ctk.CTkButton(right_box, text="检查更新", width=96, height=32, corner_radius=8,
                                        font=font(12), fg_color="#243044", hover_color="#33455e",
                                        text_color="#cbd5e1", command=self.open_update_dialog)
        self.btn_update.grid(row=0, column=3, padx=(10, 0))

        # ---------- 主体 ----------
        body = ctk.CTkFrame(self, fg_color=BG)
        body.grid(row=1, column=0, sticky="nsew", padx=22, pady=(0, 18))
        body.grid_rowconfigure(0, weight=1)
        # uniform 避免日志的默认字符宽度和长课程名挤占任务面板。
        body.grid_columnconfigure(0, weight=5, uniform="panes")
        body.grid_columnconfigure(1, weight=6, uniform="panes")
        self._body = body
        self._layout_mode = None
        self._pane_switch = ctk.CTkSegmentedButton(
            body, values=["任务与设置", "学习进度", "运行日志"], height=30, font=font(12, "bold"),
            command=self._select_pane)
        self._pane_switch.set("任务与设置")

        # ===== 左：配置滚动区 =====
        left_wrap = ctk.CTkFrame(body, fg_color=BG)
        left_wrap.grid(row=0, column=0, sticky="nsew", padx=(0, 14))
        left_wrap.grid_rowconfigure(0, weight=1)
        left_wrap.grid_columnconfigure(0, weight=1)

        self.left = ctk.CTkScrollableFrame(left_wrap, fg_color=BG, corner_radius=0,
                                           scrollbar_button_color="#2b3a52", scrollbar_button_hover_color="#3b4f6e")
        self.left.grid(row=0, column=0, sticky="nsew")
        self.left.grid_columnconfigure(0, weight=1)
        self._build_left(self.left)

        # 左下操作按钮（固定）
        self._tasks = left_wrap
        actions = self._actions = ctk.CTkFrame(body, fg_color=BG)
        actions.grid(row=2, column=0, sticky="ew", padx=(0, 14), pady=(10, 0))
        actions.grid_columnconfigure(0, weight=1)
        actions.grid_columnconfigure(1, weight=0)
        actions.grid_columnconfigure(2, weight=0)

        self.btn_start = ctk.CTkButton(actions, text="▶  开始学习", height=46, corner_radius=10,
                                       font=font(15, "bold"), fg_color=GREEN, hover_color="#15803d",
                                       command=self.start_study)
        self.btn_start.grid(row=0, column=0, sticky="ew", padx=(0, 8))
        self.btn_pause = ctk.CTkButton(actions, text="暂停", width=88, height=46, corner_radius=10,
                                       font=font(14, "bold"), fg_color="#334155", hover_color="#475569",
                                       state="disabled", command=self.toggle_pause)
        self.btn_pause.grid(row=0, column=1, padx=(0, 8))
        self.btn_stop = ctk.CTkButton(actions, text="停止", width=88, height=46, corner_radius=10,
                                      font=font(14, "bold"), fg_color="#7f1d1d", hover_color=RED,
                                      state="disabled", command=self.stop_study)
        self.btn_stop.grid(row=0, column=2)

        # ===== 右：统计 + 学习进度条 + 日志 =====
        right = self._monitor = ctk.CTkFrame(body, fg_color=BG)
        right.grid(row=0, column=1, rowspan=3, sticky="nsew")
        right.grid_rowconfigure(2, weight=1)
        right.grid_columnconfigure(0, weight=1)

        stats = ctk.CTkFrame(right, fg_color=BG)
        stats.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        for i in range(4):
            stats.grid_columnconfigure(i, weight=1, uniform="stat")
        self.stat_cells = []   # [(标题Label, 数值Label), ...]
        self.stat_labels = {}
        for i, color in enumerate(["#38bdf8", "#a78bfa", "#34d399", "#fbbf24"]):
            f = ctk.CTkFrame(stats, fg_color=CARD, corner_radius=12, border_width=1, border_color=BORDER)
            f.grid(row=0, column=i, sticky="ew", padx=(0 if i == 0 else 10, 0))
            t = ctk.CTkLabel(f, text="—", font=font(11), text_color=MUTED, anchor="w")
            t.pack(anchor="w", padx=14, pady=(10, 0))
            v = ctk.CTkLabel(f, text="0", font=font(26, "bold"), text_color=color, anchor="w")
            v.pack(anchor="w", padx=14, pady=(0, 10))
            self.stat_cells.append((t, v))
        self._update_stat_tiles("ylxue")

        # ---------- 学习进度条（总体进度，随学习推进实时更新） ----------
        prog_card = ctk.CTkFrame(right, fg_color=CARD, corner_radius=12, border_width=1, border_color=BORDER)
        prog_card.grid(row=1, column=0, sticky="ew", pady=(0, 12))
        prog_card.grid_columnconfigure(0, weight=1)
        prog_head = ctk.CTkFrame(prog_card, fg_color="transparent")
        prog_head.grid(row=0, column=0, sticky="ew", padx=16, pady=(10, 2))
        prog_head.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(prog_head, text="学习进度", font=font(14, "bold"), text_color=TEXT, anchor="w")\
            .grid(row=0, column=0, sticky="w")
        self.study_pct = ctk.CTkLabel(prog_head, text="0%", font=font(18, "bold"), text_color=ACCENT,
                                      anchor="e")
        self.study_pct.grid(row=0, column=1, sticky="e")
        self.study_bar = ctk.CTkProgressBar(prog_card, height=12, corner_radius=6, progress_color=ACCENT)
        self.study_bar.grid(row=1, column=0, sticky="ew", padx=16, pady=(2, 6))
        self.study_bar.set(0)
        self.study_note = ctk.CTkLabel(prog_card, text="尚未开始 · 点「开始学习」后，每推进/完成一个学习进度都会更新",
                                       font=font(11), text_color=MUTED, anchor="w", justify="left")
        self.study_note.grid(row=2, column=0, sticky="ew", padx=16, pady=(0, 10))

        log_card = ctk.CTkFrame(right, fg_color=CARD, corner_radius=12, border_width=1, border_color=BORDER)
        log_card.grid(row=2, column=0, sticky="nsew")
        self._stats, self._progress_card, self._log_card = stats, prog_card, log_card
        log_card.grid_rowconfigure(1, weight=1)
        log_card.grid_columnconfigure(0, weight=1)

        log_head = ctk.CTkFrame(log_card, fg_color="transparent")
        log_head.grid(row=0, column=0, sticky="ew", padx=16, pady=(12, 6))
        log_head.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(log_head, text="运行日志", font=font(14, "bold"), text_color=TEXT, anchor="w")\
            .grid(row=0, column=0, sticky="w")
        ctk.CTkButton(log_head, text="清空", width=62, height=26, corner_radius=8, font=font(12),
                      fg_color="#2a384e", hover_color="#3a4d6a", command=self.clear_log)\
            .grid(row=0, column=1, sticky="e")

        text_wrap = tk.Frame(log_card, bg="#0b1018", highlightthickness=1, highlightbackground=BORDER)
        text_wrap.grid(row=1, column=0, sticky="nsew", padx=12, pady=(0, 12))
        text_wrap.grid_rowconfigure(0, weight=1)
        text_wrap.grid_columnconfigure(0, weight=1)
        self.log_text = tk.Text(text_wrap, bg="#0b1018", fg="#cbd5e1", insertbackground="#cbd5e1",
                                relief="flat", bd=0, wrap="word", font=("Consolas", 10),
                                padx=10, pady=8, state="disabled")
        self.log_text.grid(row=0, column=0, sticky="nsew")
        sb = tk.Scrollbar(text_wrap, command=self.log_text.yview, bg="#0b1018", troughcolor="#0b1018",
                          activebackground="#334155", bd=0, width=10)
        sb.grid(row=0, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=sb.set)
        self.log_text.tag_configure("time", foreground="#64748b")
        self.log_text.tag_configure("info", foreground="#cbd5e1")
        self.log_text.tag_configure("success", foreground="#4ade80")
        self.log_text.tag_configure("warn", foreground="#fbbf24")
        self.log_text.tag_configure("error", foreground="#f87171")
        _wrap_to_parent(self.study_note)
        body.bind("<Configure>", self._resize_layout, add="+")
        self._monitor.bind("<Configure>", self._fit_stats, add="+")

        self._append_log("info", f"欢迎使用 {APP_TITLE} {__version__}（{APP_DISCLAIMER}）。当前适配版本 v{updater.current_version()}。确认网址后点「开始学习」→ 在弹出的浏览器里手动登录 → 自动进学习中心扫描并学习。")
        self._append_log("info", APP_UPDATE_NOTICE)
        self._append_log("info", "五个独立模块在「使用模块」下拉选择：公需课/专业课（ylxue 插件平台）、教师教育网（qlteacher）、暑期研修（国家中小学智慧教育平台）、灯塔党建（灯塔-党建在线）、淄博继续教育（公需课/专业课 yxlearning）。")
        self._append_log("info", "右上角「账号」下拉可切换/新建账号：每个账号有自己的登录状态与学习进度，换号不会删除原账号的任何数据（右键下拉可重命名/删除非默认账号）。")
        self._append_log("info", "程序不内置浏览器内核，复用本机 Chrome / Edge；运行日志自动保存到 数据/logs/学习日志_日期_时间.txt。")

    def _resize_layout(self, event):
        width = int(self._body._reverse_widget_scaling(event.width))
        if width < 100:
            return
        # 主体与头部各按自身所需空间切换，不重建控件或重置任务。
        single = width < 860
        toolbar = "side" if width >= 980 else "inline" if width >= 680 else "stack"
        limit = 362 if toolbar == "side" else width - (370 if toolbar == "inline" else 8)
        if self._status_limit != limit:
            self._status_limit = limit
            self._fit_status(self.status_badge.cget("text"))
        if self._layout_mode == (single, toolbar):
            return
        self._layout_mode = (single, toolbar)
        side = toolbar == "side"
        self._toolbar.grid(row=0 if side else 5, column=int(side), rowspan=5 if side else 1,
                           sticky="e" if side else "ew", padx=(12 if side else 0, 0), pady=(0 if side else 6, 0))
        inline = toolbar == "inline"
        self.status_badge.grid(row=0, column=0, columnspan=1 if inline else 4,
                               sticky="w" if inline else "e" if side else "ew", pady=(0, 0 if inline else 6))
        for col, widget in enumerate((self.opt_account, self.btn_account, self.btn_update), 1):
            widget.grid(row=0 if inline else 1, column=col, padx=(8, 0))
        self._body.grid_rowconfigure(0, weight=0 if single else 1)
        self._body.grid_rowconfigure(1, weight=1 if single else 0)
        if single:
            self._pane_switch.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 6))
            self._actions.grid(row=2, column=0, columnspan=2, sticky="ew", padx=0, pady=(6, 0))
            self._select_pane(self._pane_switch.get())
        else:
            self._pane_switch.grid_remove()
            for card in (self._stats, self._progress_card, self._log_card):
                card.grid()
            self._tasks.grid(row=0, column=0, columnspan=1, sticky="nsew", padx=(0, 14))
            self._monitor.grid(row=0, column=1, columnspan=1, rowspan=3, sticky="nsew")
            self._actions.grid(row=2, column=0, columnspan=1, sticky="ew", padx=(0, 14), pady=(10, 0))

    def _select_pane(self, name):
        show, hide = self._tasks, self._monitor
        if name != "任务与设置":
            show, hide = hide, show
            if name == "运行日志":
                self._stats.grid_remove()
                self._progress_card.grid_remove()
                self._log_card.grid()
            else:
                self._log_card.grid_remove()
                self._stats.grid()
                self._progress_card.grid()
        hide.grid_remove()
        show.grid(row=1, column=0, columnspan=2, rowspan=1, sticky="nsew", padx=0)

    def _fit_stats(self, event):
        width = self._monitor._reverse_widget_scaling(event.width)
        small = width < 520 or self.winfo_height() / self._get_window_scaling() < 600
        for title, value in self.stat_cells:
            size = 19 if small else 26
            if value.cget("font").cget("size") != size:
                value.cget("font").configure(size=size)
            pad = 7 if small else 12
            title.pack_configure(padx=pad, pady=(4 if small else 9, 0))
            value.pack_configure(padx=pad, pady=(0, 4 if small else 9))

    def _build_left(self, parent):
        # ---------- 学习任务 ----------
        c1 = Card(parent, "学习任务")
        c1.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        c1.grid_columnconfigure(0, weight=0)
        c1.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(c1, text="使用模块", font=font(12), text_color=TEXT, anchor="w")\
            .grid(row=1, column=0, sticky="w", padx=(16, 8), pady=5)
        self.opt_module = ctk.CTkOptionMenu(c1, values=self._module_choices(), height=34, corner_radius=8,
                                            font=font(12), fg_color=CARD_2, button_color="#2d4566",
                                            dropdown_fg_color=CARD_2, command=self._on_module_change)
        self.opt_module.grid(row=1, column=1, sticky="ew", padx=(0, 16), pady=5)

        # 常用网站下拉：内置常用网站（数据/rules.json → <模块>.sites，可自行追加/改名/删除）+ 各模块用过的网址（自动记住，可下拉切换）
        # 仅公需课/专业课（ylxue）保留；教师教育网改为学段+年份下拉，其余模块直接填网址。
        self.site_frame = ctk.CTkFrame(c1, fg_color="transparent")
        self.site_frame.grid(row=2, column=0, columnspan=2, sticky="ew")
        self.site_frame.grid_columnconfigure(1, weight=1)
        self.site_label = ctk.CTkLabel(self.site_frame, text="常用网站", font=font(12), text_color=TEXT, anchor="w")
        self.site_label.grid(row=0, column=0, sticky="w", padx=(16, 8), pady=5)
        self.opt_site = _ChoiceMenu(self.site_frame, values=self._site_names(), height=34, corner_radius=8,
                                    font=font(12), fg_color=CARD_2, button_color="#2d4566",
                                    dropdown_fg_color=CARD_2, command=self._on_site_change)
        self.opt_site.grid(row=0, column=1, sticky="ew", padx=(0, 16), pady=5)
        # 点开下拉：每行后面带「✕」，点 ✕ 直接删掉这个常用网站（内置平台也能删，可右键恢复默认）
        self.opt_site.set_items_provider(self._site_dropdown_items, self._on_site_picked,
                                         self._on_site_delete_clicked, min_width=260)
        try:
            self.opt_site.bind("<Button-3>", self._site_menu_popup)   # 右键：添加 / 修改 / 删除 / 恢复默认常用网站
        except Exception:
            pass
        # 教师教育网：学段 + 年份（网址在下方自动显示/可编辑），放在网址框上面
        self.ql_stage_frame = ctk.CTkFrame(c1, fg_color="transparent")
        self.ql_stage_frame.grid(row=3, column=0, columnspan=2, sticky="ew")
        self.ql_stage_frame.grid_columnconfigure(1, weight=1)
        self.ql_stage_frame.grid_columnconfigure(3, weight=1)
        ctk.CTkLabel(self.ql_stage_frame, text="学段", font=font(12), text_color=TEXT, anchor="w")\
            .grid(row=0, column=0, sticky="w", padx=(16, 8), pady=5)
        self.opt_ql_stage = ctk.CTkOptionMenu(self.ql_stage_frame, values=QL_STAGE_OPTIONS, height=34,
                                              corner_radius=8, font=font(12), fg_color=CARD_2,
                                              button_color="#2d4566", dropdown_fg_color=CARD_2,
                                              command=lambda _v=None: self._on_ql_project_change())
        self.opt_ql_stage.grid(row=0, column=1, sticky="ew", padx=(0, 12), pady=5)
        ctk.CTkLabel(self.ql_stage_frame, text="年份", font=font(12), text_color=TEXT, anchor="w")\
            .grid(row=0, column=2, sticky="w", padx=(0, 8), pady=5)
        self.entry_ql_year = ctk.CTkEntry(self.ql_stage_frame, height=34, corner_radius=8, font=font(12),
                                          fg_color=CARD_2, border_width=0, placeholder_text="如 2026")
        self.entry_ql_year.grid(row=0, column=3, sticky="ew", padx=(0, 16), pady=5)
        self.entry_ql_year.bind("<FocusOut>", lambda _e=None: self._on_ql_project_change())
        self.entry_ql_year.bind("<Return>", lambda _e=None: self._on_ql_project_change())
        self.ql_stage_frame.grid_remove()

        # 淄博继续教育：学习年度（系统年份 / 所有年度 / 指定年份），放在网址框上面
        self.sdzb_year_frame = ctk.CTkFrame(c1, fg_color="transparent")
        self.sdzb_year_frame.grid(row=3, column=0, columnspan=2, sticky="ew")
        self.sdzb_year_frame.grid_columnconfigure(1, weight=1)
        self.sdzb_year_frame.grid_columnconfigure(3, weight=1)
        ctk.CTkLabel(self.sdzb_year_frame, text="学习年度", font=font(12), text_color=TEXT, anchor="w")\
            .grid(row=0, column=0, sticky="w", padx=(16, 8), pady=5)
        self.opt_sdzb_mode = ctk.CTkOptionMenu(self.sdzb_year_frame, values=SDZB_MODE_OPTIONS, height=34,
                                               corner_radius=8, font=font(12), fg_color=CARD_2,
                                               button_color="#2d4566", dropdown_fg_color=CARD_2)
        self.opt_sdzb_mode.grid(row=0, column=1, sticky="ew", padx=(0, 12), pady=5)
        self.opt_sdzb_mode.set(SDZB_MODE_AUTO)
        ctk.CTkLabel(self.sdzb_year_frame, text="年份", font=font(12), text_color=TEXT, anchor="w")\
            .grid(row=0, column=2, sticky="w", padx=(0, 8), pady=5)
        self.entry_sdzb_year = ctk.CTkEntry(self.sdzb_year_frame, height=34, corner_radius=8, font=font(12),
                                            fg_color=CARD_2, border_width=0, placeholder_text="如 2026")
        self.entry_sdzb_year.grid(row=0, column=3, sticky="ew", padx=(0, 16), pady=5)
        self.sdzb_year_frame.grid_remove()

        # 网址输入框（所有模块共用；教师教育网放在学段/年份下面）
        self.url_label = ctk.CTkLabel(c1, text="课程 / 学习中心网址（可直接粘贴）", font=font(11), text_color=MUTED, anchor="w")
        self.url_label.grid(row=4, column=0, columnspan=2, sticky="w", padx=16, pady=(4, 2))
        url_row = ctk.CTkFrame(c1, fg_color="transparent")
        url_row.grid(row=5, column=0, columnspan=2, sticky="ew", padx=16, pady=(0, 6))
        url_row.grid_columnconfigure(0, weight=1)
        self.entry_url = ctk.CTkEntry(url_row, height=38, corner_radius=8, font=font(13),
                                      placeholder_text="粘贴课程 / 学习中心 / 专题网址")
        self.entry_url.grid(row=0, column=0, sticky="ew")
        self.entry_url.bind("<FocusOut>", lambda _e=None: self._on_ql_url_typed())
        self.entry_url.bind("<Return>", lambda _e=None: self._on_ql_url_typed())
        self.btn_detect = ctk.CTkButton(url_row, text="检测研修专题", width=100, height=38, corner_radius=8,
                                        font=font(12), fg_color="#243044", hover_color="#33455e",
                                        text_color="#cbd5e1", command=self.detect_summer_topic, state="disabled")
        self.btn_detect.grid(row=0, column=1, padx=(6, 0))
        self.btn_detect.grid_remove()
        self.url_hint = ctk.CTkLabel(c1, text="", font=font(11), text_color="#7b8ca4", justify="left",
                                     anchor="w", wraplength=390)
        self.url_hint.grid(row=6, column=0, columnspan=2, sticky="w", padx=16, pady=(0, 10))
        self.ql_url_row = url_row

        # ---------- 学习设置 ----------
        c2 = Card(parent, "学习设置")
        c2.grid(row=1, column=0, sticky="ew", pady=(0, 10))
        c2.grid_columnconfigure(1, weight=1)

        self.sw_mute = ctk.CTkSwitch(c2, text="静音播放（避免声音打扰）", font=font(12), text_color=TEXT,
                                     progress_color=ACCENT)
        self.sw_mute.grid(row=1, column=0, columnspan=2, sticky="w", padx=16, pady=(6, 2))

        # 学习模式（仅公需课/专业课）：默认正常原速，可选极速
        self.mode_frame = ctk.CTkFrame(c2, fg_color="transparent")
        self.mode_frame.grid(row=2, column=0, columnspan=2, sticky="ew")
        self.mode_frame.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(self.mode_frame, text="学习模式", font=font(12), text_color=TEXT, anchor="w")\
            .grid(row=0, column=0, sticky="w", padx=(16, 8), pady=(4, 6))
        self.opt_mode = ctk.CTkOptionMenu(self.mode_frame, values=MODE_OPTIONS, height=34, corner_radius=8,
                                          font=font(12), fg_color=CARD_2, button_color="#2d4566",
                                          dropdown_fg_color=CARD_2)
        self.opt_mode.grid(row=0, column=1, sticky="ew", padx=(0, 16), pady=(4, 6))
        self.opt_mode.set(MODE_NORMAL)
        mode_hint = ctk.CTkLabel(self.mode_frame, text="正常模式按时间原速学完；极速模式直接跳到视频结尾，网站记为完成才生效，否则自动回退。",
                                 font=font(11), text_color="#7b8ca4", justify="left", anchor="w", wraplength=370)
        mode_hint.grid(row=1, column=0, columnspan=2, sticky="w", padx=16, pady=(0, 4))

        # 考试处理直接展示，不再折叠隐藏（仅公需课/专业课 + 教师教育网有考试；暑期研修、灯塔党建没有考试 → 隐藏）
        self.exam_frame = ctk.CTkFrame(c2, fg_color="transparent")
        self.exam_frame.grid(row=3, column=0, columnspan=2, sticky="ew")
        self.exam_frame.grid_columnconfigure(1, weight=1)
        self.lbl_exam = ctk.CTkLabel(self.exam_frame, text="考试处理（学完自动考）", font=font(12), text_color=TEXT, anchor="w")
        self.lbl_exam.grid(row=0, column=0, sticky="w", padx=(16, 8), pady=(4, 6))
        self.opt_exam = ctk.CTkOptionMenu(self.exam_frame, values=EXAM_OPTIONS, height=34, corner_radius=8,
                                          font=font(12), fg_color=CARD_2, button_color="#2d4566",
                                          dropdown_fg_color=CARD_2)
        self.opt_exam.grid(row=0, column=1, sticky="ew", padx=(0, 16), pady=(4, 6))

        # 教师教育网专属（借鉴山东教师网学习助手）：自动评价（5 星+评语）、学段选择
        self.ql_eval_frame = ctk.CTkFrame(self.exam_frame, fg_color="transparent")
        self.ql_eval_frame.grid(row=1, column=0, columnspan=2, sticky="ew")
        self.ql_eval_frame.grid_columnconfigure(1, weight=1)
        self.sw_ql_eval = ctk.CTkSwitch(self.ql_eval_frame, text="课程学完自动评价（5 星 + 评语）", font=font(12),
                                        text_color=TEXT, progress_color=ACCENT)
        self.sw_ql_eval.grid(row=0, column=0, columnspan=2, sticky="w", padx=16, pady=(2, 2))
        self.sw_ql_eval.deselect()
        ctk.CTkLabel(self.ql_eval_frame, text="评价语（10~100 字）", font=font(12), text_color=TEXT, anchor="w")\
            .grid(row=1, column=0, sticky="w", padx=(16, 8), pady=(2, 6))
        self.entry_eval_text = ctk.CTkEntry(self.ql_eval_frame, height=34, corner_radius=8, font=font(12),
                                            fg_color=CARD_2, border_width=0, placeholder_text="留空用默认评语")
        self.entry_eval_text.grid(row=1, column=1, sticky="ew", padx=(0, 16), pady=(2, 6))
        self.ql_eval_frame.grid_remove()

        settings_hint = ctk.CTkLabel(c2, text="设置按模块自动生效；点「开始学习」后在弹出的浏览器里手动登录。",
                                     font=font(11), text_color="#7b8ca4", justify="left", anchor="w", wraplength=390)
        settings_hint.grid(row=4, column=0, columnspan=2, sticky="w", padx=16, pady=(6, 10))

        for label in (self.url_label, self.url_hint, mode_hint, settings_hint):
            _wrap_to_parent(label)
        for option in (self.opt_module, self.opt_site, self.opt_mode, self.opt_exam, self.opt_account):
            # CTkOptionMenu 不提供 wraplength；只设置内层 Tk 标签，不改选项或回调值。
            def wrap_option(event, menu=option):
                available = event.width - int(menu._apply_widget_scaling(51))
                if available >= 60:
                    menu._text_label.configure(wraplength=available, justify="left")
            tk.Misc.bind(option, "<Configure>", wrap_option, add="+")
        self.opt_account._text_label.configure(wraplength=int(self.opt_account._apply_widget_scaling(84)))

    # ---------- 常用网站（网址下拉：内置常用平台 + 用过的网址历史） ----------
    @staticmethod
    def _same_site_url(a, b) -> bool:
        return str(a or "").strip().rstrip("/").lower() == str(b or "").strip().rstrip("/").lower()

    @staticmethod
    def _site_label(url: str) -> str:
        """网址在下拉里的显示名：域名+路径（去掉 www.），过长截断。"""
        try:
            from urllib.parse import urlparse
            p = urlparse(str(url or "").strip())
            host = (p.netloc or "").lower()
            if host.startswith("www."):
                host = host[4:]
            path = (p.path or "").rstrip("/")
            lab = host + path
            return (lab[:36] + "…") if len(lab) > 36 else (lab or str(url)[:36])
        except Exception:
            return str(url or "")[:36]

    @staticmethod
    def _unique_site_name(base: str, taken, limit: int = 24) -> str:
        """不重名的常用网站名：重名自动加「 #2」「 #3」…；名字已到长度上限时截短主干保留序号，避免死循环。"""
        base = str(base or "").strip()[:limit] or "常用网站"
        if base not in taken:
            return base
        i = 2
        while True:
            suf = f" #{i}"
            cand = base[: max(1, limit - len(suf))] + suf
            if cand not in taken:
                return cand
            i += 1

    def _builtin_sites_raw(self, mod: str = "ylxue") -> list:
        """内置常用网站原始清单（数据/rules.json → <模块>.sites）：[{"name","url"}]，不受用户修改/隐藏影响。
        公需课/专业课=昌邑、坊子；教师教育网=初中（cz2026）、小学（xx2026）。"""
        try:
            return [{"name": str(n), "url": str(u)} for n, u in rules_mod.builtin_sites(mod)]
        except Exception:
            return []

    def _site_url_map(self, mod: str = "ylxue") -> dict:
        """当前展示的内置常用网站 {显示名: 网址}：已应用用户的修改（覆盖名称/网址）与隐藏（删除）设置。"""
        st = getattr(self, "settings", None) or {}
        hidden = (st.get("site_hidden") or {}).get(mod) or []
        ovs = (st.get("site_overrides") or {}).get(mod) or []
        out = {}
        for it in self._builtin_sites_raw(mod):
            if any(self._same_site_url(it["url"], h) for h in hidden):
                continue
            name, url = it["name"], it["url"]
            for ov in ovs:
                if isinstance(ov, dict) and self._same_site_url(ov.get("original"), it["url"]):
                    name = str(ov.get("name") or "").strip() or name
                    url = str(ov.get("url") or "").strip() or url
                    break
            out[name] = url
        return out

    def _builtin_match(self, mod, url):
        """url 若对应某个内置常用网站（含被用户改过网址的），返回原始内置 {"name","url"}；否则 None。"""
        st = getattr(self, "settings", None) or {}
        ovs = (st.get("site_overrides") or {}).get(mod) or []
        for it in self._builtin_sites_raw(mod):
            if self._same_site_url(it["url"], url):
                return it
            for ov in ovs:
                if isinstance(ov, dict) and self._same_site_url(ov.get("original"), it["url"]) \
                        and self._same_site_url(ov.get("url"), url):
                    return it
        return None

    def _site_choice_map(self, mod=None, cur_url=None) -> dict:
        """当前模块的下拉选项（有序）：{显示名: 网址}。

        顺序：① 本模块的内置常用网站（公需课/专业课=昌邑、坊子…；教师教育网=初中、小学；来自 rules.json）→
        ② 自己添加的常用网站（下行「＋ 添加常用网站…」/右键添加，存在 settings["custom_sites"]）→
        ③ 本模块用过的网址（最近在前，自动记录）→ ④ 网址框里当前这个网址（还没用过也先显示出来）→
        ⑤ 末尾固定一个「＋ 添加常用网站…」入口（值为 SITE_ADD_VALUE，选中它会弹窗让你自己加）。
        用过的多个网站都会留在下拉里，随时可以切回。
        右键下拉可：添加 / 修改当前常用网站（改名、改网址）/ 删除当前常用网站 / 恢复默认常用平台。
        """
        try:
            mod = mod or self._current_module()
            out = {}
            for name, url in self._site_url_map(mod).items():
                out[name] = url
            # 自己添加的常用网站
            custom = (getattr(self, "settings", None) or {}).get("custom_sites") or {}
            for it in (config.normalize_custom_sites(custom).get(mod) or []):
                u = it.get("url") or ""
                if not u or any(self._same_site_url(u, x) for x in out.values()):
                    continue
                base = it.get("name") or self._site_label(u)
                lab, i = base, 2
                while lab in out:
                    lab = f"{base} #{i}"
                    i += 1
                out[lab] = u
            hist = ((getattr(self, "settings", None) or {}).get("url_history") or {}).get(mod) or []
            for u in hist:
                if not isinstance(u, str) or not u.strip():
                    continue
                if any(self._same_site_url(u, x) for x in out.values()):
                    continue
                base = self._site_label(u)
                lab, i = base, 2
                while lab in out:
                    lab = f"{base} #{i}"
                    i += 1
                out[lab] = u.strip()
            cur = str(cur_url or "").strip()
            if cur.lower().startswith(("http://", "https://")) and not any(self._same_site_url(cur, x) for x in out.values()):
                base = self._site_label(cur)
                lab, i = base, 2
                while lab in out:
                    lab = f"{base} #{i}"
                    i += 1
                out[lab] = cur
            out[SITE_ADD_OPTION] = SITE_ADD_VALUE   # 自己添加常用网站的入口（永远放最后）
            return out
        except Exception:
            return {}

    def _site_names(self) -> list:
        names = list(self._site_choice_map().keys())
        if len(names) > 1:
            return names
        return ["昌邑", SITE_ADD_OPTION]

    def _refresh_site_choices(self):
        try:
            cur = ""
            try:
                cur = self.entry_url.get().strip()
            except Exception:
                cur = ""
            self.opt_site.configure(values=list(self._site_choice_map(cur_url=cur).keys()))
            self._sync_site_choice(cur)
        except Exception:
            pass

    def _sync_site_choice(self, url=None):
        """让下拉显示与网址框一致的网站名（当前网址不在列表里时临时加到下拉中）。"""
        try:
            u = (url if url is not None else self.entry_url.get()).strip()
            mp = self._site_choice_map(cur_url=u)
            labels = list(mp.keys())
            self.opt_site.configure(values=labels)
            for name, su in mp.items():
                if self._same_site_url(su, u):
                    self.opt_site.set(name)
                    return
            self.opt_site.set(labels[0] if labels else "")
        except Exception:
            pass

    def _remember_url(self, mod: str, url: str):
        """把一个网址记入该模块「用过的网址」历史（最新在前、去重、限条数）。"""
        try:
            if not mod or not str(url or "").strip():
                return
            hist = config.add_url_history((self.settings or {}).get("url_history") or {}, mod, url)
            self.settings["url_history"] = hist
        except Exception:
            pass

    def _ql_project_code(self, stage=None, year=None) -> str:
        """教师教育网项目编号 = 学段 + 年份（cz2026 / gz2027 …）；无效返回空串。"""
        stg = (self.opt_ql_stage.get() if stage is None else stage) or ""
        stg = QL_STAGE_VALUES.get(stg, stg).strip().lower()
        if stg not in QL_STAGE_CODES:
            return ""
        y = (self.entry_ql_year.get() if year is None else year) or ""
        y = str(y).strip()
        if not (y.isdigit() and len(y) == 4):
            y = time.strftime("%Y")
        return f"{stg}{y}"

    def _ql_url_from_choice(self) -> str:
        code = self._ql_project_code()
        return QL_PROJECT_URL.format(code=code) if code else ""

    def _on_ql_project_change(self, _e=None):
        """学段/年份变化后立即同步网址（教师教育网网址固定，不需要手填）。"""
        if self._current_module() != "qlteacher":
            return
        url = self._ql_url_from_choice()
        if not url:
            return
        try:
            self.entry_url.delete(0, "end")
            self.entry_url.insert(0, url)
            self.settings["url_qlteacher"] = url
            self._sync_site_choice(url)
        except Exception:
            pass

    def _sync_ql_stage_from_url(self, url=None):
        """从网址（如 .../project/cz2026/...）回填学段与年份下拉。"""
        try:
            import re as _re
            u = url if url is not None else self.entry_url.get().strip()
            m = _re.search(r"/project/([a-z]{1,3})(\d{4})(?:[/?#]|$)", str(u or ""), _re.I)
            if not m:
                return
            stg, year = m.group(1).lower(), m.group(2)
            label = next((k for k, v in QL_STAGE_VALUES.items() if v == stg), None)
            if label:
                self.opt_ql_stage.set(label)
            self.entry_ql_year.delete(0, "end")
            self.entry_ql_year.insert(0, year)
        except Exception:
            pass

    def _on_ql_url_typed(self, _e=None):
        """用户在网址框输入/粘贴网址：格式匹配自动回填学段+年份；不匹配也保留该网址直接打开。"""
        if self._current_module() != "qlteacher":
            return
        try:
            url = self.entry_url.get().strip()
        except Exception:
            return
        if not url:
            return
        if not url.lower().startswith(("http://", "https://")):
            url = "https://" + url
            try:
                self.entry_url.delete(0, "end")
                self.entry_url.insert(0, url)
            except Exception:
                pass
        self.settings["url_qlteacher"] = url
        # 识别学段/年份；识别不到就保持原样，不做任何改写
        self._sync_ql_stage_from_url(url)
        self._sync_site_choice(url)

    def _on_site_change(self, choice=None):
        mod = self._current_module()
        name = choice or self.opt_site.get()
        try:
            cur = self.entry_url.get().strip()
        except Exception:
            cur = ""
        url = self._site_choice_map(mod=mod, cur_url=cur).get(name)
        if url == SITE_ADD_VALUE or name == SITE_ADD_OPTION:
            # 选中了「＋ 添加常用网站…」→ 弹出对话框自己添加（取消则恢复原来的下拉显示）
            self._add_custom_site_clicked()
            return
        if not url:
            return
        self.entry_url.delete(0, "end")
        self.entry_url.insert(0, url)
        self.settings["url_" + mod] = url
        self._sync_site_choice(url)          # 下拉显示同步成刚选中的网站名（自定义弹层不会自动改显示）
        self._append_log("info", f"已切换常用网站：{name}（{url}）")

    def _site_dropdown_items(self) -> list:
        """常用网站下拉列表项：每个网站后面都带 ✕（点 ✕ 直接删掉它）；末尾「＋ 添加常用网站…」不带 ✕。"""
        try:
            cur = self.entry_url.get().strip()
        except Exception:
            cur = ""
        out = []
        for k, v in self._site_choice_map(cur_url=cur).items():
            out.append({"label": k, "value": k, "deletable": v != SITE_ADD_VALUE})
        return out

    def _on_site_picked(self, name):
        self._on_site_change(name)

    def _on_site_delete_clicked(self, name):
        """点常用网站下拉里某项后面的 ✕：删掉这个网站（内置平台也行，删的是隐藏，可恢复默认）。"""
        try:
            cur = self.entry_url.get().strip()
        except Exception:
            cur = ""
        url = self._site_choice_map(cur_url=cur).get(name)
        if not url or url == SITE_ADD_VALUE:
            return
        self._delete_site(url, name)

    def _add_custom_site(self, name, url, select=True) -> bool:
        """自己添加一个常用网站（存到 settings["custom_sites"]，下拉里立即可选）。网址不合法返回 False。"""
        mod = self._current_module()
        url = str(url or "").strip()
        name = str(name or "").strip()[:24]
        if not url.lower().startswith(("http://", "https://")) or "." not in url:
            return False
        if not name:
            name = self._site_label(url)
        sites = config.normalize_custom_sites((getattr(self, "settings", None) or {}).get("custom_sites"))
        lst = [dict(it) for it in (sites.get(mod) or [])]
        hit = next((it for it in lst if self._same_site_url(it.get("url"), url)), None)
        if hit is not None:
            hit["name"] = name          # 已添加过同一网址 → 只更新名字
        elif not any(self._same_site_url(url, u) for u in self._site_url_map(mod).values()):
            # 名称与内置/已添加的重名时加序号，避免下拉里分不清
            names = {it.get("name") for it in lst}
            names |= set(self._site_url_map(mod).keys())
            lst.append({"name": self._unique_site_name(name, names, 24), "url": url})
        if lst:
            sites[mod] = lst[:config.MAX_CUSTOM_SITES]
            self.settings["custom_sites"] = sites
        try:
            config.save_settings(self.settings)
        except Exception:
            pass
        if select:
            self.entry_url.delete(0, "end")
            self.entry_url.insert(0, url)
            self.settings["url_" + mod] = url
            self._remember_url(mod, url)
            self._refresh_site_choices()
        return True

    def _add_custom_site_clicked(self):
        """下拉选「＋ 添加常用网站…」或右键「添加常用网站」：弹出对话框填名称+网址，自己加到下拉里。"""
        try:
            cur = self.entry_url.get().strip()
        except Exception:
            cur = ""
        init_url = cur if cur.lower().startswith(("http://", "https://")) else "https://"
        res = ui_ask_fields(
            self, "添加常用网站",
            "添加后会一直留在「常用网站」下拉里，随时可以选。",
            [{"label": "网站名称", "initial": "", "placeholder": "例如：曲阜、济南、青岛", "required": True},
             {"label": "网址", "initial": init_url, "placeholder": "https://www.example.cn/", "required": True}],
            ok_text="添加")
        if not res:
            self._sync_site_choice(cur)
            return
        name = (res[0] if len(res) > 0 else "").strip()
        url = (res[1] if len(res) > 1 else "").strip()
        if not name or not url:
            self._sync_site_choice(cur)
            return
        if not self._add_custom_site(name, url, select=True):
            ui_alert(self, "网址格式不对", "网址需要以 http:// 或 https:// 开头，例如 https://www.example.cn/", "warn")
            self._sync_site_choice(cur)
            return
        self._append_log("success", f"已添加常用网站：{name.strip()}（{url.strip()}），以后可在「常用网站」下拉直接选择")

    def _site_menu_popup(self, event=None):
        """常用网站下拉右键：添加 / 修改当前（改名、改网址）/ 删除当前 / 恢复默认常用平台（内置项也能改能删，随时可恢复）。"""
        try:
            menu = tk.Menu(self, tearoff=0, bg=CARD_2, fg=TEXT)
        except Exception:
            return
        menu.add_command(label="＋ 添加常用网站…", command=self._add_custom_site_clicked)
        menu.add_command(label="修改当前常用网站…（改名 / 改网址）", command=self._edit_current_site)
        menu.add_command(label="删除当前常用网站（自己添加的 / 用过的 / 内置的）", command=self._delete_current_site)
        menu.add_separator()
        menu.add_command(label="恢复默认常用平台（撤销修改 / 恢复删除）", command=self._reset_sites)
        try:
            if event is not None:
                menu.tk_popup(event.x_root, event.y_root)
            else:
                menu.tk_popup(self.winfo_pointerx(), self.winfo_pointery())
        except Exception:
            pass
        finally:
            try:
                menu.grab_release()
            except Exception:
                pass

    def _delete_current_site(self):
        """右键「删除当前常用网站」：删掉网址框里正在显示的这个网站（等价于点下拉里它的 ✕）。"""
        try:
            cur = self.entry_url.get().strip()
        except Exception:
            cur = ""
        if not cur:
            return False
        mp = self._site_choice_map(mod=self._current_module(), cur_url=cur)
        label = next((k for k, v in mp.items() if self._same_site_url(v, cur)), "")
        return self._delete_site(cur, label)

    def _delete_site(self, url, label="") -> bool:
        """把 url 这个网站从常用网站下拉里移除（点下拉某项后的 ✕ 就是删它）：
        自己添加的/用过的从记录里删；内置平台（昌邑/坊子等）标记为隐藏（不改规则文件，随时可
        「恢复默认常用平台」找回）；若删的正是当前在用的网址，则切回默认网址（默认平台被删/
        隐藏时切到下拉里第一个还能用的网站）。"""
        mod = self._current_module()
        cur = str(url or "").strip()
        if not cur:
            return False
        st = getattr(self, "settings", None) or {}
        changed = False
        # ① 自己添加的 / 用过的：从 custom_sites、url_history 移除
        sites = config.normalize_custom_sites(st.get("custom_sites"))
        lst = sites.get(mod) or []
        new = [it for it in lst if not self._same_site_url(it.get("url"), cur)]
        if len(new) != len(lst):
            changed = True
            if new:
                sites[mod] = new
            else:
                sites.pop(mod, None)
            st["custom_sites"] = sites
        hist = config.normalize_url_history(st.get("url_history"))
        hl = hist.get(mod) or []
        hnew = [u for u in hl if not self._same_site_url(u, cur)]
        if len(hnew) != len(hl):
            changed = True
            if hnew:
                hist[mod] = hnew
            else:
                hist.pop(mod, None)
            st["url_history"] = hist
        # ② 内置常用平台：隐藏（不删规则文件，以后可恢复），并撤销它的修改
        raw = self._builtin_match(mod, cur)
        if raw is not None:
            hidden = dict(st.get("site_hidden") or {})
            arr = [u for u in (hidden.get(mod) or []) if not self._same_site_url(u, raw["url"])]
            arr.append(raw["url"])
            hidden[mod] = arr
            st["site_hidden"] = hidden
            ovs = dict(st.get("site_overrides") or {})
            ovl = [o for o in (ovs.get(mod) or [])
                   if not (isinstance(o, dict) and self._same_site_url(o.get("original"), raw["url"]))]
            if ovl:
                ovs[mod] = ovl
            else:
                ovs.pop(mod, None)
            st["site_overrides"] = ovs
            changed = True
        if not changed:
            ui_alert(self, "无法删除", "当前网站不在常用网站下拉里，无法删除。", "info")
            return False
        self.settings = st
        dft = config.module_default_url(mod)
        hidden_now = ((st.get("site_hidden") or {}).get(mod) or []) if self._builtin_sites_raw(mod) else []
        # 默认网址就是刚删掉的网站 / 默认平台本身已被隐藏（删的是改过网址的内置项）→ 改选下拉里第一个还能用的网站
        if self._same_site_url(dft, cur) or any(self._same_site_url(dft, h) for h in hidden_now):
            opts = [u for k, u in self._site_choice_map(mod=mod, cur_url="").items() if u != SITE_ADD_VALUE]
            if opts:
                dft = opts[0]
        try:
            box = self.entry_url.get().strip()
        except Exception:
            box = ""
        box_deleted = self._same_site_url(box, cur)
        if box_deleted or not box:
            # 删的正是网址框里这个 → 切到回退后的默认网址
            self.entry_url.delete(0, "end")
            self.entry_url.insert(0, dft)
            self.settings["url_" + mod] = dft
        elif any(self._same_site_url(self.settings.get("url_" + mod), x) for x in ([cur] + hidden_now)):
            self.settings["url_" + mod] = box
        try:
            config.save_settings(self.settings)
        except Exception:
            pass
        self._refresh_site_choices()
        name = label or cur
        self._append_log("info", f"已从「常用网站」下拉移除：{name}（当前切回默认网址）" if box_deleted
                         else f"已从「常用网站」下拉移除：{name}")
        self._flash_status(f"已删除常用网站：{name}", "success")
        return True

    def _edit_current_site(self):
        """右键「修改当前常用网站…」：改名/改网址（内置常用平台、自己添加的、用过的网址都能改），保存到本机配置。"""
        mod = self._current_module()
        try:
            cur = self.entry_url.get().strip()
        except Exception:
            cur = ""
        if not cur.lower().startswith(("http://", "https://")):
            ui_alert(self, "无法修改", "请先在网址框里填好要修改的网站网址（以 http:// 或 https:// 开头）。", "info")
            return
        mp = self._site_choice_map(mod=mod, cur_url=cur)
        cur_name = next((k for k, v in mp.items() if self._same_site_url(v, cur)), "")
        if cur_name == SITE_ADD_OPTION:
            cur_name = ""
        res = ui_ask_fields(
            self, "修改常用网站",
            "改完立即生效，并保存在本机（软件更新不会覆盖）；右键下拉可随时「恢复默认常用平台」。",
            [{"label": "网站名称", "initial": cur_name, "placeholder": "例如：昌邑、坊子、济南", "required": True},
             {"label": "网址", "initial": cur, "placeholder": "https://www.example.cn/", "required": True}],
            ok_text="保存")
        if not res:
            return
        name = (res[0] if len(res) > 0 else "").strip()[:24]
        url = (res[1] if len(res) > 1 else "").strip()
        if not url.lower().startswith(("http://", "https://")) or "." not in url:
            ui_alert(self, "网址格式不对", "网址需要以 http:// 或 https:// 开头，例如 https://www.example.cn/", "warn")
            return
        self._apply_site_edit(mod, cur, name, url)

    def _apply_site_edit(self, mod, old_url, name, url):
        """保存「修改当前常用网站」：内置→写 site_overrides；自己添加的→改 custom_sites；只在历史里的→存成自定义。"""
        st = self.settings if isinstance(getattr(self, "settings", None), dict) else {}
        self.settings = st
        old_url = str(old_url or "").strip()
        url = str(url or "").strip()
        name = str(name or "").strip()[:24] or self._site_label(url)
        custom = config.normalize_custom_sites(st.get("custom_sites"))
        lst = [dict(it) for it in (custom.get(mod) or [])]
        raw = self._builtin_match(mod, old_url)
        hit_custom = next((it for it in lst if self._same_site_url(it.get("url"), old_url)), None)
        # 名称与其它常用网站重名时自动加序号，避免下拉里分不清
        taken = {it.get("name") for it in lst if it is not hit_custom}
        bmap = self._site_url_map(mod)
        if raw is not None:
            # 内置项改名：不能和其它内置网站重名（自身原名不算占用）
            self_name = next((k for k, v in bmap.items() if self._same_site_url(v, old_url)), "")
            taken |= {k for k in bmap.keys() if k != self_name}
        else:
            taken |= set(bmap.keys())
        name = self._unique_site_name(name, taken, 24)
        if hit_custom is not None:
            hit_custom["name"] = name
            hit_custom["url"] = url
            lst = [it for it in lst if it is hit_custom or not self._same_site_url(it.get("url"), url)]
            sites = dict(custom)
            if lst:
                sites[mod] = lst[:config.MAX_CUSTOM_SITES]
            else:
                sites.pop(mod, None)
            st["custom_sites"] = sites
        elif raw is not None:
            ovs = dict(st.get("site_overrides") or {})
            arr = [dict(o) for o in (ovs.get(mod) or []) if isinstance(o, dict)]
            arr = [o for o in arr if not self._same_site_url(o.get("original"), raw["url"])]
            arr.append({"original": raw["url"], "name": name, "url": url})
            ovs[mod] = arr
            st["site_overrides"] = ovs
        else:
            # 只在用过的历史里（还没进常用网站）→ 保存成一个自己添加的常用网站
            lst = [it for it in lst if not self._same_site_url(it.get("url"), url)]
            lst.append({"name": name, "url": url})
            custom[mod] = lst[:config.MAX_CUSTOM_SITES]
            st["custom_sites"] = custom
        # 用过的网址历史：旧网址移除、新网址记到最前面
        hist = config.normalize_url_history(st.get("url_history"))
        hl = [u for u in (hist.get(mod) or [])
              if not self._same_site_url(u, old_url) and not self._same_site_url(u, url)]
        hist[mod] = ([url] + hl)[:config.MAX_URL_HISTORY]
        st["url_history"] = hist
        # 当前模块正在用这个网址 → 网址框 / 配置里的当前网址一起改成新的
        cur_in_box = ""
        try:
            cur_in_box = self.entry_url.get().strip()
        except Exception:
            cur_in_box = ""
        if self._same_site_url(st.get("url_" + mod), old_url) or self._same_site_url(cur_in_box, old_url):
            st["url_" + mod] = url
            if self._same_site_url(cur_in_box, old_url):
                self.entry_url.delete(0, "end")
                self.entry_url.insert(0, url)
        try:
            config.save_settings(st)
        except Exception:
            pass
        self._refresh_site_choices()
        if mod == self._current_module():
            try:
                self._sync_site_choice(self.entry_url.get().strip())
            except Exception:
                pass
        self._append_log("success", f"已修改常用网站：{name}（{url}）")

    def _reset_sites(self):
        """右键「恢复默认常用平台」：撤销当前模块对内置常用平台的修改与删除，回到内置默认清单。"""
        mod = self._current_module()
        st = self.settings if isinstance(getattr(self, "settings", None), dict) else {}
        self.settings = st
        for key in ("site_overrides", "site_hidden"):
            d = dict(st.get(key) or {})
            if mod in d:
                d.pop(mod, None)
                st[key] = d
        try:
            config.save_settings(st)
        except Exception:
            pass
        self._refresh_site_choices()
        self._append_log("info", "已恢复默认常用平台（撤销修改 / 恢复删除的内置平台）")

    # ============================================================
    # 配置 <-> UI
    # ============================================================
    def _module_choices(self) -> list:
        return features.enabled_choices() or [config.module_label(config.MODULES[0][0])]

    def _current_module(self) -> str:
        fid = features.id_from_label(self.opt_module.get())
        if fid:
            return fid
        return config.module_key_from_label(self.opt_module.get())

    STAT_DEFS = {
        "default": [("total", "总课程数量"), ("course", "已完成课程"), ("remaining", "剩余课程"), ("quiz", "测试题")],
        "smartedu": [("recognized", "已认定学时"), ("studied", "已学习学时"), ("cap", "总学时"), ("percent", "完成进度")],
    }

    def _update_stat_tiles(self, key: str):
        """统计卡片：暑期研修按学时缺口展示；公需课/专业课、教师教育网、灯塔党建、淄博继续教育按「总课程数量 / 已完成课程 / 剩余课程 / 测试题」展示。"""
        defs = self.STAT_DEFS["smartedu"] if key == "smartedu" else self.STAT_DEFS["default"]
        self.stat_labels = {}
        for (title_l, value_l), (k, title) in zip(self.stat_cells, defs):
            try:
                title_l.configure(text=title)
                value_l.configure(text="0")
            except Exception:
                pass
            self.stat_labels[k] = value_l

    def _update_module_ui(self, key: str):
        try:
            self._update_stat_tiles(key)
        except Exception:
            pass
        # 常用网站下拉：所有模块都显示（公需课/专业课=昌邑/坊子等内置；教师教育网=初中/小学内置；其余=用过的网址）
        # 学习模式 仅公需课/专业课显示；考试处理 仅公需课/专业课 + 教师教育网显示（暑期研修、灯塔党建没有考试，隐藏）
        try:
            self.site_frame.grid()
            # 常用网站下拉：只有公需课/专业课（ylxue）显示；教师教育网用学段+年份，其余模块（含淄博继续教育）直接填网址
            if key == "ylxue":
                self.site_label.grid()
                self.opt_site.grid()
                self._refresh_site_choices()
            else:
                self.site_label.grid_remove()
                self.opt_site.grid_remove()
            if key == "ylxue":
                self.mode_frame.grid()
            else:
                self.mode_frame.grid_remove()
            if key in ("smartedu", "dangjian", "sdzb"):
                self.exam_frame.grid_remove()
            else:
                self.exam_frame.grid()
            cur_mode = ALL_EXAM_VALUES.get(self.opt_exam.get(), "auto")
            self.lbl_exam.grid_configure(columnspan=1)
            self.opt_exam.grid()
            self.opt_exam.configure(values=EXAM_OPTIONS)
            self.opt_exam.set(next((k for k, v in EXAM_VALUES.items() if v == cur_mode), EXAM_OPTIONS[0]))
            if key == "qlteacher":
                self.lbl_exam.configure(text="测试题 / 视频弹题处理")
                self.ql_eval_frame.grid()
                self.ql_stage_frame.grid()
                self.sdzb_year_frame.grid_remove()
            elif key == "sdzb":
                self.lbl_exam.configure(text="考试处理（学完自动考）")
                self.ql_eval_frame.grid_remove()
                self.ql_stage_frame.grid_remove()
                self.sdzb_year_frame.grid()
            else:
                self.lbl_exam.configure(text="考试处理（学完自动考）")
                self.ql_eval_frame.grid_remove()
                self.ql_stage_frame.grid_remove()
                self.sdzb_year_frame.grid_remove()
        except Exception:
            pass
        # 教师教育网网址框也保留（放在学段/年份下面）：粘贴正确网址自动识别学段/年份；不符合格式也按所填网址打开
        try:
            self.url_label.grid()
            self.ql_url_row.grid()
            self.url_hint.grid()
        except Exception:
            pass
        if key == "qlteacher":
            self.url_label.configure(text="教师教育网课程页网址（粘贴后自动识别学段/年份；也可用上方学段 + 年份自动生成）")
            self.url_hint.configure(text="网址格式：https://yxjc.qlteacher.com/project/<学段><年份>/lesson/learn，"
                                         "例如 cz2026（初中 2026）、gz2027（高中 2027）。粘贴正确网址会自动填好学段和年份；"
                                         "网址不符合该格式时，仍按所填网址直接打开。")
            self.btn_detect.configure(state="disabled")
            self.btn_detect.grid_remove()
        elif key == "smartedu":
            self.url_label.configure(text="暑期研修专题网址（默认 2026 年专题，换年/换期粘贴新网址）")
            self.url_hint.configure(text="默认：https://basic.smartedu.cn/training/2026jjsqpx（可点「检测研修专题」自动探测最新专题）。")
            self.btn_detect.configure(state="normal")
            self.btn_detect.grid()
        elif key == "dangjian":
            self.url_label.configure(text="灯塔党建在线班级网址（粘贴「在线班级 / 课程详情」页完整网址）")
            self.url_hint.configure(text="默认：https://dywlxy.dtdjzx.gov.cn/online-class/class-detail?id=3827054082162431247（换班级时把浏览器地址栏网址粘贴到这里）。"
                                           "点「开始学习」后在弹出的浏览器里手动登录，自动按课程顺序学习并记住进度。")
            self.btn_detect.configure(state="disabled")
            self.btn_detect.grid_remove()
        elif key == "sdzb":
            # 淄博网址固定（公需课 sdzb-gxk 先学、专业课 sdzb-zyk 后学，同一标签自动切换）：不需要输入，隐藏网址框与标签
            self.url_label.configure(text="淄博继续教育网址")
            self.url_label.grid_remove()
            self.ql_url_row.grid_remove()
            self.url_hint.configure(text="固定网址：公需课 https://sdzb-gxk.yxlearning.com/（先学）、专业课 https://sdzb-zyk.yxlearning.com/（后学，同一标签自动切换）。"
                                           "两站同一账号，需在弹出浏览器里分别手动登录一次（有滑块验证）；点「开始学习」后按年度自动学习未完成视频（1× 原速）。")
            self.btn_detect.configure(state="disabled")
            self.btn_detect.grid_remove()
        else:
            self.url_label.configure(text="公需课 / 专业课平台网址（上方下拉可切常用网站，也可直接粘贴其他地区网址）")
            self.url_hint.configure(text="用过的网站会自动记入上方下拉；下拉里选「＋ 添加常用网站…」可添加，右键「常用网站」下拉可修改（改名/改网址）/ 删除 / 恢复默认常用平台。点「开始学习」后在弹出的浏览器里手动登录一次，自动进入学习中心并开始学习。")
            self.btn_detect.configure(state="disabled")
            self.btn_detect.grid_remove()

    def _on_module_change(self, choice=None):
        old = getattr(self, "_active_module", None)
        if old and self.running and self._current_module() != old:
            # 学习任务运行中不允许切换模块（正在跑的引擎仍按原模块工作，切了界面会串数据）
            try:
                self.opt_module.set(features.title_of(old))
            except Exception:
                pass
            ui_alert(self, "请先停止学习", "学习任务正在运行，请先点「停止」并等待结束后，再切换使用模块。", "warn")
            return
        cur_url = self.entry_url.get().strip()
        if old:
            self.settings["url_" + old] = cur_url
            self._remember_url(old, cur_url)   # 用过的网址记入该模块下拉历史
        new_key = self._current_module()
        if not features.is_enabled(new_key):
            enabled = features.enabled_ids()
            if not enabled:
                return
            new_key = enabled[0]
            self.opt_module.set(features.title_of(new_key))
        if new_key != old:
            self._topic_request = None
        self._active_module = new_key
        self.settings["module"] = new_key
        url = self.settings.get("url_" + new_key) or config.module_default_url(new_key)
        if new_key == "sdzb":
            url = config.module_default_url("sdzb")   # 淄博网址固定，不用配置/输入
        self.entry_url.delete(0, "end")
        self.entry_url.insert(0, url)
        self._update_module_ui(new_key)
        self._sync_site_choice(url)
        if new_key == "qlteacher":
            self._sync_ql_stage_from_url(url)
        if not self.running:
            self._show_saved_progress_hint()

    def _ensure_ql_url(self):
        """教师教育网开始学习前：若网址与学段/年份不匹配，按学段+年份重新生成；
        若网址是自定义的非标准地址，则保留用户填写的网址直接打开。"""
        if self._current_module() != "qlteacher":
            return
        try:
            cur = self.entry_url.get().strip()
        except Exception:
            cur = ""
        code = self._ql_project_code()
        gen = QL_PROJECT_URL.format(code=code) if code else ""
        # 网址符合项目格式（.../project/<学段><年份>/...）→ 以学段+年份为准
        import re as _re
        m = _re.search(r"/project/([a-z]{1,3})(\d{4})(?:[/?#]|$)", cur, _re.I)
        if gen and m:
            if cur != gen:
                try:
                    self.entry_url.delete(0, "end")
                    self.entry_url.insert(0, gen)
                    self.settings["url_qlteacher"] = gen
                except Exception:
                    pass
            return
        # 非标准网址：不动，直接按用户填写的网址打开
        if cur:
            self.settings["url_qlteacher"] = cur

    def _apply_settings_to_ui(self):
        s = self.settings
        mod = s.get("module") if s.get("module") in config.module_keys() else "ylxue"
        if not features.is_enabled(mod):
            enabled = features.enabled_ids()
            mod = enabled[0] if enabled else mod
            s["module"] = mod
        self._active_module = mod
        self.opt_module.set(features.title_of(mod))
        url = s.get("url_" + mod) or s.get("course_url") or config.module_default_url(mod)
        if mod == "sdzb":
            url = config.module_default_url("sdzb")   # 淄博网址固定，不用配置/输入
        self.entry_url.insert(0, url)
        self._update_module_ui(mod)
        self._sync_site_choice(url)
        if mod == "qlteacher":
            self._sync_ql_stage_from_url(url)
        if s.get("mute", True):
            self.sw_mute.select()
        else:
            self.sw_mute.deselect()
        try:
            self.opt_mode.set(MODE_FAST if s.get("fast_finish") else MODE_NORMAL)
        except Exception:
            pass
        em = str(s.get("ql_exam_mode", "auto") or "auto").lower()
        em_opts, em_tbl = EXAM_OPTIONS, EXAM_VALUES
        try:
            self.opt_exam.configure(values=em_opts)
        except Exception:
            pass
        em_text = next((k for k, v in em_tbl.items() if v == em), em_opts[0])
        self.opt_exam.set(em_text)
        try:
            if s.get("ql_auto_eval", True):
                self.sw_ql_eval.select()
            else:
                self.sw_ql_eval.deselect()
            self.entry_eval_text.delete(0, "end")
            if s.get("ql_eval_text"):
                self.entry_eval_text.insert(0, str(s.get("ql_eval_text")))
            stg = str(s.get("ql_stage", "auto") or "auto")
            self.opt_ql_stage.set(next((k for k, v in QL_STAGE_VALUES.items() if v == stg), QL_STAGE_OPTIONS[0]))
            self.entry_ql_year.delete(0, "end")
            if s.get("ql_year"):
                self.entry_ql_year.insert(0, str(s.get("ql_year")))
            if mod == "qlteacher":
                self._sync_ql_stage_from_url(url)
        except Exception:
            pass
        try:
            self._apply_sdzb_year_to_ui(s)
        except Exception:
            pass
        self._show_saved_progress_hint()

    def _apply_sdzb_year_to_ui(self, s):
        """把配置里的 sdzb_year（auto / all / 2026 / 2026,2025）回填到淄博继续教育年度控件。"""
        raw = str((s or {}).get("sdzb_year") or "auto").strip().lower()
        if raw in ("all", "full", "*"):
            self.opt_sdzb_mode.set(SDZB_MODE_ALL)
            self.entry_sdzb_year.delete(0, "end")
        elif raw.isdigit() and len(raw) == 4:
            self.opt_sdzb_mode.set(SDZB_MODE_YEAR)
            self.entry_sdzb_year.delete(0, "end")
            self.entry_sdzb_year.insert(0, raw)
        elif "," in raw and all(x.strip().isdigit() and len(x.strip()) == 4 for x in raw.split(",")):
            self.opt_sdzb_mode.set(SDZB_MODE_YEAR)
            self.entry_sdzb_year.delete(0, "end")
            self.entry_sdzb_year.insert(0, raw)
        else:
            self.opt_sdzb_mode.set(SDZB_MODE_AUTO)
            self.entry_sdzb_year.delete(0, "end")

    def _sdzb_year_value(self) -> str:
        """从淄博继续教育年度控件取值：auto（系统年份）/ all（所有年度）/ 2026 或 2026,2025。"""
        try:
            mode = SDZB_MODE_VALUES.get(self.opt_sdzb_mode.get(), "auto")
            if mode == "all":
                return "all"
            if mode == "year":
                y = (self.entry_sdzb_year.get() or "").strip()
                if y and all(x.strip().isdigit() and len(x.strip()) == 4 for x in y.split(",")):
                    return ",".join(x.strip() for x in y.split(",") if x.strip())
                return "auto"
            return "auto"
        except Exception:
            return "auto"

    def _collect_settings(self):
        s = dict(self.settings)
        mod = self._current_module()
        s["module"] = mod
        url = self.entry_url.get().strip()
        s["course_url"] = url
        s["url_" + mod] = url
        s["mute"] = bool(self.sw_mute.get())
        s["fast_finish"] = (self.opt_mode.get() == MODE_FAST)   # 默认正常原速；可选极速模式
        s["ql_monitor"] = False          # 课程由用户手动选好，不再自动监测新课
        s["ql_monitor_interval"] = 0
        s["ql_exam_mode"] = ALL_EXAM_VALUES.get(self.opt_exam.get(), "auto")
        try:
            s["ql_auto_eval"] = bool(self.sw_ql_eval.get())
            s["ql_eval_text"] = self.entry_eval_text.get().strip()
            s["ql_stage"] = QL_STAGE_VALUES.get(self.opt_ql_stage.get(), "auto")
            s["ql_year"] = self.entry_ql_year.get().strip()
            if mod == "qlteacher":
                # 网址优先用输入框里的值（可能是粘贴的非标准网址）；只有空着或还是旧格式时才按学段+年份生成
                cur = url
                code = self._ql_project_code()
                gen = QL_PROJECT_URL.format(code=code) if code else ""
                import re as _re
                is_std = bool(_re.search(r"/project/[a-z]{1,3}\d{4}(?:[/?#]|$)", cur, _re.I))
                if gen and (not cur or is_std):
                    s["course_url"] = s["url_qlteacher"] = gen
                elif cur:
                    s["course_url"] = s["url_qlteacher"] = cur
        except Exception:
            pass
        if mod == "sdzb":
            # 淄博继续教育网址固定（公需课 sdzb-gxk，程序内部自动按顺序学两站），忽略输入框
            fixed = config.module_default_url("sdzb")
            s["course_url"] = s["url_sdzb"] = fixed
        try:
            s["sdzb_year"] = self._sdzb_year_value()
        except Exception:
            s["sdzb_year"] = "auto"
        try:
            s["buffer"] = float(s.get("buffer", 0.10) if s.get("buffer") is not None else 0.10)
        except Exception:
            s["buffer"] = 0.10
        # 固定项：始终自动选浏览器、手动登录、1× 原速、不自动做题
        s["browser"] = "自动选择"
        s["login_mode"] = config.LOGIN_MODES[0]
        s["playback_rate"] = 1.0
        s["auto_quiz"] = False
        s["open_browser_headless"] = False
        return s

    # ============================================================
    # 操作
    # ============================================================
    def _prepare_run_ui(self, s, module_key):
        # 本次用到的网站记入该模块「用过的网址」历史（下拉可再次选择），并落盘
        try:
            s["url_history"] = config.add_url_history(s.get("url_history") or {}, module_key, s.get("course_url") or "")
            self.settings = s
            self._sync_site_choice(s.get("course_url") or "")
        except Exception:
            self.settings = s
        try:
            config.save_settings(s)
        except Exception:
            pass
        self._sm_result = None
        self._dj_result = None
        self._stop_requested = False
        self._reset_stats()
        self._reset_progress()
        self._set_status("运行中", "info")
        self.btn_start.configure(state="disabled", text="学习中…")
        self.btn_pause.configure(state="normal", text="暂停")
        self.btn_stop.configure(state="normal")
        self.running = True
        self.paused = False
        self._append_log("info", "────────── 开始学习 ──────────")
        self._append_log("info", f"使用模块：{config.module_label(module_key)}")
        self._append_log("info", f"目标网址：{s['course_url']}")

    def start_study(self):
        if self.running or self._closing:
            return
        if isinstance(self._account_error, str) and self._account_error:
            ui_alert(self, "账号不可用", self._account_error, "warn")
            return
        s = self._collect_settings()
        mod = s.get("module") or "ylxue"
        if mod == "qlteacher":
            self._ensure_ql_url()
            s["course_url"] = s["url_qlteacher"] = self.entry_url.get().strip()
        url = s["course_url"]
        if not url:
            ui_alert(self, "缺少网址", "请先填写网址（公需课/专业课、教师教育网课程页、暑期研修专题页、灯塔党建班级页或淄博继续教育网址）。", "warn")
            return
        if not url.lower().startswith(("http://", "https://")):
            url = "https://" + url
            s["course_url"] = s["url_" + mod] = url
            self.entry_url.delete(0, "end")
            self.entry_url.insert(0, url)
        self._topic_request = None
        self.engine = self.worker_thread = None
        try:
            self._launch_study(s, mod, url)
        except Exception as exc:
            # 初始化引擎、创建线程或 start() 失败时，不会有人发送 done。
            log = getattr(self.engine, "runlog", None)
            self.engine = self.worker_thread = None
            self._on_worker_done()
            self._set_status("启动失败", "error")
            self._append_log("error", f"无法启动学习任务：{exc}")
            if log is not None:
                log.close()

    def _launch_study(self, s, mod, url):
        if mod == "smartedu":
            try:
                sm_discover.parse_train_url(url)
            except Exception as e:
                ui_alert(self, "暑期研修专题网址不正确", str(e), "warn")
                return
            self._prepare_run_ui(s, mod)
            self._start_smartedu(s)
            return
        if mod == "dangjian":
            self._prepare_run_ui(s, mod)
            self._start_dangjian(s)
            return
        # 公需课/专业课（ylxue）或教师教育网（qlteacher）：LearningEngine 按模块调用专用适配
        self._prepare_run_ui(s, mod)
        engine = LearningEngine(
            s,
            rules=rules_mod.load_rules(),
            on_log=lambda lvl, msg: self.msg_q.put(("log", lvl, msg)),
            on_status=lambda text: self.msg_q.put(("status", text)),
            on_stats=lambda counts: self.msg_q.put(("stats", counts)),
            on_progress=lambda info: self.msg_q.put(("progress", info)),
        )
        self.engine = engine

        def worker():
            loop = None
            failed = False
            try:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                loop.run_until_complete(engine.run())
            except Exception as e:
                failed = True
                self.msg_q.put(("log", "error", f"引擎异常：{type(e).__name__}: {e}"))
                self.msg_q.put(("status", "出错"))
                self._report_bug("学习异常", f"引擎异常：{type(e).__name__}: {e}", traceback.format_exc())
            finally:
                try:
                    if loop is not None:
                        loop.close()
                    if failed and getattr(engine, "runlog", None) is not None:
                        engine.runlog.close()
                except Exception:
                    pass
                self.msg_q.put(("done", failed))

        self.worker_thread = threading.Thread(target=worker, daemon=True, name="LearningWorker")
        self.worker_thread.start()

    def _start_smartedu(self, s):
        """暑期研修模块：在后台线程运行 core.smartedu.StudyEngine（同步 Playwright）。"""
        def worker():
            try:
                log_path = str(sm_paths.logs_dir() / f"smartedu_{time.strftime('%Y%m%d_%H%M%S')}.log")
                put_log = lambda lvl, msg: self.msg_q.put(("log", lvl, msg))
                meta = sm_discover.resolve_meta(s["course_url"], log=put_log)
                if self._stop_requested:
                    return
                self.msg_q.put(("log", "info", f"暑期研修专题：{meta.train_title}（{meta.short_name}），{len(meta.modules)} 个模块 / 总学时 {meta.total_cap:g}"))
                sm_settings = {"browser": "自动选择", "buffer": float(s.get("buffer", 0.10)),
                               "mute": bool(s.get("mute", True)), "train_url": s["course_url"], "log_path": log_path}
                eng = SmStudyEngine(
                    sm_settings, meta,
                    on_log=put_log,
                    on_status=lambda text: self.msg_q.put(("status", text)),
                    on_progress=lambda snap: self.msg_q.put(("progress", snap)),
                    on_finished=lambda res: self.msg_q.put(("sm_result", res)),
                )
                self.engine = eng
                if self._stop_requested:
                    return
                eng.run()
            except Exception as e:
                self.msg_q.put(("log", "error", f"暑期研修运行异常：{type(e).__name__}: {e}"))
                self.msg_q.put(("status", "出错"))
                self._report_bug("学习异常", f"暑期研修运行异常：{type(e).__name__}: {e}", traceback.format_exc())
            finally:
                self.msg_q.put(("done",))

        self.worker_thread = threading.Thread(target=worker, daemon=True, name="SmarteduWorker")
        self.worker_thread.start()

    def _start_dangjian(self, s):
        """灯塔党建模块：在后台线程运行 core.dangjian.DangjianEngine（独立引擎，独立进度文件）。"""
        def worker():
            try:
                from core.dangjian.runner import DangjianEngine
                eng = DangjianEngine(
                    url=s["course_url"],
                    on_log=lambda lvl, msg: self.msg_q.put(("log", lvl, msg)),
                    on_status=lambda text: self.msg_q.put(("status", text)),
                    on_stats=lambda counts: self.msg_q.put(("stats", counts)),
                    on_progress=lambda info: self.msg_q.put(("progress", info)),
                    on_finished=lambda res: self.msg_q.put(("dj_result", res)),
                )
                self.engine = eng
                if self._stop_requested:
                    return
                eng.run()
            except Exception as e:
                self.msg_q.put(("log", "error", f"灯塔党建运行异常：{type(e).__name__}: {e}"))
                self.msg_q.put(("status", "出错"))
                self._report_bug("学习异常", f"灯塔党建运行异常：{type(e).__name__}: {e}", traceback.format_exc())
            finally:
                self.msg_q.put(("done",))

        try:
            self.btn_pause.configure(state="disabled", text="暂停")
        except Exception:
            pass
        self.worker_thread = threading.Thread(target=worker, daemon=True, name="DangjianWorker")
        self.worker_thread.start()

    def toggle_pause(self):
        if not self.running or self._stop_requested or self.engine is None:
            return
        if not hasattr(self.engine, "set_paused"):
            self._append_log("info", "当前模块不支持暂停，可直接点「停止」（进度已保存，下次接着学）")
            return
        self.paused = not self.paused
        self.engine.set_paused(self.paused)
        if self.paused:
            self.btn_pause.configure(text="继续")
            self._set_status("已暂停", "warn")
            self._append_log("warn", "已暂停（按「继续」恢复）")
        else:
            self.btn_pause.configure(text="暂停")
            self._set_status("运行中", "info")
            self._append_log("info", "继续学习")

    def stop_study(self):
        if not self.running:
            return
        self._stop_requested = True
        eng = self.engine
        if eng is not None:
            eng.request_stop()
            if self.paused and hasattr(eng, "set_paused"):
                eng.set_paused(False)
        self.paused = False
        self.btn_pause.configure(state="disabled", text="暂停")
        self.btn_stop.configure(state="disabled", text="停止中…")
        self._set_status("正在停止…", "warn")
        self._append_log("warn", "正在停止，请稍候…")

    def reset_default_url(self):
        """一键恢复当前模块的默认网址（昌邑 / 教师教育网示例 / 研修专题）。"""
        key = self._current_module()
        self.entry_url.delete(0, "end")
        self.entry_url.insert(0, config.module_default_url(key))
        self._sync_site_choice()

    def detect_summer_topic(self):
        """暑期研修：按年度规律探测最新专题并填入网址框。"""
        if self.running:
            ui_alert(self, "请先停止学习", "正在运行学习任务，请先停止后再检测最新专题。", "info")
            return
        if self._current_module() != "smartedu":
            self.opt_module.set(config.module_label("smartedu"))
            self._on_module_change()
        if self._current_module() != "smartedu":
            return
        request = self._topic_request = object()
        original_url = self.entry_url.get()
        self._append_log("info", "开始检测最新暑期研修专题（按年度规律探测并刷新课程/视频清单）…")

        def job():
            try:
                found = sm_discover.find_latest_training(log=lambda lvl, msg: self.msg_q.put(("log", lvl, msg)))
                if not found:
                    self.msg_q.put(("log", "warn", "未探测到可用专题，请把今年研修专题主页网址粘贴到网址框。"))
                    return
                url = found[0] if isinstance(found, (tuple, list)) else str(found)
                self.msg_q.put(("set_url", url, "smartedu", request, original_url))
                self.msg_q.put(("log", "success", f"检测到最新专题：{url}"))
            except Exception as e:
                self.msg_q.put(("log", "error", f"检测最新专题失败：{type(e).__name__}: {e}"))

        threading.Thread(target=job, daemon=True, name="DetectWorker").start()

    # ============================================================
    # 多账号：下拉切换 / 新建 / 重命名 / 删除（切换不删除原账号任何数据）
    # ============================================================
    def _account_names(self) -> list:
        try:
            names = [a.get("name") or a.get("id") for a in account_mod.list_accounts()]
        except Exception:
            names = []
        return names or [paths.DEFAULT_ACCOUNT_NAME]

    def _refresh_account_menu(self):
        try:
            names = self._account_names()
            self.opt_account.configure(values=names)
            cur = account_mod.current_account()
            self.opt_account.set(cur.get("name") or paths.DEFAULT_ACCOUNT_NAME)
        except Exception:
            pass

    def _account_dropdown_items(self) -> list:
        """账号下拉列表项：每个账号后面带 ✕（点 ✕ 直接删掉这个账号；默认账号保存本机原始数据，不能删，不带 ✕）。"""
        out = []
        try:
            cur_id = account_mod.current_id()
            accs = account_mod.list_accounts()
        except Exception:
            cur_id, accs = paths.DEFAULT_ACCOUNT_ID, []
        for a in accs:
            is_def = (a.get("id") == paths.DEFAULT_ACCOUNT_ID)
            is_cur = (a.get("id") == cur_id)
            name = a.get("name") or a.get("id") or ""
            mark = "● " if is_cur else "    "
            label = f"{mark}{name}" + ("（默认）" if is_def else "")
            out.append({"label": label, "value": a.get("id") or name, "deletable": not is_def, "id": a.get("id")})
        return out

    def _account_by_name(self, name: str) -> dict:
        """按账号 id 或账号名找账号（下拉项的值传的是 id，按 id 找不会因重名认错账号）。"""
        key = str(name or "")
        accs = account_mod.list_accounts()
        for a in accs:
            if (a.get("id") or "") == key:
                return a
        for a in accs:
            if (a.get("name") or "") == key:
                return a
        return {}

    def _on_account_delete_clicked(self, name):
        """点账号下拉里某项后面的 ✕：直接删掉这个账号（不弹确认框，删完底部提示）。"""
        acc = self._account_by_name(name)
        if acc:
            self._delete_account(acc)

    def _account_id_by_name(self, name: str) -> str:
        acc = self._account_by_name(name)
        return (acc.get("id") or "") if acc else ""

    def _apply_account_switched(self, acc: dict, closed: int = 0):
        """切换账号后刷新界面：统计与进度条改为显示当前账号自己的数据。"""
        tip = f"（已关闭上一个账号的 {closed} 个自动化浏览器进程）" if closed else ""
        self._topic_request = None
        self._reset_stats()
        self._reset_progress()
        self._show_saved_progress_hint()
        self._flash_status(f"当前账号：{acc.get('name') or ''}", "info")
        self._append_log("success", f"已切换到账号《{acc.get('name') or ''}》{tip}；该账号有自己的登录状态与学习进度，其他账号的数据原样保留。")

    def _on_account_change(self, choice=None):
        name = choice or (self.opt_account.get() if hasattr(self, "opt_account") else "")
        if self.running:
            self._refresh_account_menu()
            ui_alert(self, "请先停止学习", "学习任务正在运行，请先点「停止」并等待结束后，再切换账号。", "warn")
            return
        uid = self._account_id_by_name(name)
        if not uid or uid == account_mod.current_id():
            self._refresh_account_menu()
            return
        try:
            res = account_mod.switch_to(uid)
        except Exception as e:
            self._refresh_account_menu()
            ui_alert(self, "切换账号失败", str(e), "error")
            return
        if not res.get("ok"):
            self._refresh_account_menu()
            ui_alert(self, "切换账号失败", str(res.get("error") or "未知错误"), "error")
            return
        self._refresh_account_menu()
        self._apply_account_switched(res.get("account") or {}, int(res.get("closed") or 0))

    def _next_account_name(self) -> str:
        """一键新建账号时自动起名：账号2、账号3…（取第一个没被占用的；右键「账号」下拉可重命名）。"""
        try:
            names = {str(a.get("name") or "") for a in account_mod.list_accounts()}
        except Exception:
            names = set()
        i = 2
        while f"账号{i}" in names:
            i += 1
        return f"账号{i}"

    def new_account_clicked(self):
        """点「＋新账号」直接新建并切换：不弹窗填名字、不用点确认（要改名右键「账号」下拉→重命名）。"""
        if self.running:
            ui_alert(self, "请先停止学习", "学习任务正在运行，请先点「停止」并等待结束后，再新建账号。", "warn")
            return
        name = self._next_account_name()
        try:
            acc = account_mod.create_account(name, switch=True)
        except Exception as e:
            self._append_log("error", f"新建账号失败：{type(e).__name__}: {e}")
            ui_alert(self, "新建账号失败", str(e), "error")
            return
        show = (acc or {}).get("name") or name
        self._refresh_account_menu()
        self._apply_account_switched(acc or {})
        self._append_log("success", f"已新建并切换到账号《{show}》：点「开始学习」后在浏览器里用这个号登录即可；"
                                    "原账号的登录状态与进度都还在（右键「账号」下拉可重命名/删除）。")
        self._flash_status(f"已新建并切换到：{show}", "success")

    def _account_menu_popup(self, event=None):
        """账号下拉右键：重命名当前账号 / 删除当前账号（默认账号不可删除）。"""
        try:
            menu = tk.Menu(self, tearoff=0, bg=CARD_2, fg=TEXT)
        except Exception:
            return
        cur = account_mod.current_account()
        is_default = (cur.get("id") == paths.DEFAULT_ACCOUNT_ID)
        menu.add_command(label=f"当前账号：{cur.get('name')}", state="disabled")
        menu.add_separator()
        menu.add_command(label="重命名当前账号…", command=lambda: self._rename_current_account(cur))
        menu.add_command(label="删除当前账号（删除该账号的登录状态与进度）",
                         state="disabled" if is_default else "normal",
                         command=lambda: self._delete_current_account(cur))
        try:
            menu.tk_popup(event.x_root, event.y_root) if event is not None else menu.tk_popup(
                self.winfo_pointerx(), self.winfo_pointery())
        except Exception:
            pass
        finally:
            try:
                menu.grab_release()
            except Exception:
                pass

    def _rename_current_account(self, cur: dict):
        if self.running:
            ui_alert(self, "请先停止学习", "学习任务正在运行，请先停止后再重命名账号。", "warn")
            return
        name = ui_ask(self, "重命名账号", f"给账号《{cur.get('name')}》换个名字：",
                      initial=cur.get("name") or "", placeholder="新的账号名字", ok_text="保存")
        if name is None:
            return
        name = name.strip()
        if not name:
            return
        try:
            ok = account_mod.rename_account(cur.get("id") or "", name)
        except Exception as e:
            ok = False
            self._append_log("error", f"重命名失败：{e}")
        if ok:
            try:
                real = account_mod.current_account().get("name") or name
            except Exception:
                real = name
            self._refresh_account_menu()
            if real != name:
                self._append_log("info", f"名字《{name}》已存在，已自动改成《{real}》")
            self._flash_status(f"已重命名为：{real}", "success")
            self._append_log("success", f"账号已重命名为《{real}》")
        else:
            ui_alert(self, "重命名失败", "账号不存在或名字无法保存，请稍后再试。", "warn")

    def _delete_account(self, cur: dict, confirm: bool = False) -> bool:
        """删除一个账号（非默认账号）：下拉里点 ✕ 直接删（confirm=False）；右键菜单里确认后删（confirm=True）。"""
        cur = dict(cur or {})
        if self.running:
            ui_alert(self, "请先停止学习", "学习任务正在运行，请先停止后再删除账号。", "warn")
            return False
        if cur.get("id") == paths.DEFAULT_ACCOUNT_ID:
            ui_alert(self, "不可删除", "默认账号不能删除（它保存着本机原始数据）。", "info")
            return False
        name = cur.get("name") or ""
        if confirm and not ui_confirm(
            self, "删除账号",
            f"确定删除账号《{name}》吗？\n\n"
            "将删除该账号自己的登录状态与本地学习进度（不影响平台上的学习记录），\n"
            "其他账号（含默认账号）的数据不受影响。\n删除后不可恢复。",
            ok_text="删除账号", danger=True, level="warn",
        ):
            return False
        was_current = (cur.get("id") == account_mod.current_id())
        try:
            res = account_mod.remove_account(cur.get("id") or "")
        except Exception as e:
            res = {"ok": False, "errors": [str(e)]}
        if not res.get("ok"):
            detail = "；".join(str(x) for x in (res.get("errors") or []))
            self._append_log("error", f"删除账号未完成：{detail}")
            ui_alert(self, "删除账号失败", detail[:800] or "未知错误", "error")
            self._refresh_account_menu()
            return False
        self._refresh_account_menu()
        if was_current:
            acc = account_mod.current_account()
            self._apply_account_switched(acc)
            self._append_log("success", f"账号《{name}》已删除，当前为账号《{acc.get('name')}》")
        else:
            self._append_log("success", f"账号《{name}》已删除（其他账号不受影响）")
        self._flash_status(f"已删除账号：{name}", "success")
        return True

    def _delete_current_account(self, cur: dict):
        """右键「删除当前账号」：弹确认框后删除。"""
        self._delete_account(cur, confirm=True)

    # ============================================================
    # 检查更新 / 更新包
    # ============================================================
    def _open_url(self, url: str):
        """点头部「项目地址」网址小标签：用系统默认浏览器打开该网页（失败时退回复制网址并提示）。"""
        url = str(url or "").strip()
        if not url:
            return False
        opened = False
        try:
            opened = bool(webbrowser.open(url, new=2))
        except Exception:
            opened = False
        if not opened and hasattr(os, "startfile"):
            try:
                os.startfile(url)
                opened = True
            except Exception:
                opened = False
        if opened:
            try:
                self._append_log("info", f"已在默认浏览器打开网址：{url}")
            except Exception:
                pass
            self._flash_status("已打开网页", "info")
        elif _copy_text(self, url):
            self._flash_status("打开网页失败，网址已复制到剪贴板", "warn")
        else:
            self._flash_status("打开网页失败，请手动访问网址", "warn")
        return opened

    def _copy_repo_url(self):
        """复制项目地址到剪贴板（保留兼容；界面上的网址标签点击已改为打开网页）。"""
        try:
            self.clipboard_clear()
            self.clipboard_append(APP_REPO_URL)
            self._append_log("info", f"项目地址已复制到剪贴板：{APP_REPO_URL}")
            self._flash_status("项目地址已复制", "info")
        except Exception:
            pass

    def _copy_text_part(self, text: str):
        """点头部「邮箱」小标签：只复制邮箱本身（不带前面的说明文字），底部弹提示、不动状态徽章。"""
        text = str(text or "").strip()
        if not text:
            return False
        if not _copy_text(self, text):
            return False
        if "@" in text and "://" not in text:
            self._flash_status(f"已复制邮箱：{text}", "info")
        else:
            self._flash_status("已复制到剪贴板", "info")
        return True

    def open_update_dialog(self):
        """公开版仅支持手动升级：不联网检查、不后台下载安装更新。"""
        ui_alert(self, "检查更新", APP_UPDATE_NOTICE, "info")

    def clear_log(self):
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")

    # ============================================================
    # 队列 / 状态刷新
    # ============================================================
    def _poll_queue(self):
        self._poll_after_id = None
        if self._closing:
            return
        try:
            for _ in range(120):
                kind = None
                item = self.msg_q.get_nowait()
                kind = item[0]
                if kind == "log":
                    self._append_log(item[1], item[2])
                elif kind == "status":
                    self._handle_status(item[1])
                elif kind == "stats":
                    self._update_stats(item[1])
                elif kind == "progress":
                    self._handle_progress(item[1])
                elif kind == "sm_result":
                    self._sm_result = item[1]
                elif kind == "dj_result":
                    self._dj_result = item[1]
                elif kind == "set_url":
                    if (len(item) == 5 and item[1] and not self.running and item[3] is self._topic_request
                            and self._current_module() == item[2] and self.entry_url.get() == item[4]):
                        self._topic_request = None
                        self.entry_url.delete(0, "end")
                        self.entry_url.insert(0, item[1])
                        try:
                            self._sync_site_choice(item[1])
                        except Exception:
                            pass
                elif kind == "done":
                    try:
                        if len(item) > 1 and item[1]:
                            self.engine = None  # 不能用上次的已完成状态覆盖本次启动错误。
                        self._on_worker_done()
                    finally:
                        if self._exit_pending:
                            self._exit_pending = False
                            self.running = False
                            self._on_close()
                    if self._closing:
                        return
        except queue.Empty:
            pass
        except Exception as exc:
            try:
                self._append_log("warn", f"界面消息 {kind} 处理异常：{exc}。")
            except Exception:
                traceback.print_exc()
        if not self._closing:
            try:
                self._poll_after_id = self.after(100, self._poll_queue)
            except Exception:
                self._poll_after_id = None

    def destroy(self):
        self._closing = True
        _cancel_after(self, "_poll_after_id", "_toast_after_id")
        # 清理由根窗口/子窗口和 CustomTkinter 控件注册的未跟踪回调，避免销毁后 Tcl bgerror。
        _cancel_all_pending_after(self)
        super().destroy()

    def _set_progress(self, percent, note=None, done=False):
        """只有明确的完成消息才显示绿色 100%，不把四舍五入当作完成。"""
        try:
            p = float(percent)
        except (ValueError, TypeError, OverflowError):
            return
        if not math.isfinite(p):
            return
        finished = done is True
        p = 100.0 if finished else max(0.0, min(99.0, p))
        try:
            self.study_bar.configure(mode="determinate",
                                     progress_color=(GREEN if finished else ACCENT))
            self.study_bar.set(p / 100.0)
            self.study_pct.configure(text=f"{p:.0f}%", text_color=(GREEN if finished else ACCENT))
            if note is not None:
                self.study_note.configure(text=str(note))
        except Exception:
            pass

    def _reset_progress(self):
        self._set_progress(0, "尚未开始 · 点「开始学习」后，每推进/完成一个学习进度都会更新", done=False)

    def _partial_desc(self, partial) -> str:
        try:
            if not isinstance(partial, dict) or not partial:
                return ""
            pos = float(partial.get("pos") or 0)
            total = float(partial.get("total") or 0)
            label = str(partial.get("label") or "")
            if partial.get("kind") == "video":
                if total > 0 and pos >= total * 0.98:
                    desc = f"已看完（{fmt_duration(pos)}）"
                else:
                    desc = f"看到 {fmt_duration(pos)}" + (f" / 共 {fmt_duration(total)}" if total > 0 else "")
            else:
                desc = f"{fmt_duration(pos)} / {fmt_duration(total)}" if total > 0 else fmt_duration(pos)
            return (f"《{label[:28]}》" if label else "") + desc
        except Exception:
            return ""

    def _show_saved_progress_hint(self):
        """重新打开软件 / 切换模块时：把总体进度条恢复到上次保存的位置，并提示上次学到哪（断点续学）。
        突然关软件、断电、断网都不会让进度"没了"：本地有断点备份，平台也有学习记录。"""
        try:
            url = (self.entry_url.get() or "").strip()
        except Exception:
            url = ""
        if not url:
            return
        # 淄博继续教育模块：用自己的进度文件（按账号目录隔离）回显统计与进度条
        try:
            if self._current_module() == "sdzb":
                from core.sdzb import logic as sdzb_logic
                st = sdzb_logic.load_state()
                vids = st.get("videos") or {}
                done_n = sum(1 for v in vids.values() if isinstance(v, dict) and v.get("done"))
                if not vids:
                    return
                self._update_stats({"total": len(vids), "course": done_n,
                                    "remaining": max(0, len(vids) - done_n), "quiz": 0})
                pct = round(done_n / len(vids) * 100.0, 2) if vids else 0.0
                note = f"淄博继续教育 · 上次记录已完成 {done_n}/{len(vids)} 个视频（以平台进度为准）"
                self._set_progress(100 if vids and done_n >= len(vids) else max(0.0, min(99.0, pct)), note,
                                   done=bool(vids) and done_n >= len(vids))
                return
        except Exception:
            pass
        # 灯塔党建模块：用自己的进度文件（按账号目录隔离）回显统计与进度条
        try:
            if self._current_module() == "dangjian":
                from core.dangjian import progress as dj_progress
                h = dj_progress.hint(url)
                if not h:
                    return
                d = dj_progress.read_json_file(dj_progress.progress_file_for_url(url)) or {}
                self._update_stats(dj_progress.stats_of(d))
                note = (h.get("note") or "") + (" · 点「开始学习」会读取平台总进度，从断点接着学" if not h.get("done") else " · 全部课程已完成")
                if h.get("done"):
                    self._set_progress(100, note, done=True)
                else:
                    self._set_progress(max(0.0, min(99.0, float(h.get("percent") or 0))), note, done=False)
                return
        except Exception:
            pass
        try:
            from core.progress import ProgressStore
            st = ProgressStore(url)
            lp = st.last_progress() or {}
            partial = st.last_partial() or {}
            interrupted = bool(getattr(st, "interrupted", False))
        except Exception:
            return
        try:
            if not lp and not partial:
                return
            pct = float(lp.get("percent") or 0)
            if not math.isfinite(pct):
                pct = 0.0
            done = lp.get("done") is True
            detail = str(lp.get("detail") or "")
            parts = []
            if detail:
                parts.append(f"上次进度 {detail}")
            pdesc = self._partial_desc(partial)
            if pdesc:
                parts.append(f"上次学到 {pdesc}")
            if interrupted:
                parts.append("上次为异常中断（进度已保存，点「开始学习」自动从断点接着学）")
            else:
                parts.append("点「开始学习」会读取平台总进度，从断点接着学")
            note = " · ".join(parts)
            if done and pct >= 99.5:
                self._set_progress(100, note, done=True)
            else:
                self._set_progress(max(0.0, min(99.0, pct)), note, done=False)
        except Exception:
            pass

    def _handle_progress(self, snap):
        # 1) 引擎/站点模块上报的进度字典：{"percent", "detail", "done"}
        if isinstance(snap, dict):
            try:
                self._set_progress(snap.get("percent", 0), snap.get("detail") or "", done=snap.get("done") is True)
            except Exception:
                pass
            return
        # 2) 暑期研修 Snapshot 对象：按已认定学时/总学时折算进度
        try:
            rec = float(getattr(snap, "overall_recognized", 0) or 0)
            cap = float(getattr(snap, "overall_cap", 0) or 0)
            studied = float(getattr(snap, "overall_studied", 0) or 0)
            if not all(math.isfinite(v) and v >= 0 for v in (rec, cap, studied)) or cap <= 0:
                return
            complete = getattr(snap, "complete", False) is True
            pct = 100.0 if complete else min(99.0, rec / cap * 100.0)
            self._set_status(f"学习中 · 已认定 {rec:.2f}/{cap:g} 学时", "info")
            vals = {
                "recognized": f"{rec:.2f}",
                "studied": f"{studied:.2f}",
                "cap": f"{cap:g}",
                "percent": f"{pct:.0f}%",
            }
            for k, text in vals.items():
                w = self.stat_labels.get(k)
                if w is not None:
                    w.configure(text=text)
            note = (f"已认定 {rec:.2f}/{cap:g} 学时（已学习 {studied:.2f}）"
                    + (" · 全部认定完成" if complete else ""))
            self._set_progress(pct, note, done=complete)
            try:
                from core.progress import ProgressStore
                url = (self.entry_url.get() or "").strip()
                if url:
                    ProgressStore(url).set_last_progress(pct, note, complete, min_interval=8.0, min_delta=1.0)
            except Exception:
                pass
        except Exception:
            pass

    def _handle_status(self, text):
        # 引擎因平台冲突主动暂停时，与手动暂停共用同一个继续按钮。
        if (text == "已暂停" and self.running and not self._stop_requested
                and not self.paused and getattr(self.engine, "pause_event", None) is not None
                and self.engine.pause_event.is_set()):
            self.paused = True
            self.btn_pause.configure(text="继续")
        color = "info"
        if text in ("已完成",):
            color = "success"
        elif text.startswith(("等待", "已暂停", "正在停止", "部分完成")) or text == "等待中":
            color = "warn"
        elif text in ("出错",):
            color = "error"
        elif text in ("运行中",) or text.startswith("学习中"):
            color = "info"
        self._set_status(text, color)

    def _on_worker_done(self):
        self.running = False
        self.paused = False
        self.btn_start.configure(state="normal", text="▶  开始学习")
        self.btn_pause.configure(state="disabled", text="暂停")
        self.btn_stop.configure(state="disabled", text="停止")
        eng = self.engine
        if self._stop_requested and not self._sm_result and not self._dj_result:
            self._set_status("已停止", "muted")
        elif eng is not None and hasattr(eng, "store"):
            st = eng.store.data.get("status")
            if st == "completed":
                self._set_status("已完成", "success")
                self._set_progress(100, "全部学习任务已完成", done=True)
            elif st == "paused":
                self._set_status("已停止", "muted")
            elif st == "error":
                self._set_status("出错", "error")
        elif self._sm_result:
            res = self._sm_result
            if res == "completed":
                self._set_status("已完成", "success")
                self._set_progress(100, "全部学习任务已完成", done=True)
                self._append_log("success", "暑期研修学时已全部认定完成")
            elif res == "stopped":
                self._set_status("已停止", "muted")
            elif res == "partial":
                self._set_status("部分完成", "warn")
                self._append_log("warn", "部分模块未能自动完成，请查看日志")
            elif res == "error":
                self._set_status("出错", "error")
        elif self._dj_result:
            res = self._dj_result
            if res == "completed":
                self._set_status("已完成", "success")
                self._set_progress(100, "全部学习任务已完成", done=True)
                self._append_log("success", "灯塔党建课程已全部学完")
            elif res == "stopped":
                self._set_status("已停止", "muted")
            elif res == "partial":
                self._set_status("部分完成", "warn")
                self._append_log("warn", "灯塔党建还有课程未学完，进度已保存，下次接着学")
            elif res == "error":
                self._set_status("出错", "error")
            elif res == "idle":
                self._set_status("空闲", "muted")
        elif self._stop_requested:
            self._set_status("已停止", "muted")
        self._append_log("info", "────────── 本次运行结束 ──────────")
        self.engine = None
        self._sm_result = None
        self._dj_result = None

    def _set_status(self, text, tone="muted"):
        colors = {
            "info": ("#1d4ed8", "#ffffff"),
            "success": ("#15803d", "#ffffff"),
            "warn": ("#b45309", "#ffffff"),
            "error": ("#b91c1c", "#ffffff"),
            "muted": ("#243044", "#cbd5e1"),
        }
        bg, fg = colors.get(tone, colors["muted"])
        self._fit_status(str(text), fg_color=bg, text_color=fg)

    def _fit_status(self, text, **colors):
        badge = self.status_badge
        need = badge.cget("font").measure(text) + 38
        width = min(self._status_limit, max(120, need))
        badge.configure(text=text, width=width, wraplength=width - 36, **colors)

    def _flash_status(self, text, tone="info", ms=1600):
        """短暂浮层提示（复制成功等）：不动顶部状态徽章（空闲/运行中/已完成…保持原样），
        在窗口底部浮出一个小提示，过一会儿自动消失。"""
        _toast_show(self, text, TOAST_COLORS.get(tone, "#1d4ed8"), -16, ms)

    def _hide_toast(self):
        _toast_hide(self)

    def _append_log(self, level, msg):
        try:
            ts = time.strftime("%H:%M:%S")
            self.log_text.configure(state="normal")
            self.log_text.insert("end", f"[{ts}] ", "time")
            tag = level if level in ("info", "success", "warn", "error") else "info"
            prefix = {"info": "", "success": "✔ ", "warn": "⚠ ", "error": "✖ "}.get(tag, "")
            self.log_text.insert("end", prefix + str(msg) + "\n", tag)
            self.log_text.see("end")
            self.log_text.configure(state="disabled")
        except Exception:
            pass

    def _reset_stats(self):
        for v in self.stat_labels.values():
            try:
                v.configure(text="0")
            except Exception:
                pass

    def _update_stats(self, counts):
        """更新统计卡：总课程数量 / 已完成课程 / 剩余课程 / 测试题（暑期研修为学时 4 项）。
        兼容只上报 video/quiz/course 的旧引擎：总数按 视频+课程+测验 推算，剩余自动算。"""
        counts = dict(counts or {})
        for k, w in self.stat_labels.items():
            try:
                if k == "total":
                    if counts.get("total") is not None:
                        val = int(counts.get("total") or 0)
                    else:
                        val = (int(counts.get("video", 0) or 0) + int(counts.get("course", 0) or 0)
                               + int(counts.get("quiz", 0) or 0))
                elif k == "remaining":
                    if counts.get("remaining") is not None:
                        val = int(counts.get("remaining") or 0)
                    else:
                        if counts.get("total") is not None:
                            total = int(counts.get("total") or 0)
                        else:
                            total = (int(counts.get("video", 0) or 0) + int(counts.get("course", 0) or 0)
                                     + int(counts.get("quiz", 0) or 0))
                        course = int(counts.get("course", 0) or 0)
                        val = max(0, total - course)
                else:
                    v = counts.get(k, 0)
                    if isinstance(v, str):
                        val = v
                    else:
                        val = int(v or 0)
                w.configure(text=str(val))
            except Exception:
                pass

    def _exit_wait_notice(self):
        self._exit_timeout_id = None
        if self._exit_pending and self.running and not self._closing:
            self._set_status("正在等待任务结束", "warn")
            self._append_log("warn", "停止已超过 20 秒，仍在等待任务收尾。如浏览器没有响应，请手动关闭本次学习窗口。任务结束后软件会自动退出。")

    def _on_close(self):
        if self._closing or self._exit_pending is True:
            return
        if self.running:
            if not ui_confirm(self, "退出确认", "学习任务正在运行，确定要停止并退出吗？", ok_text="停止并退出", danger=True):
                return
            # 确认框会处理其它消息；期间任务可能已结束。
            if self._closing:
                return
            if self.running:
                self.stop_study()
                self._exit_pending = True
                self._exit_timeout_id = self.after(20000, self._exit_wait_notice)
                return  # 保持队列运行，等 worker 在资源清理后发送 done。
        self._closing = True
        _cancel_after(self, "_exit_timeout_id")
        try:
            config.save_settings(self._collect_settings())
        except Exception as exc:
            self._append_log("warn", f"退出时未能保存设置：{exc}")
        try:
            self.destroy()
        except Exception:
            pass


def main():
    app = App()
    app.mainloop()


if __name__ == "__main__":
    main()

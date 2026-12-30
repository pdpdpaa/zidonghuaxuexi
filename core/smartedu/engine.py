# -*- coding: utf-8 -*-
"""自动学习引擎（Playwright + 系统 Edge/Chrome 持久化资料）。

原生网页学习模式（不模拟页面隐藏、不强制倍速、不跳播、不主动暂停截断）：
1. 启动浏览器并打开培训主页；未登录时等待用户在浏览器中手动登录（含勾选协议、滑块验证），程序只检测登录态；
2. 从培训主页捕获 courses_period 接口（失败则解析卡片文字）得到各课程已学习学时；
3. 进入学习页后只在首次挂载时启动网页自身播放器（1.0x 静音，之后完全由网页自己播放计时），
   程序只观察网页原生进度；页面暂停、提示异常/多窗口冲突、进度长时间不变时暂停等人工处理；
4. 学习过程中定期用平台进度接口核对学时（不刷新/不打断播放页），视频播完再回培训主页核对；
   某模块学时已认定达标或全部模块完成即停止，否则继续同模块的下一个视频，直到 5 个模块全部认定。
"""
import json
import re
import socket
import threading
import time
import traceback
from datetime import datetime
from urllib.parse import quote, urlparse

from . import progress as progress_mod
from .meta import Meta, Course, Resource, course_by_id, load_meta
from . import paths
from . import state as state_mod

# 平台视频插件每秒检测实际播放速率，超过 1.2x 会强制暂停并重置为 1x
# （提示“系统检测到倍速播放，已自动暂停学习”），所以固定按 1.0x 正常速度播放。
PLAY_RATE = 1.0

# ---------- 断网检测（突然断网时等待恢复，而不是报错退出/跳过视频） ----------
_NET_ERR_HINTS = (
    "err_internet_disconnected", "err_name_not_resolved", "err_name_resolution_failed",
    "err_connection", "err_network", "err_timed_out", "err_proxy", "err_address_unreachable",
    "err_socket", "err_empty_response", "net::err", "getaddrinfo", "enotfound",
    "econnrefused", "econnreset", "etimedout", "ehostunreach", "networkerror",
    "failed to fetch", "socket hang up", "目标计算机积极拒绝",
)


def is_net_error(err) -> bool:
    try:
        s = str(err or "").lower()
    except Exception:
        return False
    return any(h in s for h in _NET_ERR_HINTS)


def network_online(url: str = "", timeout: float = 3.0) -> bool:
    """能否联网：先探测目标网站，再探测公共 DNS / 百度（任一可连即在线）。"""
    hosts = []
    try:
        h = urlparse(url or "").hostname
        if h:
            hosts += [(h, 443), (h, 80)]
    except Exception:
        pass
    hosts += [("223.5.5.5", 443), ("119.29.29.29", 443), ("www.baidu.com", 443)]
    for h, port in hosts:
        try:
            s = socket.create_connection((h, port), timeout=timeout)
            try:
                s.close()
            except Exception:
                pass
            return True
        except Exception:
            continue
    return False

# ============================================================
# 注入 JS
# ============================================================

LOGIN_CHECK_JS = r"""
() => {
  const vis = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    const s = getComputedStyle(el);
    return !(s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity || '1') === 0);
  };
  const u = location.href || '';
  const host = location.hostname || '';
  const basic = /(^|\.)smartedu\.cn$/i.test(host);
  if (!basic) return { logged_in: false, url: u, reason: 'not_basic' };
  if (/\/login|\/sso|passport|\/signin/i.test(u)) return { logged_in: false, url: u, reason: 'login_page' };
  const els = Array.from(document.querySelectorAll('a, button, div, span'));
  let loginVisible = false;
  for (const el of els) {
    if (!vis(el)) continue;
    const t = (el.innerText || '').replace(/\s+/g, '');
    if (t !== '登录' && t !== '立即登录') continue;
    const r = el.getBoundingClientRect();
    if (r.top > 650) continue;
    const cls = typeof el.className === 'string' ? el.className : '';
    if (cls.indexOf('un-login') >= 0 || el.tagName === 'A' || el.tagName === 'BUTTON') { loginVisible = true; break; }
  }
  return { logged_in: !loginVisible, url: u };
}
"""

_PICK_VIDEO = r"""
  const __pickVideo = () => {
    const vids = Array.from(document.querySelectorAll('video'));
    if (!vids.length) return null;
    let best = null, bestArea = 0;
    for (const x of vids) {
      const r = x.getBoundingClientRect();
      const s = getComputedStyle(x);
      let a = 0;
      if (r.width > 60 && r.height > 40 && s.display !== 'none' && s.visibility !== 'hidden') a = r.width * r.height;
      if (a > bestArea) { bestArea = a; best = x; }
    }
    return best || vids[0];
  };
"""

STATE_JS = (r"""() => {
""" + _PICK_VIDEO + r"""
  const vis = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    const s = getComputedStyle(el);
    return !(s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity || '1') === 0);
  };
  const clean = (s) => String(s || '').replace(/\s+/g, ' ').trim();
  const v = __pickVideo();
  const body = document.body ? (document.body.innerText || '') : '';
  const url = location.href || '';
  const errMatch = body.match(/[^\n]{0,40}(?:多个窗口|同一活动[^\n]{0,20}窗口|系统检测到倍速播放|已自动暂停学习|判定为异常|学习记录异常|出错了|网络不稳定|请刷新重试)[^\n]{0,40}/);
  const flags = {
    login: /请先登录|登录后方能学习|登录已失效|重新登录/.test(body) || location.hostname.indexOf('sso.') === 0
           || /\/login|\/sso/i.test(location.pathname + location.search),
    locked: /未解锁|暂未开放|请先完成|非培训面向对象|请报名后再进入学习|需完善个人信息|审核通过后|未到开课时间|培训暂未开始/.test(body),
    abnormal: /判定为异常|学习记录异常/.test(body)
  };
  // 播放器错误：video.error.code，或页面可见的错误浮层（教师教育网 Error Code 4 那类）
  let videoError = 0;
  if (v && v.error && v.error.code) videoError = Number(v.error.code) || 0;
  if (!videoError) {
    for (const sel of ['.prism-error', '.video-error', '[class*="prism-error"]', '.vjs-error .vjs-error-display']) {
      let el = null;
      try { el = document.querySelector(sel); } catch (e) {}
      if (el && vis(el)) {
        const mm = clean(el.innerText || '').match(/Error\s*Code\s*[:：]?\s*(\d+)/i);
        videoError = mm ? Number(mm[1]) : 4;
        break;
      }
    }
  }
  // 可见弹窗（顶层去重），用于识别断点续播提示、多窗口提示等
  const panes = Array.from(document.querySelectorAll('.ant-modal, .ant-modal-wrap, [role="dialog"], .fish-modal, .el-dialog')).filter(vis);
  const roots = panes.filter(e => !panes.some(p => p !== e && p.contains(e)));
  const modals = roots.map(p => clean(p.innerText || '').slice(0, 180)).filter(Boolean);
  const state = {
    hidden: !!document.hidden, url: url, title: document.title || '', flags: flags,
    errText: errMatch ? errMatch[0].replace(/\s+/g, ' ').trim() : '',
    doneHint: /已达到(?:该活动的)?学习完成标准|学习已完成|已完成学习/.test(body),
    videoError: videoError,
    timeMismatch: /学习时间和实际经过时间不符|请不要向后拖动视频/.test(body),
    modals: modals.slice(0, 4),
    bodyHead: body.replace(/\s+/g, ' ').trim().slice(0, 160)
  };
  if (!v) return Object.assign({ has: false }, state);
  const d = (typeof v.duration === 'number' && isFinite(v.duration) && v.duration > 0) ? v.duration : 0;
  return Object.assign({
    has: true, t: v.currentTime || 0, d: d, paused: !!v.paused, ended: !!v.ended,
    ready: v.readyState || 0, rate: v.playbackRate || 1, muted: !!v.muted,
    seeking: !!v.seeking
  }, state);
}""")

# 断点续播确认弹窗：仅当弹窗全文符合「上次播放到 mm:ss，是否继续播放」且只有一个「继续」按钮时才点。
# 先核对弹窗全文与按钮文案，避免误点「切换后的提示」等其他弹窗（与教师教育网 RESUME_VIDEO_JS 同思路）。
RESUME_VIDEO_JS = r"""() => {
  const visible = e => e.getClientRects().length > 0 && getComputedStyle(e).visibility === 'visible' && getComputedStyle(e).opacity !== '0';
  const text = e => (e.innerText || '').replace(/\s+/g, '');
  if (document.hidden) return false;
  const panes = [...document.querySelectorAll('.ant-modal, .ant-modal-wrap, [role="dialog"], .fish-modal, .el-dialog')].filter(visible);
  const roots = panes.filter(e => !panes.some(p => p !== e && p.contains(e)));
  if (roots.length !== 1) return false;
  const root = roots[0];
  const body = text(root);
  if (!/^(?:提示)?上次(?:播放|观看)到[:：]?(?:\d{1,3}:)?\d{1,3}:[0-5]\d[，,。]?是否继续(?:播放|观看)[？?]?(?:取消|从头播放)?继续(?:播放|观看)?(?:取消|从头播放)?$/.test(body)) return false;
  const buttons = [...root.querySelectorAll('button,[role="button"]')].filter(e => visible(e) && !e.disabled && e.getAttribute('aria-disabled') !== 'true' && /^继续(?:播放|观看)?$/.test(text(e)));
  if (buttons.length !== 1) return false;
  buttons[0].click();
  return true;
}"""

# 「学习时间和实际经过时间不符」提示的关闭按钮（仅关闭提示，不修改播放位置）
MISMATCH_CLOSE_JS = r"""() => {
  const vis = (el) => { if (!el) return false; const r = el.getBoundingClientRect(); const s = getComputedStyle(el); return r.width > 4 && r.height > 4 && s.display !== 'none' && s.visibility !== 'hidden' && s.opacity !== '0'; };
  const clean = (s) => String(s || '').replace(/\s+/g, ' ').trim();
  const panes = Array.from(document.querySelectorAll('.ant-modal,.ant-modal-wrap,.ant-modal-content,[class*=modal],[class*=dialog],[class*=fish-modal]')).filter(vis);
  for (const p of panes) {
    if (!/学习时间和实际经过时间不符|请不要向后拖动视频/.test(p.innerText || '')) continue;
    const b = Array.from(p.querySelectorAll('button,a,.ant-btn,[role="button"]')).find(x => vis(x) && /关\s*闭|确\s*定|知\s*道\s*了|取\s*消/.test(clean(x.innerText)));
    if (b) { try { b.click(); } catch (e) {} return {closed: true, text: clean(p.innerText).slice(0, 80)}; }
    return {closed: false, text: clean(p.innerText).slice(0, 80)};
  }
  return {closed: false, text: ''};
}"""

# 原生网页学习：只在首次挂载时启动网页自身播放器（1× 静音），之后不强制倍速/重播/暂停。
# 尊重网页暂停、切后台和用户操作；不跳播、不从头重播。
VIDEO_DRIVE_JS = (r"""(args) => {
""" + _PICK_VIDEO + r"""
  const v = __pickVideo();
  if (!v) return { ok: false, changed: false };
  let changed = false;
  try {
    if (args.mute && !v.muted) { v.muted = true; changed = true; }
  } catch (e) {}
  try {
    if (Math.abs((v.playbackRate || 1) - args.rate) > 0.01) { v.playbackRate = args.rate; changed = true; }
  } catch (e) {}
  if (v.paused && !v.ended) {
    if (document.hidden || [...document.querySelectorAll('.ant-modal, [role="dialog"]')].some(el => el.getClientRects().length)) return {deferred:true};
    const btn = v.closest('.video-js')?.querySelector('.vjs-big-play-button');
    if (btn && !btn.disabled && btn.getBoundingClientRect().width && btn.getBoundingClientRect().height) {
      btn.click();
      return {ok:true, changed:true, big:true};
    }
    try {
      const p = v.play();
      if (p && p.catch) p.catch(() => {});
      changed = true;
    } catch (e) {}
  }
  return { ok: true, changed: changed, paused: !!v.paused };
}""")

CLICK_TEXT_JS = r"""(args) => {
  const vis = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    const s = getComputedStyle(el);
    if (s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity || '1') === 0) return false;
    return true;
  };
  const want = args.texts || [];
  const norm = (s) => (s || '').replace(/\s+/g, '');
  const roots = [];
  if (args.modalOnly) {
    for (const sel of ['.ant-modal', '.ant-modal-root', '.fish-modal', 'div[role="dialog"]', '.el-dialog', '.el-message-box', '.layui-layer']) {
      try {
        document.querySelectorAll(sel).forEach(el => { if (vis(el)) roots.push(el); });
      } catch (e) {}
    }
    if (!roots.length) return { clicked: false };
  } else {
    roots.push(document);
  }
  for (const root of roots) {
    const els = Array.from(root.querySelectorAll('button, a, span, div'));
    const cands = [];
    for (const el of els) {
      if (!vis(el)) continue;
      const t = norm(el.innerText || '');
      if (!t || t.length > 20) continue;
      if (!want.includes(t)) continue;
      let inner = false;
      for (const ch of el.querySelectorAll('button, a, span, div')) {
        const ct = norm(ch.innerText || '');
        if (ct && ct.length <= 20 && want.includes(ct)) { inner = true; break; }
      }
      if (inner) continue;
      cands.push(el);
    }
    if (cands.length) {
      cands.sort((a, b) => (a.tagName === 'BUTTON' ? 0 : 1) - (b.tagName === 'BUTTON' ? 0 : 1));
      const el = cands[0];
      try { el.scrollIntoView({ block: 'center' }); } catch (e) {}
      try { el.click(); } catch (e) {}
      return { clicked: true, text: norm(el.innerText || '').slice(0, 20) };
    }
  }
  return { clicked: false };
}"""

DOM_PROGRESS_JS = r"""() => {
  const out = [];
  const els = Array.from(document.querySelectorAll('div'));
  for (const el of els) {
    const cls = typeof el.className === 'string' ? el.className : '';
    if (cls.indexOf('index-module_box_') < 0) continue;
    const txt = (el.innerText || '').replace(/\s+/g, ' ').trim();
    if (txt.length < 10 || txt.length > 900) continue;
    if (txt.indexOf('已学习') < 0) continue;
    out.push(txt);
  }
  return out;
}"""

# 学习页目录（课程详情页 .resource-item）的完成标记 —— 实机抓包确认：
#   已完成条目内含 <i class="iconfont icon_checkbox_fill">；当前播放项带 resource-item-active。
# 旧版只用「视频是否播完/平台学时是否增加」判断，没有读取目录里的完成标记，会重复进已完成的视频。
DONE_RESOURCES_JS = r"""() => {
  const out = [];
  const items = Array.from(document.querySelectorAll('.resource-item'));
  for (const el of items) {
    const icon = el.querySelector('.iconfont');
    const iconCls = icon && typeof icon.className === 'string' ? icon.className : '';
    const cls = typeof el.className === 'string' ? el.className : '';
    const done = iconCls.indexOf('icon_checkbox_fill') >= 0;
    if (!done) continue;
    const title = el.getAttribute('title') || '';
    const text = (el.innerText || '').replace(/\s+/g, ' ').trim();
    out.push({ title: title, text: text.slice(0, 120), cls: cls.slice(0, 120) });
  }
  return out;
}"""


# ============================================================
# 小工具
# ============================================================

def fmt_sec(sec) -> str:
    try:
        sec = int(max(0, float(sec)))
    except Exception:
        sec = 0
    h, m, s = sec // 3600, (sec % 3600) // 60, sec % 60
    if h:
        return f"{h}小时{m:02d}分{s:02d}秒"
    if m:
        return f"{m}分{s:02d}秒"
    return f"{s}秒"


def shorten(text, n: int = 36) -> str:
    t = re.sub(r"\s+", " ", str(text or "")).strip()
    return t if len(t) <= n else t[: max(0, n - 1)] + "…"


class StudyEngine:
    def __init__(self, settings: dict, meta: Meta = None,
                 on_log=None, on_status=None, on_progress=None, on_finished=None):
        self.settings = dict(settings or {})
        self.meta = meta or load_meta()
        self._log_cb = on_log or (lambda level, msg: None)
        self._status_cb = on_status or (lambda text: None)
        self._progress_cb = on_progress or (lambda snap: None)
        self._finished_cb = on_finished or (lambda result: None)

        self.stop_event = threading.Event()
        self.pause_event = threading.Event()

        self._pw = None
        self._context = None
        self._page = None
        self._hooked = set()
        self._status_text = ""
        self._log_fp = None
        self._last_pos = {}
        self._last_snapshot = None
        self._api_url = None
        # 借鉴教师教育网看课：多窗口冲突计数 / 时间不符提示节流 / 连续视频加载失败计数
        self._conflict_n = {}
        self._mismatch_at = 0.0
        self._v_fail_streak = 0
        # 原生网页学习观察节奏（测试可调小）
        self.poll_interval = 1.0      # 读取网页播放状态的间隔
        self.idle_limit = 90.0        # 进度多久无变化判定网页可能暂停/卡顿并暂停等人工
        self.confirm_interval = 30.0  # 播放中用平台进度接口核对学时的间隔

    # ---------- 回调 ----------
    def log(self, level: str, msg: str):
        line = f"[{datetime.now().strftime('%H:%M:%S')}] [{level}] {msg}"
        try:
            if self._log_fp is not None:
                self._log_fp.write(line + "\n")
                self._log_fp.flush()
        except Exception:
            pass
        try:
            self._log_cb(level, msg)
        except Exception:
            pass

    def _set_status(self, text: str):
        if text != self._status_text:
            self._status_text = text
            try:
                self._status_cb(text)
            except Exception:
                pass

    def _emit(self, snap):
        self._last_snapshot = snap
        # 本地断点记忆：按专题短名保存进度快照（界面不可用/控制台运行时也能记住学到哪）
        try:
            if self.meta is not None and getattr(self.meta, "modules", None):
                state_mod.save_snapshot(self.meta.short_name,
                                        state_mod.snapshot_payload(self.meta, snap),
                                        train_title=self.meta.train_title)
        except Exception:
            pass
        try:
            self._progress_cb(snap)
        except Exception:
            pass

    # ---------- 控制 ----------
    def request_stop(self):
        self.stop_event.set()

    def set_paused(self, paused: bool):
        if paused:
            self.pause_event.set()
        else:
            self.pause_event.clear()

    @property
    def is_paused(self) -> bool:
        return self.pause_event.is_set()

    def _wait(self, sec: float) -> bool:
        """可被停止打断的等待；返回 False 表示已请求停止。"""
        end = time.time() + max(0.0, sec)
        while True:
            if self.stop_event.is_set():
                return False
            left = end - time.time()
            if left <= 0:
                return True
            time.sleep(min(0.12, max(0.02, left)))

    # ---------- 断网等待 ----------
    def _net_ok(self) -> bool:
        """当前是否能联网（探测异常时当作在线，交给正常流程重试）。"""
        try:
            url = getattr(getattr(self, "meta", None), "train_url", "") or ""
            return network_online(url, 3.0)
        except Exception:
            return True

    def _wait_net(self, why: str = "") -> bool:
        """断网时停下来等网络恢复（不误报错退出、不把视频标成坏视频、不消耗重试次数）。
        返回 False 表示期间被请求停止。"""
        if self.stop_event.is_set():
            return False
        if self._net_ok():
            return True
        extra = f"（{shorten(str(why), 60)}）" if why else ""
        self.log("warn", f"检测到网络已断开或平台暂时连不上{extra}，已暂停并等待网络恢复…（已学进度不会丢失）")
        self._set_status("网络已断开 · 等待恢复")
        t0 = time.time()
        last_note = 0.0
        while not self.stop_event.is_set():
            if self._wait(2.5):
                if self._net_ok():
                    self.log("success", f"网络已恢复（断开约 {int(time.time() - t0)} 秒），自动继续学习")
                    self._set_status("运行中")
                    return True
            elapsed = time.time() - t0
            if elapsed - last_note >= 60:
                last_note = elapsed
                self.log("info", f"仍在等待网络恢复…（已等待 {int(elapsed)} 秒，已学进度已保存）")
        return False

    # ---------- 基础 ----------
    @staticmethod
    def _eval(page, js: str, arg=None, default=None):
        try:
            if page is None or page.is_closed():
                return default
            if arg is None:
                return page.evaluate(js)
            return page.evaluate(js, arg)
        except Exception:
            return default

    def _attach_page(self, page):
        try:
            pid = id(page)
            if pid in self._hooked:
                return
            self._hooked.add(pid)
            page.set_default_timeout(12000)
            page.set_default_navigation_timeout(60000)
            page.on("dialog", self._on_dialog)
        except Exception:
            pass

    def _on_dialog(self, dialog):
        try:
            msg = shorten(getattr(dialog, "message", "") or "", 40)
            self.log("warn", f"页面弹出对话框「{msg}」，自动确认")
            dialog.accept()
        except Exception:
            pass

    def _initial_page(self):
        pages = []
        try:
            pages = [p for p in self._context.pages if not p.is_closed()]
        except Exception:
            pass
        page = pages[0] if pages else None
        if page is None:
            page = self._context.new_page()
        self._attach_page(page)
        return page

    def _active_page(self):
        if self._page is not None:
            try:
                if not self._page.is_closed():
                    return self._page
            except Exception:
                pass
        pages = []
        try:
            pages = [p for p in self._context.pages if not p.is_closed()]
        except Exception:
            pass
        if pages:
            self._page = pages[-1]
            self._attach_page(self._page)
            return self._page
        try:
            p = self._context.new_page()
            self._attach_page(p)
            self._page = p
            return p
        except Exception:
            return None

    # ---------- 浏览器 ----------
    def _launch(self):
        args = [
            "--autoplay-policy=no-user-gesture-required",
            "--disable-blink-features=AutomationControlled",
            "--disable-popup-blocking",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-features=Translate,msEdgeTranslate",
            "--hide-crash-restore-bubble",
            "--disable-session-crashed-bubble",
            "--start-maximized",
        ]
        prefer = self.settings.get("browser") or "自动选择"
        table = {
            "Microsoft Edge": [("msedge", "Microsoft Edge")],
            "Google Chrome": [("chrome", "Google Chrome")],
            "自动选择": [("msedge", "Microsoft Edge"), ("chrome", "Google Chrome"), (None, "内置 Chromium")],
        }
        order = table.get(prefer) or table["自动选择"]
        errs = []
        profile = str(paths.profile_dir())
        cleaned = False
        for ch, label in order:
            while True:
                kwargs = dict(
                    user_data_dir=profile,
                    headless=bool(self.settings.get("headless", False)),
                    no_viewport=True,
                    locale="zh-CN",
                    args=args,
                    ignore_default_args=["--enable-automation"],
                )
                if ch:
                    kwargs["channel"] = ch
                try:
                    ctx = self._pw.chromium.launch_persistent_context(**kwargs)
                    self._log_safe(f"已启动浏览器：{label}")
                    return ctx
                except Exception as e:
                    msg = str(e).splitlines()[0] if str(e) else repr(e)
                    errs.append(f"{label}: {shorten(msg, 110)}")
                    low = msg.lower()
                    # 四个模块共用同一浏览器资料目录：若被残留进程占用，清理后同一浏览器重试一次
                    if not cleaned and any(k in low for k in ("profile", "singleton", "in use", "already", "process", "closed", "lock")):
                        cleaned = True
                        try:
                            from ..browser import close_profile_browsers
                            close_profile_browsers(paths.profile_dir())
                        except Exception:
                            pass
                        continue
                    break
        raise RuntimeError("浏览器启动失败（" + "；".join(errs) + "）。请确认已安装 Edge 或 Chrome。")

    def _log_safe(self, msg):
        try:
            self.log("info", msg)
        except Exception:
            pass

    # ---------- 登录 ----------
    def _is_logged_in(self, page) -> bool:
        st = self._eval(page, LOGIN_CHECK_JS)
        return bool(st and st.get("logged_in"))

    def _goto_training(self, page=None):
        page = page or self._active_page()
        if page is None:
            return
        try:
            page.goto(self.meta.train_url, wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            self.log("warn", f"打开培训主页较慢：{shorten(str(e), 80)}")
            if is_net_error(e):
                self._wait_net(str(e))

    def _wait_for_login(self) -> bool:
        self._set_status("等待登录")
        self.log("warn", "需要登录：请在打开的浏览器窗口中手动完成登录（账号、密码、勾选协议、滑块验证等全部由你操作，"
                         "程序只检测登录状态，不代替登录）；登录成功后程序自动继续")
        page = self._active_page()
        if page is not None:
            try:
                page.bring_to_front()
            except Exception:
                pass
        last_remind = time.time()
        while not self.stop_event.is_set():
            pages = []
            try:
                pages = [p for p in self._context.pages if not p.is_closed()]
            except Exception:
                pass
            if not pages:
                page = self._active_page()
                if page is None:
                    # 用户把整个浏览器窗口关了：无法再等待登录，直接结束等待
                    self.log("warn", "浏览器窗口已关闭，停止等待登录（重新点击开始学习即可再次打开）")
                    return False
                self._goto_training(page)
                time.sleep(0.5)
                continue
            for p in pages:
                try:
                    st = p.evaluate(LOGIN_CHECK_JS)
                except Exception:
                    continue
                u = (st or {}).get("url") or ""
                if (st or {}).get("logged_in") and "basic.smartedu.cn" in u:
                    self._page = p
                    self._attach_page(p)
                    self.log("success", "登录成功，开始自动学习")
                    self._set_status("运行中")
                    try:
                        p.bring_to_front()
                    except Exception:
                        pass
                    return True
            now = time.time()
            if now - last_remind > 25:
                last_remind = now
                self.log("info", "仍在等待登录…（在浏览器里完成账号、密码、协议勾选、滑块验证并登录后会自动继续）")
            time.sleep(0.3)
        return False

    # ---------- 培训主页 / 进度 ----------
    def _read_progress(self, max_wait: float = 26.0, allow_dom: bool = True):
        page = self._active_page()
        if page is None:
            return None, "no_page"
        bucket = []

        def on_response(resp):
            try:
                if "courses_period/actions/list" in (resp.url or ""):
                    bucket.append(resp)
            except Exception:
                pass

        try:
            page.on("response", on_response)
        except Exception:
            pass
        try:
            self._goto_training(page)
            t0 = time.time()
            got = None
            while time.time() - t0 < max_wait:
                if self.stop_event.is_set():
                    return None, "stopped"
                try:
                    page.wait_for_timeout(320)
                except Exception:
                    time.sleep(0.32)
                for r in list(bucket):
                    try:
                        j = r.json()
                    except Exception:
                        continue
                    m = progress_mod.normalize_map(j)
                    if m is not None:
                        got = m
                        try:
                            self._api_url = r.url or self._api_url
                        except Exception:
                            pass
                        break
                if got is not None:
                    break
                st = self._eval(page, LOGIN_CHECK_JS) or {}
                if (not st.get("logged_in")) and st.get("url") and time.time() - t0 > 3.5:
                    # 再给接口一点时间，避免登录态检测误判
                    try:
                        page.wait_for_timeout(800)
                    except Exception:
                        time.sleep(0.8)
                    if bucket:
                        for r in list(bucket):
                            try:
                                m = progress_mod.normalize_map(r.json())
                            except Exception:
                                m = None
                            if m is not None:
                                got = m
                                try:
                                    self._api_url = r.url or self._api_url
                                except Exception:
                                    pass
                                break
                    if got is None:
                        return None, "login"
                    break
            if got is None:
                st = self._eval(page, LOGIN_CHECK_JS) or {}
                if st.get("logged_in") is False:
                    return None, "login"
                if allow_dom:
                    dm = self._dom_progress_map(page)
                    if dm:
                        self.log("warn", "未捕获到进度接口，已改用页面卡片文字解析进度")
                        return dm, "ok"
                return None, "timeout"
            return got, "ok"
        finally:
            try:
                page.remove_listener("response", on_response)
            except Exception:
                pass

    def _dom_progress_map(self, page):
        blocks = self._eval(page, DOM_PROGRESS_JS, default=None)
        if not blocks:
            return None
        courses = sorted(self.meta.all_courses(), key=lambda c: -len(c.title))
        out = {}
        for txt in blocks:
            m = re.search(r"已学习\s*([0-9]+(?:\.[0-9]+)?)", txt)
            if not m:
                continue
            try:
                val = float(m.group(1))
            except Exception:
                continue
            matched = None
            for c in courses:
                if c.title and c.title in txt:
                    matched = c
                    break
            if matched and matched.id not in out:
                out[matched.id] = val
        return out if out else None

    def _done_resources(self, page):
        """读取学习页目录里已完成的视频（实机确认：.resource-item 内 .iconfont.icon_checkbox_fill）。
        返回 {resource_id: 标题}；页面没有目录/读不到返回 {}。"""
        rows = self._eval(page, DONE_RESOURCES_JS, default=None)
        if not isinstance(rows, list) or not rows:
            return {}
        res = self.meta.modules and [r for m in self.meta.modules for r in m.resources] or []
        out = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            title = str(row.get("title") or "").strip()
            text = str(row.get("text") or "").strip()
            matched = None
            for r in res:
                rt = (r.title or "").strip()
                if not rt:
                    continue
                if (title and (title == rt or rt in title)) or (text and (rt in text)):
                    matched = r
                    break
            if matched and matched.resource_id not in out:
                out[matched.resource_id] = matched.title
        return out

    def _log_progress(self, snap):
        parts = [f"总体 {snap.overall_recognized:.2f}/{snap.overall_cap:.2f} 学时（已学习 {snap.overall_studied:.2f}）"]
        for s in snap.states:
            if s.complete:
                parts.append(f"{s.title} ✓")
            else:
                parts.append(f"{s.title} 已认定{s.recognized:.2f}/{s.cap:.0f}（已学习{s.studied:.2f}）")
        self.log("info", "进度 | " + " | ".join(parts))

    # ---------- 弹窗 / 报名 ----------
    def _click_text(self, page, texts, modal_only=False):
        res = self._eval(page, CLICK_TEXT_JS, {"texts": list(texts), "modalOnly": bool(modal_only)}, default=None)
        return res or {"clicked": False}

    def _dismiss_tip_modal(self, page, texts=("我知道了", "知道了")):
        res = self._click_text(page, texts, modal_only=True)
        if res.get("clicked"):
            self.log("info", f"关闭提示弹窗：{res.get('text')}")
            return True
        return False

    def _handle_enroll(self, page):
        if page is None:
            return
        try:
            res = self._click_text(page, ["立即报名"], modal_only=False)
            if not res.get("clicked"):
                return
            self.log("info", "检测到尚未报名，已点击「立即报名」")
            self._wait(2.5)
            res2 = self._click_text(page, ["确定", "确认", "立即报名"], modal_only=True)
            if res2.get("clicked"):
                self.log("info", f"确认报名弹窗：{res2.get('text')}")
                self._wait(2.5)
            # 关闭可能弹出的问卷/新窗口
            for p in list(self._context.pages):
                try:
                    if p is not page and not p.is_closed() and "wenjuan" in (p.url or ""):
                        p.close()
                except Exception:
                    pass
        except Exception as e:
            self.log("warn", f"自动报名尝试失败：{shorten(str(e), 70)}")

    # ---------- 学习页 ----------
    def _study_url(self, res: Resource, course: Course) -> str:
        lib = course.lib_id or self.meta.library_id
        return (
            "https://basic.smartedu.cn/teacherTraining/courseDetail"
            f"?courseId={course.id}&tag={quote(self.meta.train_title, safe='')}"
            f"&channelId=&libraryId={lib}&resourceId={res.resource_id}"
        )

    def _open_study(self, page, res: Resource, course: Course) -> str:
        url = self._study_url(res, course)
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            self.log("warn", f"打开学习页较慢：{shorten(str(e), 70)}")
            if is_net_error(e) and not self._wait_net(str(e)):
                return "stopped"
        self._wait(1.6)
        if self.stop_event.is_set():
            return "stopped"
        try:
            cur = page.url or ""
        except Exception:
            cur = ""
        st = self._eval(page, LOGIN_CHECK_JS) or {}
        if st and st.get("logged_in") is False and "basic.smartedu.cn" not in cur:
            return "login"
        if "courseDetail" in cur:
            return "ok"
        # 被重定向到课程概览页（或权限/登录提示）：尝试点“开始学习/继续学习”
        self.log("info", "学习页发生跳转，尝试从课程页点击「开始学习」进入…")
        before = set()
        try:
            before = {id(p) for p in self._context.pages}
        except Exception:
            pass
        clicked = self._click_text(page, ["开始学习", "继续学习"])
        if clicked.get("clicked"):
            self.log("info", f"已点击「{clicked.get('text')}」")
            self._wait(3.0)
            # 新标签页或同页跳转
            try:
                pages = [p for p in self._context.pages if not p.is_closed()]
            except Exception:
                pages = []
            new_pages = [p for p in pages if id(p) not in before]
            if new_pages:
                self._page = new_pages[-1]
                self._attach_page(self._page)
                page = self._page
                try:
                    page.bring_to_front()
                except Exception:
                    pass
                self._wait(2.0)
            for _ in range(10):
                try:
                    if "courseDetail" in (page.url or ""):
                        return "ok"
                except Exception:
                    pass
                self._wait(0.6)
            st = self._eval(page, STATE_JS) or {}
            flags = st.get("flags") or {}
            if flags.get("login"):
                return "login"
            if flags.get("locked"):
                return "locked"
        st = self._eval(page, STATE_JS) or {}
        flags = st.get("flags") or {}
        if flags.get("login"):
            return "login"
        if flags.get("locked"):
            return "locked"
        return "redirect"

    def _wait_video_ready(self, page, timeout: float = 28.0) -> str:
        t0 = time.time()
        while time.time() - t0 < timeout:
            if self.stop_event.is_set():
                return "stopped"
            self._dismiss_tip_modal(page)
            st = self._eval(page, STATE_JS) or {}
            flags = st.get("flags") or {}
            if flags.get("login"):
                return "login"
            if st.get("has") and float(st.get("d") or 0) > 1 and int(st.get("ready") or 0) >= 1:
                return "ok"
            try:
                page.wait_for_timeout(500)
            except Exception:
                time.sleep(0.5)
        st = self._eval(page, STATE_JS) or {}
        flags = st.get("flags") or {}
        if flags.get("login"):
            return "login"
        if flags.get("locked"):
            return "locked"
        return "timeout"

    def _wait_if_paused(self):
        while self.pause_event.is_set() and not self.stop_event.is_set():
            time.sleep(0.15)

    def _hold(self, reason: str):
        """暂停等人工处理：不刷新、不切换课程、不驱动播放器；点软件「继续」后返回。"""
        self.log("warn", f"{reason}。已暂停，未自动刷新或切换课程。请处理页面后点软件的「继续」。")
        self.set_paused(True)
        self._set_status("已暂停")
        self._wait_if_paused()
        if not self.stop_event.is_set():
            self._set_status("运行中")

    def _fetch_progress_inpage(self, page):
        """在当前学习页用平台进度接口（页内 fetch，不跳转、不打断播放）读取最新学时。"""
        url = self._api_url
        if not url:
            return None
        js = r"""(u) => fetch(u, {credentials: 'include'})
          .then(r => r.text().then(t => ({status: r.status, text: t})))
          .catch(e => ({error: String(e)}))"""
        res = self._eval(page, js, url, default=None)
        if not isinstance(res, dict) or res.get("error"):
            return None
        try:
            j = json.loads(res.get("text") or "")
        except Exception:
            return None
        m = progress_mod.normalize_map(j)
        if m is None:
            return None
        return progress_mod.snapshot(self.meta, m)

    # ---------- 原生播放观察 ----------
    @staticmethod
    def _is_multi_window_tip(text) -> bool:
        """是否平台「同一活动多个窗口」冲突提示（与教师教育网 _is_multi_window_tip 同判据）。"""
        s = str(text or "")
        return ("多个窗口" in s) or ("同一活动" in s and "窗口" in s)

    def _watch(self, page, res: Resource, module_key: str = None) -> dict:
        """原生网页学习：只观察网页自身播放/计时，不强制倍速、不重播、不暂停、不跳播。
        返回 status：ended（网页播完）/ done（平台学时已确认本模块达标或全部完成）/
        stopped / login / locked / timeout / broken（视频加载失败，可换下一个）/ no_video。"""
        mute = bool(self.settings.get("mute", True))
        wall0 = time.time()
        held_total = 0.0
        advance = 0.0
        last_t = None
        last_change = wall0
        last_status_adv = -10.0
        next_confirm = wall0 + self.confirm_interval
        drove = False
        started = False
        # 借鉴教师教育网看课：片尾后等网页确认、多窗口冲突自动刷新、断点续播弹窗、加载失败重试
        reload_attempted = False
        conflict_key = res.resource_id
        load_since = wall0
        ended_at = None
        resume_attempted = False

        while True:
            if self.stop_event.is_set():
                return {"status": "stopped", "advance": advance, "last_t": last_t}
            if self.pause_event.is_set():
                self._set_status("已暂停")
                t_hold = time.time()
                self._wait_if_paused()
                held_total += time.time() - t_hold
                if self.stop_event.is_set():
                    return {"status": "stopped", "advance": advance, "last_t": last_t}
                self._set_status("运行中")
                now = time.time()
                last_change = now
                next_confirm = now + self.confirm_interval
                last_t = None
                last_status_adv = -10.0
                continue

            clicked = self._click_text(page, ["我知道了", "知道了"], modal_only=True)
            if clicked.get("clicked"):
                self.log("info", f"关闭提示弹窗：{clicked.get('text')}")

            st = self._eval(page, STATE_JS) or {}
            now = time.time()
            if not isinstance(st, dict) or not st.get("has"):
                # 有播放器错误 / 页面明确提示时，不应按「读不到视频状态」一直暂停等人工
                if now - last_change > self.idle_limit:
                    self._hold("暂时无法读取播放页面的视频状态，请检查网页中的播放画面")
                    last_change = time.time()
                    continue
                if not self._wait(self.poll_interval):
                    return {"status": "stopped", "advance": advance, "last_t": last_t}
                continue
            flags = st.get("flags") or {}
            if flags.get("login"):
                self._hold("登录状态已失效，请在浏览器中重新登录并返回当前学习页")
                last_change = time.time()
                last_t = None
                continue
            if flags.get("locked"):
                self._hold("页面提示该课程暂不可学习（未解锁/未报名/待认证），请在网页中确认")
                last_change = time.time()
                continue

            # 学习时间和实际经过时间不符：只关闭提示并放慢节奏，不修改播放位置（借鉴教师教育网）
            if st.get("timeMismatch") or "学习时间和实际经过时间不符" in str(st.get("errText") or ""):
                if now - self._mismatch_at > 120:
                    self._mismatch_at = now
                    r = self._eval(page, MISMATCH_CLOSE_JS, default=None) or {}
                    if r.get("closed"):
                        self.log("warn", "平台判定「学习时间和实际经过时间不符」，已关闭提示；请把学习页保持在前台，不要切走或最小化")
                    else:
                        self.log("warn", "平台提示「学习时间和实际经过时间不符」；请把学习页保持在前台，不要切走或最小化")
                last_change = time.time()
                last_t = None
                if not self._wait(2.0):
                    return {"status": "stopped", "advance": advance, "last_t": last_t}
                continue

            err_text = str(st.get("errText") or "")
            # 多窗口冲突：前两次自动刷新恢复，之后暂停等人工（与教师教育网一致）
            if err_text and self._is_multi_window_tip(err_text):
                n = self._conflict_n.get(conflict_key, 0) + 1
                self._conflict_n[conflict_key] = n
                if n <= 2:
                    self.log("warn", f"平台提示「同一活动打开了多个窗口」（第 {n} 次），自动刷新本页恢复")
                    try:
                        page.reload(wait_until="domcontentloaded", timeout=60000)
                    except Exception:
                        pass
                    self._wait(1.0)
                    drove = False
                    started = False
                    last_t = None
                    last_change = load_since = time.time()
                    next_confirm = last_change + self.confirm_interval
                    continue
                self.log("warn", f"平台多次提示多窗口冲突（第 {n} 次），已暂停，请先关闭其它正在播放本课的窗口或设备")
                self._hold("多次被判定为同一活动多窗口学习，请关闭其它学习窗口/设备后点「继续」")
                self._conflict_n.pop(conflict_key, None)
                last_change = time.time()
                started = False
                continue
            if err_text:
                self._hold(f"页面提示：{shorten(err_text, 70)}")
                last_change = time.time()
                last_t = None
                continue

            t = float(st.get("t") or 0)
            d = float(st.get("d") or 0)
            paused = bool(st.get("paused"))
            ended = bool(st.get("ended"))
            rate = float(st.get("rate") or 1.0)

            # 断点续播确认弹窗：仅当弹窗全文符合「上次播放到…是否继续」且只有一个继续按钮时才点（借鉴教师教育网）
            modals = st.get("modals") or []
            if not modals:
                resume_attempted = False
            elif (not resume_attempted and paused and not ended and not st.get("hidden")
                  and any("上次" in m for m in modals)):
                resume_attempted = True
                if self._eval(page, RESUME_VIDEO_JS, default=False):
                    self.log("info", "已点击断点续播，等待播放器恢复")
                    if not self._wait(1.0):
                        return {"status": "stopped", "advance": advance, "last_t": last_t}
                    continue

            # 播放器加载失败：Error Code 或长时间无时长 → 刷新一次，仍失败换下一个（借鉴教师教育网坏节处理）
            if not st.get("doneHint") and not st.get("hidden") and not modals:
                video_error = int(st.get("videoError") or 0)
                if d > 0:
                    load_since = now
                no_dur = (d <= 0 and now - load_since >= 75 and not st.get("ended"))
                if video_error > 0 or no_dur:
                    why = f"播放器报 Error Code {video_error}" if video_error > 0 else "视频 75 秒仍为 0 秒，没加载出时长"
                    if not reload_attempted:
                        reload_attempted = True
                        self.log("warn", f"⚠️ {why}，视频没加载出来，先刷新重试一次")
                        try:
                            page.reload(wait_until="domcontentloaded", timeout=60000)
                        except Exception:
                            pass
                        self._wait(2.0)
                        drove = False
                        started = False
                        last_t = None
                        last_change = load_since = time.time()
                        next_confirm = last_change + self.confirm_interval
                        continue
                    self._v_fail_streak += 1
                    self.log("warn", f"⚠️ 刷新后仍然打不开（{why}），先换下一个视频：{shorten(res.title, 40)}")
                    return {"status": "broken", "advance": advance, "last_t": last_t, "reason": why}

            if not drove and d > 1 and not ended:
                dr = self._eval(page, VIDEO_DRIVE_JS, {"mute": mute, "rate": PLAY_RATE}, default=None) or {}
                drove = bool(dr.get("ok"))
                if dr.get("changed"):
                    self.log("info", f"已启动网页原生播放（{PLAY_RATE:g}x 静音，仅首次启动，之后由网页自行计时）")
                st = self._eval(page, STATE_JS) or st
                if isinstance(st, dict) and st.get("has"):
                    t = float(st.get("t") or 0)
                    d = float(st.get("d") or 0)
                    paused = bool(st.get("paused"))
                    ended = bool(st.get("ended"))
                    rate = float(st.get("rate") or 1.0)

            if last_t is not None:
                delta = t - last_t
                if abs(delta) > 0.04:
                    last_change = now
                if delta > 0 and delta <= 12.0 * self.poll_interval + 5.0 and not paused:
                    advance += delta
            if not started and (t > 0.5 or (not paused and d > 1)):
                started = True
                last_change = now
            last_t = t

            if not paused and t > 0 and rate > 1.25:
                self._hold(f"检测到网页播放速度为 {rate:g}x，请调回 1x 正常速度")
                last_t = None
                last_change = time.time()
                continue

            if started and advance >= 1.0 and (last_status_adv < 0 or advance - last_status_adv >= 3.0):
                last_status_adv = advance
                self._set_status(f"播放中：{shorten(res.title, 14)} 已看 {fmt_sec(advance)} / 总长 {fmt_sec(d)}（网页原生计时）")

            # 学习中途用平台进度接口核对学时（页内 fetch，不跳转、不打断网页播放）
            if now >= next_confirm:
                next_confirm = now + self.confirm_interval
                snap = self._fetch_progress_inpage(page)
                if snap is not None:
                    self._emit(snap)
                    if snap.complete:
                        self.log("success", f"平台学时已确认全部 {snap.overall_cap:g} 学时完成（网页原生学习）")
                        self._v_fail_streak = 0
                        return {"status": "done", "advance": advance, "last_t": t, "duration": d}
                    if module_key:
                        cur = next((s for s in snap.states if s.key == module_key), None)
                        if cur is not None and cur.complete:
                            self.log("info", f"平台学时已确认【{cur.title}】达标（{cur.recognized:.2f}/{cur.cap:.2f}），结束当前视频")
                            self._v_fail_streak = 0
                            return {"status": "done", "advance": advance, "last_t": t, "duration": d}

            if ended:
                # 片尾后等几秒再交回核对，让平台把完成状态写入（借鉴教师教育网 ended_at 等待）
                if ended_at is None:
                    ended_at = now
                    self.log("info", f"  已到片尾，等待网页确认完成（{shorten(res.title, 24)}，总长 {fmt_sec(d)}）")
                if now - ended_at < 4.0:
                    if not self._wait(1.0):
                        return {"status": "stopped", "advance": advance, "last_t": t}
                    continue
                self.log("info", f"  网页显示视频已播完（{shorten(res.title, 24)}，总长 {fmt_sec(d)}）")
                if not self._wait(1.5):
                    return {"status": "stopped", "advance": advance, "last_t": t}
                self._v_fail_streak = 0
                return {"status": "ended", "advance": advance, "last_t": max(last_t or 0.0, t), "duration": d}

            if now - last_change > self.idle_limit:
                if paused and not ended:
                    reason = "视频处于暂停状态，网页原生播放已停下"
                else:
                    reason = "页面进度长时间未变化，尚未确认完成"
                self._hold(reason + "，请检查播放/网络状态并在网页中继续播放")
                last_t = None
                last_change = time.time()
                next_confirm = last_change + self.confirm_interval
                continue

            limit = max(600.0, d * 1.6 + 300.0) if d > 1 else max(600.0, self.idle_limit * 3)
            if (now - wall0 - held_total) > limit:
                self.log("warn", "等待视频播放超时，未确认完成")
                return {"status": "timeout", "advance": advance, "last_t": last_t}

            if not self._wait(self.poll_interval):
                return {"status": "stopped", "advance": advance, "last_t": last_t}

    # ---------- 主循环 ----------
    def _read_progress_retry(self, tries: int = 3):
        i = 0
        while i < tries:
            if self.stop_event.is_set():
                return None, "stopped"
            cmap, msg = self._read_progress()
            if cmap is not None:
                return cmap, "ok"
            if msg in ("login", "stopped"):
                return None, msg
            if not self._net_ok():
                # 断网读不到进度：等网络恢复后重新读取，不计入失败次数（否则会误报"无法读取学习进度"）
                if not self._wait_net("读取学习进度失败"):
                    return None, "stopped"
                continue
            i += 1
            if i < tries:
                self.log("warn", f"读取学习进度失败（{msg}），重试 {i}/{tries - 1}…")
                self._wait(2.0)
        return None, "timeout"

    def _study_loop(self) -> str:
        cmap, msg = self._read_progress_retry(3)
        if cmap is None:
            if msg == "login":
                if not self._wait_for_login():
                    return "stopped"
                cmap, msg = self._read_progress_retry(3)
            if cmap is None and not self._net_ok():
                # 断网：等网络恢复再读一次，不误报"无法读取学习进度"
                if not self._wait_net("无法读取学习进度"):
                    return "stopped"
                cmap, msg = self._read_progress_retry(3)
            if cmap is None:
                self.log("error", "无法读取学习进度：请确认已登录、已报名本专题，且培训主页能正常显示学时。")
                self._set_status("读取进度失败")
                return "error"
        snap = progress_mod.snapshot(self.meta, cmap)
        self._emit(snap)
        self._log_progress(snap)
        self._handle_enroll(self._active_page())
        if snap.complete:
            self.log("success", f"检测到全部 {self.meta.total_cap:g} 学时已全部认定，无需再学习！")
            self._set_status("已完成")
            return "completed"

        self.log("info", "原生网页学习模式：视频由网页自身播放并计时，程序只观察进度；平台确认某模块学时达标即停止该模块。请保持学习页在前台。")
        blocked_modules = set()
        skip_res = set()
        bad_res = set()
        fail_streak = 0
        total_fail = 0

        while not self.stop_event.is_set():
            self._emit(snap)
            if snap.complete:
                self.log("success", f"★ 全部 {self.meta.total_cap:g} 学时已认定完成！")
                self._set_status("已完成")
                return "completed"
            pending = [s for s in snap.states if (not s.complete) and (s.key not in blocked_modules)]
            if not pending:
                self.log("warn", "剩余模块未能自动完成（视频受限或学时未入账），已停止。可在浏览器中手动检查。")
                self._set_status("部分完成")
                return "partial"
            ms = pending[0]
            module = self.meta.module(ms.key)
            if module is None:
                blocked_modules.add(ms.key)
                continue

            self._set_status(f"学习中：{ms.title}")
            self.log("info", f"—— 模块【{ms.title}】已认定 {ms.recognized:.2f}/{ms.cap:.2f}，进入网页原生学习（网页自行播放计时，平台确认达标后结束） ——")

            cands = sorted(module.resources, key=lambda r: (-r.seconds, r.order))
            cands = [r for r in cands if r.resource_id not in skip_res and r.resource_id not in bad_res]
            # 6 小时内加载失败过的视频先跳过，避免反复撞同一节（借鉴教师教育网 bad_sections）
            bad_here = [r for r in cands if state_mod.bad_video_active(self.meta.short_name, r.resource_id)]
            if bad_here:
                cands = [r for r in cands if r.resource_id not in {b.resource_id for b in bad_here}]
                self.log("warn", f"剩余 {len(bad_here)} 个视频在坏视频黑名单内，6 小时内不再重试，稍后再试")

            acc = 0.0
            # 旧版计划仅用于分批选课，不截断视频，也不作为完成凭据。
            # 校准节奏：优先用实测值（每次播完按 实际观看秒数/平台学时增量 写回），默认 3600 秒/学时
            # （平台 period/3600 验证；period_conversion_ratio=2700 不是视频→学时换算率）。
            units = max(0.0, ms.cap - ms.recognized) + float(self.settings.get("buffer", 0.1))
            planned = max(40.0, units * state_mod.load_calibration(self.meta.short_name) * 1.03)
            self.log("info", f"本批预计观看 {fmt_sec(planned)}，整段播完后按平台学时重新选课")
            attempted = 0
            got_login = False
            confirmed_done = False

            for res in cands:
                if self.stop_event.is_set():
                    return "stopped"
                course = course_by_id(self.meta, res.course_id)
                if course is None:
                    bad_res.add(res.resource_id)
                    continue
                page = self._active_page()
                if page is None:
                    self.log("error", "浏览器页面已关闭")
                    return "error"
                self._set_status(f"打开视频：{shorten(res.title, 18)}")
                res_open = self._open_study(page, res, course)
                if res_open == "stopped":
                    return "stopped"
                if res_open == "login":
                    got_login = True
                    break
                if res_open != "ok":
                    fl = ""
                    if res_open == "locked":
                        fl = "（页面提示受限/未报名/待认证）"
                    self.log("warn", f"打开视频页失败：{res_open}{fl}，换下一个视频")
                    bad_res.add(res.resource_id)
                    continue

                ready = self._wait_video_ready(page, 28.0)
                if ready == "stopped":
                    return "stopped"
                if ready == "login":
                    got_login = True
                    break
                if ready != "ok":
                    self.log("warn", f"视频加载未就绪（{ready}），换下一个视频")
                    bad_res.add(res.resource_id)
                    continue

                # 学习页目录里的已完成标记（.iconfont.icon_checkbox_fill）：平台记为已完成的视频直接跳过，
                # 不再重复进入；只补目录里没有勾选的视频（实机抓包确认该标记）。
                done_map = self._done_resources(page)
                if res.resource_id in done_map:
                    self.log("info", f"目录已显示完成，跳过：{shorten(res.title, 30)}")
                    skip_res.add(res.resource_id)
                    continue
                # 同目录里其它已完成视频也一并记下，后面轮次不再重复进入
                for rid in list(done_map.keys()):
                    if rid not in skip_res:
                        skip_res.add(rid)

                st = self._eval(page, STATE_JS) or {}
                t0 = float(st.get("t") or 0)
                d = float(st.get("d") or 0)
                if bool(st.get("ended")):
                    self.log("info", "该视频此前已看完，跳过")
                    skip_res.add(res.resource_id)
                    continue

                prev = self._last_pos.get(res.resource_id)
                if prev is not None and prev > 240 and t0 < prev - 420:
                    self.log("warn", f"续播位置异常（上次 {fmt_sec(prev)}，本次 {fmt_sec(t0)}），跳过该视频")
                    bad_res.add(res.resource_id)
                    continue

                if d < 1:
                    skip_res.add(res.resource_id)
                    continue

                attempted += 1
                self._set_status(f"播放中：{shorten(res.title, 18)}")
                self.log("info", f"▶ 进入原生播放：{shorten(res.title, 30)}（总长 {fmt_sec(d)}，从 {fmt_sec(t0)} 开始，{PLAY_RATE:g}x 静音，由网页自行计时）")
                wr = self._watch(page, res, ms.key)
                adv = float(wr.get("advance") or 0.0)
                acc += adv
                if wr.get("last_t") is not None:
                    try:
                        self._last_pos[res.resource_id] = float(wr["last_t"])
                    except Exception:
                        pass
                status = wr.get("status")
                if status == "stopped":
                    return "stopped"
                if status == "login":
                    got_login = True
                    break
                if status == "done":
                    confirmed_done = True
                    break
                if status == "ended":
                    skip_res.add(res.resource_id)
                    state_mod.clear_bad_video(self.meta.short_name, res.resource_id)
                elif status == "broken":
                    # 播放器报错/长时间无时长：刷新仍失败，记坏视频跳过，不暂停等人工
                    self.log("warn", f"  视频加载失败（{wr.get('reason') or '加载异常'}），已跳过，稍后重试")
                    bad_res.add(res.resource_id)
                    try:
                        state_mod.mark_bad_video(self.meta.short_name, res.resource_id)
                    except Exception:
                        pass
                    if self._v_fail_streak >= 3:
                        self._v_fail_streak = 0
                        self._hold("连续 3 个视频都加载失败，可能是本机网络问题，请检查网络（或关闭安全软件）后点「继续」")
                    continue
                else:
                    self.log("warn", f"  播放未正常完成（{status}），保留进度稍后重试")
                    bad_res.add(res.resource_id)
                    continue

                # 网页播完后回培训主页核对平台学时（以平台记录为准）
                self.log("info", "视频已播完，核对平台学时…")
                new_cmap, pmsg = self._read_progress_retry(2)
                if new_cmap is None:
                    if pmsg == "login":
                        got_login = True
                        break
                    if pmsg == "stopped":
                        return "stopped"
                    if not self._net_ok():
                        if not self._wait_net("核对学时失败"):
                            return "stopped"
                        new_cmap, pmsg = self._read_progress_retry(2)
                if new_cmap is None:
                    self.log("warn", "核对进度失败，稍后重试")
                    break
                new_snap = progress_mod.snapshot(self.meta, new_cmap)
                new_ms = next((s for s in new_snap.states if s.key == ms.key), ms)
                gained_rec = new_ms.recognized - ms.recognized
                gained_studied = new_ms.studied - ms.studied
                # 实测校准节奏：本次实际观看秒数 ÷ 平台已学习学时增量，写回供下次选批使用
                if gained_studied > 0.02 and acc > 60:
                    try:
                        rate_sec = acc / gained_studied
                        if 900.0 <= rate_sec <= 10800.0:
                            state_mod.save_calibration(self.meta.short_name, rate_sec, self.meta.train_title)
                            self.log("info", f"实测节奏：约 {int(rate_sec)} 秒/学时（已保存，供下次分批参考）")
                    except Exception:
                        pass
                ms = new_ms
                snap = new_snap
                self._emit(snap)
                self.log("info", f"学时核对：【{ms.title}】已学习 {new_ms.studied:.2f}，已认定 {new_ms.recognized:.2f}/{new_ms.cap:.2f}（本次 +{max(0.0, gained_rec):.2f}）")
                self._log_progress(snap)
                if snap.complete or new_ms.complete:
                    confirmed_done = True
                    break
                if gained_rec > 0.002:
                    fail_streak = 0
                else:
                    fail_streak += 1
                    total_fail += 1
                    self.log("warn", f"该视频播完后平台学时暂未增加（连续 {fail_streak} 次，可能平台延迟入账）")
                    if fail_streak >= 3:
                        # 服务端可能有延迟，稍等再回主页刷新一次
                        self._wait(5.0)
                        c2, m2 = self._read_progress()
                        if c2 is not None:
                            s2 = progress_mod.snapshot(self.meta, c2)
                            ms2 = next((s for s in s2.states if s.key == ms.key), new_ms)
                            snap = s2
                            self._emit(snap)
                            if snap.complete or ms2.complete:
                                confirmed_done = True
                                break
                            if ms2.recognized - new_ms.recognized > 0.002:
                                fail_streak = 0
                                ms = ms2
                                self.log("info", f"学时核对（延迟入账）：【{ms.title}】已认定 {ms2.recognized:.2f}/{ms2.cap:.2f}")
                                continue
                        if total_fail >= 8:
                            self.log("error", "多次观看后平台学时仍未增加，可能账号学习记录受限或平台规则变化，已停止。请在浏览器中检查学习记录。")
                            self._set_status("学时未入账")
                            return "error"
                        bad_res.add(res.resource_id)
                if acc >= planned * 0.985:
                    break

            if self.stop_event.is_set():
                return "stopped"
            if got_login:
                if not self._wait_for_login():
                    return "stopped"
                cmap2, msg2 = self._read_progress_retry(2)
                if cmap2 is not None:
                    snap = progress_mod.snapshot(self.meta, cmap2)
                    self._emit(snap)
                continue
            if confirmed_done:
                # 以平台记录复核一次，再决定是否全部完成/进入下一个模块
                cmap_d, _md = self._read_progress_retry(2)
                if cmap_d is not None:
                    snap = progress_mod.snapshot(self.meta, cmap_d)
                    self._emit(snap)
                    self._log_progress(snap)
                if snap.complete:
                    self.log("success", f"全部 {snap.overall_cap:g} 学时已认定完成！")
                    self._set_status("已完成")
                    return "completed"
                continue
            if acc >= planned * 0.985:
                continue
            if attempted == 0 and acc <= 0:
                blocked_modules.add(ms.key)
                self.log("warn", f"模块【{ms.title}】没有可播放的新视频，暂时跳过该模块")
                continue

            # 候选视频都试过仍未达标：刷新一次平台记录，仍未达标则跳过该模块
            new_cmap, pmsg = self._read_progress_retry(2)
            if new_cmap is not None:
                snap = progress_mod.snapshot(self.meta, new_cmap)
                self._emit(snap)
                self._log_progress(snap)
                if snap.complete:
                    self.log("success", f"全部 {snap.overall_cap:g} 学时已认定完成！")
                    self._set_status("已完成")
                    return "completed"
                ms_now = next((s for s in snap.states if s.key == ms.key), ms)
                if ms_now.complete:
                    continue
            blocked_modules.add(ms.key)
            self.log("warn", f"模块【{ms.title}】的视频已全部看过，平台学时仍未达标，暂时跳过该模块")

        return "stopped"

    # ---------- 生命周期 ----------
    def _cleanup(self):
        try:
            if self._context is not None:
                self._context.close()
        except Exception:
            pass
        self._context = None
        self._page = None
        try:
            if self._log_fp is not None:
                self._log_fp.close()
        except Exception:
            pass
        self._log_fp = None

    def run(self):
        try:
            from playwright.sync_api import sync_playwright
        except Exception as e:
            self._log_safe(f"缺少 Playwright 依赖：{e}")
            self._set_status("环境缺少依赖")
            self._finished_cb("error")
            return
        try:
            paths.logs_dir().mkdir(parents=True, exist_ok=True)
            log_path = self.settings.get("log_path")
            if log_path:
                # 与专题解析日志共用同一个运行日志文件（追加写入）
                self._log_fp = open(log_path, "a", encoding="utf-8")
            else:
                self._log_fp = open(paths.logs_dir() / f"run_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log",
                                    "w", encoding="utf-8")
        except Exception:
            self._log_fp = None
        # 每次任务使用新的引擎；日志初始化期间收到的停止请求同样有效。
        result = "error"
        try:
            if self.stop_event.is_set():
                result = "stopped"
                return
            self._set_status("正在启动浏览器…")
            m = self.meta
            self.log("info", f"专题：{m.train_title}（{m.short_name}）｜网址：{m.train_url}｜"
                             f"{len(m.modules)} 个模块 / {sum(len(x.resources) for x in m.modules)} 个视频 / 共 {m.total_cap:g} 学时")
            self.log("info", f"教师暑期研修自动学习助手启动（目标：{m.total_cap:g} 学时，原生网页学习：{PLAY_RATE:g}x 静音由网页自身播放计时，平台确认学时达标即止）")
            with sync_playwright() as pw:
                self._pw = pw
                if self.stop_event.is_set():
                    result = "stopped"
                    return
                self._context = self._launch()
                if self.stop_event.is_set():
                    result = "stopped"
                    return
                self._page = self._initial_page()
                self._attach_page(self._page)
                try:
                    self._page.bring_to_front()
                except Exception:
                    pass
                self._goto_training(self._page)
                self._wait(2.5)
                if self.stop_event.is_set():
                    result = "stopped"
                    return
                if not self._is_logged_in(self._page):
                    if not self._wait_for_login():
                        result = "stopped"
                        return
                else:
                    self.log("success", "已检测到登录状态")
                self._set_status("运行中")
                result = self._study_loop()
        except Exception as e:
            self.log("error", f"运行异常：{type(e).__name__}: {e}")
            try:
                self.log("error", traceback.format_exc().strip().splitlines()[-1])
            except Exception:
                pass
            self._set_status("运行出错")
            result = "error"
        finally:
            self._cleanup()
            if self.stop_event.is_set() and result not in ("completed",):
                if result != "error":
                    result = "stopped"
                self._set_status("已停止")
            try:
                self._finished_cb(result)
            except Exception:
                pass

# -*- coding: utf-8 -*-
"""自动学习引擎：签到 → 章节测验 → 视频播放/续播 → 文章阅读 → 切下一项 → 完成检测。

设计要点：
- 通过 CDP 连接系统 Edge/Chrome，复用真实浏览器与持久化登录态；
- 所有页面操作都尽量用「文本 + 语义」启发式，不依赖某一平台的固定 class；
- 所有异常可恢复：视频卡住自动重试、刷新；会话过期自动等待/引导登录；
- 进度落盘，支持断点续学与重复运行不重复统计。
"""
import asyncio
import math
import hashlib
import re
import time
import traceback
from datetime import date
from urllib.parse import urlparse

from . import quiz, rules as rules_mod
from . import APP_TITLE, __version__
from .browser import ensure_browser
from .progress import ProgressStore, norm_signature
from .runlog import RunLog

# ============================================================
# 注入到页面的 JS 工具
# ============================================================

_VIS_JS = r"""
  const __clean = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const __vis = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    const s = getComputedStyle(el);
    if (s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity || '1') === 0) return false;
    return true;
  };
  const __inpOk = (inp) => {
    if (!inp || inp.disabled) return false;
    if (__vis(inp)) return true;
    const lab = inp.closest('label');
    if (lab && __vis(lab)) return true;
    const p = inp.parentElement;
    return !!(p && __vis(p));
  };
"""

PASSWORD_STATE_JS = r"""() => {
  const vis = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    const s = getComputedStyle(el);
    return !(s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity || '1') === 0);
  };
  const pw = Array.from(document.querySelectorAll("input[type='password']")).filter(vis);
  return { has_password: pw.length > 0, url: location.href, title: document.title };
}"""

FILL_LOGIN_JS = r"""(args) => {
  __VIS__
  const setVal = (el, val) => {
    const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    const desc = Object.getOwnPropertyDescriptor(proto, 'value');
    if (desc && desc.set) desc.set.call(el, val); else el.value = val;
    el.dispatchEvent(new Event('input', {bubbles: true}));
    el.dispatchEvent(new Event('change', {bubbles: true}));
  };
  const pwInputs = Array.from(document.querySelectorAll("input[type='password']")).filter(__vis);
  if (!pwInputs.length) return {password_found: false};
  const pw = pwInputs[0];
  let user = null;
  for (const s of (args.username_selectors || [])) {
    try {
      const els = Array.from(document.querySelectorAll(s)).filter(el =>
        __vis(el) && el !== pw && !['password', 'hidden', 'checkbox', 'radio', 'submit', 'button'].includes(el.type)
      );
      if (els.length) { user = els[0]; break; }
    } catch (e) {}
  }
  if (!user) {
    const texts = Array.from(document.querySelectorAll("input[type='text'], input[type='tel'], input[type='email'], input:not([type])"))
      .filter(el => __vis(el) && (el.compareDocumentPosition(pw) & Node.DOCUMENT_POSITION_FOLLOWING));
    user = texts.length ? texts[texts.length - 1] : null;
  }
  let user_filled = false;
  if (user && args.username) { setVal(user, args.username); user_filled = true; }
  setVal(pw, args.password || '');
  return {password_found: true, user_filled: user_filled, pass_filled: true};
}""".replace("__VIS__", _VIS_JS)

CLICK_LOGIN_JS = r"""(args) => {
  __VIS__
  const match = (t) => (args.submit_texts || []).some(x => t === x || (t.length <= 8 && t.includes(x)));
  for (const s of (args.submit_selectors || [])) {
    try {
      for (const el of document.querySelectorAll(s)) {
        if (__vis(el)) { el.click(); return {clicked: true, text: __clean(el.innerText) || s}; }
      }
    } catch (e) {}
  }
  const nodes = Array.from(document.querySelectorAll("button, a, input[type='submit'], input[type='button'], div, span"));
  for (const el of nodes) {
    if (!__vis(el)) continue;
    const txt = __clean(el.innerText || el.value || '');
    if (!txt || txt.length > 10) continue;
    if (!match(txt)) continue;
    let inner = false;
    for (const ch of el.querySelectorAll("button, a, span, div")) {
      const ct = __clean(ch.innerText || '');
      if (ct && ct.length <= 10 && match(ct)) { inner = true; break; }
    }
    if (inner) continue;
    el.scrollIntoView({block: 'center'});
    el.click();
    return {clicked: true, text: txt};
  }
  return {clicked: false};
}""".replace("__VIS__", _VIS_JS)

POPUP_DISMISS_JS = r"""(args) => {
  __VIS__
  const dialogs = [];
  for (const s of (args.dialog_selectors || [])) {
    try { document.querySelectorAll(s).forEach(el => { if (__vis(el)) dialogs.push(el); }); } catch (e) {}
  }
  const clicked = [];
  const texts = args.dismiss_texts || [];
  for (const dlg of dialogs) {
    if (!__vis(dlg)) continue;
    let done = false;
    const nodes = Array.from(dlg.querySelectorAll("button, a, span, div, p"));
    for (const el of nodes) {
      if (!__vis(el)) continue;
      const txt = __clean(el.innerText || '');
      if (!txt || txt.length > 12 || !texts.includes(txt)) continue;
      let inner = false;
      for (const ch of el.querySelectorAll("button, a, span, div")) {
        const ct = __clean(ch.innerText || '');
        if (ct && ct.length <= 12 && texts.includes(ct)) { inner = true; break; }
      }
      if (inner) continue;
      el.click(); clicked.push(txt); done = true; break;
    }
    if (done) continue;
    const closers = Array.from(dlg.querySelectorAll(
      "[class*='close'], [aria-label='Close'], [aria-label='关闭'], .el-dialog__headerbtn, .layui-layer-close, .ant-modal-close, .van-popup__close-icon"));
    for (const c of closers) { if (__vis(c)) { c.click(); clicked.push('[x]'); break; } }
  }
  return {clicked: clicked};
}""".replace("__VIS__", _VIS_JS)

CHECKIN_JS = r"""(args) => {
  __VIS__
  const bodyText = document.body ? (document.body.innerText || '') : '';
  const doneVisible = (args.done_texts || []).some(t => bodyText.includes(t));
  const nodes = Array.from(document.querySelectorAll("button, a, span, div, li, p, label, i"));
  const matches = [];
  for (const el of nodes) {
    if (!__vis(el)) continue;
    const txt = __clean(el.innerText || '');
    if (!txt || txt.length > 8) continue;
    if (!(args.click_texts || []).includes(txt)) continue;
    if ((args.done_texts || []).some(t => txt.includes(t))) continue;
    let inner = false;
    for (const ch of el.querySelectorAll("button, a, span, div, li, p")) {
      const ct = __clean(ch.innerText || '');
      if (ct && (args.click_texts || []).includes(ct)) { inner = true; break; }
    }
    if (inner) continue;
    let p = el.parentElement, pText = '';
    for (let i = 0; i < 2 && p; i++) { pText += ' ' + (p.innerText || ''); p = p.parentElement; }
    if ((args.done_texts || []).some(t => pText.includes(t))) continue;
    let d = 0, n = el; while (n && n !== document.body) { d++; n = n.parentElement; }
    matches.push({el: el, txt: txt, depth: d});
  }
  if (!matches.length) return {clicked: false, doneVisible: doneVisible};
  matches.sort((a, b) => b.depth - a.depth);
  const m = matches[0];
  m.el.scrollIntoView({block: 'center'});
  m.el.click();
  return {clicked: true, text: m.txt, doneVisible: doneVisible};
}""".replace("__VIS__", _VIS_JS)

VIDEO_STATE_JS = r"""() => {
  const vids = Array.from(document.querySelectorAll("video"));
  if (!vids.length) return {found: false};
  let best = -1, bestArea = 0;
  vids.forEach((v, i) => {
    const r = v.getBoundingClientRect();
    const s = getComputedStyle(v);
    if (r.width > 60 && r.height > 40 && s.display !== 'none' && s.visibility !== 'hidden') {
      const a = r.width * r.height;
      if (a > bestArea) { bestArea = a; best = i; }
    }
  });
  if (best < 0) return {found: false};
  const v = vids[best];
  const d = (typeof v.duration === 'number' && isFinite(v.duration)) ? v.duration : 0;
  const t = (typeof v.currentTime === 'number' && isFinite(v.currentTime)) ? v.currentTime : 0;
  let label = '';
  try {
    let n = v.parentElement;
    for (let i = 0; i < 6 && n && n !== document.body; i++, n = n.parentElement) {
      const h = n.querySelector('h1, h2, h3, h4, h5, .title, .chapter-name, .lesson-title, .video-title');
      const ht = h ? String(h.innerText || '').replace(/\s+/g, ' ').trim() : '';
      if (ht) { label = ht.slice(0, 80); break; }
    }
  } catch (e) {}
  return {
    found: true, index: best, count: vids.length,
    paused: !!v.paused, ended: !!v.ended, t: t, d: d,
    readyState: v.readyState || 0, rate: v.playbackRate || 1, muted: !!v.muted,
    src: String(v.currentSrc || v.src || '').slice(0, 160),
    label: label,
    error: v.error ? (v.error.code || 0) : 0,
    title: document.title || '',
  };
}"""

VIDEO_PLAY_JS = r"""(args) => {
  const v = document.querySelectorAll("video")[args.index];
  if (!v) return {ok: false, reason: 'no_video'};
  try { v.muted = !!args.mute; } catch (e) {}
  try { v.playbackRate = args.speed; } catch (e) {}
  try {
    const p = v.play();
    if (p && p.catch) p.catch(() => {});
    return {ok: true, paused: !!v.paused, rate: v.playbackRate || 1};
  } catch (e) {
    return {ok: false, reason: String(e)};
  }
}"""

VIDEO_KEEP_JS = r"""(args) => {
  const v = document.querySelectorAll("video")[args.index];
  if (!v) return {ok: false};
  try { v.muted = !!args.mute; } catch (e) {}
  try { if (Math.abs((v.playbackRate || 1) - args.speed) > 0.01) v.playbackRate = args.speed; } catch (e) {}
  if (args.force_play) {
    try { const p = v.play(); if (p && p.catch) p.catch(() => {}); } catch (e) {}
  }
  return {ok: true, paused: !!v.paused, t: v.currentTime || 0, d: (isFinite(v.duration) ? v.duration : 0)};
}"""

VIDEO_PAUSE_JS = r"""(args) => {
  const v = document.querySelectorAll("video")[args.index];
  if (!v) return {ok: false};
  try { v.pause(); } catch (e) {}
  return {ok: true};
}"""

# ---------- 题目块识别（提取与作答共用同一套逻辑，保证下标一致） ----------
_QUIZ_HELPERS = r"""
  const __optText = (inp) => {
    let t = '';
    if (inp.id) {
      try { const l = document.querySelector('label[for="' + CSS.escape(inp.id) + '"]'); if (l) t = l.innerText || ''; } catch (e) {}
    }
    if (!t) { const l = inp.closest('label'); if (l) t = l.innerText || ''; }
    if (!t && inp.nextElementSibling) t = inp.nextElementSibling.innerText || '';
    if (!t && inp.parentElement) t = inp.parentElement.innerText || '';
    return __clean(t).slice(0, 300);
  };
  const __inpAll = (root) => Array.from((root || document).querySelectorAll("input[type=radio], input[type=checkbox]")).filter(__inpOk);
  const __buildBlocks = (args) => {
    let blocks = [];
    for (const s of (args.container_selectors || [])) {
      try {
        document.querySelectorAll(s).forEach(el => { if (__vis(el) && __inpAll(el).length >= 1) blocks.push(el); });
      } catch (e) {}
    }
    if (!blocks.length) {
      const inputs = __inpAll(document);
      const seen = new Set();
      for (const inp of inputs) {
        let node = inp.parentElement, best = null;
        for (let i = 0; i < 9 && node && node !== document.body; i++, node = node.parentElement) {
          const cnt = __inpAll(node).length;
          if (cnt >= 2 && __clean(node.innerText || '').length >= 4) { best = node; break; }
        }
        if (!best) continue;
        // 向上扩展：父级没有引入新的输入框 => 把题干一起包进来
        while (best.parentElement && best.parentElement !== document.body) {
          const par = best.parentElement;
          const parCnt = __inpAll(par).length;
          const myCnt = __inpAll(best).length;
          const parLen = __clean(par.innerText || '').length;
          const myLen = __clean(best.innerText || '').length;
          if (parCnt === myCnt && parLen <= myLen + 500) best = par;
          else break;
        }
        if (!seen.has(best)) { seen.add(best); blocks.push(best); }
      }
    }
    blocks = blocks.filter((el, i) => blocks.indexOf(el) === i);
    blocks = blocks.filter(el => !blocks.some(o => o !== el && el.contains(o)));
    return blocks;
  };
"""

QUIZ_EXTRACT_JS = (r"""(args) => {
  __VIS__
""" + _QUIZ_HELPERS + r"""
  const blocks = __buildBlocks(args);
  const out = [];
  blocks.forEach((block, bi) => {
    if (!__vis(block)) return;
    const ins = __inpAll(block);
    if (!ins.length) return;
    const type = ins[0].type === 'checkbox' ? 'checkbox' : 'radio';
    const options = ins.map((inp, oi) => ({
      i: oi, text: __optText(inp), checked: !!inp.checked, value: inp.value || ''
    }));
    const optKeys = options.map(o => __clean(o.text)).filter(Boolean);
    const rawLines = (block.innerText || '').split('\n').map(__clean).filter(Boolean);
    const stemLines = [];
    for (const ln of rawLines) {
      const looksOpt = /^[A-H]\s*[\.、．:：\)）]/.test(ln) ||
        optKeys.some(k => k === ln || (ln.length >= 2 && (k.startsWith(ln) || ln.startsWith(k))));
      if (stemLines.length && looksOpt) break;
      if (looksOpt && !stemLines.length) break;
      stemLines.push(ln);
      if (stemLines.join('').length > 500) break;
    }
    let stem = stemLines.join('\n').trim();
    if (!stem) stem = rawLines.slice(0, 2).join(' ');
    out.push({
      idx: bi, text: stem, type: type, options: options,
      answered: options.some(o => o.checked)
    });
  });
  return out;
}""").replace("__VIS__", _VIS_JS)

QUIZ_APPLY_JS = (r"""(args) => {
  __VIS__
""" + _QUIZ_HELPERS + r"""
  const blocks = __buildBlocks(args);
  const answers = args.answers || {};
  let applied = 0, checkedCount = 0;
  const labelOf = (inp) => {
    if (inp.id) { try { const l = document.querySelector('label[for="' + CSS.escape(inp.id) + '"]'); if (l) return l; } catch (e) {} }
    return inp.closest('label');
  };
  blocks.forEach((block, bi) => {
    const want = answers[String(bi)];
    if (!want || !want.length) return;
    const ins = __inpAll(block);
    if (!ins.length) return;
    want.forEach(oi => {
      const inp = ins[oi];
      if (!inp) return;
      if (!inp.checked) {
        const lab = labelOf(inp);
        (lab || inp).click();
        if (!inp.checked) inp.click();
      }
      if (inp.checked) checkedCount++;
      inp.dispatchEvent(new Event('input', {bubbles: true}));
      inp.dispatchEvent(new Event('change', {bubbles: true}));
    });
    applied++;
  });
  // 在题目块外层查找提交按钮
  let submit = null, submitText = '';
  const texts = args.submit_texts || [];
  const matchBtn = (el) => {
    if (!__vis(el)) return false;
    const t = __clean(el.innerText || el.value || '');
    if (!t || t.length > 10) return false;
    return texts.some(x => t === x || t.includes(x));
  };
  if (blocks.length) {
    let node = blocks[0].parentElement;
    for (let i = 0; i < 9 && node && node !== document.body && !submit; i++, node = node.parentElement) {
      const btns = Array.from(node.querySelectorAll("button, a, input[type='submit'], input[type='button'], div[role='button'], span"));
      for (const b of btns) {
        if (matchBtn(b)) { submit = b; submitText = __clean(b.innerText || b.value || ''); break; }
      }
    }
  }
  let submitted = false;
  if (submit && args.click_submit !== false) {
    submit.scrollIntoView({block: 'center'});
    submit.click();
    submitted = true;
  }
  return {blocks: blocks.length, applied: applied, checked: checkedCount, submitted: submitted, submitText: submitText};
}""").replace("__VIS__", _VIS_JS)

CONFIRM_DIALOG_JS = r"""(args) => {
  __VIS__
  const dlgs = [];
  for (const s of (args.dialog_selectors || [])) {
    try { document.querySelectorAll(s).forEach(el => { if (__vis(el)) dlgs.push(el); }); } catch (e) {}
  }
  const texts = args.confirm_texts || [];
  for (const dlg of dlgs) {
    const btns = Array.from(dlg.querySelectorAll("button, a, span, div"));
    for (const b of btns) {
      if (!__vis(b)) continue;
      const t = __clean(b.innerText || '');
      if (!t || t.length > 8 || !texts.includes(t)) continue;
      let inner = false;
      for (const ch of b.querySelectorAll("button, a, span, div")) {
        const ct = __clean(ch.innerText || '');
        if (ct && ct.length <= 8 && texts.includes(ct)) { inner = true; break; }
      }
      if (inner) continue;
      b.click();
      return {clicked: true, text: t};
    }
  }
  return {clicked: false};
}""".replace("__VIS__", _VIS_JS)

ARTICLE_INFO_JS = r"""(args) => {
  __VIS__
  const bodyText = __clean(document.body ? document.body.innerText : '');
  let art = null, bestLen = 0;
  for (const s of (args.article_selectors || [])) {
    try {
      document.querySelectorAll(s).forEach(el => {
        if (!__vis(el)) return;
        const len = __clean(el.innerText || '').length;
        if (len > bestLen) { bestLen = len; art = el; }
      });
    } catch (e) {}
  }
  if (!art || bestLen < 250) return {ok: false, reason: 'no_article', bestLen: bestLen};
  if (!(args.task_texts || []).some(t => bodyText.includes(t))) return {ok: false, reason: 'not_task'};
  // 页面上正在放视频时不当做阅读任务
  if (Array.from(document.querySelectorAll('video')).some(__vis)) return {ok: false, reason: 'has_video'};
  const height = Math.max(document.documentElement.scrollHeight, document.body.scrollHeight, art.scrollHeight || 0);
  const viewport = window.innerHeight || 800;
  const doneMarker = (args.done_texts || []).some(t => bodyText.includes(t));
  return {
    ok: true, title: document.title || '', url: location.href,
    height: height, viewport: viewport, len: bestLen, doneMarker: doneMarker
  };
}""".replace("__VIS__", _VIS_JS)

CLICK_CANDIDATES_JS = r"""(args) => {
  __VIS__
  const texts = args.texts || [];
  const finished = args.finishedTexts || [];
  const exactAllowed = args.exactAllowed || [];
  const skip = args.skipKeys || [];
  const all = Array.from(document.querySelectorAll("a, button, li, div, span, p, dd, h3, h4"));
  const cands = [];
  for (const el of all) {
    if (!__vis(el)) continue;
    if (el.querySelector("input, textarea, select, video")) continue;
    if (el.closest(".el-dialog, .ant-modal, .layui-layer, [role='dialog']")) continue;
    const txt = __clean(el.innerText || el.textContent || '');
    if (!txt || txt.length > 60) continue;
    if (!texts.some(t => txt === t || txt.includes(t))) continue;
    if (finished.some(t => txt.includes(t))) continue;
    if (txt.length < 5 && !exactAllowed.includes(txt)) continue;
    // 只要最内层匹配元素（与顶层候选同一套有效性规则）
    let inner = false;
    for (const ch of el.querySelectorAll("a, button, li, div, span, p")) {
      const ct = __clean(ch.innerText || '');
      if (!ct || ct.length > 60) continue;
      if (!texts.some(t => ct === t || ct.includes(t))) continue;
      if (finished.some(t => ct.includes(t))) continue;
      if (ct.length < 5 && !exactAllowed.includes(ct)) continue;
      inner = true; break;
    }
    if (inner) continue;
    const cls = typeof el.className === 'string' ? el.className : '';
    if (el.disabled || /disabled|is-disabled/i.test(cls) || el.getAttribute('aria-disabled') === 'true') continue;
    const par = el.parentElement;
    if (par && (par.disabled || par.getAttribute('aria-disabled') === 'true' || /disabled/i.test(typeof par.className === 'string' ? par.className : ''))) continue;
    const a = el.closest('a');
    const href = el.getAttribute('href') || (a ? a.getAttribute('href') : '') || '';
    const key = args.pageKey + '|' + txt + '|' + href;
    if (skip.includes(key)) continue;
    let d = 0, n = el; while (n && n !== document.body) { d++; n = n.parentElement; }
    cands.push({_el: el, key: key, text: txt, tag: el.tagName, href: href, depth: d});
  }
  if (!cands.length) return {clicked: false};
  cands.sort((a, b) => (a.text.length - b.text.length) || (b.depth - a.depth));
  const c = cands[0];
  c._el.scrollIntoView({block: 'center'});
  c._el.click();
  return {clicked: true, key: c.key, text: c.text, tag: c.tag, href: c.href};
}""".replace("__VIS__", _VIS_JS)

COMPLETE_JS = r"""(args) => {
  const body = ((document.body ? document.body.innerText : '') || '').replace(/\s+/g, ' ');
  for (const t of (args.complete_texts || [])) {
    if (t && body.includes(t)) return {complete: true, reason: t};
  }
  return {complete: false};
}"""


# ============================================================
# 小工具
# ============================================================

def fmt_duration(sec: float) -> str:
    sec = int(max(0, sec))
    h, m, s = sec // 3600, (sec % 3600) // 60, sec % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def shorten(text: str, n: int = 36) -> str:
    t = re.sub(r"\s+", " ", (text or "")).strip()
    return t if len(t) <= n else t[: n - 1] + "…"


def normalize_url(u: str) -> str:
    u = (u or "").strip()
    if not u:
        return ""
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://", u):
        u = "https://" + u
    return u


def _url_key(u: str) -> str:
    return re.sub(r"#.*$", "", (u or "").rstrip("/")).lower()


# ---------- 断网检测（突然断网时等待恢复，而不是误报错/误判完成） ----------
_NET_ERR_HINTS = (
    "ERR_INTERNET_DISCONNECTED", "ERR_NAME_NOT_RESOLVED", "ERR_NAME_RESOLUTION_FAILED",
    "ERR_CONNECTION", "ERR_NETWORK", "ERR_TIMED_OUT", "ERR_PROXY", "ERR_ADDRESS_UNREACHABLE",
    "ERR_SOCKET", "ERR_EMPTY_RESPONSE", "ERR_TUNNEL", "net::ERR", "NS_ERROR_",
    "getaddrinfo", "ENOTFOUND", "ECONNREFUSED", "ECONNRESET", "ETIMEDOUT", "EHOSTUNREACH",
    "NetworkError", "Failed to fetch", "network error", "socket hang up",
    "目标计算机积极拒绝", "因为目标计算机积极拒绝",
)


def is_net_error(err) -> bool:
    """异常/报错文本是否属于「网络不通 / 连接被断开 / 超时」这类可恢复的网络错误。"""
    try:
        s = str(err or "")
    except Exception:
        return False
    sl = s.lower()
    return any((h.lower() in sl) for h in _NET_ERR_HINTS)


def _probe_hosts(url: str = ""):
    hosts = []
    try:
        h = urlparse(normalize_url(url or "")).hostname
        if h:
            hosts += [(h, 443), (h, 80)]
    except Exception:
        pass
    hosts += [("223.5.5.5", 443), ("119.29.29.29", 443), ("www.baidu.com", 443)]
    return hosts


def network_online(url: str = "", timeout: float = 3.0) -> bool:
    """判断当前能否联网：先探测目标网站，再探测公共 DNS / 百度（任一可连即视为在线）。"""
    import socket
    for h, port in _probe_hosts(url):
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
# 引擎
# ============================================================

class LearningEngine:
    def __init__(self, settings: dict, rules: dict = None,
                 on_log=None, on_status=None, on_stats=None, on_progress=None):
        self.settings = settings
        self.rules = rules or rules_mod.load_rules()
        self.url = normalize_url(settings.get("course_url", ""))
        self._log_cb = on_log or (lambda level, msg: None)
        self._status_cb = on_status or (lambda text: None)
        self._stats_cb = on_stats or (lambda counts: None)
        self._progress_cb = on_progress or (lambda info: None)
        self._last_progress_sig = None

        self.store = ProgressStore(self.url)
        # 控制标志：GUI 线程直接调用 request_stop() / set_paused()
        import threading as _threading
        self.stop_event = _threading.Event()
        self.pause_event = _threading.Event()

        self._pw = None
        self._browser = None
        self._context = None
        self._active_page = None
        self._browser_info = None
        self._hooked = set()

        self._bank = []
        self._bank_path = None
        self._click_cooldown = {}
        self._checkin_done_keys = set()
        self._submitted_quizzes = set()
        self._quiz_partial_sig = ""
        self._quiz_retry_sig = ""
        self._idle_logged = False
        self._idle_reloads = 0
        self._login_attempted_url = None
        self._status_text = ""
        self._last_detect_ts = 0.0
        self._detect_tries = 0
        self._tried_center_click = False
        self.site = None
        # 运行日志文件（数据/logs/学习日志_*.txt）；初始化失败不影响主流程
        self.runlog = None
        if settings.get("save_log", True):
            try:
                self.runlog = RunLog()
            except Exception:
                self.runlog = None

    # ---------- 回调 ----------
    def log(self, level: str, msg: str):
        if self.runlog is not None:
            self.runlog.write(level, msg)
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

    def _effective_stats(self) -> dict:
        """统计卡与完成日志统一使用的有效计数：
        站点适配器上报的总数/已完成课程/测验优先（包含平台上早已学完、本次无需再学的部分），
        其余（已看课时等）用本地进度标记计数。"""
        try:
            counts = dict(self.store.counts())
        except Exception:
            counts = {}
        ov = dict(getattr(self, "_stats_override", None) or {})

        def _n(v):
            try:
                return max(0, int(v or 0))
            except Exception:
                return 0

        video = _n(counts.get("video", 0))
        quiz = _n(ov["quiz"]) if ov.get("quiz") is not None else _n(counts.get("quiz", 0))
        if ov.get("total") is not None:
            total = _n(ov.get("total"))
        else:
            total = video + _n(counts.get("course", 0)) + quiz
        course = _n(ov["course"]) if ov.get("course") is not None else _n(counts.get("course", 0))
        if total and course > total:
            total = course
        counts["total"] = total
        counts["course"] = course
        counts["remaining"] = max(0, total - course)
        counts["quiz"] = quiz
        counts["video"] = video
        return counts

    def _emit_stats(self):
        """上报界面统计卡：总课程数量 / 已完成课程 / 剩余课程 / 测试题。
        站点适配器可用 report_stats() 指定「总课程数量 / 已完成课程」；否则按本地完成计数推算。"""
        try:
            self._stats_cb(self._effective_stats())
        except Exception:
            pass

    def report_stats(self, total=None, course=None, quiz=None):
        """站点适配器上报统计卡数据（总课程数量 / 已完成课程 / 测试题）；剩余课程自动算。"""
        ov = dict(getattr(self, "_stats_override", None) or {})
        for k, v in (("total", total), ("course", course), ("quiz", quiz)):
            if v is not None:
                try:
                    ov[k] = max(0, int(v))
                except Exception:
                    pass
        self._stats_override = ov
        self._emit_stats()

    def report_progress(self, percent, detail: str = "", done: bool = False):
        """上报学习进度（0~100），供界面进度条实时显示。
        仅当百分比/说明/完成标记变化时才回调，避免重复消息刷屏。"""
        try:
            value = float(percent)
            if not math.isfinite(value):
                return
            p = round(max(0.0, min(100.0, value)), 2)
        except Exception:
            return
        detail = str(detail or "")
        sig = (p, detail, bool(done))
        if sig == self._last_progress_sig:
            return
        self._last_progress_sig = sig
        try:
            self.store.set_last_progress(p, detail, bool(done))  # 重新打开软件时进度条恢复到上次位置
        except Exception:
            pass
        try:
            self._progress_cb({"percent": p, "detail": detail, "done": bool(done)})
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

    # ---------- 基础 ----------
    async def _sleep(self, sec: float) -> bool:
        """可被停止打断的 sleep；返回 False 表示已请求停止。"""
        end = time.time() + max(0.0, sec)
        while True:
            if self.stop_event is not None and self.stop_event.is_set():
                return False
            left = end - time.time()
            if left <= 0:
                return True
            await asyncio.sleep(min(0.2, max(0.02, left)))

    async def _wait_if_paused(self):
        announced = False
        while self.pause_event is not None and self.pause_event.is_set():
            if self.stop_event is not None and self.stop_event.is_set():
                return
            if not announced:
                announced = True
                self._set_status("已暂停")
            await asyncio.sleep(0.25)
        if announced:
            self._set_status("运行中")

    # ---------- 断网等待 / 断点回显 ----------
    async def _network_ok(self) -> bool:
        """当前是否能联网（探测失败时不要误判：异常一律当作在线，交给正常重试逻辑）。"""
        try:
            return await asyncio.to_thread(network_online, self.url, 3.0)
        except Exception:
            try:
                return network_online(self.url, 3.0)
            except Exception:
                return True

    async def _wait_network(self, why: str = "") -> bool:
        """断网时暂停推进、等网络恢复后自动继续（不误报错退出、不误判完成、不消耗重试次数）。
        返回 False 表示期间被请求停止。"""
        if self.stop_event is not None and self.stop_event.is_set():
            return False
        if await self._network_ok():
            return True
        extra = f"（{shorten(str(why), 60)}）" if why else ""
        self.log("warn", f"检测到网络已断开或平台暂时连不上{extra}，已暂停推进并等待网络恢复…（已学进度不会丢失）")
        self._set_status("网络已断开 · 等待恢复")
        t0 = time.time()
        last_note = 0.0
        while not (self.stop_event is not None and self.stop_event.is_set()):
            await asyncio.sleep(2.5)
            if await self._network_ok():
                self.log("success", f"网络已恢复（断开约 {int(time.time() - t0)} 秒），自动继续学习")
                self._set_status("运行中")
                return True
            elapsed = time.time() - t0
            if elapsed - last_note >= 60:
                last_note = elapsed
                self.log("info", f"仍在等待网络恢复…（已等待 {int(elapsed)} 秒，已学进度已保存）")
        return False

    def _log_resume_hint(self):
        """开始运行前回显上次的断点：异常中断提示 + 上次学到哪。"""
        try:
            if self.store.recovered_from:
                src = "备份（.bak）" if self.store.recovered_from == "bak" else "临时文件（.tmp）"
                self.log("warn", f"上次本地进度文件没有写完（突然关闭/断电），已自动从{src}恢复；平台记录不受影响。")
        except Exception:
            pass
        try:
            if self.store.interrupted:
                self.log("warn", "检测到上次学习是异常中断（软件被直接关闭/断电/崩溃，未正常收尾）；平台学习记录仍然保留，本次会自动按平台进度接着学。")
        except Exception:
            pass
        try:
            self._log_partial_hint(self.store.last_partial())
        except Exception:
            pass

    def _log_partial_hint(self, partial):
        try:
            if not isinstance(partial, dict) or not partial:
                return
            pos = float(partial.get("pos") or 0)
            total = float(partial.get("total") or 0)
            if partial.get("kind") == "video":
                if total > 0 and pos >= total * 0.98:
                    desc = f"已看完（{fmt_duration(pos)}）"
                else:
                    desc = f"看到 {fmt_duration(pos)}" + (f" / 共 {fmt_duration(total)}" if total > 0 else "")
            else:
                desc = (f"{fmt_duration(pos)} / {fmt_duration(total)}" if total > 0 else fmt_duration(pos))
            self.log("info", f"上次学习位置：{shorten(str(partial.get('label') or ''), 40)}（{desc}，记录于 {partial.get('at') or '?'}）；本次会从平台记录的进度接着学。")
        except Exception:
            pass

    @staticmethod
    async def _eval(frame, script: str, arg=None, default=None):
        try:
            if arg is None:
                return await frame.evaluate(script)
            return await frame.evaluate(script, arg)
        except Exception:
            return default

    def _load_bank(self):
        from . import config as cfg
        p = cfg.ensure_bank_file(self.settings)
        self._bank_path = p
        local = quiz.load_bank(p)
        # 公共题库（随更新包下发到 资源/题库_公共.json）：本地题库匹配不到时兜底，答案有误时靠更新修正
        shared = []
        try:
            sp = cfg.shared_bank_path()
            if sp.exists():
                shared = quiz.load_bank(sp)
        except Exception:
            shared = []
        self._bank = local + shared
        if self._bank:
            extra = f"；另含公共题库 {len(shared)} 条（随更新下发）" if shared else ""
            self.log("info", f"已加载题库：{p.name}（本地 {len(local)} 条{extra}，共 {len(self._bank)} 条）")
        else:
            if p.exists():
                self.log("warn", f"题库为空或格式有误：{p}（可从「编辑题库」查看格式）")

    # ---------- 浏览器/页面 ----------
    async def run(self):
        # 每次启动创建新引擎；不能清掉 UI 在工作线程调度前已发出的停止或暂停。
        if self.stop_event.is_set():
            if self.runlog is not None:
                self.runlog.close()
            self._set_status("已停止")
            return
        from playwright.async_api import async_playwright

        self._set_status("运行中")
        self._log_resume_hint()  # 上次异常中断提示 + 上次学到哪（在清空 partial 之前读）
        self.store.set_status("running")
        self._emit_stats()
        self._load_bank()
        self.log("info", "程序已启动（仅供学习交流）")
        self.log("info", f"{APP_TITLE} {__version__}｜目标网址：{self.url}")
        module = str(self.settings.get('module') or 'auto').lower()
        params = [f"浏览器={self.settings.get('browser', '自动选择')}",
                  f"登录方式={self.settings.get('login_mode', '手动登录（推荐·最通用）')}"]
        if module == 'qlteacher':
            exam = '暂停等待人工完成' if str(self.settings.get('ql_exam_mode')).lower() == 'manual' else '跳过，最后提醒手动完成'
            params.extend(['教师教育网视频=1.0×原速静音（网页原生计时）', f'独立测试={exam}'])
        else:
            params.extend([f"倍速={self.settings.get('playback_rate', 1.0)}×",
                           f"静音={bool(self.settings.get('mute', True))}",
                           f"自动测验={bool(self.settings.get('auto_quiz', True))}"])
            if module == 'ylxue':
                params.append('学习模式=' + ('极速模式' if self.settings.get('fast_finish', False) else '正常模式（按时间原速）'))
        self.log('info', '运行参数：' + '，'.join(params))
        if self.runlog is not None and self.runlog.path:
            self.log("info", f"运行日志文件：{self.runlog.relpath()}")

        failed = False
        try:
            pw = None
            last_err = None
            for attempt in range(2):  # Playwright 驱动偶发首次启动即断开（环境/占用），重试一次
                if self.stop_event.is_set():
                    return
                try:
                    cm = async_playwright()
                    pw = await cm.start()
                    break
                except Exception as e:
                    last_err = e
                    pw = None
                    if attempt == 0:
                        self.log("warn", f"浏览器驱动启动失败，1.5 秒后重试：{type(e).__name__}: {e}")
                        await asyncio.sleep(1.5)
            if pw is None:
                raise last_err or RuntimeError("Playwright 驱动启动失败")
            self._pw = pw
            if self.stop_event.is_set():
                return
            ok = await self._open_browser()
            if not ok:
                failed = True
                self._set_status("出错")
                return
            if self.site is None:
                # 通用流程；若运行中途识别到专用平台会返回 "site"
                await self._main_loop()
            if self.site is not None and not self.stop_event.is_set():
                res = await self.site.run(self)
                if res == "error":
                    failed = True
                    self._set_status("出错")
        except Exception as e:
            failed = True
            self.log("error", f"运行异常：{type(e).__name__}: {e}")
            try:
                tb_text = traceback.format_exc()
                for ln in tb_text.strip().splitlines()[-12:]:
                    self.log("error", ln)
                rpt = ""
                try:
                    from . import bugreport
                    rpt = bugreport.write_report("学习异常", detail=f"{type(e).__name__}: {e}",
                                                 exc_text=tb_text)
                except Exception:
                    rpt = ""
                if rpt:
                    self.log("warn", f"已保存问题记录：{rpt}（可发给作者协助排查）")
            except Exception:
                pass
            self._set_status("出错")
        finally:
            try:
                if self.stop_event.is_set():
                    self.store.set_status("paused")
                elif failed and self.store.data.get("status") != "completed":
                    self.store.set_status("error")
            except Exception:
                pass
            await self._cleanup()
            try:
                if self._pw is not None:
                    await self._pw.stop()
            except Exception:
                pass
            self._pw = None
            try:
                c = self._effective_stats()
                self.log("info", f"本次结束：状态={self.store.data.get('status')}；累计完成：已看课时 {c.get('video', 0)} · "
                                 f"已完成课程 {c.get('course', 0)} · 完成测验 {c.get('quiz', 0)}")
                if self.store.save_error:
                    self.log("warn", f"本地进度未保存，请检查磁盘空间和目录权限。平台进度请在网站核对：{self.store.save_error}")
                elif self.store.data.get("status") != "completed":
                    self.log("info", "本地进度已保存，下次开始时将重新核对平台记录。")
                if self.runlog is not None and self.runlog.path:
                    self.log("info", f"运行日志已保存：{self.runlog.relpath()}")
            except Exception:
                pass
            if self.runlog is not None:
                self.runlog.close()

    async def _open_browser(self):
        self.log("info", "正在准备浏览器…")
        try:
            info = ensure_browser(
                prefer=self.settings.get("browser", "自动选择"),
                headless=bool(self.settings.get("open_browser_headless")),
                log=self.log,
            )
        except Exception as e:
            self.log("error", f"浏览器启动失败：{e}")
            return False
        self._browser_info = info
        port = info["port"]
        try:
            self._browser = await self._pw.chromium.connect_over_cdp(
                f"http://127.0.0.1:{port}", timeout=20000)
        except Exception as e:
            self.log("error", f"连接浏览器调试端口失败：{e}")
            return False
        ctxs = self._browser.contexts
        self._context = ctxs[0] if ctxs else await self._browser.new_context()
        try:
            self._context.on("page", lambda p: asyncio.ensure_future(self._attach_page(p)))
        except Exception:
            pass
        # 复用 about:blank 标签页，避免每次启动多开一个空白标签
        try:
            blanks = [p for p in self._context.pages if not p.is_closed() and (p.url or "") in ("about:blank", "")]
            page = blanks[0] if blanks else await self._context.new_page()
        except Exception:
            page = await self._context.new_page()
        await self._attach_page(page)
        self._active_page = page
        self.log("info", f"正在打开学习页面：{shorten(self.url, 60)}")
        try:
            await page.goto(self.url, wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            self.log("warn", f"页面加载较慢或超时（继续尝试）：{shorten(str(e), 80)}")
            if is_net_error(e):
                await self._wait_network(str(e))
        await asyncio.sleep(1.2)
        # 等待页面/iframe 渲染，尽早识别专用平台（通用页面最多多等约 0.8 秒）
        for i in range(6):
            self._detect_site(page)
            if self.site is not None:
                break
            if i >= 1:
                try:
                    ready = await self._eval(page.main_frame, "() => document.readyState", default="")
                    if ready == "complete":
                        break
                except Exception:
                    pass
            await asyncio.sleep(0.8)
        self._last_detect_ts = time.time()
        if self.site is None:
            mod = str(self.settings.get("module") or "auto").lower()
            if mod in ("ylxue", "qlteacher"):
                name = "公需课/专业课（ylxue）" if mod == "ylxue" else "教师教育网（qlteacher）"
                self.log("warn", f"未识别为所选模块「{name}」的平台页面，已按通用学习流程尝试；请检查网址或重新选择「使用模块」")
            else:
                self.log("info", "未识别到专用平台适配，启用通用学习流程（登录 / 视频 / 章节测验 / 阅读 / 签到 / 自动翻页）")
        return True

    def _detect_site(self, page):
        """按界面「使用模块」选择调用对应适配：
        module=ylxue → 只尝试 ylxue（公需课/专业课）；qlteacher → 只尝试教师教育网；
        auto（兼容旧配置/测试）→ 依次尝试 qlteacher、ylxue；都未命中则由调用方走通用流程。"""
        mod = str((getattr(self, "settings", None) or {}).get("module") or "auto").lower()
        if mod == "qlteacher":
            try:
                from .site_qlteacher import detect_qlteacher, QlteacherSite
                self.site = QlteacherSite(self.url, self.rules) if detect_qlteacher(page, self.rules) else None
            except Exception:
                self.site = None
            return
        if mod == "ylxue":
            try:
                from .site_ylxue import detect_ylxue, YlxueSite
                if detect_ylxue(page, self.rules):
                    self.site = YlxueSite(self.url, self.rules)
                    self.log("info", "已识别为继续教育插件平台（ylxue / 亿学云版），启用专用学习流程")
                else:
                    self.site = None
            except Exception:
                self.site = None
            return
        try:
            from .site_qlteacher import detect_qlteacher, QlteacherSite
            if detect_qlteacher(page, self.rules):
                self.site = QlteacherSite(self.url, self.rules)
                return
        except Exception:
            pass
        try:
            from .site_ylxue import detect_ylxue, YlxueSite
            if detect_ylxue(page, self.rules):
                self.site = YlxueSite(self.url, self.rules)
                self.log("info", "已识别为继续教育插件平台（ylxue / 亿学云版），启用专用学习流程")
        except Exception:
            self.site = None

    async def _attach_page(self, page):
        try:
            page.set_default_timeout(8000)
        except Exception:
            pass
        try:
            pid = id(page)
            if pid not in self._hooked:
                page.on("dialog", self._on_dialog)
                self._hooked.add(pid)
        except Exception:
            pass

    def _on_dialog(self, dialog):
        try:
            msg = (dialog.message or "")[:40]
            self.log("warn", f"页面弹出对话框「{msg}」，自动确认")
            asyncio.ensure_future(dialog.accept())
        except Exception:
            pass

    @staticmethod
    def _host(u: str) -> str:
        try:
            return (urlparse(u or "").hostname or "").lower()
        except Exception:
            return ""

    def _frames(self, page):
        """只返回可操作的业务 frame，忽略浏览器扩展注入的 frame。"""
        out = []
        try:
            for f in page.frames:
                try:
                    u = (f.url or "").lower()
                except Exception:
                    continue
                if u.startswith(("chrome-extension://", "edge-extension://", "extension://",
                                 "chrome-untrusted://", "devtools://", "chrome://", "edge://")):
                    continue
                out.append(f)
        except Exception:
            pass
        if not out:
            try:
                out = [page.main_frame]
            except Exception:
                pass
        return out

    def _pages(self):
        """只返回与当前学习站点相关的页面，忽略其它标签页和扩展页。"""
        out = []
        try:
            if self._context is None:
                return out
            active = self._active_page
            active_ok = False
            if active is not None:
                try:
                    active_ok = not active.is_closed()
                except Exception:
                    active_ok = False
            hosts = set()
            h0 = self._host(self.url)
            if h0:
                hosts.add(h0)
            if active_ok:
                ha = self._host(active.url)
                if ha:
                    hosts.add(ha)

            for p in self._context.pages:
                try:
                    if p.is_closed():
                        continue
                    u = (p.url or "").lower()
                    if not u.startswith(("http://", "https://", "file://")):
                        continue
                    if active_ok and p is active:
                        out.append(p)
                        continue
                    if self._host(p.url) in hosts:
                        out.append(p)
                except Exception:
                    pass
            # 兜底：如果活跃页被关闭而没有任何可用页面，至少返回同域页面或空
        except Exception:
            pass
        if active_ok and active in out:
            out.remove(active)
            out.insert(0, active)
        return out

    async def _current_page(self):
        if self._context is None:
            return None
        try:
            if self._active_page is not None and not self._active_page.is_closed():
                return self._active_page
        except Exception:
            pass
        pages = self._pages()
        if pages:
            self._active_page = pages[0]
            return pages[0]
        try:
            p = await self._context.new_page()
            await self._attach_page(p)
            self._active_page = p
            return p
        except Exception:
            return None

    async def _cleanup(self):
        try:
            page = self._active_page
            if page is not None and not page.is_closed():
                await page.close()
        except Exception:
            pass
        try:
            if self._browser is not None:
                # 通过 CDP 让浏览器自己退出（connect_over_cdp 的 browser.close 有时只断开连接）
                try:
                    session = await self._browser.new_browser_cdp_session()
                    await session.send("Browser.close")
                except Exception:
                    pass
                try:
                    await self._browser.close()
                except Exception:
                    pass
        except Exception:
            pass
        try:
            from .browser import close_browser_process
            close_browser_process(self._browser_info)
        except Exception:
            pass

    async def _reopen(self):
        page = await self._current_page()
        if page is None:
            return
        self.log("info", "重新打开课程页面…")
        try:
            await page.goto(self.url, wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            self.log("warn", f"打开页面超时：{shorten(str(e), 70)}")
            if is_net_error(e):
                await self._wait_network(str(e))
        await asyncio.sleep(1.5)

    async def _reload_page(self):
        page = await self._current_page()
        if page is None:
            await self._reopen()
            return
        try:
            await page.reload(wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            if is_net_error(e):
                await self._wait_network(str(e))
        await asyncio.sleep(1.5)

    # ---------- 登录 ----------
    async def _has_password_field(self, page) -> bool:
        try:
            if page.is_closed():
                return False
            for frame in self._frames(page):
                st = await self._eval(frame, PASSWORD_STATE_JS)
                if st and st.get("has_password"):
                    return True
        except Exception:
            pass
        return False

    async def _handle_login(self, page) -> bool:
        self._set_status("等待登录")
        manual_only = str(self.settings.get("login_mode", "") or "").startswith("手动")
        # 自动填一次账号密码（手动登录模式下不自动填，由用户在浏览器里登录）
        if (not manual_only and self.settings.get("username") and self.settings.get("password")
                and self._login_attempted_url != page.url):
            self._login_attempted_url = page.url
            login_cfg = self.rules.get("login", {})
            for frame in self._frames(page):
                st = await self._eval(frame, PASSWORD_STATE_JS)
                if not st or not st.get("has_password"):
                    continue
                res = await self._eval(frame, FILL_LOGIN_JS, {
                    "username_selectors": login_cfg.get("username_selectors", []),
                    "username": self.settings.get("username", ""),
                    "password": self.settings.get("password", ""),
                })
                if res and res.get("pass_filled"):
                    await asyncio.sleep(0.4)
                    cl = await self._eval(frame, CLICK_LOGIN_JS, {
                        "submit_texts": login_cfg.get("submit_texts", []),
                        "submit_selectors": login_cfg.get("submit_selectors", []),
                    })
                    extra = "并点击登录" if (cl and cl.get("clicked")) else "，请手动点击登录"
                    self.log("info", f"已自动填写账号密码{extra}")
                    await self._sleep(3.0)
                break

        if not await self._has_password_field(page):
            self.log("success", "登录成功")
            self._login_attempted_url = None
            self._set_status("运行中")
            return True

        if manual_only:
            self.log("warn", "手动登录模式：请在浏览器窗口中完成登录（账号密码/短信/扫码均可），登录成功后程序自动继续")
        else:
            self.log("warn", "需要登录：请在浏览器窗口中完成扫码 / 验证码 / 登录，登录成功后程序自动继续")
        last_remind = time.time()
        while not self.stop_event.is_set():
            await self._sleep(1.5)
            if self.stop_event.is_set():
                return False
            if not await self._has_password_field(page):
                self.log("success", "登录成功，继续自动学习")
                self._login_attempted_url = None
                self._set_status("运行中")
                return True
            if time.time() - last_remind > 25:
                last_remind = time.time()
                self.log("info", "仍在等待登录…（完成登录后自动继续）")
        return False

    async def _goto_course_if_needed(self, page):
        try:
            if _url_key(page.url) != _url_key(self.url):
                await self._reopen()
        except Exception:
            pass

    # ---------- 主循环 ----------
    def _maybe_redetect(self, page) -> bool:
        """运行中周期性尝试识别专用平台（防止首页 iframe 加载慢漏判）。"""
        now = time.time()
        if now - self._last_detect_ts < 2.5 or self._detect_tries >= 8:
            return False
        self._last_detect_ts = now
        self._detect_tries += 1
        self._detect_site(page)
        return self.site is not None

    async def _main_loop(self):
        idle_rounds = 0
        last_idle_remind = time.time()
        while not self.stop_event.is_set():
            if self.pause_event.is_set():
                await self._wait_if_paused()
                continue

            page = await self._current_page()
            acted = False
            try:
                if page is None:
                    await asyncio.sleep(1.0)
                    idle_rounds += 1
                    continue

                if self._maybe_redetect(page):
                    self.log("info", "切换为专用学习流程")
                    return "site"

                # 1) 登录墙
                if await self._has_password_field(page):
                    ok = await self._handle_login(page)
                    if self.stop_event.is_set():
                        break
                    if ok:
                        await self._goto_course_if_needed(page)
                        idle_rounds = 0
                        continue
                    break

                if not self.store.data.get("title"):
                    t = await self._eval(page.main_frame, "() => document.title", default="")
                    if t:
                        self.store.set_title(str(t))

                # 2) 关闭提示弹窗
                await self._dismiss_popups()

                # 3) 章节测验
                if self.settings.get("auto_quiz", True):
                    if await self._handle_quiz():
                        idle_rounds = 0
                        self._idle_logged = False
                        await self._sleep(1.2)
                        continue

                # 4) 视频
                vres = await self._handle_video()
                if vres == "acted":
                    idle_rounds = 0
                    self._idle_logged = False
                    continue
                if vres == "reload":
                    await self._reload_page()
                    idle_rounds = 0
                    continue

                # 5) 文章阅读
                if await self._handle_reading():
                    idle_rounds = 0
                    self._idle_logged = False
                    await self._sleep(1.0)
                    continue

                # 6) 每日签到
                if await self._handle_checkin():
                    idle_rounds = 0
                    self._idle_logged = False
                    await self._sleep(1.0)
                    continue

                # 7) 进入下一项 / 下一页
                if await self._click_next():
                    idle_rounds = 0
                    self._idle_logged = False
                    await self._sleep(1.0)
                    continue
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if is_net_error(e):
                    # 断网/连接被重置：等待网络恢复后自动继续，不当作失败、不误判完成
                    if not await self._wait_network(str(e)):
                        break
                    idle_rounds = 0
                    continue
                self.log("warn", f"本轮处理异常（自动重试）：{type(e).__name__}: {shorten(str(e), 100)}")
                await self._sleep(1.5)
                idle_rounds += 1
                continue

            if acted:
                continue

            # ---- 空闲：检测是否全部完成 ----
            idle_rounds += 1
            if await self._is_course_complete():
                await self._finish_completed()
                return

            if idle_rounds == 4 and not self._idle_logged:
                self._idle_logged = True
                self._set_status("等待中")
                self.store.set_status("waiting")
                self.log("warn", "暂未发现可自动执行的任务：可能已全部学完，或需要手动点进具体课程/章节。")
                self.log("info", "提示：可在浏览器窗口手动点开课程，程序会自动继续接管；长时间无动作可点「停止」后重试。")

            # 尝试点击「学习中心 / 我的课程 / 继续学习」等入口（通用平台登录后的首页跳转）
            if idle_rounds == 5 and not self._tried_center_click:
                self._tried_center_click = True
                try:
                    if await self._click_center_entry():
                        idle_rounds = 2
                        continue
                except Exception:
                    pass

            # 尝试回到课程首页（防止点偏）
            if idle_rounds >= 6 and self._idle_reloads < 2:
                self._idle_reloads += 1
                self._idle_logged = False
                self.log("info", "当前页面没有可执行任务，尝试重新打开课程网址…")
                await self._reopen()
                idle_rounds = 2
                continue

            if time.time() - last_idle_remind > 60 and self._idle_logged:
                last_idle_remind = time.time()
                self.log("info", "仍在等待可执行任务…（如已学完请手动停止，或检查是否需手动进入章节）")

            await self._sleep(1.5 if idle_rounds < 10 else 3.0)

    # ---------- 弹窗 ----------
    async def _dismiss_popups(self):
        page = await self._current_page()
        if page is None:
            return
        pop_cfg = self.rules.get("popup", {})
        arg = {
            "dialog_selectors": pop_cfg.get("dialog_selectors", []),
            "dismiss_texts": pop_cfg.get("dismiss_texts", []),
        }
        for frame in self._frames(page):
            res = await self._eval(frame, POPUP_DISMISS_JS, arg)
            if res and res.get("clicked"):
                self.log("info", f"关闭页面弹窗：{'、'.join(res['clicked'])}")
                await asyncio.sleep(0.4)
                break

    # ---------- 测验 ----------
    def _quiz_signature(self, url: str, questions: list) -> str:
        raw = (url or "") + "||" + "|".join(norm_signature(q.get("text", ""), 200) for q in questions)
        return "quiz:" + hashlib.md5(raw.encode("utf-8")).hexdigest()[:16]

    def _solve_question(self, q: dict):
        source = self.settings.get("quiz_source", "题库优先 + AI兜底")
        text = q.get("text", "")
        options = [(chr(65 + i), o.get("text", "")) for i, o in enumerate(q.get("options", []))]
        if source in ("题库优先 + AI兜底", "仅题库"):
            m = quiz.match_bank(text, options, self._bank)
            if m:
                letters = "".join(chr(65 + i) for i in m[0])
                self.log("info", f"题库命中（相似度 {m[2]:.2f}）→ {letters}：{shorten(text, 30)}")
                return m[0]
            if source == "仅题库":
                return None
        if source in ("题库优先 + AI兜底", "仅AI"):
            self.log("info", f"题库未命中，AI 作答中：{shorten(text, 30)}")
            try:
                idx = quiz.ask_ai(self.settings, text, q.get("type", "radio"), options)
                letters = "".join(chr(65 + i) for i in idx)
                self.log("info", f"AI 答案 → {letters}")
                return idx
            except Exception as e:
                self.log("error", f"AI 作答失败：{shorten(str(e), 120)}")
                return None
        return None

    async def _handle_quiz(self) -> bool:
        pages = self._pages()
        quiz_cfg = self.rules.get("quiz", {})
        container_selectors = quiz_cfg.get("container_selectors", [])
        for page in pages:
            try:
                frames = self._frames(page)
            except Exception:
                continue
            for frame in frames:
                qs = await self._eval(frame, QUIZ_EXTRACT_JS,
                                      {"container_selectors": container_selectors}, default=None)
                if not qs or not isinstance(qs, list):
                    continue
                valid = [q for q in qs if q.get("text") and q.get("options")]
                if not valid:
                    continue
                unanswered = [q for q in valid if not q.get("answered")]
                if not unanswered:
                    continue
                sig = self._quiz_signature(page.url, valid)
                if sig in self._submitted_quizzes or self.store.has("quiz", sig):
                    continue

                plan = {}
                missing = 0
                for q in unanswered:
                    ans = self._solve_question(q)
                    if ans:
                        plan[str(q["idx"])] = ans
                    else:
                        missing += 1
                if not plan:
                    if self._quiz_retry_sig != sig:
                        self._quiz_retry_sig = sig
                        self.log("warn", f"检测到测验（{len(valid)} 题），但未能得出答案，已跳过。")
                        if self.settings.get("quiz_source") != "仅题库":
                            self.log("info", "可在界面配置 AI 接口，或把题目/答案补充进题库文件后重新开始。")
                    continue
                if missing:
                    if self._quiz_partial_sig != sig:
                        self._quiz_partial_sig = sig
                        self.log("warn", f"测验共 {len(valid)} 题：已解 {len(plan)} 题，还有 {missing} 题暂无答案，暂不提交（以免得低分）。")
                        self.log("info", "可为剩余题目配置 AI 答题或补充题库。")
                    continue

                self.log("info", f"检测到章节测验（{len(valid)} 题），正在自动作答…")
                res = await self._eval(frame, QUIZ_APPLY_JS, {
                    "container_selectors": container_selectors,
                    "answers": plan,
                    "submit_texts": quiz_cfg.get("submit_texts", []),
                    "click_submit": True,
                })
                if not res or not res.get("applied"):
                    continue
                self.log("info", f"已选择 {res.get('applied')} 道题的答案")
                await asyncio.sleep(0.9)

                # 提交确认弹窗
                for _ in range(2):
                    conf = await self._eval(frame, CONFIRM_DIALOG_JS, {
                        "dialog_selectors": self.rules.get("popup", {}).get("dialog_selectors", []),
                        "confirm_texts": quiz_cfg.get("confirm_texts", ["确定", "确认", "提交"]),
                    })
                    if conf and conf.get("clicked"):
                        self.log("info", f"点击确认按钮「{conf.get('text')}」")
                        await asyncio.sleep(0.7)
                    else:
                        break

                if res.get("submitted"):
                    self._submitted_quizzes.add(sig)
                    self.store.mark("quiz", sig, f"{len(valid)}题")
                    self._emit_stats()
                    self.log("success", f"测验已提交（{len(plan)}/{len(valid)} 题作答）")
                    await asyncio.sleep(0.8)
                    return True
                else:
                    if self._quiz_retry_sig != sig + ":nosubmit":
                        self._quiz_retry_sig = sig + ":nosubmit"
                        self.log("warn", "已选中答案但未找到提交按钮，请手动点击提交（程序稍后会再次检查）。")
                    continue
        return False

    # ---------- 视频 ----------
    def _video_signature(self, page, st: dict) -> str:
        raw = (f"{_url_key(page.url)}|{st.get('src', '')}|{int(float(st.get('d') or 0))}|"
               f"{st.get('label', '')}|{page.title}")
        return "video:" + hashlib.md5(raw.encode("utf-8")).hexdigest()[:16]

    async def _click_video_center(self, page, frame, idx):
        try:
            loc = frame.locator("video").nth(idx)
            box = await loc.bounding_box()
            if box:
                await page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                return True
        except Exception:
            pass
        return False

    async def _handle_video(self):
        if self.stop_event.is_set():
            return "stopped"
        speed = float(self.settings.get("playback_rate", 1.0) or 1.0)
        mute = bool(self.settings.get("mute", True))
        ratio_need = float(self.settings.get("watch_ratio", 0.95) or 0.95)

        for page in self._pages():
            try:
                frames = self._frames(page)
            except Exception:
                continue
            for frame in frames:
                st = await self._eval(frame, VIDEO_STATE_JS)
                if not st or not st.get("found"):
                    continue
                idx = int(st.get("index", 0))
                d, t, ended = float(st.get("d") or 0), float(st.get("t") or 0), bool(st.get("ended"))
                done = ended or (d > 0 and (t / d >= ratio_need or d - t <= max(0.45, min(1.5, d * 0.01))))
                if done:
                    sig = self._video_signature(page, st)
                    if self.store.mark("video", sig, await self._page_title(page)):
                        self._emit_stats()
                        self.log("success", f"视频已完成：{shorten(await self._page_title(page), 36)}")
                        await asyncio.sleep(1.4)
                        return "acted"
                    # 已记录且仍停在完成的视频上：跳过，继续找其他任务
                    continue

                # 开始播放
                title = await self._page_title(page)
                self.log("info", f"开始播放视频：{shorten(title, 36)}（倍速 {speed:g}×，{'静音' if mute else '有声'}）")
                self._set_status("学习中 · 视频播放中")
                res = await self._eval(frame, VIDEO_PLAY_JS, {"index": idx, "mute": mute, "speed": speed})
                if st.get("paused") or not res or not res.get("ok"):
                    await asyncio.sleep(0.25)
                    await self._click_video_center(page, frame, idx)
                    await asyncio.sleep(0.35)
                    await self._eval(frame, VIDEO_PLAY_JS, {"index": idx, "mute": mute, "speed": speed})
                return await self._monitor_video(page, frame, idx)
        return None

    async def _page_title(self, page) -> str:
        t = await self._eval(page.main_frame, "() => document.title", default="")
        return str(t or page.url or "")

    async def _monitor_video(self, page, frame, idx):
        speed = float(self.settings.get("playback_rate", 1.0) or 1.0)
        mute = bool(self.settings.get("mute", True))
        ratio_need = float(self.settings.get("watch_ratio", 0.95) or 0.95)

        last_t = -1.0
        last_change = time.time()
        last_keep = 0.0
        last_progress_log = 0.0
        last_pct_logged = -100
        last_pause_note = 0.0
        paused_by_us = False
        stall_retries = 0

        while not self.stop_event.is_set():
            # GUI 暂停
            if self.pause_event.is_set():
                if not paused_by_us:
                    await self._eval(frame, VIDEO_PAUSE_JS, {"index": idx})
                    paused_by_us = True
                    self._set_status("已暂停")
                await asyncio.sleep(0.3)
                continue
            elif paused_by_us:
                paused_by_us = False
                self._set_status("运行中")
                await self._eval(frame, VIDEO_PLAY_JS, {"index": idx, "mute": mute, "speed": speed})

            st = await self._eval(frame, VIDEO_STATE_JS)
            if not st or not st.get("found"):
                self.log("warn", "视频元素消失（可能已自动跳到下一步）")
                await asyncio.sleep(1.0)
                return "acted"
            if int(st.get("index", idx)) != idx:
                idx = int(st.get("index", idx))

            d = float(st.get("d") or 0)
            t = float(st.get("t") or 0)
            ended = bool(st.get("ended"))
            paused = bool(st.get("paused"))
            now = time.time()

            pct = int(t / d * 100) if d > 0 else 0
            pct = min(100, max(0, pct))

            # 完成判断
            if ended or (d > 0 and (t / d >= ratio_need or d - t <= max(0.45, min(1.5, d * 0.01)))):
                self._set_status("运行中")
                self.log("success", f"视频播放完成（{pct}%，{fmt_duration(t)} / {fmt_duration(d)}）")
                await asyncio.sleep(1.6)
                return "acted"

            # 进度日志
            if pct >= last_pct_logged + 10 or (now - last_progress_log >= 25) or last_pct_logged < 0:
                last_pct_logged = pct
                last_progress_log = now
                self.log("info", f"视频进度 {pct}%（{fmt_duration(t)} / {fmt_duration(d) if d > 0 else '?'}）")
                self._set_status(f"学习中 · 视频 {pct}%")
                # 记录"看到哪"（断点）：突然关软件/断电/断网后下次能回显并续学
                try:
                    if d > 0:
                        ttl = str(self.store.data.get("title") or "")
                        if not ttl:
                            ttl = await self._page_title(page)
                        self.store.set_partial("video", self._video_signature(page, st), ttl, t, d)
                except Exception:
                    pass

            # 进度是否前进
            if t > last_t + 0.02:
                last_t = t
                last_change = now
                stall_retries = 0

            # 定时保活：保持静音 / 倍速
            if now - last_keep >= 4.0:
                last_keep = now
                await self._eval(frame, VIDEO_KEEP_JS, {
                    "index": idx, "mute": mute, "speed": speed, "force_play": False})

            stalled = (now - last_change)

            if paused:
                # 被暂停：自动恢复
                if now - last_pause_note >= 3.0:
                    if last_pause_note > 0:
                        self.log("info", "检测到视频暂停，自动恢复播放…")
                    last_pause_note = now
                    await self._eval(frame, VIDEO_PLAY_JS, {"index": idx, "mute": mute, "speed": speed})
                    await self._click_video_center(page, frame, idx)
                    await asyncio.sleep(0.25)
                    await self._eval(frame, VIDEO_PLAY_JS, {"index": idx, "mute": mute, "speed": speed})
                if stalled > 75:
                    if not await self._network_ok():
                        if not await self._wait_network("视频暂停、网络不通"):
                            return "stopped"
                        last_change = time.time()
                        last_t = -1.0
                        last_pause_note = 0.0
                        continue
                    stall_retries += 1
                    if stall_retries >= 2:
                        self.log("warn", "视频长时间处于暂停且无法恢复，刷新页面重试")
                        return "reload"
            else:
                # 在播放但进度不动（缓冲/卡住）
                if stalled > 20 and stall_retries < 5 and (now - last_pause_note >= 8):
                    if not await self._network_ok():
                        # 断网导致视频缓冲停住：等网络恢复（不消耗重试次数、不刷新丢进度）
                        if not await self._wait_network("视频缓冲、网络不通"):
                            return "stopped"
                        last_change = time.time()
                        last_t = -1.0
                        last_pause_note = 0.0
                        continue
                    stall_retries += 1
                    last_pause_note = now
                    self._set_status(f"学习中 · 视频 {pct}%")
                    self.log("info", f"视频缓冲/卡顿中（已停 {int(stalled)} 秒），继续尝试播放…")
                    await self._eval(frame, VIDEO_PLAY_JS, {"index": idx, "mute": mute, "speed": speed})
                if stalled > 100:
                    if not await self._network_ok():
                        if not await self._wait_network("视频长时间无进度"):
                            return "stopped"
                        last_change = time.time()
                        last_t = -1.0
                        last_pause_note = 0.0
                        continue
                    self.log("warn", "视频长时间无进度，刷新页面后重试")
                    return "reload"

            await self._sleep(1.0)
        return "stopped"

    # ---------- 阅读 ----------
    async def _handle_reading(self) -> bool:
        if self.stop_event.is_set():
            return False
        read_cfg = self.rules.get("reading", {})
        dwell = max(0.15, float(self.settings.get("reading_dwell", 5.0) or 5.0))
        for page in self._pages():
            try:
                frames = self._frames(page)
            except Exception:
                continue
            for frame in frames:
                info = await self._eval(frame, ARTICLE_INFO_JS, {
                    "article_selectors": read_cfg.get("article_selectors", []),
                    "task_texts": read_cfg.get("task_texts", []),
                    "done_texts": read_cfg.get("done_texts", []),
                })
                if not info or not info.get("ok"):
                    continue
                sig = "read:" + hashlib.md5(norm_signature(
                    f"{_url_key(page.url)}|{info.get('title','')}|{info.get('url','')}|{info.get('len', 0)}", 300
                ).encode("utf-8")).hexdigest()[:16]
                if self.store.has("reading", sig):
                    continue

                height = int(info.get("height") or 0)
                vh = int(info.get("viewport") or 800)
                title = str(info.get("title") or "")
                self.log("info", f"检测到阅读/文章任务：{shorten(title, 36)}，开始自动滚动阅读（每屏停留 {dwell:g} 秒）")
                self._set_status("学习中 · 文章阅读")

                step = max(180, int(vh * 0.72))
                y = 0
                steps = 0
                max_steps = 90
                while y < height + vh and steps < max_steps:
                    if self.stop_event.is_set():
                        return False
                    if self.pause_event.is_set():
                        await self._wait_if_paused()
                        if self.stop_event.is_set():
                            return False
                    await self._eval(frame, "(y) => window.scrollTo(0, y)", y)
                    ok = await self._sleep(dwell)
                    if not ok:
                        return False
                    y += step
                    steps += 1
                    if steps % 5 == 0:
                        h2 = await self._eval(
                            frame,
                            "() => Math.max(document.documentElement.scrollHeight, document.body ? document.body.scrollHeight : 0, 0)",
                            default=height)
                        try:
                            height = max(height, int(h2 or height))
                        except Exception:
                            pass

                await self._eval(frame, "() => window.scrollTo(0, document.body ? document.body.scrollHeight : 0)")
                if not await self._sleep(dwell):
                    return False
                await self._eval(frame, "() => window.scrollTo(0, 0)")
                await asyncio.sleep(0.6)

                self.store.mark("reading", sig, title)
                self._emit_stats()
                self.log("success", f"文章阅读完成（共滚动 {steps} 屏）：{shorten(title, 36)}")
                return True
        return False

    # ---------- 签到 ----------
    async def _handle_checkin(self) -> bool:
        if self.store.checkin_today() or self._checkin_done_keys:
            return False
        ck_cfg = self.rules.get("checkin", {})
        arg = {"click_texts": ck_cfg.get("click_texts", []), "done_texts": ck_cfg.get("done_texts", [])}
        for page in self._pages():
            for frame in self._frames(page):
                res = await self._eval(frame, CHECKIN_JS, arg)
                if not res:
                    continue
                if res.get("clicked"):
                    self._checkin_done_keys.add(_url_key(page.url))
                    self.log("info", f"执行每日签到：点击「{res.get('text')}」")
                    await asyncio.sleep(1.2)
                    # 可能弹出确认框（如“立即签到”），再点一次
                    res2 = await self._eval(frame, CHECKIN_JS, arg)
                    if res2 and res2.get("clicked"):
                        self.log("info", f"确认签到：点击「{res2.get('text')}」")
                        await asyncio.sleep(1.0)
                    today = date.today().isoformat()
                    self.store.mark("checkin", f"{today}|{_url_key(page.url)}", res.get("text", "签到"))
                    self._emit_stats()
                    self.log("success", "签到成功（今日已签到）")
                    return True
                elif res.get("doneVisible"):
                    today = date.today().isoformat()
                    self.store.mark("checkin", f"{today}|{_url_key(page.url)}", "已签到")
                    self._emit_stats()
                    self.log("info", "今日已签到")
                    self._checkin_done_keys.add(_url_key(page.url))
                    return False
        return False

    # ---------- 下一项 ----------
    def _page_key(self, page) -> str:
        return _url_key(page.url)

    def _current_skip_keys(self, page_key: str) -> list:
        now = time.time()
        skip = []
        for k, ts in list(self._click_cooldown.items()):
            if now - ts > 6.0:
                self._click_cooldown.pop(k, None)
            elif k.startswith(page_key + "|"):
                skip.append(k)
        return skip

    async def _click_center_entry(self) -> bool:
        """通用平台登录后可能停在首页/工作台：尝试点击「学习中心 / 我的课程」等入口。"""
        page = await self._current_page()
        if page is None:
            return False
        texts = (self.rules.get("next", {}) or {}).get("center_texts") or []
        if not texts:
            return False
        page_key = self._page_key(page)
        for frame in self._frames(page):
            res = await self._eval(frame, CLICK_CANDIDATES_JS, {
                "texts": texts,
                "finishedTexts": [],
                "exactAllowed": texts,
                "skipKeys": [],
                "pageKey": page_key,
            })
            if res and res.get("clicked"):
                self.log("info", f"点击入口「{shorten(res.get('text', ''), 30)}」进入学习中心")
                await asyncio.sleep(1.5)
                return True
        return False

    async def _click_next(self) -> bool:
        page = await self._current_page()
        if page is None:
            return False
        next_cfg = self.rules.get("next", {})
        finished = next_cfg.get("finished_texts", [])
        plan = [
            ("unfinished_texts", ["去学习", "开始学习", "继续学习"]),
            ("next_texts", None),          # None = 列表本身全部允许短文本
            ("pagination_texts", None),
        ]
        for key, exact_allowed in plan:
            texts = next_cfg.get(key) or []
            if not texts:
                continue
            for frame in self._frames(page):
                page_key = self._page_key(page)
                arg = {
                    "texts": texts,
                    "finishedTexts": finished,
                    "exactAllowed": texts if exact_allowed is None else exact_allowed,
                    "skipKeys": self._current_skip_keys(page_key),
                    "pageKey": page_key,
                }
                pages_before = list(self._pages())
                res = await self._eval(frame, CLICK_CANDIDATES_JS, arg)
                if not res or not res.get("clicked"):
                    continue
                ckey = res.get("key", "")
                self._click_cooldown[ckey] = time.time()
                self.log("info", f"点击「{shorten(res.get('text', ''), 40)}」进入下一项")
                await asyncio.sleep(0.9)
                # 新标签页检测
                try:
                    cur_host = self._host(page.url)
                    new_pages = [p for p in self._context.pages
                                 if p not in pages_before and not p.is_closed()
                                 and (self._host(p.url) == cur_host or not p.url or p.url == "about:blank")]
                    # 过滤浏览器扩展/翻译插件等自动弹出的无关页面
                    new_pages = [p for p in new_pages if self._host(p.url) == cur_host]
                except Exception:
                    new_pages = []
                if new_pages:
                    np = new_pages[-1]
                    await self._attach_page(np)
                    self._active_page = np
                    try:
                        await np.wait_for_load_state("domcontentloaded", timeout=8000)
                    except Exception:
                        pass
                    self.log("info", "已切换到新打开的标签页")
                else:
                    try:
                        await page.wait_for_load_state("domcontentloaded", timeout=6000)
                    except Exception:
                        pass
                await asyncio.sleep(0.8)
                return True
        return False

    # ---------- 完成 ----------
    async def _is_course_complete(self) -> bool:
        arg = {"complete_texts": self.rules.get("complete_texts", [])}
        for page in self._pages():
            info = await self._eval(page.main_frame, COMPLETE_JS, arg)
            if info and info.get("complete"):
                self.log("info", f"页面出现完成提示：「{info.get('reason')}」")
                return True
        return False

    async def _finish_completed(self):
        try:
            self.store.clear_partial()
        except Exception:
            pass
        self.store.set_status("completed")
        self._emit_stats()
        self.log("success", "🎉 检测到课程已全部完成！")
        n = self._effective_stats()
        self.log("success", f"累计完成：已看课时 {n.get('video', 0)} · 已完成课程 {n.get('course', 0)} · 完成测验 {n.get('quiz', 0)}")
        self._set_status("已完成")

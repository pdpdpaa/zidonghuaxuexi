# -*- coding: utf-8 -*-
"""潍坊市专业技术人员继续教育平台（ylxue / 亿学云插件版）专用学习流程。

适配站点特征：
- 主站为 Vue SPA（如 www.wfgyxx.cn 及潍坊各区县同类站点），学习中心 / 我的课程 / 播放页
  均通过 iframe 嵌入 plugservice-v3.ylxue.net 的插件页面；
- 登录为 iframe 账号密码 + 图形验证码（ddddocr 识别）；
- 培训卡片含「学习进度 xx%」「查看课程 / 开始选课」按钮；
- 课程卡片列表（.item）+ 进度（.el-progress aria-valuenow）；
- 播放页课程列表（#listClasses .item，已学完带 .finished 类），视频为原生 <video>。
"""
import asyncio
import base64
import hashlib
import json
import random
import re
import time
from urllib.parse import urlparse, parse_qs

_ocr = None


def _get_ocr():
    global _ocr
    if _ocr is None:
        import ddddocr
        _ocr = ddddocr.DdddOcr(show_ad=False)
    return _ocr


def _short(s, n=36):
    s = re.sub(r"\s+", " ", s or "").strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def _norm_title(s):
    return re.sub(r"\s+", "", (s or "")).lower()


def _cfg_float(value, default, lo=None, hi=None):
    """读取可配置的数值参数（rules.json 里可能写成字符串/数字），非法或越界时回落到安全范围。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        v = float(default)
    if v != v:  # NaN
        v = float(default)
    if lo is not None and v < lo:
        v = lo
    if hi is not None and v > hi:
        v = hi
    return v


def _exam_decode_answer(item):
    """从考试接口返回的题目对象里还原标准答案的选项字母列表。

    平台字段：AnswerItems=[{AnswersCode:'a',Answers:'正确'},...]，Answer=MD5(选项字母 + RandomCode)。
    对单选/判断直接 md5(code+rand)；多选枚举组合（按选项顺序拼接，也试逗号/竖线分隔）。
    """
    try:
        ans = str(item.get("Answer") or "").strip().lower()
        rand = str(item.get("RandomCode") or "").strip()
        opts = item.get("AnswerItems") or []
        codes = [str(o.get("AnswersCode") or "").strip().lower() for o in opts if str(o.get("AnswersCode") or "").strip()]
        if not ans or not codes:
            return []
        if not rand:
            return []
        md5 = lambda s: hashlib.md5(s.encode("utf-8")).hexdigest()
        for c in codes:
            if md5(c + rand) == ans:
                return [c]
            if md5(c.upper() + rand) == ans:
                return [c]
        # 多选题：枚举组合
        n = len(codes)
        if 1 < n <= 6:
            for mask in range(1, 1 << n):
                combo = [codes[i] for i in range(n) if mask & (1 << i)]
                for sep in ("", ",", "|", "_", "-", "."):
                    s = sep.join(combo) + rand
                    if md5(s) == ans or md5(s.upper()) == ans:
                        return combo
        return []
    except Exception:
        return []


def _exam_parse_questions(body_text):
    """解析 GetQuestions 接口返回 JSON，返回 {规范化题干: [正确选项字母]}。"""
    out = {}
    try:
        data = json.loads(body_text)
    except Exception:
        return out
    rows = None
    if isinstance(data, dict):
        for k in ("Data", "data", "Result", "result"):
            if isinstance(data.get(k), list):
                rows = data[k]
                break
    elif isinstance(data, list):
        rows = data
    for it in rows or []:
        if not isinstance(it, dict):
            continue
        title = _norm_title(re.sub(r"^\s*\d+[、.．)]\s*", "", str(it.get("Title") or "")))
        if not title:
            continue
        got = _exam_decode_answer(it)
        if got:
            out[title] = got
    return out


def _fmt(sec):
    sec = int(max(0, sec or 0))
    h, m, s = sec // 3600, (sec % 3600) // 60, sec % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def _is_net_error(e) -> bool:
    """是否属于断网/连接被断开类错误（引擎提供时直接用引擎的实现）。"""
    try:
        from .engine import is_net_error
        return bool(is_net_error(e))
    except Exception:
        s = str(e or "").lower()
        return any(h in s for h in ("net::err", "err_internet_disconnected", "err_name_not_resolved",
                                    "err_connection", "err_timed_out", "err_network", "failed to fetch"))


async def _eng_network_ok(eng) -> bool:
    fn = getattr(eng, "_network_ok", None)
    if fn is None:
        return True
    try:
        return bool(await fn())
    except Exception:
        return True


async def _eng_wait_network(eng, why: str = "") -> bool:
    """断网时等待网络恢复（引擎提供时）；返回 False 表示期间被请求停止。"""
    fn = getattr(eng, "_wait_network", None)
    if fn is None:
        return not eng.stop_event.is_set()
    try:
        return bool(await fn(why))
    except Exception:
        return not eng.stop_event.is_set()


def detect_ylxue(page, rules=None) -> bool:
    """是否为亿学云（ylxue）插件版继续教育平台（域名不限于潍坊，按插件特征 + 可配置关键字识别）。"""
    kw = ((rules or {}).get("ylxue") or {}).get("url_keywords") or ["wfgyxx", "ylxue"]
    kw = [str(k).lower() for k in kw if str(k).strip()]
    try:
        for f in page.frames:
            u = (getattr(f, "url", "") or "").lower()
            if "plugservice" in u and "ylxue" in u:
                return True
            if any(k in u for k in kw) and ("learning/" in u or "user/login" in u):
                return True
    except Exception:
        pass
    try:
        u = (page.url or "").lower()
        if any(k in u for k in kw):
            return True
    except Exception:
        pass
    return False


# ============================================================
# 页面 JS
# ============================================================

_JS_VIS = r"""
  const __clean = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const __vis = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    const s = getComputedStyle(el);
    return !(s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity || '1') === 0);
  };
"""

JS_CLICK_BUTTON = (r"""(args) => {
  __VIS__
  const texts = args.texts || [];
  const cands = [];
  for (const el of document.querySelectorAll("button, a, span, div, li")) {
    if (!__vis(el)) continue;
    const t = __clean(el.innerText || el.value || '');
    if (!texts.includes(t)) continue;
    let inner = false;
    for (const ch of el.querySelectorAll("button, a, span, div, li")) {
      if (__vis(ch) && texts.includes(__clean(ch.innerText || ''))) { inner = true; break; }
    }
    if (inner) continue;
    const btn = el.closest('button') || el;
    if (btn.disabled || btn.getAttribute('aria-disabled') === 'true') continue;
    let d = 0, n = el; while (n && n !== document.body) { d++; n = n.parentElement; }
    cands.push({el: btn, d: d});
  }
  if (!cands.length) return {clicked: false};
  cands.sort((a, b) => b.d - a.d);
  cands[0].el.scrollIntoView({block: 'center'});
  cands[0].el.click();
  return {clicked: true};
}""").replace("__VIS__", _JS_VIS)

JS_CENTER_CARDS = (r"""(args) => {
  __VIS__
  args = args || {};
  // 内置文字始终生效，rules 里配置的文字只做追加（避免短列表漏掉「开始学习」等按钮文字）
  const viewTexts = Array.from(new Set(['查看课程', '进入学习', '去学习', '查看培训班', '开始学习', '继续学习', '开始观看', '继续观看', '立即学习'].concat(args.viewTexts || [])));
  const selectTexts = Array.from(new Set(['开始选课', '继续选课', '去选课', '立即选课', '开始报名', '去报名', '立即报名', '继续报名'].concat(args.selectTexts || [])));
  const actionTexts = viewTexts.concat(selectTexts);
  const cards = [];
  const seen = new Set();
  for (const btn of document.querySelectorAll("button, a, [role='button']")) {
    if (!__vis(btn)) continue;
    const btxt = __clean(btn.innerText || '');
    if (!actionTexts.includes(btxt)) continue;
    let node = btn.parentElement, card = null;
    for (let i = 0; i < 8 && node && node !== document.body; i++, node = node.parentElement) {
      const t = __clean(node.innerText || '');
      if (t.length < 700 && (t.includes('学习进度') || t.includes('已选课时') || t.includes('报名截止') || t.includes('培训截止'))) { card = node; break; }
    }
    if (!card || seen.has(card)) continue;
    seen.add(card);
    const ctext = __clean(card.innerText || '');
    let title = '';
    const tEl = card.querySelector('.title, .name, .training-name, .training-title, h3, h4');
    if (tEl) title = __clean(tEl.innerText || '');
    if (!title) {
      const m = ctext.match(/^(.*?)(?:欢迎学员|报名截止|培训截止|已选学时|学习进度)/);
      title = m ? __clean(m[1]) : ctext.slice(0, 50);
    }
    const pm = ctext.match(/学习进度[：:\s]*([\d.]+)\s*%/);
    let pct = pm ? Math.round(parseFloat(pm[1])) : null;
    if (pct === null) {
      // 兜底：新版卡片进度条是 .progress > .fill（style="width:100%"），没有 .el-progress
      const fillEl = card.querySelector('.progress .fill');
      const wm = fillEl ? String(fillEl.getAttribute('style') || '').match(/width\s*:\s*([\d.]+)\s*%/) : null;
      if (wm) pct = Math.round(parseFloat(wm[1]));
    }
    const btns = Array.from(card.querySelectorAll('button, a, [role="button"]')).filter(__vis).map(b => __clean(b.innerText || ''));
    const em = ctext.match(/是否考试[：:\s]*(需考试|免考试|无需考试|不需要考试)/);
    const rm = ctext.match(/考试结果[：:\s]*(不合格|未合格|未通过|未考试|合格|通过)/);
    cards.push({title: title, pct: pct,
                hasView: btns.some(x => viewTexts.includes(x)),
                hasSelect: btns.some(x => selectTexts.includes(x)), btns: btns,
                examNeed: em ? em[1] : '', examResult: rm ? rm[1] : '',
                hasExam: btns.some(x => x.indexOf('考试中心') >= 0 || x.indexOf('开始考试') >= 0)});
  }
  const tabs = [];
  const tabSeen = new Set();
  const addTab = (el) => {
    if (!el || !__vis(el)) return;
    if (el.children.length > 0) return;
    const t = __clean(el.innerText || '');
    if (!t || t.length > 10 || tabSeen.has(t)) return;
    if (viewTexts.includes(t) || selectTexts.includes(t)) return;
    const cls = (typeof el.className === 'string' ? el.className : '');
    const pcls = el.parentElement && typeof el.parentElement.className === 'string' ? el.parentElement.className : '';
    tabSeen.add(t);
    tabs.push({t: t, active: /active|selected|current/i.test(cls) || /active|selected|current/i.test(pcls)});
  };
  const scanBox = (box) => {
    if (!box) return;
    for (const el of box.querySelectorAll(
      ".items > .item, .items > span, .items > a, .items > li, .el-tabs__item, [role='tab'], .tab-item, .tabs-item, .tab-title")) {
      addTab(el);
    }
  };
  for (const box of document.querySelectorAll(".section, .sub-filter, .filter, .tabs, .tab, .nav, [class*='tab-'], [class*='filter']")) {
    scanBox(box);
  }
  for (const el of document.querySelectorAll(".el-tabs__item, [role='tab'], .tab-item, .tabs-item, .tab-title, .category-item")) {
    addTab(el);
  }
  const bodyText = __clean(document.body ? document.body.innerText : '');
  return {cards: cards, tabs: tabs,
          emptyHint: /暂无|没有数据|还没有|未查询到|无数据/.test(bodyText)};
}""").replace("__VIS__", _JS_VIS)

JS_CLICK_VIEW = (r"""(args) => {
  __VIS__
  const want = args.title || '';
  const viewTexts = Array.from(new Set(['查看课程', '进入学习', '去学习', '查看培训班', '开始学习', '继续学习', '开始观看', '继续观看', '立即学习'].concat(args.viewTexts || [])));
  for (const btn of document.querySelectorAll("button, a, [role='button']")) {
    if (!__vis(btn)) continue;
    if (!viewTexts.includes(__clean(btn.innerText || ''))) continue;
    let node = btn.parentElement, card = null;
    for (let i = 0; i < 8 && node && node !== document.body; i++, node = node.parentElement) {
      const t = __clean(node.innerText || '');
      if (t.length < 700 && (t.includes('学习进度') || t.includes('已选课时') || t.includes('报名截止') || t.includes('培训截止'))) { card = node; break; }
    }
    if (!card) continue;
    let title = '';
    const tEl = card.querySelector('.title, .name, .training-name, .training-title, h3, h4');
    if (tEl) title = __clean(tEl.innerText || '');
    if (!title) continue;
    if (title !== want && !title.includes(want) && !want.includes(title)) continue;
    btn.scrollIntoView({block: 'center'});
    btn.click();
    return {clicked: true, title: title};
  }
  return {clicked: false};
}""").replace("__VIS__", _JS_VIS)

# ---------------- 在线考试（ylxue 考试中心 / 考场 / 交卷） ----------------
# 点击卡片上的「考试中心 / 开始考试」按钮（按卡片标题定位，避免点到别的培训班）
JS_CLICK_EXAM = (r"""(args) => {
  __VIS__
  const want = args.title || '';
  const btnTexts = ['考试中心', '开始考试'];
  for (const btn of document.querySelectorAll("button, a, [role='button']")) {
    if (!__vis(btn)) continue;
    const btxt = __clean(btn.innerText || '');
    if (!btnTexts.some(x => btxt.indexOf(x) >= 0)) continue;
    let node = btn.parentElement, card = null;
    for (let i = 0; i < 8 && node && node !== document.body; i++, node = node.parentElement) {
      const t = __clean(node.innerText || '');
      if (t.length < 700 && (t.includes('学习进度') || t.includes('已选课时') || t.includes('报名截止') || t.includes('培训截止'))) { card = node; break; }
    }
    if (!card) continue;
    let title = '';
    const tEl = card.querySelector('.title, .name, .training-name, .training-title, h3, h4');
    if (tEl) title = __clean(tEl.innerText || '');
    if (!title) {
      const m = __clean(card.innerText || '').match(/^(.*?)(?:欢迎学员|报名截止|培训截止|已选学时|学习进度)/);
      title = m ? __clean(m[1]) : '';
    }
    if (want && !(title === want || title.includes(want) || want.includes(title))) continue;
    btn.scrollIntoView({block: 'center'});
    btn.click();
    return {clicked: true, title: title};
  }
  return {clicked: false};
}""").replace("__VIS__", _JS_VIS)

# 通用：按可见文字点击按钮/叶子节点（用于 进入考场 / 开始考试 / 交卷 / 确认 等）
JS_EXAM_CLICK_BTN = (r"""(args) => {
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  // 按钮文字可能带换行/空格（如「交 卷」），比较时去掉全部空白
  const squash = s => clean(s).replace(/\s+/g, '');
  const texts = (args && args.texts) || [];
  const wants = texts.map(squash);
  const exact = !!(args && args.exact);
  const all = Array.from(document.querySelectorAll('button, .el-button, a, span, div, input[type=button], input[type=submit]'));
  const sample = [];
  for (const el of all) {
    if (el.children.length > 0) continue;
    const raw = el.innerText || el.value || '';
    const t = clean(raw);
    if (!t) continue;
    const sq = squash(raw);
    if (sample.length < 10 && el.closest('button, .el-button, a')) sample.push(t.slice(0, 12));
    const hit = exact ? wants.includes(sq) : wants.some(x => sq === x || sq.includes(x));
    if (!hit) continue;
    const btn = el.closest('button, .el-button, a') || el;
    if (btn.disabled || btn.getAttribute('aria-disabled') === 'true') continue;
    if (btn.getClientRects().length === 0) continue;
    try { btn.scrollIntoView({block: 'center'}); } catch (e) {}
    btn.click();
    return {clicked: true, text: t, tag: btn.tagName};
  }
  return {clicked: false, sample: sample};
}""")

# 考试中心页（剩余次数 / 是否已合格 / 是否可进考场）
JS_EXAM_CENTER_INFO = (r"""() => {
  const raw = document.body ? (document.body.innerText || '') : '';
  // 去掉表头「是否合格」等固定字眼，避免把「是否合格」里的「合格」当成已合格
  const t = raw.replace(/\s+/g, ' ')
              .replace(/是否合格/g, ' ')
              .replace(/合格分数|及格分数|合格标准|合格线/g, ' ');
  const m = t.match(/剩余考试次数[：:\s]*(\d+)/);
  const bad = /未考试|未参加考试|未合格|不合格|未通过|缺考/.test(t);
  const passed = !bad && /合格|通过/.test(t) && !/是否合格|合格分数|及格分数/.test(raw.replace(/是否合格/g, ''));
  const btns = Array.from(document.querySelectorAll('button, .el-button, a'))
    .filter(x => x.getClientRects().length > 0)
    .map(x => (x.innerText || '').replace(/\s+/g, ' ').trim());
  const canEnter = btns.some(x => x.indexOf('进入考场') >= 0);
  // 页面数据是否已加载（只有表头/次数、没有考试行时不算就绪）
  const ready = !!(bad || canEnter || /查看试卷|再考一次/.test(t) || /(合格|通过)\s+\d/.test(t));
  return {remaining: m ? parseInt(m[1], 10) : null, passed: passed, canEnter: canEnter,
          ready: ready, text: t.slice(0, 260)};
}""")

# 试卷页：读取题目、选项（判断/单选/多选通用）
JS_EXAM_PAPER = (r"""() => {
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const out = [];
  const groups = document.querySelectorAll('.q-group');
  if (groups.length) {
    groups.forEach(g => {
      const gt = clean((g.querySelector('.q-group-title') || {}).innerText || '');
      g.querySelectorAll('.q-item').forEach(it => {
        const title = clean((it.querySelector('.q-title') || {}).innerText || '');
        const opts = Array.from(it.querySelectorAll('.q-options-item')).map(o => ({
          code: clean((o.querySelector('.q-code') || {}).innerText || '').toLowerCase(),
          text: clean((o.querySelector('.q-option-text') || {}).innerText || '')
        }));
        out.push({group: gt, title: title, opts: opts});
      });
    });
  } else {
    document.querySelectorAll('.q-item').forEach(it => {
      const title = clean((it.querySelector('.q-title') || {}).innerText || '');
      const opts = Array.from(it.querySelectorAll('.q-options-item')).map(o => ({
        code: clean((o.querySelector('.q-code') || {}).innerText || '').toLowerCase(),
        text: clean((o.querySelector('.q-option-text') || {}).innerText || '')
      }));
      out.push({group: '', title: title, opts: opts});
    });
  }
  return out;
}""")

# 试卷页：按题号选择选项（codes 为选项字母，如 ['a']）
JS_EXAM_PICK = (r"""(payload) => {
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const items = Array.from(document.querySelectorAll('.q-item'));
  let picked = 0;
  const failed = [];
  for (const p of (payload || [])) {
    const it = items[p.idx];
    if (!it) { failed.push(p.idx); continue; }
    const want = (p.codes || []).map(c => String(c).toLowerCase());
    let any = false;
    for (const opt of it.querySelectorAll('.q-options-item')) {
      const code = clean((opt.querySelector('.q-code') || {}).innerText || '').toLowerCase();
      if (!want.includes(code)) continue;
      opt.scrollIntoView({block: 'center'});
      opt.click();
      any = true;
    }
    if (any) picked++; else failed.push(p.idx);
  }
  return {picked: picked, failed: failed, total: items.length};
}""")

# 成绩结果弹窗：分数 / 合格与否 / 答对答错
JS_EXAM_RESULT = (r"""() => {
  const b = document.body ? document.body.innerText : '';
  const t = b.replace(/\s+/g, ' ');
  const sm = t.match(/(\d+(?:\.\d+)?)\s*分/);
  const cm = t.match(/答对[：:\s]*(\d+)/);
  const wm = t.match(/答错[：:\s]*(\d+)/);
  const passed = /合格/.test(t) && !/不合格/.test(t);
  return {score: sm ? parseFloat(sm[1]) : null, correct: cm ? parseInt(cm[1], 10) : null,
          wrong: wm ? parseInt(wm[1], 10) : null, passed: passed, text: t.slice(0, 200)};
}""")

# 考试过程中平台弹出的「操作过快 / 答题过快 / 考试异常」类提示（toast / message-box / alert）
JS_EXAM_ABNORMAL = (r"""() => {
  const pat = /过快|太快|过短|太短|频繁|稍后再试|请稍后|异常|间隔|手速/;
  const sels = ['.el-message', '.el-message-box', '.el-notification',
                '[class*="toast"]', '[role="alert"]'];
  const seen = [];
  for (const el of document.querySelectorAll(sels.join(','))) {
    try {
      if (!el.getClientRects || el.getClientRects().length === 0) continue;
      const t = (el.innerText || '').replace(/\s+/g, ' ').trim();
      if (t && t.length <= 200) seen.push(t);
    } catch (e) {}
  }
  const hit = seen.find(x => pat.test(x));
  return hit ? hit.slice(0, 120) : '';
}""")

JS_COURSE_CARDS = (r"""() => {
  __VIS__
  const cards = [];
  for (const el of document.querySelectorAll('.item')) {
    if (!__vis(el)) continue;
    const titleEl = el.querySelector('.title');
    if (!titleEl) continue;
    const progEl = el.querySelector('.el-progress');
    let pct = -1;
    if (progEl) {
      const v = progEl.getAttribute('aria-valuenow');
      if (v !== null && v !== '' && !isNaN(parseInt(v, 10))) pct = parseInt(v, 10);
    }
    if (pct < 0) {
      // 兜底：新版课程卡片进度条是 .progress > .fill（style="width:100%"），没有 .el-progress
      const fillEl = el.querySelector('.progress .fill');
      const wm = fillEl ? String(fillEl.getAttribute('style') || '').match(/width\s*:\s*([\d.]+)\s*%/) : null;
      if (wm) pct = Math.round(parseFloat(wm[1]));
    }
    const text = __clean(el.innerText || '');
    if (pct < 0) {
      const m = text.match(/([\d.]+)\s*%/);
      if (m) pct = Math.round(parseFloat(m[1]));
    }
    const imgEl = el.querySelector('img');
    const img = imgEl ? (imgEl.getAttribute('src') || '') : '';
    cards.push({idx: cards.length, title: __clean(titleEl.innerText || ''), pct: pct,
                img: img, key: img || ((cards.length) + '|' + __clean(titleEl.innerText || '')),
                html: el.outerHTML.slice(0, 200), text: text.slice(0, 120)});
  }
  return cards;
}""").replace("__VIS__", _JS_VIS)

JS_CLICK_COURSE = (r"""(args) => {
  __VIS__
  const want = args.title || '';
  const wantKey = args.key || '';
  const wantIdx = (typeof args.idx === 'number' && args.idx >= 0) ? args.idx : -1;
  const items = Array.from(document.querySelectorAll('.item')).filter(el => __vis(el) && el.querySelector('.title'));
  const info = (el) => {
    const tEl = el.querySelector('.title');
    const imgEl = el.querySelector('img');
    const img = imgEl ? (imgEl.getAttribute('src') || '') : '';
    return {t: __clean(tEl ? tEl.innerText : ''), img: img};
  };
  let target = null;
  // 1) 优先按卡片位置定位：同名课程（标题完全相同）时也不会点错成已完成的另一张卡
  if (wantIdx >= 0 && wantIdx < items.length) {
    const it = info(items[wantIdx]);
    if (!want || it.t === want || it.t.includes(want) || want.includes(it.t)) target = items[wantIdx];
  }
  // 2) 按封面(key)定位
  if (!target && wantKey) {
    for (const el of items) { if (info(el).img === wantKey) { target = el; break; } }
  }
  // 3) 最后退回按标题
  if (!target) {
    for (const el of items) {
      const t = info(el).t;
      if (t === want || t.includes(want) || want.includes(t)) { target = el; break; }
    }
  }
  if (!target) return {clicked: false};
  target.scrollIntoView({block: 'center'});
  target.click();
  return {clicked: true, title: info(target).t};
}""").replace("__VIS__", _JS_VIS)

_LESSON_SEL = "#listClasses .item, .class-list .item, .lesson-list .item, .catalog-list .item, .list-classes .item"

JS_LESSONS = (r"""() => {
  const SEL = "__SEL__";
  const vis = (el) => {
    const r = el.getBoundingClientRect();
    const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.display !== 'none';
  };
  const items = Array.from(document.querySelectorAll(SEL));
  return items.filter(vis).map((el, i) => {
    const txt = (el.innerText || '').replace(/\s+/g, ' ').trim();
    return {
      idx: i, id: el.id || ('lesson_' + i),
      finished: el.classList.contains('finished') || /已学完|已完成/.test(txt),
      active: el.classList.contains('active') || /playing|current/.test(typeof el.className === 'string' ? el.className : ''),
      text: txt.slice(0, 100)
    };
  });
}""").replace("__SEL__", _LESSON_SEL)

JS_CLICK_LESSON = (r"""(args) => {
  const SEL = "__SEL__";
  const items = Array.from(document.querySelectorAll(SEL));
  for (const el of items) {
    if ((el.id || '') === args.id) {
      el.scrollIntoView({block: 'center'});
      el.click();
      return {clicked: true};
    }
  }
  return {clicked: false};
}""").replace("__SEL__", _LESSON_SEL)

JS_PLAY_TITLE = r"""() => {
  const clean = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const sels = ['.player-panel .title', '.course-title', '.player-container .title', '.course-info .title'];
  for (const s of sels) {
    const el = document.querySelector(s);
    if (el && clean(el.innerText)) return clean(el.innerText);
  }
  const lines = (document.body.innerText || '').split('\n').map(clean).filter(Boolean);
  const i = lines.indexOf('返回');
  if (i >= 0 && lines[i + 1]) return lines[i + 1];
  return document.title || '';
}"""

JS_VIDEO_STATE = r"""() => {
  const vids = Array.from(document.querySelectorAll('video'));
  if (!vids.length) return {exists: false};
  let v = vids[0], bestArea = 0;
  vids.forEach(x => { const r = x.getBoundingClientRect(); const a = r.width * r.height; if (a > bestArea) { bestArea = a; v = x; } });
  const d = (typeof v.duration === 'number' && isFinite(v.duration)) ? v.duration : 0;
  const t = (typeof v.currentTime === 'number' && isFinite(v.currentTime)) ? v.currentTime : 0;
  return {exists: true, t: t, d: d, paused: !!v.paused, ended: !!v.ended,
          rate: v.playbackRate || 1, muted: !!v.muted, readyState: v.readyState || 0,
          error: v.error ? v.error.code : 0};
}"""

JS_VIDEO_CTRL = r"""(args) => {
  const vids = Array.from(document.querySelectorAll('video'));
  if (!vids.length) return {ok: false};
  let v = vids[0], bestArea = 0;
  vids.forEach(x => { const r = x.getBoundingClientRect(); const a = r.width * r.height; if (a > bestArea) { bestArea = a; v = x; } });
  if (args.op === 'pause') { try { v.pause(); } catch (e) {} return {ok: true}; }
  try { if (typeof args.mute === 'boolean') v.muted = args.mute; } catch (e) {}
  try { if (args.speed) v.playbackRate = args.speed; } catch (e) {}
  if (args.op === 'play') {
    try { const p = v.play(); if (p && p.catch) p.catch(() => {}); } catch (e) {}
  }
  return {ok: true, paused: !!v.paused, rate: v.playbackRate || 1, muted: !!v.muted};
}"""

# 极速模式：0 = 直接拉到视频结尾（currentTime = duration）触发 ended；也可设 >0 表示跳到末尾前 N 秒
FAST_TAIL_SECONDS = 0.0
# Alook 模式：ylxue 播放器脚本里「最后 120 秒内禁止向前跳转」的风控分支特征串
_ALOOK_JS_PATTERN = "**/MyPlayer*.js"
_ALOOK_GUARD_SNIPPET = "if(k.value&&!M.showSpeedOptions){"


def _patch_myplayer_js(body: str):
    """把 MyPlayer 脚本中「最后 2 分钟内禁止快进」的分支条件替换为 if(false)。
    返回 (改写后的脚本, 是否发生了改写)。脚本版本变化未匹配时不改动、原样返回。"""
    if body and _ALOOK_GUARD_SNIPPET in body:
        return body.replace(_ALOOK_GUARD_SNIPPET, "if(false){", 1), True
    return body, False
JS_SEEK_END = r"""(args) => {
  const vids = Array.from(document.querySelectorAll('video'));
  if (!vids.length) return {ok: false, reason: 'no_video'};
  let v = vids[0], bestArea = 0;
  vids.forEach(x => { const r = x.getBoundingClientRect(); const a = r.width * r.height; if (a > bestArea) { bestArea = a; v = x; } });
  const d = (typeof v.duration === 'number' && isFinite(v.duration)) ? v.duration : 0;
  if (!d) return {ok: false, reason: 'no_duration'};
  const off = (typeof args.offset === 'number') ? args.offset : 0.0;
  let target = d - off;
  if (args.not_before && args.not_before > target) target = args.not_before;  // 只往后跳，不回退
  if (target < 0) target = 0;
  try { v.muted = true; } catch (e) {}
  try { v.currentTime = target; } catch (e) { return {ok: false, reason: String(e)}; }
  try { const p = v.play(); if (p && p.catch) p.catch(() => {}); } catch (e) {}
  return {ok: true, t: v.currentTime, d: d, paused: !!v.paused, ended: !!v.ended};
}"""

JS_SEEK_TO = r"""(args) => {
  const vids = Array.from(document.querySelectorAll('video'));
  if (!vids.length) return {ok: false, reason: 'no_video'};
  let v = vids[0], bestArea = 0;
  vids.forEach(x => { const r = x.getBoundingClientRect(); const a = r.width * r.height; if (a > bestArea) { bestArea = a; v = x; } });
  const d = (typeof v.duration === 'number' && isFinite(v.duration)) ? v.duration : 0;
  const pos = Number(args.pos || 0);
  if (!d || !(pos > 0) || pos >= d - 2) return {ok: false, reason: 'bad_target', t: v.currentTime || 0, d: d};
  try { v.currentTime = pos; } catch (e) { return {ok: false, reason: String(e)}; }
  return {ok: true, t: v.currentTime || 0, d: d};
}"""

JS_CLICK_LOGIN_ENTRY = r"""() => {
  const clean = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const vis = (el) => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el); return r.width > 0 && r.height > 0 && s.display !== 'none' && s.visibility !== 'hidden'; };
  const texts = ['登录 / 注册', '登录/注册', '登录', '请登录'];
  const cands = [];
  for (const el of document.querySelectorAll("span.btn-item, .btn-item, .nav-item, a, button, span, div, li")) {
    if (!vis(el)) continue;
    const t = clean(el.innerText || '');
    if (!texts.includes(t)) continue;
    let inner = false;
    for (const ch of el.querySelectorAll('*')) {
      if (ch !== el && vis(ch) && clean(ch.innerText || '') === t) { inner = true; break; }
    }
    if (inner) continue;
    let d = 0, n = el; while (n && n !== document.body) { d++; n = n.parentElement; }
    cands.push({el: el, t: t, d: d});
  }
  if (!cands.length) return {clicked: false};
  cands.sort((a, b) => b.d - a.d);
  const c = cands[0];
  c.el.scrollIntoView({block: 'center'});
  c.el.click();
  return {clicked: true, text: c.t};
}"""

JS_CLOSE_NOTICE = r"""(args) => {
  const texts = args.texts || [];
  const body = (document.body ? (document.body.innerText || '') : '');
  // 只处理真正的提示弹窗（跨站 iframe 有时 url 为空，不能只靠 url 判断）
  const isNotice = /温馨提示|通知公告|我知道了|notice\/pop/i.test(body + ' ' + location.href);
  if (!isNotice) return {clicked: false};
  for (const el of document.querySelectorAll('button, span, div, a')) {
    if (el.children.length > 1) continue;
    const t = (el.innerText || '').trim();
    if (!texts.includes(t)) continue;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) continue;
    const btn = el.closest('button') || el;
    btn.click();
    return {clicked: true, text: t};
  }
  return {clicked: false};
}"""

JS_LOGIN_STATE = r"""() => {
  const clean = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const vis = (el) => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el); return r.width > 0 && r.height > 0 && s.display !== 'none' && s.visibility !== 'hidden'; };
  const body = document.body ? clean(document.body.innerText) : '';
  let loggedOut = ['登录 / 注册', '登录/注册', '请登录', '请先登录'].some(t => body.includes(t));
  if (!loggedOut) {
    // 顶部仍存在「登录」/「登录 / 注册」入口按钮也视为未登录
    for (const el of document.querySelectorAll('span.btn-item, .btn-item, .nav-item, a, button')) {
      if (!vis(el)) continue;
      if (/^(登录\s*\/\s*注册|登录|请登录)$/.test(clean(el.innerText || ''))) { loggedOut = true; break; }
    }
  }
  return {loggedOut: loggedOut, url: location.href, title: document.title};
}"""

JS_FILL_LOGIN = r"""(args) => {
  const setVal = (el, val) => {
    const proto = HTMLInputElement.prototype;
    const desc = Object.getOwnPropertyDescriptor(proto, 'value');
    if (desc && desc.set) desc.set.call(el, val); else el.value = val;
    el.dispatchEvent(new Event('input', {bubbles: true}));
    el.dispatchEvent(new Event('change', {bubbles: true}));
  };
  const vis = (el) => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el); return r.width > 0 && r.height > 0 && s.display !== 'none'; };
  const visInputs = Array.from(document.querySelectorAll('input')).filter(vis);
  const pw = visInputs.find(i => i.type === 'password');
  if (!pw) return {ok: false, reason: 'no password'};
  const user = visInputs.find(i => i !== pw && ['text', 'tel', 'email'].includes(i.type) && /手机|账号|身份证|用户/.test(i.placeholder || ''));
  if (!user) return {ok: false, reason: 'no username'};
  setVal(user, args.username || '');
  setVal(pw, args.password || '');
  return {ok: true, userPh: user.placeholder || '', pwPh: pw.placeholder || ''};
}"""

JS_FILL_CAPTCHA = r"""(args) => {
  const vis = (el) => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el); return r.width > 0 && r.height > 0 && s.display !== 'none'; };
  const visInputs = Array.from(document.querySelectorAll('input')).filter(vis);
  const cap = visInputs.find(i => /验证码/.test(i.placeholder || ''));
  if (!cap) return {ok: false};
  const desc = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value');
  if (desc && desc.set) desc.set.call(cap, args.code || ''); else cap.value = args.code || '';
  cap.dispatchEvent(new Event('input', {bubbles: true}));
  cap.dispatchEvent(new Event('change', {bubbles: true}));
  return {ok: true};
}"""

JS_CLICK_TEXT_EXACT = r"""(args) => {
  const texts = args.texts || [];
  const vis = (el) => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el); return r.width > 0 && r.height > 0 && s.display !== 'none'; };
  for (const el of document.querySelectorAll('button, a, span, div')) {
    if (!vis(el)) continue;
    if (el.children.length > 1) continue;
    const t = (el.innerText || '').trim();
    if (!texts.includes(t)) continue;
    const btn = el.closest('button') || el;
    btn.scrollIntoView({block: 'center'});
    btn.click();
    return {clicked: true, text: t};
  }
  return {clicked: false};
}"""


class YlxueSite:
    DEFAULT_CFG = {
        "url_keywords": ["wfgyxx", "ylxue"],
        "center_tabs": ["专业课", "公需课"],
        "view_texts": ["查看课程", "进入学习", "去学习", "查看培训班", "开始学习", "继续学习", "开始观看", "继续观看", "立即学习"],
        "select_texts": ["开始选课", "继续选课", "去选课", "立即选课", "开始报名", "去报名", "立即报名", "继续报名"],
    }

    def __init__(self, url: str, rules: dict = None):
        p = urlparse(url or "")
        self.base = f"{p.scheme}://{p.netloc}" if p.netloc else "http://www.wfgyxx.cn"
        self.host = (p.netloc or "www.wfgyxx.cn").lower()
        cfg = dict(self.DEFAULT_CFG)
        for k, v in (((rules or {}).get("ylxue") or {}).items()):
            if not v:
                continue
            # 按钮文字列表只做「追加合并」：内置文字始终保留，rules 里的只追加，
            # 避免旧版 rules.json 里的短列表把「开始学习」等默认按钮文字挤掉，导致识别不到卡片
            if k in ("view_texts", "select_texts") and isinstance(v, (list, tuple)):
                merged = list(cfg[k])
                for x in v:
                    if x not in merged:
                        merged.append(x)
                cfg[k] = merged
            else:
                cfg[k] = v
        self.cfg = cfg

        self.tid_done = set()
        self.local_done_courses = set()      # 本地已确认学完的课程标题
        self.completed_training_titles = set()
        self.current_mycourse_title = ""
        self.pending_view_title = ""
        self.tried_courses = set()
        self.skipped_lessons = set()
        self.skipped_course_titles = set()     # 仍有课时未标记完成而放弃的课程（规范化标题）
        self.skipped_training_titles = set()   # 含放弃课程、无法 100% 完成的培训班标题
        self.empty_mycourse_counts = {}        # 培训课程列表为空的次数（防止空列表来回跳转）
        self.lesson_retries = {}
        self.lesson_reloads = {}
        self.fast_tried = set()                # 已尝试过极速模式的课时
        self.fast_gave_up = set()              # 极速连续失败达到上限的课时（之后走正常原速播放）
        self.center_tab_wait = 10.0            # 学习中心切换标签后等待列表刷新的秒数
        self.center_tab_retry_wait = 8.0       # 真实点击重试后等待刷新的秒数
        self._last_eval_err = ""               # 最近一次页面脚本执行失败的原因（诊断用）
        self._center_diag = ""                 # 学习中心本轮扫描诊断信息
        self.fast_fail_count = {}              # 课时 → 极速失败次数
        self.alook_patched = False
        self._alook_pages = set()              # 已对该页面禁用/清理缓存的 page id
        self._alook_hits = 0                   # 拦截到的 MyPlayer 脚本请求次数
        self._alook_patched_hits = 0           # 成功打上补丁的次数
        self._alook_miss_logged = 0
        self._alook_logged = False
        self.view_click_fails = {}
        self.last_center_summary = ""
        self.idle_logged = False
        self.saw_any_selected_training = False
        self.rate_locked = False
        self._play_ctx = {}                   # 当前培训班/课程的进度上下文（界面进度条）
        self._enter_course_title = ""         # 最近一次从培训班列表点进去的课程卡片标题
        self._enter_course_key = ""           # 最近一次进入课程的唯一标识（同名课程靠它区分）
        self._last_card_summary = {}          # 培训班 → 上次日志打印的课程卡片摘要
        self._last_lesson_summary = ""        # 上次日志打印的课时状态摘要
        self.exam_done_titles = set()          # 已自动考试合格的培训班（规范化标题）
        self.exam_give_up = set()              # 自动考试未通过/无次数，放弃自动重试的培训班
        self.exam_rounds = {}                  # 培训班 → 已进行的自动考试轮数（防止死循环）
        self.pending_exams = []                # 课程已学完、待自动考试的培训班（step_center 设置，step_exam 读取）
        self._exam_qbank = {}                  # 试卷接口解析出的标准答案 {规范化题干: [正确选项字母]}
        self._exam_resp_hooked = set()         # 已挂载考试接口监听的 page id
        self.exam_ready_wait = _cfg_float(cfg.get("exam_ready_wait"), 8.0, 3.0, 60.0)      # 开考后等待页面稳定的秒数（太早点选会被平台踢回考试中心）
        self.exam_pick_interval = _cfg_float(cfg.get("exam_pick_interval"), 1.2, 0.3, 15.0)  # 逐题点选间隔（秒）
        self.exam_min_seconds = _cfg_float(cfg.get("exam_min_seconds"), 20.0, 8.0, 300.0)  # 开考到交卷的最短用时（秒）
        self.exam_submit_wait = _cfg_float(cfg.get("exam_submit_wait"), 2.0, 0.5, 30.0)    # 答完后交卷前等待（秒）
        self.exam_abnormal_cooldown = _cfg_float(cfg.get("exam_abnormal_cooldown"), 15.0, 0.0, 300.0)  # 平台提示异常后的冷却（秒）
        self._exam_extra_wait = 0.0             # 平台提示异常后追加的开考等待（逐次递增）
        self._exam_started_at = 0.0             # 最近一次点击「开始考试」的时间戳
        self._exam_dialog_msg = ""              # 考试中浏览器原生弹窗（alert/confirm）的提示文字
        self.exam_abnormal_retries = {}         # 培训班 → 因平台提示异常/重置而放慢重试的次数

    # ---------------- 学习进度上报（界面进度条） ----------------
    @staticmethod
    def _clamp_pct(value) -> float:
        try:
            v = float(value)
        except Exception:
            return 0.0
        return max(0.0, min(100.0, v))

    def _report_progress(self, eng, percent, detail, done=False):
        try:
            eng.report_progress(percent, detail, done=done)
        except Exception:
            pass

    def _emit_progress(self, eng, video_pct=None, course_pct=None):
        """把「当前培训班 + 当前课程课时」折算成整体进度上报给界面进度条。
        培训班进度 = (其它课程已有进度之和 + 当前课程进度) / 培训班课程总数；
        当前课程进度 = (已完成课时数 + 当前视频进度) / 总课时数。"""
        ctx = getattr(self, "_play_ctx", None) or {}
        total = int(ctx.get("total") or 0)
        if total <= 0:
            return
        finished = max(0, min(total, int(ctx.get("finished") or 0)))
        vp = None if video_pct is None else self._clamp_pct(video_pct)
        if course_pct is None:
            sub = vp / 100.0 if vp is not None else 0.0
            course_pct = min(100.0, (finished + (sub if finished < total else 0.0)) / total * 100.0)
        else:
            course_pct = self._clamp_pct(course_pct)
        if finished >= total:
            course_pct = 100.0
        n = int(ctx.get("n") or 0)
        if n > 1:
            overall = (float(ctx.get("other_sum") or 0.0) + course_pct) / n
        else:
            overall = course_pct
        train = _short(self.current_mycourse_title or "", 20)
        ctitle = _short(ctx.get("course_title") or "", 22)
        prefix = f"培训班《{train}》·" if train else ""
        if vp is not None and finished < total:
            detail = f"{prefix}《{ctitle}》第 {finished + 1}/{total} 课时 · 视频 {int(vp)}%"
        else:
            detail = f"{prefix}《{ctitle}》已完成 {finished}/{total} 课时"
        self._report_progress(eng, overall, detail, done=(finished >= total and (n <= 1 or overall >= 99.5)))

    def _bump_play_done(self, eng):
        """一个课时被网站标记完成后推进进度条。"""
        ctx = getattr(self, "_play_ctx", None)
        if not ctx:
            return
        total = int(ctx.get("total") or 0)
        if total <= 0:
            return
        ctx["finished"] = min(total, int(ctx.get("finished") or 0) + 1)
        self._emit_progress(eng, course_pct=ctx["finished"] / total * 100.0)

    def _report_center_progress(self, eng, vals):
        """学习中心：已选培训班的平均学习进度（全部 100% 的完成确认由 step_center 完成分支统一上报）。"""
        if not vals:
            return
        avg = sum(vals) / len(vals)
        done_n = sum(1 for v in vals if v >= 100.0)
        try:
            eng.report_stats(total=len(vals), course=done_n)
        except Exception:
            pass
        if done_n >= len(vals):
            return
        self._report_progress(eng, avg, f"学习中心 · 已选培训班 {done_n}/{len(vals)} 个已完成")

    # ---------------- 基础工具 ----------------
    async def _install_alook_route(self, eng, page=None):
        """Alook 模式：拦截 ylxue 播放器脚本 MyPlayer*.js，去掉「最后 120 秒内禁止向前跳转」
        的前端风控分支（实测未处理时跳到末尾前 3 秒会被拉回到 时长-120 秒）。
        与 Alook 用自带播放器绕过网页脚本同一思路；是否记为学完仍由网站自身决定。

        同时对播放页禁用浏览器缓存并清缓存：播放器脚本常被浏览器缓存，第二次打开时
        请求不走网络拦截，拿到的仍是未打补丁的旧脚本，导致极速失败、刷新后才恢复。"""
        ctx = getattr(eng, "_context", None)
        if ctx is None:
            return
        if not self.alook_patched:
            self.alook_patched = True

            async def handler(route):
                try:
                    resp = await route.fetch()
                    body, patched = _patch_myplayer_js(await resp.text())
                    self._alook_hits += 1
                    if patched:
                        self._alook_patched_hits += 1
                    await route.fulfill(response=resp, body=body)
                    if patched and not self._alook_logged:
                        self._alook_logged = True
                        eng.log("info", "Alook 模式已生效：已移除播放器“最后 2 分钟内禁止快进”的前端限制")
                    elif not patched and self._alook_miss_logged < 3:
                        self._alook_miss_logged += 1
                        eng.log("warn", "播放器脚本内容可能已变化，Alook 补丁未匹配到快进限制分支（仍会尝试极速）")
                except Exception:
                    try:
                        await route.continue_()
                    except Exception:
                        pass

            try:
                await ctx.route(_ALOOK_JS_PATTERN, handler)
            except Exception as e:
                self.alook_patched = False
                eng.log("warn", f"Alook 模式挂载失败，将按原播放器规则运行：{_short(str(e), 80)}")

        # 对当前页面禁用并清理缓存（每个页面只做一次）
        if page is not None and id(page) not in self._alook_pages:
            self._alook_pages.add(id(page))
            try:
                cdp = await ctx.new_cdp_session(page)
                try:
                    await cdp.send("Network.setCacheDisabled", {"cacheDisabled": True})
                except Exception:
                    pass
                try:
                    await cdp.send("Network.clearBrowserCache")
                except Exception:
                    pass
                eng.log("info", "已对播放页禁用浏览器缓存（确保极速补丁每次生效）")
            except Exception:
                pass

    async def _eval(self, frame, script, arg=None, default=None):
        try:
            if arg is None:
                return await frame.evaluate(script)
            return await frame.evaluate(script, arg)
        except Exception as e:
            self._last_eval_err = f"{type(e).__name__}: {str(e)[:120]}"
            return default

    async def _close_notices(self, eng, page):
        """关闭平台弹出的「温馨提示」遮挡层。
        注意：插件的提示弹窗是跨站 iframe，Playwright 里 frame.url 可能为空，
        所以这里不按 url 过滤，而是把关闭脚本发到每个 frame，由脚本自己判断是否为提示弹窗。"""
        closed_any = False
        for _ in range(4):
            clicked = False
            try:
                frames = list(eng._frames(page) if eng is not None else page.frames)
            except Exception:
                frames = list(page.frames)
            for f in frames:
                try:
                    res = await self._eval(f, JS_CLOSE_NOTICE, {"texts": ["我知道了", "关闭", "确定"]})
                except Exception:
                    continue
                if res and res.get("clicked"):
                    clicked = True
                    closed_any = True
                    await asyncio.sleep(0.5)
            if not clicked:
                break
            await asyncio.sleep(0.4)
        return closed_any

    async def _frame_with_text(self, eng, page, keyword, timeout=20.0, min_len=25):
        """按 url 关键字或页面内容定位业务 iframe（有些跨站 iframe 的 url 为空，需按内容兜底）。"""
        probe = self._frame_probe_js(keyword)
        deadline = time.time() + timeout
        while time.time() < deadline:
            if eng.stop_event.is_set():
                return None
            frames = []
            try:
                frames = list(eng._frames(page) if eng is not None else page.frames)
            except Exception:
                frames = list(page.frames)
            # 1) url 匹配
            for f in frames:
                try:
                    if keyword in (f.url or ""):
                        n = await f.evaluate(
                            "() => document.body ? (document.body.innerText || '').trim().length : 0",
                            )
                        if n and n >= min_len:
                            return f
                except Exception:
                    pass
            # 2) 内容兜底
            if probe:
                for f in frames:
                    try:
                        if await f.evaluate(probe):
                            return f
                    except Exception:
                        pass
            await asyncio.sleep(0.4)
        return None

    @staticmethod
    def _frame_probe_js(keyword):
        """返回按页面内容识别 iframe 的探测脚本；识别不到返回 None。"""
        if keyword == "learning/center":
            return r"""() => {
              const b = document.body ? (document.body.innerText || '') : '';
              return !!(document.querySelector('.learning-center') ||
                        /培训班类型|全部培训|已报名培训/.test(b));
            }"""
        if keyword == "learning/myCourse":
            return r"""() => {
              const b = document.body ? (document.body.innerText || '') : '';
              if (/培训班类型|全部培训|已报名培训/.test(b)) return false;
              return !!(/学习进度/.test(b) && (/专题系列课程|我的课程|课程列表|返回学习中心/.test(b) ||
                        document.querySelector('.item .title')));
            }"""
        if keyword == "exam_confirm":
            return r"""() => {
              const b = document.body ? (document.body.innerText || '') : '';
              return /考试须知/.test(b) && /开始考试/.test(b);
            }"""
        if keyword == "exam_submit_confirm":
            return r"""() => {
              const b = document.body ? (document.body.innerText || '') : '';
              return /确认提交|是否交卷|未答/.test(b) && /确认/.test(b) && /取消/.test(b);
            }"""
        if keyword == "exam_result":
            return r"""() => {
              const b = document.body ? (document.body.innerText || '') : '';
              return /您的分数为/.test(b) || (/答对/.test(b) && /答错/.test(b));
            }"""
        if keyword == "learning/play":
            return r"""() => {
              const b = document.body ? (document.body.innerText || '') : '';
              return !!(document.querySelector('video') ||
                        (/课时/.test(b) && (/时长/.test(b) || /课程列表/.test(b) || /返回/.test(b))));
            }"""
        return None

    async def _frame_present(self, eng, page, keyword, timeout=15.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if eng.stop_event.is_set():
                return False
            for f in eng._frames(page):
                try:
                    if keyword in (f.url or ""):
                        return True
                except Exception:
                    pass
            await asyncio.sleep(0.4)
        return False

    async def _wait_url(self, eng, page, keyword, timeout=12.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if keyword in (page.url or ""):
                    return True
            except Exception:
                return False
            await asyncio.sleep(0.3)
        return False

    async def _goto(self, eng, page, url, wait_frame=None, timeout=25.0):
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            eng.log("warn", f"打开页面较慢：{_short(str(e), 70)}")
            if _is_net_error(e):
                await _eng_wait_network(eng, str(e))
        await asyncio.sleep(1.0)
        await self._close_notices(eng, page)
        if wait_frame:
            return await self._frame_with_text(eng, page, wait_frame, timeout=timeout)
        return True

    async def _goto_center(self, eng, page):
        self.current_mycourse_title = ""
        await self._goto(eng, page, self.base + "/studyCenter", wait_frame="learning/center", timeout=25)

    async def _goto_my_course(self, eng, page, tid):
        url = self.base + "/studyCenter/myCourse" + (f"?tid={tid}" if tid else "")
        await self._goto(eng, page, url, wait_frame="learning/myCourse", timeout=25)

    # ---------------- 登录 ----------------
    async def _is_logged_in(self, eng, page) -> bool:
        st = await self._eval(page.main_frame, JS_LOGIN_STATE, default=None)
        if not st:
            return False
        return not st.get("loggedOut")

    async def _find_login_frame(self, eng, page):
        frames = []
        try:
            frames = list(eng._frames(page) if eng is not None else page.frames)
        except Exception:
            frames = list(page.frames)
        for f in frames:
            try:
                n = await f.evaluate("""() => {
                  const vis = (el) => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el); return r.width > 0 && r.height > 0 && s.display !== 'none'; };
                  const inputs = Array.from(document.querySelectorAll('input')).filter(vis);
                  return inputs.length >= 3 && inputs.some(i => (i.type || '').toLowerCase() === 'password') ? inputs.length : 0;
                }""")
                if n and n >= 3:
                    return f
            except Exception:
                pass
        return None

    async def _login_frame_visible(self, eng, page) -> bool:
        return (await self._find_login_frame(eng, page)) is not None

    async def _ensure_login(self, eng, page) -> bool:
        if await self._is_logged_in(eng, page) and not await self._login_frame_visible(eng, page):
            return True

        # 先回首页并关公告
        try:
            if "studyCenter" in (page.url or "") or "/userCenter" in (page.url or ""):
                await page.goto(self.base + "/", wait_until="domcontentloaded", timeout=60000)
                await asyncio.sleep(1.5)
        except Exception:
            pass
        await self._close_notices(eng, page)
        if await self._is_logged_in(eng, page):
            return True

        username = (eng.settings.get("username") or "").strip()
        password = (eng.settings.get("password") or "").strip()
        manual_only = str(eng.settings.get("login_mode", "") or "").startswith("手动")

        if manual_only:
            eng.log("info", "手动登录模式：请在浏览器窗口中完成登录（账号密码/图形验证码/扫码均可），登录成功后程序自动继续")
            try:
                if await self._find_login_frame(eng, page) is None:
                    await page.evaluate(JS_CLICK_LOGIN_ENTRY)
            except Exception:
                pass
        elif username and password:
            eng.log("info", "检测到登录页，正在自动登录（账号 + 密码 + 图形验证码识别）…")
            # 若登录框已打开（如用户手动点开或会话失效重登），不再重复点击「登录 / 注册」
            lf = await self._find_login_frame(eng, page)
            if lf is None:
                # 点击顶部「登录 / 注册」（取最内层、绑定点击事件的元素；潍坊/坊子等同类站点通用）
                try:
                    res = await page.evaluate(JS_CLICK_LOGIN_ENTRY)
                    if not (res and res.get("clicked")):
                        eng.log("warn", "未找到页面上的「登录 / 注册」入口，将等待手动登录")
                except Exception:
                    pass
                deadline = time.time() + 10
                while time.time() < deadline and not eng.stop_event.is_set():
                    lf = await self._find_login_frame(eng, page)
                    if lf:
                        break
                    await asyncio.sleep(0.4)

            if lf is not None:
                filled = await self._eval(lf, JS_FILL_LOGIN, {"username": username, "password": password})
                if filled and filled.get("ok"):
                    # 找验证码图片（弹窗可能有过渡动画/图片稍晚渲染，最多等 6 秒）
                    cap = None
                    for _wy in range(15):
                        if eng.stop_event.is_set():
                            return False
                        try:
                            imgs = lf.locator("img")
                            for i in range(await imgs.count()):
                                el = imgs.nth(i)
                                try:
                                    if await el.is_visible():
                                        box = await el.bounding_box()
                                        if box and 15 <= box["width"] <= 280 and box["height"] >= 18:
                                            cap = el
                                            break
                                except Exception:
                                    pass
                        except Exception:
                            pass
                        if cap is not None:
                            break
                        await asyncio.sleep(0.4)
                    if cap is not None:
                        try:
                            ocr = _get_ocr()
                        except Exception as e:
                            eng.log("error", f"验证码识别组件加载失败：{_short(str(e), 80)}")
                            ocr = None
                        if ocr is not None:
                            for attempt in range(1, 9):
                                if eng.stop_event.is_set():
                                    return False
                                if attempt > 1:
                                    # 验证码刷新优先真实鼠标点击（JS click 在坊子等站点触发不了 Vue 刷新）
                                    await self._real_click_text(lf, "换一个")
                                    # 重新填一次账号密码，避免首次失败后表单被重置
                                    await self._eval(lf, JS_FILL_LOGIN, {"username": username, "password": password})
                                    await asyncio.sleep(0.9)
                                try:
                                    png = await self._captcha_png(cap)
                                    code = str(ocr.classification(png)).strip()
                                except Exception as e:
                                    eng.log("warn", f"读取验证码图片失败：{_short(str(e), 60)}")
                                    await asyncio.sleep(0.8)
                                    continue
                                eng.log("info", f"验证码识别结果：{code!r}（第 {attempt} 次）")
                                await self._eval(lf, JS_FILL_CAPTCHA, {"code": code})
                                await asyncio.sleep(0.25)
                                # 提交登录优先真实鼠标点击（部分站点 Vue 只响应真实点击）
                                await self._real_click_text(lf, "立即登录")
                                # 等待登录结果
                                ok = False
                                deadline = time.time() + 4.0
                                while time.time() < deadline:
                                    await asyncio.sleep(0.5)
                                    if await self._is_logged_in(eng, page) and not await self._login_frame_visible(eng, page):
                                        ok = True
                                        break
                                if ok:
                                    eng.log("success", "登录成功")
                                    await asyncio.sleep(1.0)
                                    await self._close_notices(eng, page)
                                    return True
                                # 未成功：若登录框已消失但仍未识别为登录，再确认一次
                                if not await self._login_frame_visible(eng, page):
                                    await asyncio.sleep(0.8)
                                    if await self._is_logged_in(eng, page):
                                        eng.log("success", "登录成功")
                                        return True
                                eng.log("warn", "本次登录未成功（可能验证码识别有误），重试…")
                            eng.log("error", "自动登录多次未成功，请在浏览器窗口中手动完成登录。")
                        else:
                            eng.log("warn", "缺少验证码识别组件，请手动登录。")
                    else:
                        eng.log("warn", "未找到验证码图片，请手动完成登录。")
                else:
                    eng.log("warn", "登录表单结构未识别，请手动完成登录。")
            else:
                eng.log("warn", "登录框未出现，请手动点击登录。")
        else:
            eng.log("warn", "未填写账号或密码，请在浏览器窗口中手动登录。")
            try:
                await page.evaluate(JS_CLICK_LOGIN_ENTRY)
            except Exception:
                pass

        # 手动登录等待（手动模式 / 自动登录失败 / 未填账号时都走这里）
        eng.log("warn", "等待手动登录：请在浏览器窗口中完成登录（自动登录未成功时也可在已打开的登录框里输入），成功后程序自动继续…")
        last = time.time()
        while not eng.stop_event.is_set():
            await asyncio.sleep(1.5)
            try:
                if await self._is_logged_in(eng, page) and not await self._login_frame_visible(eng, page):
                    eng.log("success", "登录成功，继续自动学习")
                    await asyncio.sleep(1.0)
                    await self._close_notices(eng, page)
                    return True
            except Exception:
                pass
            if time.time() - last > 25:
                last = time.time()
                eng.log("info", "仍在等待登录…（登录后自动继续）")
        return False

    # ---------------- 页面动作 ----------------
    async def _click_tab(self, lc, tab_text) -> bool:
        res = await self._eval(lc, JS_CLICK_BUTTON, {"texts": [tab_text]})
        if res and res.get("clicked"):
            return True
        # JS 点击找不到元素时退回 Playwright 真实点击（触发 Vue 事件）
        try:
            return await self._real_click_text(lc, tab_text, timeout=2000)
        except Exception:
            return False

    def _plan_center_tabs(self, raw_tabs, cur_year=None):
        """从页面识别到的标签中分离「年份筛选」与「培训班类型」：
        - 年份：优先选当前年（没有则选最大年份），只点这一个，避免在空年份间空等；
        - 类型：去掉年份/全部/更多等，保留专业课、公需课等，并合并配置兜底项。"""
        raw = [str(x).strip() for x in (raw_tabs or []) if str(x).strip()]
        years = [x for x in raw if re.fullmatch(r"20\d{2}\s*年?", x)]
        cy = str(cur_year or time.localtime().tm_year)
        target_year = None
        for cand in (cy, cy + "年"):
            if cand in years:
                target_year = cand
                break
        if target_year is None and years:
            target_year = sorted(years, key=lambda s: int(re.sub(r"\D", "", s) or 0))[-1]
        skip = set(years) | {"全部", "更多", "收起", "展开", "返回", "首页"}
        tabs = []
        for x in raw:
            if x in skip or x in tabs:
                continue
            tabs.append(x)
        for tt in self.cfg.get("center_tabs") or []:
            if tt not in tabs and tt not in skip:
                tabs.append(tt)
        return target_year, tabs

    async def _real_click_text(self, lf, text, timeout=2500) -> bool:
        """在登录框内点击指定文字：优先 Playwright 真实点击（触发 Vue 事件），失败退回 JS click。"""
        try:
            await lf.locator(f"text={text}").last.click(timeout=timeout)
            return True
        except Exception:
            pass
        res = await self._eval(lf, JS_CLICK_TEXT_EXACT, {"texts": [text]})
        return bool(res and res.get("clicked"))

    async def _real_click_tab(self, lf, tab_text, timeout=2000) -> bool:
        """真实点击学习中心的培训班类型标签（按完整文字精确匹配，避免点到卡片标题里的同名文字）。"""
        try:
            loc = lf.get_by_text(tab_text, exact=True).first
            if await loc.count() > 0:
                await loc.click(timeout=timeout)
                return True
        except Exception:
            pass
        try:
            return await self._real_click_text(lf, tab_text, timeout=timeout)
        except Exception:
            return False

    @staticmethod
    def _tab_card_mismatch(tab, cards) -> bool:
        """校验读到的卡片类别是否与标签一致（如点「公需课」却读到「专业课」的卡片）。
        标题里看不出类别时不判断，避免不同站点命名差异导致误报。"""
        def cat_key(s):
            s = s or ""
            for k in ("公需", "专业", "选修"):
                if k in s:
                    return k
            return ""
        tk = cat_key(tab)
        if not tk:
            return False
        titles = " ".join(str(c.get("title") or "") for c in (cards or []))
        if not any(m in titles for m in ("公需", "专业", "选修")):
            return False
        return tk not in titles

    async def _captcha_png(self, cap):
        """把验证码图片转成白底放大 PNG 字节再交给 OCR。
        兼容 data:image/svg+xml 的 SVG 验证码（直接元素截图会得到空白图）与普通位图。"""
        try:
            data_url = await cap.evaluate(r"""async (img) => {
              if (!img.complete) { await new Promise(r => { img.onload = r; img.onerror = r; setTimeout(r, 1500); }); }
              const w = img.naturalWidth || img.width || 120;
              const h = img.naturalHeight || img.height || 40;
              const c = document.createElement('canvas');
              c.width = Math.max(160, w * 3); c.height = Math.max(60, h * 3);
              const g = c.getContext('2d');
              g.fillStyle = '#ffffff'; g.fillRect(0, 0, c.width, c.height);
              g.drawImage(img, 0, 0, c.width, c.height);
              return c.toDataURL('image/png');
            }""")
            if isinstance(data_url, str) and data_url.startswith("data:image/png;base64,"):
                png = base64.b64decode(data_url.split(",", 1)[1])
                if len(png) > 200:
                    return png
        except Exception:
            pass
        return await cap.screenshot()

    async def _parse_center(self, lc):
        arg = {"viewTexts": self.cfg["view_texts"], "selectTexts": self.cfg["select_texts"]}
        self._last_eval_err = ""
        info = await self._eval(lc, JS_CENTER_CARDS, arg, default=None)
        if not isinstance(info, dict):
            # 读取失败（如 iframe 被重建导致旧 frame 失效）：把原因带回给调用方，便于诊断与重定位
            return {"cards": [], "tabs": [], "_error": self._last_eval_err or "页面返回为空"}
        return info

    async def _click_view_course(self, lc, title) -> bool:
        res = await self._eval(lc, JS_CLICK_VIEW, {"title": title, "viewTexts": self.cfg["view_texts"]})
        return bool(res and res.get("clicked"))

    # ---------------- 学习中心 ----------------
    async def step_center(self, eng, page):
        lc = await self._frame_with_text(eng, page, "learning/center", timeout=15, min_len=10)
        if lc is None:
            # 页面可能被路由回首页/未登录
            if not await self._is_logged_in(eng, page):
                return "relogin"
            # 重新导航到学习中心
            await self._goto_center(eng, page)
            lc = await self._frame_with_text(eng, page, "learning/center", timeout=15)
            if lc is None:
                return "waiting"
        await self._close_notices(eng, page)

        # 自动发现页面上的年份筛选与培训班类型标签（专业课 / 公需课 / 选修课…），识别不到用配置兜底
        base_info = await self._parse_center(lc)
        raw_tabs = [(t.get("t") or "").strip() for t in (base_info.get("tabs") or [])]
        target_year, tabs = self._plan_center_tabs(raw_tabs)
        if target_year:
            # 平台带年份筛选时优先切到当前年份（每年课程自动对应；历史年份如无课可学不逐个空点）
            await self._click_tab(lc, target_year)
            await asyncio.sleep(0.8)
            base_info = await self._parse_center(lc) or base_info

        summary_parts = []
        progress_vals = []          # 已选培训班的学习进度（界面进度条）
        tabs_checked = 0
        has_selected = False
        all_selected_done = True
        incomplete_left = False
        unknown_tabs = []           # 点击了但未能读取/切换的标签（不能当作“已完成”）
        prev_titles = None
        pending_exams = []          # 课程已学完但需考试的培训班
        giveup_exams = []           # 自动考试未通过且无次数可再考的培训班

        def _active_tabs(info):
            try:
                return [str(t.get("t") or "") for t in (info.get("tabs") or []) if t.get("active")]
            except Exception:
                return []

        async def _wait_tab_cards(prev, need_change, timeout=None, expect_tab=None):
            """等待标签切换后卡片列表刷新；返回 (最近一次 info, 是否确认已刷新/为空)。
            若页面能读到标签选中态（active），则必须确认点击的标签真的被选中，避免把旧列表当成新标签的结果。
            若业务 iframe 在切换过程中被页面重建（旧 frame 失效），会自动重新定位，避免一直读空。"""
            nonlocal lc
            end = time.time() + (self.center_tab_wait if timeout is None else timeout)
            info = {"cards": [], "tabs": []}
            reloc = 0                      # 本轮等待中重定位 iframe 的次数
            err = ""
            while time.time() < end:
                await asyncio.sleep(0.6)
                try:
                    dead = lc.is_detached()
                except Exception:
                    dead = True
                if dead:
                    fresh = await self._frame_with_text(eng, page, "learning/center",
                                                        timeout=1.5, min_len=5)
                    if fresh is not None and fresh is not lc:
                        lc = fresh
                        reloc += 1
                try:
                    info = await self._parse_center(lc)
                except Exception as e:
                    err = f"{type(e).__name__}: {str(e)[:70]}"
                    continue
                if info.get("_error"):
                    err = str(info.get("_error"))
                    # 读取失败的常见原因是 iframe 已重建但对象还没标记 detached：换一个新 frame 再试
                    fresh = await self._frame_with_text(eng, page, "learning/center",
                                                        timeout=1.0, min_len=5)
                    if fresh is not None and fresh is not lc:
                        lc = fresh
                        reloc += 1
                    continue
                active = _active_tabs(info)
                if expect_tab and active and expect_tab not in active:
                    continue
                cards = info.get("cards") or []
                if cards:
                    titles = tuple(c.get("title", "") for c in cards)
                    if (not need_change) or titles != prev:
                        info["_reloc"] = reloc
                        return info, True
                elif info.get("emptyHint"):
                    info["_reloc"] = reloc
                    return info, True
            try:
                info = await self._parse_center(lc)
            except Exception as e:
                err = f"{type(e).__name__}: {str(e)[:70]}"
                info = {"cards": [], "tabs": []}
            info["_err"] = info.get("_error") or err
            info["_reloc"] = reloc
            active = _active_tabs(info)
            if expect_tab and active and expect_tab not in active:
                return info, False
            return info, False

        for tab in tabs:
            if eng.stop_event.is_set():
                return "stopped"
            # 每轮重新定位学习中心 iframe（跨站 iframe 重建/url 为空时也能拿到）
            lc_now = await self._frame_with_text(eng, page, "learning/center", timeout=2.0, min_len=5)
            if lc_now is not None:
                lc = lc_now
            await self._close_notices(eng, page)
            clicked = await self._click_tab(lc, tab)
            info, changed = await _wait_tab_cards(prev_titles, prev_titles is not None, expect_tab=tab)
            if not changed:
                # 点击可能未生效、被新弹窗挡住或列表加载较慢：先关提示弹窗，再用真实点击重试一次
                await self._close_notices(eng, page)
                try:
                    await self._real_click_tab(lc, tab)
                except Exception:
                    pass
                await asyncio.sleep(0.5)
                info2, changed2 = await _wait_tab_cards(prev_titles, prev_titles is not None,
                                                        timeout=self.center_tab_retry_wait, expect_tab=tab)
                if changed2 or (len(info2.get("cards") or []) > len(info.get("cards") or []) and
                                (not _active_tabs(info2) or tab in _active_tabs(info2))):
                    info, changed = info2, True
            cards = info.get("cards") or []
            tab_empty_hint = bool(info.get("emptyHint"))
            if not cards and not tab_empty_hint:
                unknown_tabs.append(tab)
                summary_parts.append(f"{tab[0:2]}·(未能读取)")
                diag = (f"点击={'成功' if clicked else '失败'}，"
                        f"选中标签={'/'.join(_active_tabs(info)) or '未知'}，"
                        f"重定位iframe={info.get('_reloc', 0)}次")
                if info.get("_err"):
                    diag += f"，读取异常={_short(str(info.get('_err')), 50)}"
                eng.log("warn", f"未能读取「{tab}」标签下的培训班列表（{diag}；页面可能仍在加载或结构有变化），稍后自动重试…")
                continue
            if cards and prev_titles is not None and (not changed) and \
                    tuple(c.get("title", "") for c in cards) == prev_titles:
                unknown_tabs.append(tab)
                summary_parts.append(f"{tab[0:2]}·(切换未生效)")
                eng.log("warn", f"切换到「{tab}」标签后页面内容没有变化，稍后自动重试…")
                continue
            if cards and self._tab_card_mismatch(tab, cards):
                unknown_tabs.append(tab)
                summary_parts.append(f"{tab[0:2]}·(类别不符)")
                eng.log("warn", f"「{tab}」标签下读到的课程类别与标签不一致（可能切换未生效），稍后自动重试…")
                continue
            await asyncio.sleep(0.3)
            tabs_checked += 1
            for c in cards:
                if c.get("hasView"):
                    progress_vals.append(self._clamp_pct(c.get("pct")))
            self._report_center_progress(eng, progress_vals)

            for c in cards:
                title = c.get("title") or ""
                pct = c.get("pct")
                pct_s = f"{pct}%" if pct is not None else "?"
                summary_parts.append(f"{tab[0:2]}·{_short(title, 22)} {pct_s}")
                if not c.get("hasView"):
                    # 未选课（开始选课）
                    continue
                has_selected = True
                self.saw_any_selected_training = True
                # 培训班课程已 100% 但需考试：先记录考试状态（考试合格才算真正完成）
                if pct is not None and pct >= 100:
                    ex_need = str(c.get("examNeed") or "")
                    ex_res = str(c.get("examResult") or "")
                    if c.get("hasExam") or ex_need:
                        nkey = _norm_title(title)
                        if self._exam_passed_res(ex_res) or nkey in self.exam_done_titles:
                            continue
                        if nkey in self.exam_give_up:
                            giveup_exams.append(title)
                            continue
                        pending_exams.append({"tab": tab, "title": title, "result": ex_res})
                    continue
                if title in self.completed_training_titles:
                    continue
                if pct is not None and pct >= 100:
                    continue
                if title in self.skipped_training_titles:
                    # 该培训班内有课时多次播放仍未标记完成，已放弃；不重复进入
                    incomplete_left = True
                    continue
                # 该培训班未完成：进入
                fails = self.view_click_fails.get(title, 0)
                if fails >= 3:
                    incomplete_left = True
                    continue
                ok = await self._click_view_course(lc, title)
                if ok:
                    eng.log("info", f"进入{tab}培训班：{_short(title, 32)}（学习进度 {pct_s}）")
                    self.pending_view_title = title
                    self.current_mycourse_title = title
                    if await self._wait_url(eng, page, "myCourse", 12):
                        mc = await self._frame_with_text(eng, page, "learning/myCourse", timeout=20)
                        if mc is not None:
                            return "acted"
                        return "relogin"
                    self.view_click_fails[title] = fails + 1
                    eng.log("warn", f"未能进入课程列表页，稍后重试（{fails + 1}/3）")
                    incomplete_left = True
                else:
                    self.view_click_fails[title] = fails + 1
                    incomplete_left = True
            prev_titles = tuple(c.get("title", "") for c in cards)

        if unknown_tabs:
            incomplete_left = True

        summary = "；".join(summary_parts) if summary_parts else "未发现培训卡片"
        if summary != self.last_center_summary:
            self.last_center_summary = summary
            eng.log("info", f"学习中心概况：{summary}")

        if not has_selected:
            if not self.idle_logged:
                self.idle_logged = True
                eng.log("warn", "当前年度尚未选课（卡片显示「开始选课 / 开始报名」）。请先在网页中手动选好公需课/专业课，程序会自动开始学习。")
            return "waiting"

        if not incomplete_left and not self.saw_any_selected_training:
            return "waiting"

        if giveup_exams:
            incomplete_left = True

        if not incomplete_left and has_selected:
            if pending_exams:
                mode = str((eng.settings or {}).get("ql_exam_mode", "auto") or "auto").lower()
                names = "、".join(_short(e["title"], 22) for e in pending_exams)
                if mode != "manual":
                    self.pending_exams = pending_exams
                    self._report_progress(eng, 98, f"课程已学完 · 准备自动考试（{len(pending_exams)} 个培训班）", done=False)
                    eng.log("info", f"课程已全部学完，检测到 {len(pending_exams)} 个培训班需要考试（{names}），开始自动考试（合格后任务完成）…")
                    return "exam"
                self._report_progress(eng, 100, "学习中心 · 课程已全部完成（考试请手动完成）", done=True)
                eng.log("warn", f"课程已全部学完，但还有 {len(pending_exams)} 个培训班需考试（{names}）；考试处理=人工完成，未自动考试。")
                eng.log("success", "所有已选培训班的学习进度均已达到 100%，学习任务已完成（考试请手动完成）。")
                return "complete"
            self._report_progress(eng, 100, "学习中心 · 课程与考试已全部完成", done=True)
            if self.exam_done_titles:
                eng.log("success", f"所有已选培训班的课程已学完，考试已合格（{len(self.exam_done_titles)} 个），学习任务全部完成。")
            else:
                eng.log("success", "所有已选培训班的学习进度均已达到 100%，学习任务已完成。")
            return "complete"

        if not self.idle_logged:
            self.idle_logged = True
            if giveup_exams:
                eng.log("warn", f"有 {len(giveup_exams)} 个培训班自动考试未通过（{'、'.join(_short(t, 20) for t in giveup_exams)}），"
                                "请手动到「考试中心」完成考试；程序将保持等待。")
            elif unknown_tabs:
                eng.log("warn", f"有标签未能读取成功（{'、'.join(unknown_tabs)}），暂不能确认全部完成，稍后自动重试…")
            elif self.skipped_training_titles:
                eng.log("warn", f"有 {len(self.skipped_training_titles)} 个培训班未能全部完成（部分课时网站未记录进度），请手动检查；程序将保持等待。")
            else:
                eng.log("warn", "存在未完成培训班但暂未成功进入，稍后自动重试…")
        return "waiting"

    # ---------------- 我的课程 ----------------
    async def _parse_courses(self, mc):
        cards = await self._eval(mc, JS_COURSE_CARDS, default=None)
        return cards if isinstance(cards, list) else []

    async def step_my_course(self, eng, page):
        q = parse_qs(urlparse(page.url).query)
        tid = (q.get("tid") or [""])[0]
        if tid and tid in self.tid_done:
            await self._goto_center(eng, page)
            return "acted"

        mc = await self._frame_with_text(eng, page, "learning/myCourse", timeout=20, min_len=20)
        if mc is None:
            if not await self._is_logged_in(eng, page):
                return "relogin"
            await self._goto_center(eng, page)
            return "acted"
        await self._close_notices(eng, page)
        await asyncio.sleep(0.5)

        # 等卡片渲染
        cards = []
        deadline = time.time() + 12
        while time.time() < deadline:
            cards = await self._parse_courses(mc)
            if cards:
                break
            await asyncio.sleep(0.6)
        if not cards:
            tkey = self.current_mycourse_title or tid or "?"
            cnt = self.empty_mycourse_counts.get(tkey, 0) + 1
            self.empty_mycourse_counts[tkey] = cnt
            if cnt >= 2:
                self.skipped_training_titles.add(tkey)
                eng.log("warn", f"培训班「{_short(tkey, 24)}」未显示任何课程（可能尚未选课），已跳过；请手动检查该培训班")
            else:
                eng.log("warn", "培训课程列表为空或未加载出来，返回学习中心重试")
            await self._goto_center(eng, page)
            return "acted"

        # 诊断日志：完整记录每门课程卡片的进度（有变化才写，便于排查“最后一门课未学完”）
        try:
            summary = "；".join(f"{_short(c.get('title'), 16)}={c.get('pct')}%" for c in cards)
            if self._last_card_summary.get(tid) != summary:
                self._last_card_summary[tid] = summary
                eng.log("info", f"课程卡片进度：{summary}")
        except Exception:
            pass

        # 课程用「培训班 + 封面图/位置」作为唯一标识：同名课程（标题完全相同）是两门不同的课，
        # 不能按标题去重，否则其中一门已完成会把另一门未完成的误当成已学完/跳过。
        def _ckey(c):
            k = c.get("key") or c.get("img")
            if k:
                return f"{tid}|{k}"
            return _norm_title(c.get("title"))

        local_done = self.local_done_courses
        not_done = [c for c in cards
                    if (c.get("pct") is None or c.get("pct", 0) < 100)
                    and _ckey(c) not in local_done]
        # 其中已放弃的课程（课时多次重播仍未被网站记录完成）不再重复进入
        unfinished = [c for c in not_done
                      if _ckey(c) not in self.skipped_course_titles]
        skipped_here = [c for c in not_done
                        if _ckey(c) in self.skipped_course_titles]
        extra = f"（其中 {len(skipped_here)} 门已跳过）" if skipped_here else ""
        eng.log("info", f"本培训班共 {len(cards)} 门课程，未完成 {len(not_done)} 门{extra}")

        if not unfinished:
            if skipped_here:
                # 仍有课程无法完成：绝不当作全部学完，也不标记该培训班完成
                eng.log("warn", f"本培训班仍有 {len(skipped_here)} 门课程未能全部学完（课时未被网站记录完成），先学其它培训班")
                if self.current_mycourse_title:
                    self.skipped_training_titles.add(self.current_mycourse_title)
                await asyncio.sleep(0.8)
                await self._goto_center(eng, page)
                return "acted"
            for c in cards:
                try:
                    eng.store.mark("course", f"course:{tid}:{c.get('key') or c.get('title','')}", c.get("title", ""))
                except Exception:
                    pass
            if tid:
                self.tid_done.add(tid)
            if self.current_mycourse_title:
                self.completed_training_titles.add(self.current_mycourse_title)
            eng.log("success", f"本培训班全部课程已学完（{len(cards)} 门）")
            await asyncio.sleep(1.0)
            await self._goto_center(eng, page)
            return "acted"

        # ---- 界面进度条：本培训班课程进度 ----
        vals = [self._clamp_pct(c.get("pct")) for c in cards]
        done_cnt = sum(1 for c in cards
                       if self._clamp_pct(c.get("pct")) >= 100.0 or _ckey(c) in local_done)
        train_title = _short(self.current_mycourse_title or "", 20)
        self._report_progress(eng, (sum(vals) / len(vals)) if vals else 0.0,
                              f"培训班《{train_title}》· 已完成 {done_cnt}/{len(cards)} 门课程")
        # 统计卡：总课程数量 / 已完成课程 / 剩余课程（测试题按已完成的测验计）
        try:
            eng.report_stats(total=len(cards), course=done_cnt)
        except Exception:
            pass
        # 读取平台总进度（包含你手动学过的部分），接着学未完成的部分
        prog_sig = (train_title, done_cnt, len(cards), tuple(int(v) for v in vals))
        if getattr(self, "_last_prog_sig", None) != prog_sig:
            self._last_prog_sig = prog_sig
            avg_pct = (sum(vals) / len(vals)) if vals else 0.0
            eng.log("info", f"已读取平台总进度：培训班《{train_title}》已完成 {done_cnt}/{len(cards)} 门课程（平均 {avg_pct:.0f}%），"
                            f"接着学剩下的 {len(cards) - done_cnt} 门")

        target = unfinished[0]
        title = target.get("title") or ""
        self._enter_course_title = title
        self._enter_course_key = _ckey(target)
        # 记住本次要进入的课程在培训班中的位置，播放页用「其它课程已学进度之和 + 当前课程进度」折算整体进度
        idx = next((i for i, c in enumerate(cards) if c is target), -1)
        cur_val = vals[idx] if 0 <= idx < len(vals) else self._clamp_pct(target.get("pct"))
        self._play_ctx = {"course_title": title, "n": len(cards),
                          "other_sum": max(0.0, sum(vals) - cur_val),
                          "total": 0, "finished": 0}
        self.tried_courses.add(self._enter_course_key)
        pct = target.get("pct")
        eng.log("info", f"进入课程：{_short(title, 40)}（学习进度 {pct if pct is not None else '?'}%）")
        res = await self._eval(mc, JS_CLICK_COURSE,
                               {"title": title, "key": target.get("img") or "",
                                "idx": int(target.get("idx")) if target.get("idx") is not None else -1})
        if not res or not res.get("clicked"):
            eng.log("warn", "未能点击进入课程卡片，返回学习中心重试")
            await self._goto_center(eng, page)
            return "acted"
        if not await self._wait_url(eng, page, "/play", 15):
            eng.log("warn", "点击课程后页面未跳转到播放页，返回学习中心重试")
            await self._goto_center(eng, page)
            return "acted"
        pf = await self._frame_with_text(eng, page, "learning/play", timeout=25, min_len=10)
        if pf is None:
            if not await self._is_logged_in(eng, page):
                return "relogin"
            await asyncio.sleep(1.5)
        return "acted"

    # ---------------- 播放页 ----------------
    async def _parse_lessons(self, pf):
        lessons = await self._eval(pf, JS_LESSONS, default=None)
        return lessons if isinstance(lessons, list) else []

    async def _vstate(self, pf):
        return await self._eval(pf, JS_VIDEO_STATE, default={"exists": False})

    async def _vctrl(self, pf, op="play", speed=1.0, mute=True):
        return await self._eval(pf, JS_VIDEO_CTRL, {"op": op, "speed": speed, "mute": mute})

    async def _click_video_center(self, page, pf):
        try:
            box = await pf.locator("video").first.bounding_box()
            if box:
                await page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                return True
        except Exception:
            pass
        return False

    async def _start_video(self, eng, page, pf, speed, mute):
        await self._vctrl(pf, "play", speed, mute)
        await asyncio.sleep(0.5)
        st = await self._vstate(pf)
        if not st or not st.get("exists"):
            return
        if st.get("paused") and not st.get("ended"):
            # 真实鼠标点击播放区（提供用户手势，兼容阿里云播放器大播放按钮）
            await self._click_video_center(page, pf)
            await asyncio.sleep(0.5)
            await self._vctrl(pf, "play", speed, mute)
            await asyncio.sleep(0.4)
            st = await self._vstate(pf)
            if st.get("paused"):
                await self._click_video_center(page, pf)
                await asyncio.sleep(0.3)
                await self._vctrl(pf, "play", speed, mute)

    async def _wait_play_ready(self, eng, pf, timeout=25.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if eng.stop_event.is_set():
                return False
            lessons = await self._parse_lessons(pf)
            st = await self._vstate(pf)
            if lessons or (st and st.get("exists")):
                return True
            await asyncio.sleep(0.6)
        return False

    async def _wait_video_ready(self, eng, pf, timeout=25.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if eng.stop_event.is_set():
                return None
            st = await self._vstate(pf)
            if st and st.get("exists") and st.get("d", 0) > 0:
                return st
            # 尝试主动播放以触发加载
            await self._vctrl(pf, "play", 1.0 if self.rate_locked else float(eng.settings.get("playback_rate", 1.0) or 1.0),
                              bool(eng.settings.get("mute", True)))
            await asyncio.sleep(0.8)
        return None

    def _mark_video_done(self, eng, lesson):
        """统计「已看课时」：课时被网站标记完成后 +1（按 平台+课程+课时 去重）。"""
        try:
            key = lesson.get("id") or lesson.get("text", "") or "?"
            sig = f"ylxue:{self.host}:{self.current_mycourse_title}:{key}"
            if eng.store.mark("video", sig, str(lesson.get("text", "") or "视频")):
                try:
                    eng._emit_stats()
                except Exception:
                    pass
        except Exception:
            pass

    async def _wait_lesson_finished(self, eng, pf, lesson, timeout=22.0):
        """视频播完后等待网站把课时标记为已学完。"""
        deadline = time.time() + timeout
        last_confirm = 0
        while time.time() < deadline:
            if eng.stop_event.is_set():
                return False
            lessons = await self._parse_lessons(pf)
            cur = next((l for l in lessons if l.get("id") == lesson.get("id")), None)
            if cur and cur.get("finished"):
                self._mark_video_done(eng, cur)
                return True
            # 自动切到了下一课时且原课时已完成
            if lessons and not any(l.get("id") == lesson.get("id") for l in lessons):
                self._mark_video_done(eng, lesson)
                return True
            if time.time() - last_confirm > 4:
                last_confirm = time.time()
                # 可能弹出「学完提示 / 继续学习」确认框
                await self._click_confirm_dialog(eng, pf)
            await asyncio.sleep(1.0)
        return False

    async def _click_confirm_dialog(self, eng, pf):
        try:
            res = await pf.evaluate(r"""() => {
              const vis = (el) => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el); return r.width > 0 && r.height > 0 && s.display !== 'none'; };
              for (const dlg of document.querySelectorAll('.el-dialog, .el-message-box, .modal, [role=dialog], .van-popup, .layui-layer')) {
                if (!vis(dlg)) continue;
                for (const b of dlg.querySelectorAll('button, span')) {
                  if (!vis(b)) continue;
                  const t = (b.innerText || '').trim();
                  if (['确定', '知道了', '我知道了', '继续学习', '下一节', '关闭'].includes(t)) {
                    (b.closest('button') || b).click();
                    return {clicked: true, text: t};
                  }
                }
              }
              return {clicked: false};
            }""")
            if res and res.get("clicked"):
                eng.log("info", f"处理弹窗：点击「{res.get('text')}」")
                await asyncio.sleep(0.6)
        except Exception:
            pass

    def _reload_or_skip(self, eng, lesson, reason):
        """同一课时刷新重试次数过多则跳过，避免无限刷新死循环。"""
        key = lesson.get("id") or lesson.get("text", "")
        n = self.lesson_reloads.get(key, 0) + 1
        self.lesson_reloads[key] = n
        if n > 5:
            eng.log("error", f"课时多次重试仍无法完成（{reason}），已跳过（请手动检查该课时）。")
            self.skipped_lessons.add(key)
            eng._set_status("运行中")
            return "acted"
        eng.log("warn", f"{reason}，刷新页面重试（第 {n}/5 次）")
        return "reload"

    async def _fast_finish(self, eng, page, pf, lesson, timeout=32.0):
        """极速模式：先直接跳到视频结尾（触发 ended 与平台上报），
        若网站未记录，再试「末尾前 5 秒自然播完」（让播放器产生完整进度上报）。

        返回值：
        - True：网站已标记该课时学完；
        - "tail"：平台把进度限制到了末尾前约 2 分钟，交给调用方正常播完最后一段；
        - False：失败/未被记录，由调用方回退原速完整播放。
        """
        st = await self._vstate(pf)
        if not st or not st.get("exists"):
            return False
        try:
            d = float(st.get("d") or 0)
        except Exception:
            d = 0.0
        if d <= FAST_TAIL_SECONDS + 1:
            return False

        deadline = time.time() + timeout
        attempts = 0
        last_t = -1.0
        last_change = time.time()
        target_t = d - FAST_TAIL_SECONDS
        tail_play_tried = False

        async def seek_tail(offset=None):
            nonlocal attempts
            attempts += 1
            off = FAST_TAIL_SECONDS if offset is None else offset
            await self._eval(pf, JS_SEEK_END, {"offset": off})
            await asyncio.sleep(0.5)
            s2 = await self._vstate(pf)
            if s2 and s2.get("exists") and s2.get("paused") and not s2.get("ended"):
                # 播放器可能因缺少用户手势停住：点一下画面再跳
                await self._click_video_center(page, pf)
                await asyncio.sleep(0.3)
                await self._eval(pf, JS_SEEK_END, {"offset": off})

        await seek_tail()
        last_change = time.time()

        while time.time() < deadline:
            if eng.stop_event.is_set():
                return False
            st = await self._vstate(pf)
            if not st or not st.get("exists"):
                return False
            dd = float(st.get("d") or 0)
            tt = float(st.get("t") or 0)
            paused = bool(st.get("paused"))
            at_end = bool(st.get("ended")) or (dd > 0 and tt >= dd - 0.9)

            if at_end:
                # 已播到结尾：等网站更新课时状态（内部每秒轮询课时列表并处理确认弹窗）
                remain = min(13.0, max(3.0, deadline - time.time()))
                if await self._wait_lesson_finished(eng, pf, lesson, timeout=remain):
                    return True
                if tail_play_tried:
                    return False
                # 直接跳到结尾没被记录：改从末尾前 5 秒正常播完，产生完整的进度上报
                tail_play_tried = True
                eng.log("info", "到结尾未被网站记录，改试「末尾前 5 秒自然播完」…")
                await seek_tail(5.0)
                last_t = -1.0
                last_change = time.time()
                continue

            # 被平台限制在末尾前约 2 分钟且在正常播放：不再反复跳，交给正常观看播完最后一段
            if (not paused) and dd > 0 and (dd - 130.0) <= tt <= (target_t - 1.0):
                eng.log("info", f"平台把进度限制在末尾前约 {int(dd - tt)} 秒，从该处继续正常播完最后一段")
                return "tail"

            now = time.time()
            if tt > last_t + 0.05:
                last_t = tt
                last_change = now
            # 只剩约 3 秒在正常播放时不打扰；仅当进度被风控拉回远处或停住不动才再跳一次
            pulled_back = (not tail_play_tried) and dd > 0 and tt < dd - FAST_TAIL_SECONDS - 3.0
            stalled = (now - last_change) > (6.0 if tail_play_tried else 2.5) and not paused
            if pulled_back or stalled:
                if attempts >= 5:
                    return False
                await seek_tail()
                last_t = -1.0
                last_change = time.time()
            await asyncio.sleep(0.5)
        return False

    async def _resume_video_partial(self, eng, pf, lesson):
        """断点续播：本地记录了上次这个课时看到的位置（突然关软件/断网前），
        而播放器又从 0 开始，就跳到上次位置继续。任何异常都不影响正常播放。"""
        try:
            lkey0 = lesson.get("id") or lesson.get("text") or ""
            sig0 = f"ylxue:{self.host}:{self.current_mycourse_title}:{lkey0}"
            lastp = eng.store.last_partial()
            if isinstance(lastp, dict) and lastp.get("sig") == sig0:
                prev = float(lastp.get("pos") or 0)
                st0 = await self._vstate(pf)
                if prev > 45 and st0 and st0.get("exists"):
                    d0 = float(st0.get("d") or 0)
                    t0 = float(st0.get("t") or 0)
                    if d0 > prev + 10 and t0 < prev - 45:
                        r = await self._eval(pf, JS_SEEK_TO, {"pos": prev})
                        if isinstance(r, dict) and r.get("ok"):
                            eng.log("info", f"断点续播：上次看到 {_fmt(prev)}，已跳到该位置继续（{_short(lesson.get('text'), 30)}）")
                            await asyncio.sleep(0.6)
        except Exception:
            pass

    async def _watch_video(self, eng, page, pf, lesson):
        speed = float(eng.settings.get("playback_rate", 1.0) or 1.0)
        mute = bool(eng.settings.get("mute", True))
        ratio_need = min(0.995, max(0.5, float(eng.settings.get("watch_ratio", 0.95) or 0.95)))

        eng._set_status("学习中 · 视频播放中")
        await self._start_video(eng, page, pf, 1.0 if self.rate_locked else speed, mute)
        await self._resume_video_partial(eng, pf, lesson)

        last_t = -1.0
        last_change = time.time()
        last_keep = 0.0
        last_log = 0.0
        last_pct_logged = -100
        last_ui_pct = -1
        last_paused_by_ui = False
        last_pause_note = 0.0
        last_lesson_check = 0.0
        stall_retries = 0
        lkey = lesson.get("id") or lesson.get("text", "")

        while not eng.stop_event.is_set():
            if eng.pause_event.is_set():
                if not last_paused_by_ui:
                    await self._vctrl(pf, "pause")
                    last_paused_by_ui = True
                    eng._set_status("已暂停")
                await asyncio.sleep(0.3)
                continue
            elif last_paused_by_ui:
                last_paused_by_ui = False
                eng._set_status("运行中")
                await self._vctrl(pf, "play", 1.0 if self.rate_locked else speed, mute)

            st = await self._vstate(pf)
            now = time.time()
            eff_speed = 1.0 if self.rate_locked else speed

            if not st or not st.get("exists"):
                done, result, stall_retries = await self._video_missing(eng, pf, lesson, stall_retries)
                if done:
                    return result
                continue

            d = float(st.get("d") or 0)
            t = float(st.get("t") or 0)
            ended = bool(st.get("ended"))
            paused = bool(st.get("paused"))
            pct = int(t / d * 100) if d > 0 else 0
            pct = min(100, max(0, pct))

            # 界面进度条：视频每前进 1% 就更新一次（引擎侧会去重）
            if pct != last_ui_pct:
                last_ui_pct = pct
                self._emit_progress(eng, video_pct=pct)

            # 检测平台是否锁定倍速（平台通常会在播放几秒内把 playbackRate 强制重置回 1.0）
            # 每轮都检查实际倍速，发现被重置立即锁定为 1.0×，之后不再强行改倍速，避免触发风控
            if speed > 1.02 and not self.rate_locked:
                try:
                    cur_rate = float(st.get("rate") or 1.0)
                except Exception:
                    cur_rate = 1.0
                if abs(cur_rate - speed) > 0.05:
                    self.rate_locked = True
                    eff_speed = 1.0
                    eng.log("warn", "该平台已锁定 1.0× 正常倍速，将按原速完整播放（已忽略倍速设置）。")
                    await self._vctrl(pf, "noop", 1.0, mute)

            # 每 5 秒检查课时状态（识别自动切换/已完成）
            if now - last_lesson_check >= 5.0:
                last_lesson_check = now
                done = await self._video_lesson_check(eng, pf, lesson, ended, lkey)
                if done is not None:
                    return done

            # 播放结束：ended，或已到末尾阈值
            near_end = d > 0 and (ended or t >= d - 0.35 or (t / d) >= ratio_need and t >= d - 3)
            if ended or near_end:
                return await self._video_near_end(eng, pf, lesson, t, d, ended, eff_speed, mute, lkey)

            # 进度日志
            if pct >= last_pct_logged + 10 or now - last_log >= 30 or last_pct_logged < 0:
                last_pct_logged = pct
                last_log = now
                eng.log("info", f"视频进度 {pct}%（{_fmt(t)} / {_fmt(d) if d > 0 else '?'}）")
                eng._set_status(f"学习中 · 视频 {pct}%")
                self._save_video_partial(eng, lesson, t, d, lkey)

            # 进度是否前进
            if t > last_t + 0.02:
                last_t = t
                last_change = now
                stall_retries = 0

            # 保活：维持静音与倍速（平台锁速后保持 1.0×，不再强行改倍速）
            if now - last_keep >= 4.0:
                last_keep = now
                await self._vctrl(pf, "play" if paused and not ended else "noop", eff_speed, mute)
                st_after = await self._vstate(pf)
                if st_after and st_after.get("exists") and st_after.get("paused") and not st_after.get("ended"):
                    if now - last_pause_note >= 3.0:
                        if last_pause_note > 0:
                            eng.log("info", "检测到视频暂停，自动恢复播放…")
                        last_pause_note = now
                        await self._vctrl(pf, "play", eff_speed, mute)
                        await self._click_video_center(page, pf)
                        await asyncio.sleep(0.3)
                        await self._vctrl(pf, "play", eff_speed, mute)
            elif paused and now - last_pause_note >= 3.0:
                if last_pause_note > 0:
                    eng.log("info", "检测到视频暂停，自动恢复播放…")
                last_pause_note = now
                await self._vctrl(pf, "play", eff_speed, mute)
                await self._click_video_center(page, pf)

            # 卡住检测
            stalled = now - last_change
            if not paused and stalled > 25 and (now - last_pause_note >= 8):
                if not await _eng_network_ok(eng):
                    # 断网导致视频缓冲停住：等网络恢复，不消耗刷新重试次数、不跳过课时
                    if not await _eng_wait_network(eng, "视频缓冲、网络不通"):
                        return "stopped"
                    last_change = time.time()
                    last_t = -1.0
                    last_pause_note = 0.0
                    continue
                last_pause_note = now
                stall_retries += 1
                eng.log("info", f"视频缓冲/卡顿中（已停 {int(stalled)} 秒），尝试继续播放…")
                await self._vctrl(pf, "play", eff_speed, mute)
            if stalled > 150:
                return self._reload_or_skip(eng, lesson, "视频长时间无进度")

            await eng._sleep(1.0)
        return "stopped"

    async def _video_missing(self, eng, pf, lesson, stall_retries):
        """视频元素消失时的处理。返回 (是否结束, 结果, 新 stall_retries)：
        结束时结果为 "acted"/"stopped"/reload 字符串；未结束时结果为 "continue"。
        与原实现一致：视频短暂消失后恢复时直接继续循环（不额外 sleep）。"""
        await asyncio.sleep(1.0)
        st2 = await self._vstate(pf)
        if st2 and st2.get("exists"):
            return False, "continue", stall_retries
        # 视频消失：可能自动切换了课时或已学完
        lessons = await self._parse_lessons(pf)
        cur = next((l for l in lessons if l.get("id") == lesson.get("id")), None)
        if cur and cur.get("finished"):
            eng.log("success", f"课时已完成：{_short(lesson.get('text'), 40)}")
            self._bump_play_done(eng)
            self.lesson_reloads.pop(lesson.get("id") or lesson.get("text", ""), None)
            return True, "acted", stall_retries
        if lessons and not cur:
            eng.log("info", "播放器已切换到其它课时")
            return True, "acted", stall_retries
        await asyncio.sleep(1.2)
        st3 = await self._vstate(pf)
        if not st3 or not st3.get("exists"):
            stall_retries += 1
            if stall_retries >= 3:
                return True, self._reload_or_skip(eng, lesson, "视频元素消失"), stall_retries
        return False, "continue", stall_retries

    async def _video_lesson_check(self, eng, pf, lesson, ended, lkey):
        """每 5 秒的课时状态检查。返回 None 表示继续，否则返回 "acted"。"""
        lessons = await self._parse_lessons(pf)
        cur = next((l for l in lessons if l.get("id") == lesson.get("id")), None)
        if cur and cur.get("finished") and not lesson.get("finished"):
            self._mark_video_done(eng, cur)
            self._bump_play_done(eng)
            eng.log("success", f"课时已完成：{_short(lesson.get('text'), 40)}")
            self.lesson_reloads.pop(lkey, None)
            return "acted"
        active = next((l for l in lessons if l.get("active")), None)
        if active and active.get("id") != lesson.get("id") and not ended:
            eng.log("info", f"播放器已切换到下一课时：{_short(active.get('text'), 36)}")
            return "acted"
        return None

    async def _video_near_end(self, eng, pf, lesson, t, d, ended, eff_speed, mute, lkey):
        """播放到末尾后的处理。返回 None 表示本轮未结束（继续循环），否则返回结果字符串。"""
        eng.log("success", f"视频播放结束：{_short(lesson.get('text'), 40)}（{_fmt(t)} / {_fmt(d)}）")
        eng._set_status("学习中 · 等待网站记录进度…")
        # 先确保视频真正播放到末尾（触发 ended 事件）
        if not ended and d > 0 and t < d - 0.2:
            await self._vctrl(pf, "play", eff_speed, mute)
            await asyncio.sleep(0.8)
        finished = await self._wait_lesson_finished(eng, pf, lesson, timeout=20)
        if finished:
            self._bump_play_done(eng)
            eng.log("success", f"课时已标记完成：{_short(lesson.get('text'), 40)}")
            eng._set_status("运行中")
            self.lesson_reloads.pop(lkey, None)
            self.lesson_retries.pop(lkey, None)
            return "acted"
        if eng.stop_event.is_set():
            return "stopped"
        # 网站未标记完成
        cnt = self.lesson_retries.get(lkey, 0) + 1
        self.lesson_retries[lkey] = cnt
        if cnt <= 2:
            return self._reload_or_skip(eng, lesson, f"视频已播完但网站尚未标记完成（第 {cnt}/2 次）")
        eng.log("error", "该课时多次播放后仍未标记为已学完，已跳过（请检查平台是否限制倍速/挂机）。")
        self.skipped_lessons.add(lkey)
        eng._set_status("运行中")
        return "acted"

    def _save_video_partial(self, eng, lesson, t, d, lkey):
        """记录"看到哪"（断点）：突然关软件/断电/断网后下次能回显并续学（节流落盘）。"""
        try:
            if d > 0:
                eng.store.set_partial("video", f"ylxue:{self.host}:{self.current_mycourse_title}:{lkey}",
                                      str(lesson.get("text") or "视频"), t, d)
        except Exception:
            pass

    async def step_play(self, eng, page):
        q = parse_qs(urlparse(page.url).query)
        tid = (q.get("tid") or [""])[0]
        cid = (q.get("cid") or [""])[0]

        if eng.settings.get("fast_finish", True):
            try:
                await self._install_alook_route(eng, page)
            except Exception:
                pass

        pf = await self._frame_with_text(eng, page, "learning/play", timeout=25, min_len=10)
        if pf is None:
            if not await self._is_logged_in(eng, page):
                return "relogin"
            eng.log("warn", "播放页加载失败，刷新重试")
            await eng._reload_page()
            return "acted"
        await self._close_notices(eng, page)

        if not await self._wait_play_ready(eng, pf, timeout=25):
            eng.log("warn", "播放页内容加载超时，刷新重试")
            await eng._reload_page()
            return "acted"

        lessons = await self._parse_lessons(pf)
        if not lessons:
            eng.log("warn", "未识别到课程列表，刷新重试")
            await eng._reload_page()
            return "acted"

        title = await self._eval(pf, JS_PLAY_TITLE, default="") or ""

        def _lkey(ls):
            return ls.get("id") or ls.get("text", "")

        not_finished = [l for l in lessons if not l.get("finished")]
        skipped_here = [l for l in not_finished if _lkey(l) in self.skipped_lessons]
        unfinished = [l for l in not_finished if _lkey(l) not in self.skipped_lessons]

        # 诊断日志：记录课时列表状态（有变化才写）
        try:
            lesson_summary = "；".join(
                f"{'✔' if l.get('finished') else '·'}{_short(l.get('text'), 14)}" for l in lessons)
            if lesson_summary != self._last_lesson_summary:
                self._last_lesson_summary = lesson_summary
                eng.log("info", f"课时状态（{_short(title, 20)}）：{lesson_summary}")
        except Exception:
            pass

        # ---- 界面进度条：当前课程课时进度 ----
        try:
            ctx = self._play_ctx if isinstance(self._play_ctx, dict) else {}
            if not ctx:
                ctx = {"n": 0, "other_sum": 0.0}
            if title:
                ctx["course_title"] = title
            ctx["total"] = len(lessons)
            ctx["finished"] = sum(1 for l in lessons if l.get("finished"))
            self._play_ctx = ctx
            self._emit_progress(eng)
        except Exception:
            pass

        # 课程唯一标识：优先用进课时记下的「培训班+封面」标识，避免同名课程互相污染
        def _playing_key():
            if self._enter_course_key:
                return self._enter_course_key
            return _norm_title(title or self._enter_course_title)

        if not unfinished:
            if skipped_here:
                # 仍有课时未被网站记录完成：绝不标记课程完成（避免误报“全部学完”）
                eng.log("warn", f"本课程仍有 {len(skipped_here)} 个课时未学完（网站未记录进度），先跳过该课程，学习其它课程")
                self.skipped_course_titles.add(_playing_key())
                await asyncio.sleep(1.0)
                await self._goto_my_course(eng, page, tid)
                return "acted"
            eng.log("success", f"本课程全部课时已学完：{_short(title, 40)}")
            self._emit_progress(eng, course_pct=100.0)
            if cid:
                eng.store.mark("course", f"course:{tid}:{cid}", title)
            self.local_done_courses.add(_playing_key())
            await asyncio.sleep(1.2)
            await self._goto_my_course(eng, page, tid)
            return "acted"

        target = unfinished[0]
        if not target.get("active"):
            eng.log("info", f"切换到未学课时：{_short(target.get('text'), 42)}")
            res = await self._eval(pf, JS_CLICK_LESSON, {"id": target.get("id")})
            if not res or not res.get("clicked"):
                eng.log("warn", "点击课时失败，刷新页面重试")
                await eng._reload_page()
                return "acted"
            await asyncio.sleep(1.0)
            # 点击后重新读取：等待目标课时真正变为当前播放项，避免继续播放旧课时的视频
            deadline = time.time() + 6.0
            cur = target
            while time.time() < deadline and not eng.stop_event.is_set():
                await asyncio.sleep(0.5)
                lessons2 = await self._parse_lessons(pf)
                cur = next((l for l in lessons2 if l.get("id") == target.get("id")), None)
                if cur is None:
                    break
                if cur.get("finished"):
                    self._mark_video_done(eng, cur)
                    eng.log("success", f"课时已完成：{_short(cur.get('text'), 42)}")
                    return "acted"
                if cur.get("active"):
                    break
            if cur is not None and not cur.get("active") and not cur.get("finished"):
                eng.log("warn", "切换课时未生效，刷新页面重试")
                await eng._reload_page()
                return "acted"

        st = await self._wait_video_ready(eng, pf, timeout=25)
        if st is None:
            eng.log("warn", "视频加载失败，刷新页面重试")
            await eng._reload_page()
            return "acted"

        eng.log("info", f"开始学习：{_short(title, 32)} / {_short(target.get('text'), 36)}")

        # 极速模式：直接拉到视频结尾；只有网站把课时标成「已学完」才采用，否则有限次重试后回退原速。
        # 之前失败一次就永久放弃，导致之后只能刷新/重开软件；现在失败会刷新后再试一次（共 2 次）。
        lkey = _lkey(target)
        if eng.settings.get("fast_finish", True) and lkey not in self.fast_gave_up:
            self.fast_tried.add(lkey)
            fails = int(self.fast_fail_count.get(lkey, 0))
            if FAST_TAIL_SECONDS > 0:
                eng.log("info", f"极速模式：跳到视频末尾前 {FAST_TAIL_SECONDS:g} 秒…（第 {fails + 1} 次）")
            else:
                eng.log("info", f"极速模式：直接拉到视频结尾…（第 {fails + 1} 次）")
            eng._set_status("学习中 · 极速模式尝试中")
            fast_res = await self._fast_finish(eng, page, pf, target)
            if fast_res is True:
                eng.log("success", f"网站已标记该课时学完（极速模式）：{_short(target.get('text'), 40)}（Alook 补丁命中 {self._alook_patched_hits}/{self._alook_hits} 次）")
                eng._set_status("运行中")
                return "acted"
            if fast_res == "tail":
                # 平台把进度限制到了末尾前约 2 分钟：从当前进度继续正常播完最后一段
                eng.log("warn", f"极速模式受限（平台把进度限制在末尾前约 2 分钟），改为正常播完最后一段（Alook 补丁命中 {self._alook_patched_hits}/{self._alook_hits} 次）")
                eng._set_status("学习中 · 视频播放中")
                res = await self._watch_video(eng, page, pf, target)
                if res == "reload":
                    await eng._reload_page()
                    return "acted"
                return res
            if eng.stop_event.is_set():
                return "stopped"
            fails += 1
            self.fast_fail_count[lkey] = fails
            if fails >= 2:
                self.fast_gave_up.add(lkey)
                eng.log("warn", f"极速模式连续 {fails} 次未被网站记录（Alook 补丁命中 {self._alook_patched_hits}/{self._alook_hits} 次），本课时改为正常原速播放")
            else:
                eng.log("warn", f"极速模式未被网站记录（第 {fails} 次，Alook 补丁命中 {self._alook_patched_hits}/{self._alook_hits} 次），刷新页面后再试一次极速…")
            eng._set_status("运行中")
            await eng._reload_page()
            return "acted"

        res = await self._watch_video(eng, page, pf, target)
        if res == "reload":
            await eng._reload_page()
            return "acted"
        return res

    # ---------------- 在线考试（课程学完后自动进入考试中心作答并交卷） ----------------
    @staticmethod
    def _exam_passed_res(res_text: str) -> bool:
        """学习中心卡片「考试结果」是否已合格（未考试/不合格/未通过 均不算）。"""
        s = str(res_text or "")
        if not s or "未" in s or "不合格" in s or "未通过" in s:
            return False
        return ("合格" in s) or ("通过" in s)

    @staticmethod
    def _is_judge_question(q) -> bool:
        g = str(q.get("group") or "")
        opts = q.get("opts") or []
        texts = [str(o.get("text") or "").strip() for o in opts]
        if "判断" in g:
            return True
        return len(opts) == 2 and all(t in ("正确", "错误", "对", "错", "√", "×", "是", "否") for t in texts)

    @staticmethod
    def _judge_code(q, want_true: bool):
        """返回「正确/错误」对应的选项 code；找不到则退回第一个选项。"""
        opts = q.get("opts") or []
        true_set = ("正确", "对", "√", "是", "T", "true", "True")
        false_set = ("错误", "错", "×", "否", "F", "false", "False")
        ws = true_set if want_true else false_set
        for o in opts:
            t = str(o.get("text") or "").strip()
            if t in ws or (want_true and "正确" in t) or ((not want_true) and "错误" in t):
                return o.get("code")
        return opts[0].get("code") if opts else None

    # 判断题「明显错误」提示词（只列强特征，尽量保守：默认按「正确」作答）
    _FALSE_CUES = (
        "不需要", "不必", "无需", "不用", "无关", "没有任何", "可以随意", "随意", "翻看", "侵犯",
        "越大越好", "越小越好", "可以忽略", "不重要", "没有影响", "不影响", "完全错误", "全部都是",
        "任何情况下都", "永远", "绝对", "唯一", "只需", "只要", "仅仅",
    )

    @staticmethod
    def _strip_q_no(title: str) -> str:
        return re.sub(r"^\s*\d+\s*[、.．\)）:：]\s*", "", str(title or "")).strip()

    def _solve_exam(self, eng, questions, strategy):
        """按题库和原有内置策略返回每道题的选项 code 列表。"""
        try:
            from . import quiz as _quiz
        except Exception:
            _quiz = None
        bank = list(getattr(eng, "_bank", None) or [])
        out = []
        for q in questions or []:
            title = self._strip_q_no(q.get("title") or "")
            opts = q.get("opts") or []
            codes = [str(o.get("code") or "").lower() for o in opts]
            ans = None
            # 0) 试卷接口标准答案（Answer = MD5(选项字母 + RandomCode)，登录后在浏览器里由本站解码）
            if self._exam_qbank:
                std = self._exam_qbank.get(_norm_title(title))
                if std:
                    got = [c for c in std if c in codes]
                    if got:
                        ans = got
            # 1) 本地题库
            if _quiz is not None and bank and title and opts:
                try:
                    pairs = [((codes[i].upper() if i < len(codes) else str(i)), str(o.get("text") or ""))
                             for i, o in enumerate(opts)]
                    m = _quiz.match_bank(title, pairs, bank)
                    if m and m[0]:
                        ans = [codes[i] for i in m[0] if 0 <= i < len(codes)]
                except Exception:
                    ans = None
            # 2) 启发式 / 策略作答
            if not ans:
                group = str(q.get("group") or "")
                if self._is_judge_question(q):
                    if strategy == "all_false":
                        want_true = False
                    elif strategy == "all_true":
                        want_true = True
                    else:
                        want_true = not any(c in title for c in self._FALSE_CUES)
                    code = self._judge_code(q, want_true)
                    ans = [code] if code else []
                elif "多" in group:
                    ans = list(codes)          # 多选题无依据时全选
                else:
                    ans = [codes[0]] if codes else []
            out.append([a for a in ans if a])
        return out

    async def _click_exam_button(self, lc, title) -> bool:
        res = await self._eval(lc, JS_CLICK_EXAM, {"title": title})
        if res and res.get("clicked"):
            return True
        # 退回真实点击（Vue 事件）：定位卡片内「考试中心」按钮
        try:
            loc = lc.get_by_role("button", name="考试中心")
            n = await loc.count()
            for i in range(n):
                card_text = await loc.nth(i).evaluate(
                    "el => { let n = el; for (let k = 0; k < 8 && n; k++, n = n.parentElement) { const t = n.innerText || ''; if (t.length < 700 && /学习进度/.test(t)) return t; } return ''; }")
                if title and not (title in card_text or card_text in title):
                    continue
                await loc.nth(i).click(timeout=3000)
                return True
        except Exception:
            pass
        return False

    async def _enter_exam(self, eng, page, tab, title):
        """从学习中心 → 该培训班「考试中心」→ 进入考场 → 开始考试 → 读取试卷。"""
        self._hook_exam_api(page)
        self._exam_dialog_msg = ""
        self._exam_started_at = 0.0
        if "/studyCenter" not in (page.url or ""):
            await self._goto_center(eng, page)
        lc = await self._frame_with_text(eng, page, "learning/center", timeout=15, min_len=8)
        if lc is None:
            await self._goto_center(eng, page)
            lc = await self._frame_with_text(eng, page, "learning/center", timeout=15, min_len=8)
        if lc is None:
            return {"ok": False, "why": "学习中心未加载"}
        await self._close_notices(eng, page)
        # 切到所在标签（专业课 / 公需课）
        if tab:
            try:
                await self._click_tab(lc, tab)
                await asyncio.sleep(1.5)
                lc2 = await self._frame_with_text(eng, page, "learning/center", timeout=3, min_len=5)
                if lc2 is not None:
                    lc = lc2
                    await self._close_notices(eng, page)
            except Exception:
                pass
        ok = await self._click_exam_button(lc, title)
        if not ok:
            await asyncio.sleep(1.0)
            ok = await self._click_exam_button(lc, title)
        if not ok:
            return {"ok": False, "why": "未找到卡片上的「考试中心」按钮"}
        if not await self._wait_url(eng, page, "/exam/center", 12):
            return {"ok": False, "why": "未跳转到考试中心页"}
        ec = await self._frame_with_text(eng, page, "examCenter", timeout=15, min_len=8)
        if ec is None:
            return {"ok": False, "why": "考试中心未加载"}
        info = None
        for _ in range(20):
            info = await self._eval(ec, JS_EXAM_CENTER_INFO, default=None)
            if isinstance(info, dict) and info.get("ready"):
                break
            await asyncio.sleep(0.5)
        info = info if isinstance(info, dict) else {}
        if not info.get("ready"):
            return {"ok": False, "why": "考试中心数据未加载完成"}
        if info.get("passed"):
            return {"ok": True, "already": True, "remaining": info.get("remaining")}
        remain = info.get("remaining")
        if remain is not None and int(remain) <= 0:
            return {"ok": False, "why": "剩余考试次数为 0", "exhausted": True, "remaining": 0}
        if not info.get("canEnter"):
            return {"ok": False, "why": "考试中心未出现「进入考场」按钮"}
        r = await self._eval(ec, JS_EXAM_CLICK_BTN, {"texts": ["进入考场"]})
        if not (r and r.get("clicked")):
            return {"ok": False, "why": "点击「进入考场」失败"}
        dlg = await self._frame_with_text(eng, page, "exam_confirm", timeout=12, min_len=5)
        if dlg is None:
            return {"ok": False, "why": "未弹出考试须知"}
        await asyncio.sleep(0.8)
        r2 = await self._eval(dlg, JS_EXAM_CLICK_BTN, {"texts": ["开始考试"], "exact": True})
        if not (r2 and r2.get("clicked")):
            r2 = await self._eval(dlg, JS_EXAM_CLICK_BTN, {"texts": ["开始考试"]})
        if not (r2 and r2.get("clicked")):
            return {"ok": False, "why": "点击「开始考试」失败"}
        self._exam_started_at = time.time()
        paper = await self._frame_with_text(eng, page, "/exam/do?uid=", timeout=22, min_len=8)
        if paper is None:
            return {"ok": False, "why": "试卷页面未加载"}
        qs = None
        for _ in range(25):
            if eng.stop_event.is_set():
                return {"ok": False, "why": "已停止"}
            qs = await self._eval(paper, JS_EXAM_PAPER, default=None)
            if isinstance(qs, list) and qs:
                break
            await asyncio.sleep(0.6)
        if not (isinstance(qs, list) and qs):
            return {"ok": False, "why": "未读取到试题"}
        # 平台要求开考后页面先稳定一小会儿（太早点选答案会被踢回考试中心，试卷作废重进）
        wait_s = float(self.exam_ready_wait) + float(self._exam_extra_wait)
        eng.log("info", f"自动考试：开考后先等待 {wait_s:.0f} 秒让试卷页面稳定，再开始作答…")
        if not await self._exam_sleep(eng, wait_s):
            return {"ok": False, "why": "已停止"}
        paper = None
        for f in self._all_frames(eng, page):
            try:
                if "/exam/do?uid=" in (f.url or ""):
                    paper = f
            except Exception:
                pass
        if paper is None or "/exam/do" not in (page.url or ""):
            return {"ok": False, "why": "开考后考场页面被平台重置", "abnormal": True}
        warn_msg = await self._exam_abnormal_prompt(eng, page)
        if warn_msg:
            return {"ok": False, "why": f"平台提示「{_short(warn_msg, 40)}」", "abnormal": True}
        return {"ok": True, "questions": qs, "remaining": remain}

    async def _exam_sleep(self, eng, sec: float) -> bool:
        """考试等待：可被停止打断；返回 False 表示已请求停止。"""
        sec = max(0.0, float(sec or 0))
        try:
            if eng is not None and hasattr(eng, "_sleep"):
                return await eng._sleep(sec)
        except Exception:
            pass
        await asyncio.sleep(sec)
        return True

    async def _on_exam_dialog(self, dialog):
        """捕获考试中的浏览器原生弹窗（如「操作过快，请稍后再试」），记录并关闭。"""
        msg = ""
        try:
            msg = dialog.message or ""
        except Exception:
            pass
        try:
            if msg and re.search(r"过快|太快|过短|太短|频繁|稍后再试|请稍后|异常|间隔|手速", msg):
                self._exam_dialog_msg = msg
                await dialog.dismiss()
            else:
                await dialog.accept()
        except Exception:
            pass

    def _take_exam_dialog(self) -> str:
        msg = (self._exam_dialog_msg or "").strip()
        self._exam_dialog_msg = ""
        return msg

    async def _exam_abnormal_prompt(self, eng, page) -> str:
        """检查平台是否弹出「操作过快/答题过快/考试异常」类提示（原生弹窗或页面 toast）。"""
        msg = self._take_exam_dialog()
        if msg:
            return msg
        for f in self._all_frames(eng, page):
            try:
                r = await f.evaluate(JS_EXAM_ABNORMAL)
            except Exception:
                continue
            if isinstance(r, str) and r.strip():
                return r.strip()
        return ""

    async def _exam_alive(self, eng, page) -> bool:
        """考场页面是否仍在（未被平台踢回考试中心）。"""
        try:
            if "/exam/do" not in (page.url or "") or "/exam/center" in (page.url or ""):
                return False
        except Exception:
            return False
        for f in self._all_frames(eng, page):
            try:
                if "/exam/do?uid=" in (f.url or ""):
                    return True
            except Exception:
                pass
        return False

    async def _on_exam_response(self, resp):
        """监听试卷接口（GetQuestions）：还原 Answer=MD5(字母+RandomCode) 的标准答案。"""
        try:
            u = resp.url or ""
            if "GetQuestions" not in u:
                return
            body = await resp.text()
            got = _exam_parse_questions(body)
            if got:
                self._exam_qbank.update(got)
        except Exception:
            pass

    def _hook_exam_api(self, page):
        try:
            pid = id(page)
            if pid in self._exam_resp_hooked:
                return
            self._exam_resp_hooked.add(pid)
            page.on("response", lambda r: asyncio.ensure_future(self._on_exam_response(r)))
            page.on("dialog", lambda d: asyncio.ensure_future(self._on_exam_dialog(d)))
        except Exception:
            pass

    async def _pick_exam_answers(self, eng, page, questions, answers):
        paper = None
        for f in self._all_frames(eng, page):
            try:
                if "/exam/do?uid=" in (f.url or ""):
                    paper = f
            except Exception:
                pass
        if paper is None:
            return 0
        # 逐题点选并在题间留出正常作答间隔：一次性秒选全部题目会被平台判为「操作过快/异常」
        interval = float(self.exam_pick_interval)
        picked = 0
        total = len(answers)
        for i, ans in enumerate(answers):
            if eng.stop_event.is_set():
                break
            payload = [{"idx": i, "codes": list(ans or [])}]
            r = await self._eval(paper, JS_EXAM_PICK, payload, default=None)
            if isinstance(r, dict) and int(r.get("picked") or 0) > 0:
                picked += 1
            if i < total - 1:
                if not await self._exam_sleep(eng, interval * random.uniform(0.85, 1.25)):
                    break
        return picked

    @staticmethod
    def _all_frames(eng, page):
        """尽量枚举所有可操作 frame（跨站弹窗/对话框的 url 可能为空，考试也可能开在新标签页，所以并上全部页面）。"""
        out = []
        pages = []
        try:
            pages.append(page)
        except Exception:
            pass
        try:
            ctx = page.context if page is not None else None
            if ctx is not None:
                for p in ctx.pages:
                    if p not in pages:
                        pages.append(p)
        except Exception:
            pass
        for p in pages:
            try:
                for f in (eng._frames(p) if eng is not None else p.frames):
                    if f not in out:
                        out.append(f)
            except Exception:
                pass
            try:
                for f in p.frames:
                    if f not in out:
                        out.append(f)
            except Exception:
                pass
        return out

    async def _click_text_any_frame(self, eng, page, texts, exact=False, skip_urls=()):
        """在所有 frame 里找按钮并点击，返回命中的 frame（便于后续读取）。"""
        for f in self._all_frames(eng, page):
            try:
                u = (f.url or "").lower()
            except Exception:
                u = ""
            if any(k in u for k in skip_urls):
                continue
            r = await self._eval(f, JS_EXAM_CLICK_BTN, {"texts": texts, "exact": exact}, default=None)
            if isinstance(r, dict) and r.get("clicked"):
                return f
        return None

    async def _wait_any_frame(self, eng, page, probe, timeout=12.0, skip_urls=()):
        """按内容探测脚本在任意 frame 里等待目标出现，返回该 frame。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if eng.stop_event.is_set():
                return None
            for f in self._all_frames(eng, page):
                try:
                    u = (f.url or "").lower()
                except Exception:
                    u = ""
                if any(k in u for k in skip_urls):
                    continue
                try:
                    if await f.evaluate(probe):
                        return f
                except Exception:
                    pass
            await asyncio.sleep(0.4)
        return None

    async def _submit_exam(self, eng, page):
        self._exam_dialog_msg = ""
        info = await self._frame_with_text(eng, page, "/exam/doInfo", timeout=12, min_len=5)
        # 交卷按钮可能在 doInfo 侧栏，也可能在其它 frame；按文字在全部 frame 找
        hit_f = None
        r = None
        deadline = time.time() + 8
        while time.time() < deadline:
            if info is not None:
                r = await self._eval(info, JS_EXAM_CLICK_BTN, {"texts": ["交卷"], "exact": True}, default=None)
                if isinstance(r, dict) and r.get("clicked"):
                    hit_f = info
                    break
                r = await self._eval(info, JS_EXAM_CLICK_BTN, {"texts": ["交卷"]}, default=None)
                if isinstance(r, dict) and r.get("clicked"):
                    hit_f = info
                    break
            hit_f = await self._click_text_any_frame(eng, page, ["交卷"], exact=True)
            if hit_f is not None:
                break
            hit_f = await self._click_text_any_frame(eng, page, ["交卷"])
            if hit_f is not None:
                break
            await asyncio.sleep(0.6)
        if hit_f is None:
            sample = ""
            if isinstance(r, dict):
                sample = f"（可见按钮：{r.get('sample')}）"
            return {"ok": False, "why": f"未找到/无法点击「交卷」按钮{sample}"}
        # 交卷确认框（dialog/confirm iframe，内容：确认提交 您目前答题5道… 确认 取消）
        dlg = await self._wait_any_frame(
            eng, page, self._frame_probe_js("exam_submit_confirm"), timeout=12)
        if dlg is None:
            # 有的版本确认框文案里没有「未答」，放宽为任意含「确认」+「取消」的小弹窗
            for f in self._all_frames(eng, page):
                try:
                    t = await f.evaluate("() => document.body ? document.body.innerText : ''") or ""
                except Exception:
                    continue
                if "确认" in t and "取消" in t and len(t) < 400:
                    dlg = f
                    break
        if dlg is None:
            return {"ok": False, "why": "未弹出交卷确认框"}
        await asyncio.sleep(0.6)
        r2 = None
        for _ in range(3):
            r2 = await self._eval(dlg, JS_EXAM_CLICK_BTN, {"texts": ["确认"], "exact": True}, default=None)
            if isinstance(r2, dict) and r2.get("clicked"):
                break
            r2 = await self._eval(dlg, JS_EXAM_CLICK_BTN, {"texts": ["确认提交", "确认", "确定"]}, default=None)
            if isinstance(r2, dict) and r2.get("clicked"):
                break
            await asyncio.sleep(0.5)
        if not (isinstance(r2, dict) and r2.get("clicked")):
            return {"ok": False, "why": "无法点击「确认」提交"}
        # 结果页：exam/result iframe（您的分数为 / 答对 / 答错）；同时留意平台弹出的异常提示
        probe = self._frame_probe_js("exam_result")
        resf = None
        abnormal = ""
        deadline = time.time() + 22
        while time.time() < deadline:
            if eng.stop_event.is_set():
                return {"ok": False, "why": "已停止"}
            for f in self._all_frames(eng, page):
                try:
                    if await f.evaluate(probe):
                        resf = f
                        break
                except Exception:
                    pass
            if resf is not None:
                break
            abnormal = await self._exam_abnormal_prompt(eng, page)
            if abnormal:
                break
            await asyncio.sleep(0.5)
        if resf is None and abnormal:
            return {"ok": False, "abnormal": True, "why": f"平台提示「{_short(abnormal, 46)}」"}
        if resf is None:
            resf = await self._frame_with_text(eng, page, "exam_result", timeout=5, min_len=5)
        if resf is None:
            # 已交卷但结果页未捕获：检查 doInfo 是否出现「已交卷」
            itxt = ""
            for f in self._all_frames(eng, page):
                try:
                    u = (f.url or "").lower()
                except Exception:
                    u = ""
                if "/exam/doinfo" in u:
                    itxt = await f.evaluate("() => document.body ? document.body.innerText : ''") or ""
                    break
            if "已交卷" in itxt:
                return {"ok": True, "passed": None, "score": None, "correct": None, "wrong": None}
            abnormal = await self._exam_abnormal_prompt(eng, page)
            if abnormal:
                return {"ok": False, "abnormal": True, "why": f"平台提示「{_short(abnormal, 46)}」"}
            return {"ok": False, "why": "交卷后未出现成绩结果"}
        await asyncio.sleep(0.6)
        res = await self._eval(resf, JS_EXAM_RESULT, default=None)
        if not isinstance(res, dict):
            return {"ok": False, "why": "成绩结果读取失败"}
        res["ok"] = True
        res["frame_url"] = getattr(resf, "url", "") or ""
        return res

    async def _close_exam_result(self, eng, page):
        """关闭成绩弹窗（点「确认」），失败不阻塞。"""
        resf = await self._wait_any_frame(eng, page, self._frame_probe_js("exam_result"), timeout=3)
        if resf is None:
            resf = await self._frame_with_text(eng, page, "exam_result", timeout=2, min_len=5)
        if resf is None:
            return
        await self._eval(resf, JS_EXAM_CLICK_BTN, {"texts": ["确认"], "exact": True})
        await asyncio.sleep(1.2)
        try:
            await self._close_notices(eng, page)
        except Exception:
            pass

    async def step_exam(self, eng, page):
        """自动完成待考培训班的在线考试：进入考场 → 作答 → 交卷 → 未合格则换策略重考（直到合格/次数用尽）。"""
        pending = list(self.pending_exams or [])
        if not pending:
            return "acted"
        for item in pending:
            if eng.stop_event.is_set():
                return "stopped"
            title = item.get("title") or ""
            tab = item.get("tab") or ""
            nkey = _norm_title(title)
            if nkey in self.exam_done_titles or nkey in self.exam_give_up:
                continue
            rounds = int(self.exam_rounds.get(nkey, 0))
            if rounds >= 3:
                # 一次 step_exam 内已尝试过多轮仍未通过：先放弃，避免死循环
                self.exam_give_up.add(nkey)
                continue
            self.exam_rounds[nkey] = rounds + 1
            passed = False
            abnormal = False
            score = None
            attempts_used = 0
            remain_left = None
            for attempt in range(1, 11):
                if eng.stop_event.is_set():
                    return "stopped"
                strategy = ("heuristic", "all_true", "all_false")[(attempt - 1) % 3] if attempt > 1 else "heuristic"
                try:
                    eng._set_status(f"自动考试 · {_short(title, 18)}")
                except Exception:
                    pass
                ent = await self._enter_exam(eng, page, tab, title)
                if ent.get("already"):
                    passed = True
                    score = None
                    eng.log("success", f"「{_short(title, 26)}」考试状态已是合格，跳过自动考试")
                    break
                if not ent.get("ok"):
                    why = ent.get("why") or "进入考场失败"
                    abnormal = bool(ent.get("abnormal")) or ("重置" in why)
                    eng.log("warn", f"自动考试：进入「{_short(title, 24)}」考场失败（{why}），稍后重试")
                    if ent.get("exhausted"):
                        self.exam_give_up.add(nkey)
                    break
                remain_left = ent.get("remaining")
                questions = ent.get("questions") or []
                eng.log("info", f"自动考试：已进入「{_short(title, 24)}」考场，共 {len(questions)} 道题"
                                + (f"，剩余考试次数 {remain_left} 次" if remain_left is not None else "")
                                + f"，本次策略={ {'heuristic': '启发式（默认正确，明显错误改选错误）', 'all_true': '全部选正确', 'all_false': '全部选错误'}.get(strategy, strategy) }")
                answers = self._solve_exam(eng, questions, strategy)
                hit_std = sum(1 for q, a in zip(questions, answers)
                              if a and _norm_title(self._strip_q_no(q.get("title") or "")) in self._exam_qbank)
                if hit_std:
                    eng.log("info", f"自动考试：已还原 {hit_std}/{len(questions)} 道题的标准答案，按标准答案作答")
                picked = await self._pick_exam_answers(eng, page, questions, answers)
                brief = "；".join(
                    f"{_short(self._strip_q_no(q.get('title')), 16)}→"
                    + "/".join(str(o.get('text') or o.get('code')) for o in (q.get('opts') or []) if str(o.get('code') or '').lower() in (a or []))
                    for q, a in zip(questions, answers))
                eng.log("info", f"自动考试作答（第 {attempt} 次）：{brief}")
                if picked < len(questions):
                    eng.log("warn", f"自动考试：有 {len(questions) - picked} 道题选项未能选中，放弃本次交卷并重试")
                    break
                # 作答过程中平台若弹出「操作过快 / 答题过快 / 异常」提示：本次不交卷，放慢节奏后重试
                warn_msg = await self._exam_abnormal_prompt(eng, page)
                if warn_msg:
                    abnormal = True
                    eng.log("warn", f"自动考试：作答过程中平台提示「{_short(warn_msg, 40)}」，本次不交卷，稍后放慢节奏重试")
                    break
                # 保证开考到交卷的最短用时：作答太快会被平台判为异常
                started = float(getattr(self, "_exam_started_at", 0) or 0)
                if started > 0:
                    left_s = float(self.exam_min_seconds) - (time.time() - started)
                    if left_s > 0:
                        eng.log("info", f"自动考试：作答完成，再等待 {left_s:.0f} 秒后交卷（避免答题过快被平台判异常）…")
                        if not await self._exam_sleep(eng, left_s):
                            return "stopped"
                if not await self._exam_sleep(eng, float(self.exam_submit_wait)):
                    return "stopped"
                if not await self._exam_alive(eng, page):
                    abnormal = True
                    eng.log("warn", "自动考试：作答后考场页面被平台重置（开考后尚未稳定），稍后放慢节奏重新进入考场再试…")
                    break
                res = await self._submit_exam(eng, page)
                if not res.get("ok"):
                    abnormal = bool(res.get("abnormal"))
                    eng.log("warn", f"自动考试：交卷未成功（{res.get('why') or '未知原因'}），稍后重试")
                    break
                attempts_used += 1
                score = res.get("score")
                detail = (f"{score if score is not None else '?'} 分"
                          + (f"，答对 {res.get('correct')} 道" if res.get("correct") is not None else "")
                          + (f"，答错 {res.get('wrong')} 道" if res.get("wrong") is not None else ""))
                if res.get("passed"):
                    passed = True
                    self._exam_extra_wait = 0.0
                    eng.log("success", f"「{_short(title, 26)}」考试合格：{detail}（第 {attempt} 次交卷通过）")
                    await self._close_exam_result(eng, page)
                    break
                if remain_left is not None:
                    remain_left = int(remain_left) - 1
                eng.log("warn", f"「{_short(title, 26)}」考试未合格：{detail}"
                                + (f"，剩余 {remain_left} 次机会，换策略重考…" if (remain_left is None or remain_left > 0) else "，考试次数已用尽"))
                await self._close_exam_result(eng, page)
                if remain_left is not None and remain_left <= 0:
                    self.exam_give_up.add(nkey)
                    break
                # 回学习中心准备下一次
                try:
                    await self._goto_center(eng, page)
                    await asyncio.sleep(1.2)
                except Exception:
                    pass
            if passed:
                self._exam_extra_wait = 0.0
                self.exam_done_titles.add(nkey)
                try:
                    eng.store.mark("quiz", f"ylxue:exam:{nkey}", f"{_short(title, 22)} 考试{'' if score is None else int(score)}分")
                except Exception:
                    pass
            elif eng.stop_event.is_set():
                return "stopped"
            elif abnormal:
                # 平台提示异常/开考后被重置：不计入考试轮数，放慢节奏（延长开考等待 + 冷却）后重试，最多 4 次
                retries = int(self.exam_abnormal_retries.get(nkey, 0)) + 1
                self.exam_abnormal_retries[nkey] = retries
                if retries <= 4:
                    self._exam_extra_wait = min(20.0, self._exam_extra_wait + 5.0)
                    self.exam_rounds[nkey] = rounds
                    cool = float(self.exam_abnormal_cooldown) + self._exam_extra_wait
                    eng.log("warn", f"「{_short(title, 24)}」检测到平台异常/重置提示，冷却 {cool:.0f} 秒后放慢节奏重试"
                                    f"（开考后等待 {self.exam_ready_wait + self._exam_extra_wait:.0f} 秒，第 {retries}/4 次）…")
                    if not await self._exam_sleep(eng, cool):
                        return "stopped"
                else:
                    self.exam_give_up.add(nkey)
                    eng.log("warn", f"「{_short(title, 24)}」因平台多次提示异常/重置已暂停自动考试，请稍后在「考试中心」手动完成。")
            else:
                eng.log("warn", f"「{_short(title, 26)}」自动考试暂未通过，稍后自动重试；若多次未过请手动在「考试中心」完成。")
            try:
                await self._goto_center(eng, page)
                await asyncio.sleep(1.2)
            except Exception:
                pass
        await self._goto_center(eng, page)
        return "acted"

    # ---------------- 主流程 ----------------
    async def run(self, eng):
        page = await eng._current_page()
        if page is None:
            return "error"
        await self._close_notices(eng, page)

        if eng.settings.get("fast_finish", True):
            await self._install_alook_route(eng, page)

        if not await self._ensure_login(eng, page):
            return "stopped"

        if "/studyCenter" not in (page.url or "") or "/studyCenter/" in (page.url or ""):
            await self._goto_center(eng, page)
        else:
            # 确保学习中心内容加载
            lc = await self._frame_with_text(eng, page, "learning/center", timeout=8, min_len=10)
            if lc is None:
                await self._goto_center(eng, page)

        idle = 0
        while not eng.stop_event.is_set():
            if eng.pause_event.is_set():
                await eng._wait_if_paused()
                continue
            page = await eng._current_page()
            if page is None:
                await asyncio.sleep(1.0)
                continue
            await self._close_notices(eng, page)
            url = page.url or ""
            try:
                if "/studyCenter/myCourse" in url:
                    res = await self.step_my_course(eng, page)
                elif "/studyCenter/play" in url:
                    res = await self.step_play(eng, page)
                else:
                    res = await self.step_center(eng, page)
            except Exception as e:
                if _is_net_error(e):
                    # 断网/连接被重置：等待网络恢复后自动继续，不当作失败、不误判完成
                    if not await _eng_wait_network(eng, str(e)):
                        return "stopped"
                    idle = 0
                    continue
                eng.log("warn", f"步骤异常（自动重试）：{type(e).__name__}: {_short(str(e), 110)}")
                await eng._sleep(1.5)
                continue

            if res == "exam":
                res = await self.step_exam(eng, page)
                if res == "stopped":
                    return "stopped"
                idle = 0
                await asyncio.sleep(1.0)
                continue
            if res == "complete":
                await eng._finish_completed()
                return "completed"
            if res == "relogin":
                eng.log("warn", "登录状态可能已失效，准备重新登录…")
                try:
                    await page.goto(self.base + "/", wait_until="domcontentloaded", timeout=60000)
                    await asyncio.sleep(1.5)
                except Exception:
                    pass
                if not await self._ensure_login(eng, page):
                    return "stopped"
                await self._goto_center(eng, page)
                idle = 0
                continue
            if res == "stopped":
                return "stopped"
            if res == "acted":
                idle = 0
                continue
            idle += 1
            await eng._sleep(1.5)
        return "stopped"

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""继续教育自动学习工具 · 登录后只读自检采集器（不改任何项目文件）。

用途：
  老师登录学习网站后运行本脚本：只读取当前页面 URL/iframe/按钮文案/关键接口/进度，
  与内置预期对照，生成差异报告，供 AI（WorkBuddy）判断是否需要按 ai/自愈手册.md 适配。

用法：
  python tools/selfcheck.py --module smartedu --url "https://basic.smartedu.cn/training/2026jjsqpx"
  python tools/selfcheck.py --module qlteacher --url "https://yxjc.qlteacher.com/project/cz2026/lesson/learn" --cdp-url http://127.0.0.1:9222
  python tools/selfcheck.py --static --module smartedu --url "https://basic.smartedu.cn/training/2026jjsqpx"
  python tools/selfcheck.py --module dangjian --url "https://dywlxy.dtdjzx.gov.cn/online-class/class-detail?id=..."
  python tools/selfcheck.py --module sdzb --url "https://sdzb-gxk.yxlearning.com/"

浏览器连接（三选一）：
  1) --cdp-url http://127.0.0.1:<端口>   （WorkBuddy 自己启动的带远程调试的 Edge/Chrome）
  2) --port <端口>                        （同上，简写）
  3) 不传：自动读取 数据/browser_profile/DevToolsActivePort（本工具启动的浏览器）
     或环境变量 SELFCHECK_CDP_PORT

输出：数据/自检/自检报告_<模块>_<时间戳>.md 与同名 .json
退出码：0=正常；3=发现异常（需要适配）；2=浏览器连接/采集失败；1=参数错误。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlparse

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

MODULES = ("ylxue", "qlteacher", "smartedu", "dangjian", "sdzb")
MODULE_NAMES = {
    "ylxue": "公需课 / 专业课（ylxue 插件平台）",
    "qlteacher": "教师教育网（qlteacher）",
    "smartedu": "暑期研修（国家中小学智慧教育平台）",
    "dangjian": "灯塔党建（灯塔-党建在线）",
    "sdzb": "淄博继续教育（公需课 / 专业课 yxlearning）",
}
DEFAULT_URLS = {
    "ylxue": "http://www.wfgyxx.cn/",
    "qlteacher": "https://yxjc.qlteacher.com/project/cz2026/lesson/learn",
    "smartedu": "https://basic.smartedu.cn/training/2026jjsqpx",
    "dangjian": "https://dywlxy.dtdjzx.gov.cn/online-class/class-detail?id=3827054082162431247",
    "sdzb": "https://sdzb-gxk.yxlearning.com/",
}
SDZB_HOSTS = ("sdzb-gxk.yxlearning.com", "sdzb-zyk.yxlearning.com")
SFILE_HOSTS = ("https://s-file-1.ykt.cbern.com.cn", "https://s-file-2.ykt.cbern.com.cn")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

# ---------------------------------------------------------------------------
# 页面内 JS（只读）
# ---------------------------------------------------------------------------
VISIBLE_JS = r"""
() => {
  const clean = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const vis = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    const s = getComputedStyle(el);
    return s.display !== 'none' && s.visibility !== 'hidden' && parseFloat(s.opacity || '1') !== 0;
  };
  const texts = [];
  const seen = new Set();
  for (const el of document.querySelectorAll('button,a,[role=button],li,span,div')) {
    if (!vis(el)) continue;
    const t = clean(el.innerText);
    if (!t || t.length > 24) continue;
    if (seen.has(t)) continue;
    seen.add(t);
    texts.push(t);
    if (texts.length >= 120) break;
  }
  const pws = Array.from(document.querySelectorAll("input[type='password']")).filter(vis);
  const body = document.body ? (document.body.innerText || '') : '';
  return {
    url: location.href,
    title: document.title || '',
    pwVisible: pws.length > 0,
    texts: texts,
    bodyLen: body.length,
    bodyText: clean(body).slice(0, 6000),
  };
}
"""

SMARTEDU_LOGIN_JS = r"""
() => {
  const vis = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    const s = getComputedStyle(el);
    return s.display !== 'none' && s.visibility !== 'hidden' && parseFloat(s.opacity || '1') !== 0;
  };
  const u = location.href || '';
  const host = location.hostname || '';
  if (!/(^|\.)smartedu\.cn$/i.test(host)) return { logged_in: false, reason: 'not_smartedu', url: u };
  if (/\/login|\/sso|passport|\/signin/i.test(u)) return { logged_in: false, reason: 'login_page', url: u };
  let loginVisible = false;
  for (const el of document.querySelectorAll('a,button,div,span')) {
    if (!vis(el)) continue;
    const t = (el.innerText || '').replace(/\s+/g, '');
    if (t !== '登录' && t !== '立即登录') continue;
    const r = el.getBoundingClientRect();
    if (r.top > 650) continue;
    const cls = typeof el.className === 'string' ? el.className : '';
    if (cls.indexOf('un-login') >= 0 || el.tagName === 'A' || el.tagName === 'BUTTON') { loginVisible = true; break; }
  }
  return { logged_in: !loginVisible, url: u, login_visible: loginVisible };
}
"""

SMARTEDU_CARDS_JS = r"""
() => {
  const boxes = Array.from(document.querySelectorAll('div[class*="index-module_box_"]'));
  return boxes.map((el) => (el.innerText || '').replace(/\s+/g, ' ').trim()).filter(Boolean).slice(0, 30);
}
"""

FETCH_GET_JS = r"""
async (u) => {
  try {
    const r = await fetch(u, { credentials: 'include', headers: { 'Accept': 'application/json' } });
    const t = await r.text();
    let j = null;
    try { j = JSON.parse(t); } catch (e) {}
    return { status: r.status, json: j, text: j ? null : t.slice(0, 200) };
  } catch (e) {
    return { status: 0, error: String(e) };
  }
}
"""


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------
def read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def load_config(root: Path) -> dict:
    d = read_json(root / "数据" / "config.json")
    return d if isinstance(d, dict) else {}


def load_rules(root: Path) -> dict:
    try:
        from core.rules import DEFAULT_RULES, _merge  # type: ignore
    except Exception:
        DEFAULT_RULES, _merge = {}, None
    raw = read_json(root / "数据" / "rules.json") or {}
    if isinstance(raw, dict) and raw and _merge:
        return _merge(DEFAULT_RULES, raw)
    if isinstance(raw, dict) and raw:
        return raw
    return DEFAULT_RULES if isinstance(DEFAULT_RULES, dict) else {}


def http_get_json(url: str, timeout: float = 12.0):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read().decode("utf-8", "ignore")
            try:
                return r.status, json.loads(body)
            except Exception:
                return r.status, None
    except urllib.error.HTTPError as e:
        return e.code, None
    except Exception:
        return 0, None


def parse_smartedu_short(url: str) -> str:
    m = re.search(r"/training/([A-Za-z0-9_-]+)", url or "")
    return m.group(1) if m else ""


def parse_ql_project(url: str) -> str:
    try:
        from core.site_qlteacher import parse_project_id  # type: ignore
        return parse_project_id(url or "")
    except Exception:
        m = re.search(r"/(?:pre-)?project/([^/?#]+)", url or "")
        return m.group(1) if m else ""


def _short(text, n: int = 240) -> str:
    s = str(text if text is not None else "")
    s = re.sub(r"\s+", " ", s).strip()
    return s if len(s) <= n else s[: n - 1] + "…"


# ---------------------------------------------------------------------------
# 报告
# ---------------------------------------------------------------------------
class Report:
    def __init__(self, module: str, url: str, static: bool):
        self.module = module
        self.url = url
        self.static = static
        self.when = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.page_url = ""
        self.page_title = ""
        self.checks = []   # [{name, ok(True/False/None), evidence, advice}]
        self.extra = {}

    def add(self, name: str, ok, evidence: str = "", advice: str = ""):
        self.checks.append({
            "name": str(name),
            "ok": ok if ok in (True, False, None) else bool(ok),
            "evidence": _short(evidence, 500),
            "advice": _short(advice, 300),
        })

    @property
    def anomalies(self):
        return [c for c in self.checks if c["ok"] is False]

    @property
    def hints(self):
        return [c for c in self.checks if c["ok"] is None]

    def to_dict(self) -> dict:
        return {
            "module": self.module,
            "module_name": MODULE_NAMES.get(self.module, self.module),
            "static_mode": self.static,
            "time": self.when,
            "url": self.url,
            "page_url": self.page_url,
            "page_title": self.page_title,
            "result": "OK" if not self.anomalies else "ANOMALY",
            "anomaly_count": len(self.anomalies),
            "checks": self.checks,
            "extra": self.extra,
        }

    @staticmethod
    def _cell(text) -> str:
        return str(text if text is not None else "").replace("|", "\\|").replace("\n", " ")

    def to_md(self) -> str:
        lines = [
            f"# 自检报告 · {MODULE_NAMES.get(self.module, self.module)}",
            "",
            f"- 时间：{self.when}",
            f"- 模块：`{self.module}`",
            f"- 目标网址：{self.url}",
            f"- 实际页面：{self.page_url or '-'}",
            f"- 页面标题：{self.page_title or '-'}",
            f"- 模式：{'静态检查（未连接浏览器）' if self.static else '登录后浏览器采集'}"
            + ("（只读，不改任何代码）" if not self.static else ""),
            f"- 结论：**{'正常（自检通过）' if not self.anomalies else f'发现 {len(self.anomalies)} 项异常'}**",
            "",
            "## 检查明细",
            "",
            "| 检查项 | 结果 | 证据 | 建议 |",
            "|---|---|---|---|",
        ]
        for c in self.checks:
            tag = "通过" if c["ok"] is True else ("异常" if c["ok"] is False else "提示")
            lines.append(f"| {self._cell(c['name'])} | {tag} | {self._cell(c['evidence'])} | {self._cell(c['advice'])} |")
        lines += ["", "## 下一步", ""]
        if self.anomalies:
            lines.append("- 自检发现异常：请 AI 按 `ai/自愈手册.md` 处理（先 L1 改 `数据/rules.json`，不够再 L2 改适配常量/代码；改前备份、改后跑测试并重新自检）。")
            for c in self.anomalies:
                lines.append(f"  - 异常项：**{c['name']}** — {c['advice'] or c['evidence']}")
        else:
            lines.append("- 自检通过：正常路径**不要改任何代码**，按 `WorkBuddy开发文档.md` 对应模块继续学习。")
        if self.hints:
            lines.append("- 提示项（不影响判定，供参考）：" + "；".join(c["name"] for c in self.hints))
        lines.append("")
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# 暑期研修 · 公开静态数据（无需登录）
# ---------------------------------------------------------------------------
def check_smartedu_static(res: Report, short: str) -> dict:
    """探测专题静态数据，返回摘要 dict；不抛异常。"""
    if not short:
        res.add("暑期研修·专题短名解析", False, "网址路径里找不到 /training/{短名}",
                "使用形如 https://basic.smartedu.cn/training/2026jjsqpx 的专题网址")
        return {}
    info = None
    used_host = ""
    last_code = 0
    for host in SFILE_HOSTS:
        code, j = http_get_json(f"{host}/teach/api_static/trains/{short}.json")
        last_code = code
        if code == 200 and isinstance(j, dict) and isinstance(j.get("train"), dict):
            info = j
            used_host = host
            break
    res.add("暑期研修·专题静态数据", info is not None,
            f"short={short}; host={used_host or '-'}; 最后一次HTTP={last_code}",
            "确认当年专题网址（可点官网/问老师粘贴新链接）；若换年，按 ai/自愈手册 §3 smartedu 检查探测规律")
    if info is None:
        return {}

    train = info.get("train") or {}
    phases = info.get("train_phase_list") or []
    res.add("暑期研修·专题信息", bool(train.get("id")),
            f"title={_short(train.get('title'), 60)}; train_id={train.get('id')}; phases={len(phases)}; max_period={train.get('max_period')}",
            "若 train_id 缺失或字段改名，按 ai/自愈手册 §3.1 改 core/smartedu/discover.py")

    courses = None
    course_code = 0
    for host in [used_host] + [h for h in SFILE_HOSTS if h != used_host]:
        code, j = http_get_json(f"{host}/teach/api_static/trains/{short}/train_courses.json")
        course_code = code
        if code == 200 and isinstance(j, list):
            courses = j
            break
    if courses is None:
        res.add("暑期研修·课程清单", False, f"HTTP={course_code}",
                "train_courses.json 不能解析：按 ai/自愈手册 §3.1 检查 discover._fetch_raw 路径/字段")
        return {"train": train, "phases": phases}

    def _on(c):
        if not isinstance(c, dict):
            return False
        if str(c.get("status")) in ("0", "False", "false"):
            return False
        tid = c.get("train_id")
        if tid and train.get("id") and str(tid) != str(train.get("id")):
            return False
        return True

    active = [c for c in courses if _on(c)]
    res.add("暑期研修·课程清单可解析", len(active) > 0,
            f"课程总数={len(courses)}; 启用={len(active)}; 样例字段={sorted(list(active[0].keys()) if active else [])[:12]}",
            "若课程为 0 或字段名变化，按 ai/自愈手册 §3.1 改 build_meta_dict/_active_courses")
    res.extra["smartedu_static"] = {
        "short": short,
        "train_title": train.get("title"),
        "train_id": train.get("id"),
        "phases": len(phases),
        "course_total": len(courses),
        "course_active": len(active),
    }
    return {"train": train, "phases": phases, "courses": active}


# ---------------------------------------------------------------------------
# 浏览器连接
# ---------------------------------------------------------------------------
def resolve_cdp(root: Path, port=None, cdp_url: str = "") -> str:
    if cdp_url:
        return cdp_url.rstrip("/")
    p = port or os.environ.get("SELFCHECK_CDP_PORT")
    if not p:
        f = root / "数据" / "browser_profile" / "DevToolsActivePort"
        try:
            first = f.read_text(encoding="utf-8", errors="ignore").splitlines()[0].strip()
            if first.isdigit():
                p = int(first)
        except Exception:
            pass
    if not p:
        return ""
    return f"http://127.0.0.1:{int(p)}"


def cdp_alive(cdp_url: str, timeout: float = 2.0) -> bool:
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(cdp_url.rstrip("/") + "/json/version", timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", "ignore"))
            return bool(data.get("webSocketDebuggerUrl"))
    except Exception:
        return False


async def safe_eval(target, js: str, arg=None, timeout: float = 8.0):
    try:
        coro = target.evaluate(js) if arg is None else target.evaluate(js, arg)
        return await asyncio.wait_for(coro, timeout=timeout)
    except Exception:
        return None


async def pick_page(ctx, module: str, url: str, rules: dict):
    """返回 (page, created)。优先复用已打开的目标标签页；没有就新开一个（只读导航）。"""
    pages = [p for p in ctx.pages if not p.is_closed()]
    target_host = (urlparse(url).netloc or "").lower()

    def match(p) -> bool:
        u = (p.url or "").lower()
        if module == "smartedu":
            return "smartedu.cn" in u and "coursedetail" not in u and "teachertraining" not in u
        if module == "qlteacher":
            return "qlteacher.com" in u and "/project/" in u and "/learning/" not in u
        if module == "dangjian":
            return "dtdjzx.gov.cn" in u and "login" not in u
        if module == "sdzb":
            return "yxlearning.com" in u and "/login" not in u
        # ylxue：优先主站页面（非插件 iframe 子页）
        if target_host and target_host in u:
            return "plugservice" not in u
        kws = [str(x).lower() for x in (((rules or {}).get("ylxue") or {}).get("url_keywords") or [])]
        return any(k in u for k in kws) and "plugservice" not in u

    for p in pages:
        try:
            if match(p):
                return p, False
        except Exception:
            pass
    page = await ctx.new_page()
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=45000)
        await page.wait_for_timeout(2500)
    except Exception:
        pass
    return page, True


# ---------------------------------------------------------------------------
# 分模块检查（只读）
# ---------------------------------------------------------------------------
async def check_dangjian(page, res: Report):
    """灯塔党建只读自检：确认已登录并停留在在线班级详情页。"""
    url = page.url or ""
    host = (urlparse(url).netloc or "").lower()
    res.add("灯塔党建页面", "dtdjzx.gov.cn" in host, f"url={url}",
            "请在浏览器里手动登录后停留在「在线班级详情」页再运行自检")
    try:
        title = await asyncio.wait_for(page.title(), timeout=5) or ""
    except Exception:
        title = ""
    res.add("页面标题", bool(title), f"标题={title}", "若标题为空请确认已登录且班级网址有效")
    res.add("进度目录", True, "数据/灯塔党建/", "进度与断点保存在 数据/灯塔党建/；换班级或换账号互不影响")


async def check_sdzb(page, res: Report):
    """淄博继续教育只读自检：确认已登录并停留在「我的学习」或学习页。"""
    url = page.url or ""
    host = (urlparse(url).netloc or "").lower()
    res.add("淄博继续教育页面", "yxlearning.com" in host, f"url={url}",
            "请在浏览器里手动登录后停留在「我的学习」页（sdzb-gxk 公需课 / sdzb-zyk 专业课）再运行自检")
    try:
        title = await asyncio.wait_for(page.title(), timeout=5) or ""
    except Exception:
        title = ""
    res.add("页面标题", bool(title), f"标题={title}", "若标题为空请确认已登录且网址有效")
    st = await safe_eval(page, r"""() => {
        const vis = (el) => {
            if (!el) return false;
            const r = el.getBoundingClientRect();
            const s = getComputedStyle(el);
            return r.width > 2 && r.height > 2 && s.display !== 'none' && s.visibility !== 'hidden';
        };
        const items = [...document.querySelectorAll('.course-detail')].map(e => (e.innerText || '').trim());
        const pw = Array.from(document.querySelectorAll("input[type='password']")).filter(vis).length;
        const bp = window.baiJiaYunPlayer;
        return {
            pwVisible: pw > 0,
            courseItems: items.slice(0, 8),
            hasPlayer: !!document.querySelector('.bplayer-wrap'),
            playerTime: (bp && typeof bp.currentTime === 'number') ? Math.round(bp.currentTime) : null,
            body: (document.body ? (document.body.innerText || '') : '').slice(0, 600),
        };
    }""") or {}
    res.add("登录态（未见登录表单）", not st.get("pwVisible"), f"可见密码输入框={st.get('pwVisible')}",
            "若显示未登录：请在浏览器窗口手动登录（滑块验证需人工完成），登录后重跑自检")
    res.add("学习页元素（参考）", None,
            f"课程列表项={len(st.get('courseItems') or [])}; 播放器容器={st.get('hasPlayer')}; 播放器时间={st.get('playerTime')}",
            "登录后请停留在「我的学习」页；若课程列表读不到，按 ai/自愈手册 §3 sdzb 核对选择器")
    res.add("进度目录", True, "数据/淄博继续教育/",
            "视频完成/失败状态保存在 数据/淄博继续教育/study_state.json；登录态由浏览器资料目录记住")


async def check_ylxue(page, res: Report, rules: dict):
    frames = list(page.frames)
    frame_urls = [(getattr(f, "url", "") or "") for f in frames]
    kw = [str(k).lower() for k in (((rules.get("ylxue") or {}).get("url_keywords")) or ["wfgyxx", "ylxue"])]
    is_plug = any("plugservice" in u.lower() and "ylxue" in u.lower() for u in frame_urls)
    kw_hit = any(any(k in u.lower() for k in kw) for u in frame_urls)
    res.add("平台特征识别", bool(is_plug or kw_hit),
            f"frames={len(frame_urls)}; plugservice+ylxue={is_plug}; 关键字命中={kw_hit}; 示例={frame_urls[:3]}",
            "若换了新地区站点：若 iframe 仍是 plugservice+ylxue 无需改；否则在 数据/rules.json 的 ylxue.url_keywords 追加域名")

    infos = []
    for f in frames:
        info = await safe_eval(f, VISIBLE_JS)
        if isinstance(info, dict):
            infos.append(info)
    pw_visible = any(i.get("pwVisible") for i in infos)
    all_texts = []
    for i in infos:
        all_texts.extend([str(t) for t in (i.get("texts") or [])])
    login_words = [t for t in all_texts if t.replace(" ", "") in ("登录", "登录/注册", "立即登录", "登录/注册/忘记密码", "登录/注册/忘记密码?")]
    body_all = " ".join(str(i.get("bodyText") or "") for i in infos)

    res.add("登录态（未见登录表单）", not pw_visible,
            f"可见密码输入框={pw_visible}; 登录入口文案={login_words[:5]}",
            "若显示未登录：请老师在该浏览器窗口手动登录（账号/验证码/扫码均可），登录后重跑自检")

    hints = ["学习进度", "查看课程", "开始选课", "继续选课", "学习中心", "我的课程", "查看培训班", "进入学习", "去学习"]
    matched = [h for h in hints if h in body_all]
    if pw_visible:
        res.add("学习中心关键文案（登录后检查）", None, "当前可见登录表单，已跳过",
                "请老师手动登录并进入学习中心后重跑自检")
    else:
        res.add("学习中心关键文案", bool(matched),
                f"命中={matched}; 文本片段={_short(body_all, 200)}",
                "登录后请停留在「学习中心 / 我的课程」页再跑自检；若已在该页仍找不到，按 ai/自愈手册 §3.3 核对 ylxue 文案/选择器")

    year_tabs = sorted({t for t in all_texts if re.fullmatch(r"20\d{2}", t)})[:6]
    cfg_tabs = [t for t in all_texts if t in ("专业课", "公需课", "选修课", "全部")]
    res.add("年份/类型标签（参考）", None,
            f"年份={year_tabs}; 类型={sorted(set(cfg_tabs))}; frames={len(frame_urls)}",
            "")
    res.extra["frames"] = frame_urls[:10]
    res.extra["ylxue_hints"] = matched


def _summarize_progress_payload(j):
    """把暑期研修进度接口返回归一化为 {course_id: 学时}；无法识别返回 None。"""
    def parse(m):
        if isinstance(m, dict):
            if not m:
                return {}
            nums = {}
            for k, v in m.items():
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    nums[str(k)] = float(v)
            if len(nums) == len(m):
                return nums
            for k in ("data", "result", "list", "items", "records", "course_periods"):
                if k in m and isinstance(m[k], (dict, list)):
                    r = parse(m[k])
                    if r is not None:
                        return r
            return None
        if isinstance(m, list):
            if not m:
                return {}
            out = {}
            for item in m:
                if not isinstance(item, dict):
                    continue
                cid = item.get("course_id") or item.get("courseId") or item.get("content_id") or item.get("id")
                val = None
                for k in ("period", "learn_period", "study_period", "read_period",
                          "learned_period", "period_hour", "study_hour", "hours", "progress"):
                    if k in item:
                        v = item[k]
                        if isinstance(v, (int, float)) and not isinstance(v, bool):
                            val = float(v)
                        elif isinstance(v, str):
                            try:
                                val = float(v.strip())
                            except Exception:
                                val = None
                        if val is not None:
                            break
                if cid and val is not None:
                    out[str(cid)] = val
            return out if out else None
        return None

    if not isinstance(j, dict):
        return None
    code = j.get("code")
    if code not in (None, 0, "0", 200, "200", True):
        return None
    if "data" in j:
        return parse(j.get("data"))
    return parse(j)


async def check_smartedu(page, res: Report, rules: dict, static_info: dict, url: str):
    short = parse_smartedu_short(url) or parse_smartedu_short(page.url or "")
    if not static_info:
        static_info = check_smartedu_static(res, short)
    phases = int(res.extra.get("smartedu_static", {}).get("phases") or 0)

    st = await safe_eval(page, SMARTEDU_LOGIN_JS)
    if not isinstance(st, dict):
        st = {}
    logged = bool(st.get("logged_in"))
    res.add("登录态", logged,
            f"logged_in={logged}; reason={st.get('reason', '')}; url={_short(st.get('url') or page.url, 120)}",
            "未登录/登录失效：请老师在浏览器窗口手动登录（账号、密码、协议、滑块/短信/扫码均由老师操作），登录后重跑自检")

    if not logged:
        res.add("进度读取（登录后检查）", None, "当前未登录，已跳过进度接口与卡片检查",
                "请老师在浏览器窗口手动登录后重跑自检")
        res.extra["smartedu"] = {"logged_in": False, "progress_count": None, "dom_cards": None}
        return

    # 进度接口：重载培训主页并捕获 courses_period/actions/list（只读）
    bucket = []

    def on_response(resp):
        try:
            if "courses_period/actions/list" in (resp.url or ""):
                bucket.append(resp)
        except Exception:
            pass

    payload = None
    try:
        page.on("response", on_response)
    except Exception:
        pass
    try:
        try:
            await asyncio.wait_for(page.reload(wait_until="domcontentloaded", timeout=35000), timeout=40)
        except Exception:
            pass
        t0 = time.time()
        while time.time() - t0 < 9 and not bucket:
            try:
                await page.wait_for_timeout(300)
            except Exception:
                await asyncio.sleep(0.3)
        for r in list(bucket):
            try:
                payload = await asyncio.wait_for(r.json(), timeout=3)
                break
            except Exception:
                continue
    finally:
        try:
            page.remove_listener("response", on_response)
        except Exception:
            pass

    progress = _summarize_progress_payload(payload) if payload is not None else None
    if progress is not None:
        res.add("进度接口（courses_period/actions/list）", True,
                f"捕获成功：课程进度条数={len(progress)}；总已学习={sum(progress.values()):.2f} 学时",
                "")
    else:
        res.add("进度接口（courses_period/actions/list）", False,
                f"未捕获到可解析数据；已捕获响应数={len(bucket)}；payload={'无' if payload is None else sorted(payload.keys())[:8] if isinstance(payload, dict) else type(payload).__name__}",
                "若页面进度卡片正常显示可先用 DOM 兜底；接口确实变了按 ai/自愈手册 §3.1 改 engine._read_progress / progress.normalize_map")

    # DOM 兜底：卡片文字「已学习 x」
    cards = await safe_eval(page, SMARTEDU_CARDS_JS)
    cards = [str(x) for x in cards] if isinstance(cards, list) else []
    learned_vals = []
    for c in cards:
        m = re.search(r"已学习\s*([0-9]+(?:\.[0-9]+)?)", c)
        if m:
            learned_vals.append(m.group(1))
    dom_ok = len(learned_vals) > 0
    res.add("页面进度卡片（DOM 兜底）", dom_ok,
            f"模块卡片数={len(cards)}; 已学习数值={learned_vals[:10]}; 卡片样例={_short(' | '.join(cards[:2]), 180)}",
            "若卡片结构变化导致解析不到「已学习 x」：按 ai/自愈手册 §3.1 改 engine._dom_progress_map / DOM_PROGRESS_JS")
    res.extra["smartedu"] = {
        "logged_in": logged,
        "progress_count": len(progress) if progress is not None else 0,
        "progress_sum": round(sum(progress.values()), 3) if progress is not None else None,
        "dom_cards": len(cards),
        "dom_learned_values": learned_vals[:10],
        "phases": phases,
    }


async def check_qlteacher(page, res: Report, rules: dict, url: str):
    pid = parse_ql_project(page.url or "") or parse_ql_project(url)
    res.add("项目编号解析", bool(pid), f"projectId={pid or '未解析到'}",
            "使用形如 https://yxjc.qlteacher.com/project/{项目编号}/lesson/learn 的当年课程页网址")

    cfg = rules.get("qlteacher") or {}
    api_tpl = cfg.get("api_lessons") or "/api/lesson/lessons/my?projectId={project_id}"
    api_path = api_tpl.format(project_id=quote(pid, safe="")) if pid else ""
    payload = None
    status = 0
    if api_path:
        r = await safe_eval(page, FETCH_GET_JS, api_path, timeout=15)
        if isinstance(r, dict):
            status = int(r.get("status") or 0)
            payload = r.get("json")
            if payload is None and r.get("error"):
                res.extra["ql_fetch_error"] = r.get("error")

    code = payload.get("code") if isinstance(payload, dict) else None
    try:
        code_int = int(code) if code is not None else 0
    except Exception:
        code_int = 0
    ok_api = status == 200 and code_int == 200 and isinstance(payload, dict)
    if not ok_api:
        ev = f"HTTP={status}; code={code}; msg={_short((payload or {}).get('msg') if isinstance(payload, dict) else (res.extra.get('ql_fetch_error') or ''), 80)}"
        advice = "若页面在登录页或接口返回401/403：请老师手动登录并停留在课程页后重跑；若已登录仍失败：按 ai/自愈手册 §3.2 检查 interface 路径/字段"
        res.add("课程清单接口 / 登录态", False, ev, advice)
        # 仍然收集页面文案供参考
        info = await safe_eval(page.main_frame, VISIBLE_JS) or {}
        res.add("页面文本（参考）", None, _short(info.get("bodyText") if isinstance(info, dict) else "", 200), "")
        return

    res.add("课程清单接口 / 登录态", True, f"HTTP=200; code=200; data 类型={type(payload.get('data')).__name__}", "")

    try:
        from core.site_qlteacher import collect_lessons, lesson_status, lesson_done  # type: ignore
    except Exception:
        collect_lessons = None
    if collect_lessons is None:
        res.add("课程清单解析", False, "无法导入 core.site_qlteacher 解析函数", "确认项目目录完整、Python 环境可导入 core 包")
        return
    lessons = collect_lessons(payload.get("data"))
    statuses = {}
    for l in lessons:
        stt = lesson_status(l)
        statuses[stt] = statuses.get(stt, 0) + 1
    fs = cfg.get("finished_statuses") or [1, 2]
    done = sum(1 for l in lessons if lesson_done(l, fs))
    sample_keys = sorted(list(lessons[0].keys()))[:15] if lessons else []
    res.add("课程清单可解析", len(lessons) > 0,
            f"课程数={len(lessons)}; 已完成={done}; 状态分布={statuses}; 首条字段={sample_keys}",
            "课程为 0 或字段缺失：按 ai/自愈手册 §3.2 检查 collect_lessons/lesson_status 字段名")
    res.add("课程状态字段", any(("lessonLearnStatus" in l or "lessonStatus" in l) for l in lessons) if lessons else False,
            f"样例 lessonLearnStatus={_short((lessons[0].get('lessonLearnStatus') if lessons else None), 120)}",
            "状态字段改名会导致无法判断已完成：按 ai/自愈手册 §3.2 改 lesson_status")
    res.extra["qlteacher"] = {
        "project_id": pid,
        "lessons": len(lessons),
        "done": done,
        "statuses": statuses,
        "sample_keys": sample_keys,
        "finished_statuses": fs,
    }


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
async def run_browser(args, root: Path, res: Report, rules: dict) -> int:
    cdp = resolve_cdp(root, args.port, args.cdp_url)
    if not cdp:
        res.add("浏览器连接", False, "未指定 --cdp-url/--port，且未找到 数据/browser_profile/DevToolsActivePort",
                "请保持已登录的浏览器打开；或用 --cdp-url http://127.0.0.1:<调试端口> 指定（详见 ai/自愈手册 §1）")
        return 2
    if not cdp_alive(cdp):
        res.add("浏览器连接", False, f"调试端口不可达：{cdp}",
                "确认浏览器是以远程调试方式启动并已登录；也可先运行本工具让浏览器打开后再重试")
        return 2

    try:
        from playwright.async_api import async_playwright  # type: ignore
    except Exception as e:
        res.add("浏览器连接", False, f"缺少 Playwright：{e}", "执行 pip install -r requirements.txt")
        return 2

    pw = None
    created = False
    page = None
    try:
        pw = await async_playwright().start()
        browser = await pw.chromium.connect_over_cdp(cdp, timeout=15000)
        ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
        page, created = await pick_page(ctx, args.module, args.url, rules)
        try:
            res.page_url = page.url or ""
            res.page_title = await asyncio.wait_for(page.title(), timeout=5) or ""
        except Exception:
            pass

        if args.module == "ylxue":
            await check_ylxue(page, res, rules)
        elif args.module == "qlteacher":
            await check_qlteacher(page, res, rules, args.url)
        elif args.module == "dangjian":
            await check_dangjian(page, res)
        elif args.module == "sdzb":
            await check_sdzb(page, res)
        else:
            static_info = check_smartedu_static(res, parse_smartedu_short(args.url) or parse_smartedu_short(page.url or ""))
            await check_smartedu(page, res, rules, static_info, args.url)
        return 0
    finally:
        if created and page is not None:
            try:
                await page.close()
            except Exception:
                pass
        if pw is not None:
            try:
                await pw.stop()
            except Exception:
                pass


def run_static(args, root: Path, res: Report, rules: dict) -> int:
    res.add("规则文件可加载", isinstance(rules, dict) and bool(rules),
            f"规则段={sorted([k for k in rules.keys() if k in ('ylxue', 'qlteacher')]) if isinstance(rules, dict) else []}",
            "若规则加载失败：检查 数据/rules.json 是否为合法 JSON（可临时重命名后再运行）")
    if args.module == "smartedu":
        check_smartedu_static(res, parse_smartedu_short(args.url))
        res.add("浏览器采集（登录后）", None, "静态模式未连接浏览器", "登录后不加 --static 再跑一次完整自检")
    elif args.module == "qlteacher":
        pid = parse_ql_project(args.url)
        res.add("项目编号解析", bool(pid), f"projectId={pid or '未解析到'}",
                "请使用形如 https://yxjc.qlteacher.com/project/{项目编号}/lesson/learn 的网址")
        res.add("浏览器采集（登录后）", None, "静态模式未连接浏览器", "登录后不加 --static 再跑一次完整自检")
    elif args.module == "dangjian":
        host = (urlparse(args.url).netloc or "").lower()
        res.add("网址格式", "dtdjzx.gov.cn" in host,
                f"host={host}", "请填写灯塔-党建在线班级网址（如 https://dywlxy.dtdjzx.gov.cn/online-class/class-detail?id=...）")
        res.add("浏览器采集（登录后）", None, "静态模式未连接浏览器", "登录后不加 --static 再跑一次完整自检")
    elif args.module == "sdzb":
        host = (urlparse(args.url).netloc or "").lower()
        res.add("网址格式", "yxlearning.com" in host,
                f"host={host}", "请填写淄博继续教育网址（公需课 https://sdzb-gxk.yxlearning.com/ 或专业课 https://sdzb-zyk.yxlearning.com/）")
        res.add("浏览器采集（登录后）", None, "静态模式未连接浏览器", "登录后不加 --static 再跑一次完整自检")
    else:
        host = urlparse(args.url).netloc
        res.add("网址格式", bool(host and args.url.lower().startswith(("http://", "https://"))),
                f"host={host}", "请填写公需课/专业课网址（如 http://www.wfgyxx.cn/）")
        res.add("浏览器采集（登录后）", None, "静态模式未连接浏览器", "登录后不加 --static 再跑一次完整自检")
    return 0


def write_report(res: Report, out_dir: Path):
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    base = out_dir / f"自检报告_{res.module}_{stamp}"
    md_path = base.with_suffix(".md")
    json_path = base.with_suffix(".json")
    try:
        md_path.write_text(res.to_md(), encoding="utf-8")
        json_path.write_text(json.dumps(res.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:
        print(f"[selfcheck] 写入报告失败：{e}")
        return None, None
    return md_path, json_path


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="继续教育自动学习工具 · 登录后只读自检（不改代码）")
    ap.add_argument("--module", choices=MODULES, default="",
                    help="模块：" + " / ".join(MODULES) + "（默认读 数据/config.json）")
    ap.add_argument("--url", default="", help="当年学习入口网址（默认取配置或模块默认网址）")
    ap.add_argument("--cdp-url", default="", help="浏览器调试地址，如 http://127.0.0.1:9222")
    ap.add_argument("--port", type=int, default=0, help="浏览器调试端口（与 --cdp-url 二选一）")
    ap.add_argument("--out", default="", help="报告输出目录（默认 数据/自检）")
    ap.add_argument("--static", action="store_true", help="静态检查：不连接浏览器（只查规则/网址/研修公开数据）")
    args = ap.parse_args(argv)

    cfg = load_config(ROOT)
    if not args.module:
        args.module = str(cfg.get("module") or "ylxue").lower()
        if args.module not in MODULES:
            args.module = "ylxue"
    if not args.url:
        args.url = str(cfg.get("url_" + args.module) or cfg.get("course_url") or DEFAULT_URLS[args.module])
    args.url = args.url.strip()
    if not args.url.lower().startswith(("http://", "https://")):
        print("[selfcheck] 网址需以 http:// 或 https:// 开头：" + args.url)
        return 1

    rules = load_rules(ROOT)
    res = Report(args.module, args.url, bool(args.static))

    if args.static:
        rc = run_static(args, ROOT, res, rules)
    else:
        try:
            rc = asyncio.run(run_browser(args, ROOT, res, rules))
        except Exception as e:
            res.add("自检执行", False, f"{type(e).__name__}: {e}", "保留现场并把本报告交给 WorkBuddy；按 ai/自愈手册 §1 排查")
            rc = 2

    out_dir = Path(args.out) if args.out else (ROOT / "数据" / "自检")
    md_path, json_path = write_report(res, out_dir)

    n_anom = len(res.anomalies)
    print(f"[selfcheck] 模块={args.module} 检查项={len(res.checks)} 异常={n_anom} 提示={len(res.hints)}")
    for c in res.anomalies:
        print(f"[selfcheck][ANOMALY] {c['name']}: {c['evidence']}")
    if md_path:
        print(f"[selfcheck] 报告: {md_path}")
    if rc == 0 and n_anom > 0:
        rc = 3
    print(f"[selfcheck] RESULT: {'OK' if rc == 0 else ('ANOMALY' if rc == 3 else 'ERROR')} (exit={rc})")
    return rc


if __name__ == "__main__":
    sys.exit(main())

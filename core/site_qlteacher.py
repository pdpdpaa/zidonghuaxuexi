# -*- coding: utf-8 -*-
"""教师教育网（山东省教师教育网 / 智慧学习平台）专用适配。

平台页面与接口（全部动态读取，不写死课程/年份/活动 ID）：

  课程列表页  https://yxjc.qlteacher.com/project/{projectId}/lesson/learn
      GET /api/lesson/lessons/my?projectId=...            我的课程（含学习状态）
      GET /api/lesson/learning/url?projectId=&lessonId=   取学习地址（player 的 token）

  播放页      https://player.qlteacher.com/learning/{token}[/{actId}]
      GET  /api/learning/{token}/course                   章节与活动清单
      GET  /api/learning/{token}/activity/{actId}         活动详情（actToken / studyTime / 题目）
      PUT  /api/learning/{token}/duration/{video|doc|txt|link}/{actId}/{actToken}/{seconds}
      POST /api/learning/{token}/test                     试卷提交

学习进度（学时）由平台页面组件自己计时并上报；本适配只做：
等待手动登录 → 拉课程清单 → 进播放器 → 观察网页原生计时（异常暂停等人工处理）→
活动完成后切下一个 → 学完所有课程后按间隔自动监测新课程。
页面结构或文案变化时，优先改 数据/rules.json → qlteacher 或本文件顶部的常量。
"""
import asyncio
import re
import time
from enum import Enum
from types import SimpleNamespace
from urllib.parse import parse_qs, quote, urlparse

# ============================================================
# 可在 数据/rules.json → qlteacher 中覆盖的默认值
# ============================================================
DEFAULT_CFG = {
    "url_keywords": ["qlteacher.com"],                  # 页面 URL 含这些关键字即识别为本平台
    "api_lessons": "/api/lesson/lessons/my?projectId={project_id}",
    "api_learning_url": "/api/lesson/learning/url?projectId={project_id}&lessonId={lesson_id}",
    "api_learning": "/api/learning",                    # 播放器接口前缀
    "monitor": False,                                   # 全部学完后自动监测新课程（已停用：课程由用户手动选好）
    "monitor_interval": 600,                            # 监测间隔（秒）
    "exam_mode": "auto",                                # auto=自动作答（接口答案/题库/组合尝试，失败转人工）/ manual=人工完成
    "auto_eval": True,                                  # 整课完成后自动 5 星 + 评语提交评价（借鉴 exe tryEvaluate）
    "eval_text": "",                                    # 自动评价评语（平台要求 10~100 字，过短/过长自动补齐/截断）
    "finished_statuses": [1, 2],                        # yxjc 课程：1 已完成 / 2 超时完成
}

SKIP_TYPES = {"homework", "assignment"}                 # 作业/任务类，平台自身也会从学习活动里过滤
COURSEWARE_TYPES = {"courseware", "ppt", "pptx", "pdf", "docx", "slides"}
TEXT_TYPES = {"teletext", "txt", "text"}
DOCUMENT_TYPES = {"doc", "document"}
TIMED_TYPES = TEXT_TYPES | DOCUMENT_TYPES | {"link"} | COURSEWARE_TYPES
EXAM_TYPES = {"exam", "test", "testpaper"}
RESOURCE_TYPES = {"resource"}
# 旧调用方兼容标记，新流程直接返回完成状态。
EXAM_SKIPPED = object()
# 内部哨兵：抽取出的分支方法返回它表示「本轮已处理，调用方继续循环」。
_HANDLED = object()

TYPE_CN = {
    "video": "视频", "teletext": "图文", "txt": "图文", "text": "图文", "doc": "文档",
    "document": "文档", "link": "链接", "exam": "测试", "test": "测试", "testpaper": "测试",
    "resource": "资源", "homework": "作业", "assignment": "任务",
}

STATUS_CN = {-1: "未学习", 0: "未完成", 1: "已完成", 2: "超时完成"}


# ============================================================
# 纯逻辑（可单测）
# ============================================================
def parse_project_id(url: str) -> str:
    """从课程页网址解析项目编号（如 cz2026、2025cqyx）；兼容 /project/{id}、/pre-project/{id} 及 ?projectId={id}。"""
    try:
        p = urlparse(url or "")
    except Exception:
        return ""
    m = re.search(r"/(?:pre-)?project/([^/?#]+)", p.path or "")
    if m:
        return m.group(1)
    try:
        q = parse_qs(p.query or "")
        for k in ("projectId", "project_id", "projectid"):
            v = str((q.get(k) or [""])[0] or "").strip()
            if v:
                return v
    except Exception:
        pass
    return ""


def parse_learning_url(url: str):
    """解析学习地址 → (origin, token, path)。不是播放页格式时 token 为空。"""
    try:
        p = urlparse(url or "")
    except Exception:
        return "", "", ""
    m = re.search(r"/learning/([^/?#]+)", p.path or "")
    token = m.group(1) if m else ""
    origin = f"{p.scheme}://{p.netloc}" if (p.scheme and p.netloc) else ""
    return origin, token, (p.path or "")


def _num(v, default=0.0):
    try:
        if v is None or v == "":
            return default
        return float(v)
    except Exception:
        return default


def _int(v, default=0):
    try:
        if v is None or v == "":
            return default
        return int(float(v))
    except Exception:
        return default


def fmt_duration(sec) -> str:
    s = int(_num(sec, 0))
    if s < 0:
        s = 0
    h, r = divmod(s, 3600)
    m, ss = divmod(r, 60)
    return f"{h}:{m:02d}:{ss:02d}" if h else f"{m}:{ss:02d}"


def short(text, n=36) -> str:
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    return s if len(s) <= n else s[: max(1, n - 1)] + "…"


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


def collect_lessons(payload) -> list:
    """递归收集课程对象（带 lessonLearnStatus 的 id/name 对象），按 id 去重。

    兼容接口把课程放在 groups/modules 等多层嵌套里的情况；每年项目/分组变化不用改。
    """
    out = []
    seen = set()

    def add(n):
        lid = str(n.get("id") or "")
        if not lid or lid in seen:
            return
        seen.add(lid)
        out.append(n)

    def walk(n):
        if isinstance(n, list):
            for x in n:
                walk(x)
        elif isinstance(n, dict):
            if (n.get("id") and n.get("name") and "lessonLearnStatus" in n):
                add(n)
            for v in n.values():
                if isinstance(v, (list, dict)):
                    walk(v)

    walk(payload)
    if isinstance(payload, (dict, list)):
        # 补充：少数课程对象没有 lessonLearnStatus 字段（或字段结构变了），按课程特征字段再收一次（已收过的按 id 去重）
        def walk2(n):
            if isinstance(n, list):
                for x in n:
                    walk2(x)
            elif isinstance(n, dict):
                if (n.get("id") and n.get("name") and
                        any(k in n for k in ("learnHour", "studyFinished", "lessonStatusText",
                                             "allowView", "allowLearn", "lessonStatus", "lessonLearnStatus"))):
                    add(n)
                for v in n.values():
                    if isinstance(v, (list, dict)):
                        walk2(v)

        walk2(payload)
    return out


def lesson_status(lesson: dict):
    """课程学习状态：-1 未学习 / 0 未完成 / 1 已完成 / 2 超时完成。"""
    st = lesson.get("lessonLearnStatus")
    if isinstance(st, dict) and "status" in st and st.get("status") is not None:
        return _int(st.get("status"), -1)
    if lesson.get("lessonStatus") is not None:
        return _int(lesson.get("lessonStatus"), -1)
    return -1


def lesson_done(lesson: dict, finished_statuses=None) -> bool:
    # 兼容 rules.json 里把状态写成字符串（如 ["1", "2"]）的情况
    fs = {_int(x, -99) for x in (finished_statuses if finished_statuses is not None else (1, 2))}
    return lesson_status(lesson) in fs


def lesson_need_learn(lesson: dict, finished_statuses=None) -> bool:
    if lesson.get("allowLearn") is False:
        return False
    if lesson.get("allowView") is False and lesson.get("allowLearn") is not True:
        return False
    return not lesson_done(lesson, finished_statuses)


def _course_data(payload) -> dict:
    if not isinstance(payload, dict):
        return {}
    d = payload.get("data")
    if isinstance(d, dict):
        return d
    return payload


def flatten_activities(course_data: dict) -> list:
    """展开课程下的全部学习活动（sections → courseSessions）。"""
    out = []
    if not isinstance(course_data, dict):
        return out
    for s in (course_data.get("sections") or []):
        if not isinstance(s, dict):
            continue
        for a in (s.get("courseSessions") or []):
            if isinstance(a, dict) and a.get("id"):
                out.append(a)
    return out


def finished_acts_map(course_data: dict) -> dict:
    m = {}
    if not isinstance(course_data, dict):
        return m
    fa = course_data.get("finishedActs")
    if isinstance(fa, dict):
        m.update(fa)
    cs = course_data.get("courseStat")
    if isinstance(cs, dict) and isinstance(cs.get("finishedActs"), dict):
        m.update(cs["finishedActs"])
    return m


def act_type(act) -> str:
    if not isinstance(act, dict):
        return ""
    kind = str(act.get("sessionType") or act.get("type") or "").strip().lower()
    # 仅按课程活动的明确前缀区分必学课件和普通附件，不能按标题包含“课件”判断。
    if kind in RESOURCE_TYPES and act_is_must(act) and not act.get('plus'):
        title = str(act.get('title') or act.get('name') or '').strip()
        if re.match(r'^(?:必学\s*)?(?:【课件】|\[课件\])', title) and not re.search(r'下载|拓展资源|参考资料', title):
            return 'courseware'
    return kind


def act_is_done(course_data: dict, act: dict) -> bool:
    if not isinstance(act, dict):
        return True
    if course_data.get("finished") is True:
        return True
    if _int(act.get("status"), 0) == 1:
        return True
    return str(act.get("id") or "") in finished_acts_map(course_data)


def act_is_must(act: dict) -> bool:
    return _int(act.get("mustLearn"), 0) == 1 or act.get("isMustLearn") is True


CHAPTER_ROWS_JS = r"""(pick) => {
  const shown = el => el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden';
  const norm = s => s.replace(/^(必学|选学|必修|选修)\s*/, '').replace(/[\s·、，,。.:：\-—_+()（）]/g, '').toLowerCase();
  const drawer = !!pick?.drawer;
  const scope = drawer ? document.querySelector('.chapter-drawer.show') : document;
  if (drawer && (!scope || !shown(scope))) {
    const menu = [...document.querySelectorAll('nz-sider .menu-item')].find(el => shown(el) && el.innerText.trim() === '章节');
    if (!menu || pick.opened) return false;
    menu.click();
    return 'opening';
  }
  const candidates = [];
  for (const li of scope.querySelectorAll('li.ant-list-item')) {
    if (!shown(li) || li.querySelector('li.ant-list-item,[download],a[target="_blank"]') ||
        li.closest('[hidden],.resource-list,.materials,.attachment-list') || (!drawer && li.closest('.chapter-drawer'))) continue;
    const raw = li.innerText.replace(/\s+/g, ' ').trim();
    const label = li.querySelector('ellipsis[title]')?.getAttribute('title') || raw;
    const title = label.replace(/^(?:必学|选学|必修|选修)\s*/, '').replace(/(?:\s*[·•.]?\s*(?:最近学习|已完成|复习一下|未完成|未学习|学习中|进行中))+$/, '').trim();
    if (!title || /资料下载|下载资料|^下载$/.test(raw)) continue;
    const done = (/已完成|复习一下/.test(raw) && !/未完成|未学习|学习中|进行中/.test(raw))
      || !!li.querySelector('.anticon-check-circle');
    candidates.push({li,title,done});
  }
  if (candidates.length || drawer) {
    if (!pick) return candidates.map(({title,done}) => ({title,done}));
    const matches = candidates.filter(c => norm(c.title) === norm(pick.title));
    const target = drawer ? (matches.length === 1 && matches[0]) : candidates[pick.index];
    if (!target || target.done || norm(target.title) !== norm(pick.title)) return false;
    target.li.click();
    return true;
  }
  // 旧版非列表布局：只处理课程章节范围内明确带标签的行。
  const visible = e => e.getClientRects().length && getComputedStyle(e).visibility === 'visible';
  const text = e => (e.innerText || '').trim();
  const labels = [...document.querySelectorAll('body *')].filter(e => !e.children.length && visible(e));
  const heading = labels.find(e => text(e) === '课程章节');
  if (!heading) return [];
  const rows = [];
  const seen = new Set();
  for (const badge of labels) {
    if (!(heading.compareDocumentPosition(badge) & 4)) continue;
    if (/^(课程资料|资料下载|下载资料|资料|参考资料)$/.test(text(badge)) && !badge.closest('li.ant-list-item')) break;
    const item = badge.closest('li.ant-list-item');
    const tagged = /^(必学|选学)$/.test(text(badge));
    if (!tagged && (!item || !/^(已完成|复习一下|未完成|未学习|学习中|进行中)$/.test(text(badge)))) continue;
    if (item && (seen.has(item) || item.querySelector('li.ant-list-item,[download]') || /下载资料|资料下载/.test(text(item)))) continue;
    let row = item || badge.parentElement;
    while (row && row !== document.body) {
      const raw = text(row);
      if (raw.includes('课程章节') || (!item && raw.split(/必学|选学/).length > 2)) break;
      const title = raw.replace(/^(?:必学|选学)\s*/, '').replace(/\s*(已完成|未完成|未学习|学习中|进行中)$/, '').trim();
      if (title) {
        // 标题仍从必学标签附近提取；状态可能在同一列表行的右侧兄弟元素。
        const stripStatus = s => s.replace(/(?:\s*[·•.]?\s*(?:最近学习|已完成|复习一下|未完成|未学习|学习中|进行中))+$/, '').trim();
        const name = stripStatus(title);
        if (!name || /资料下载|下载资料/.test(name)) break;
        if (item) seen.add(item);
        const scope = row;
        const full = text(scope).replace(/\s+/g, ' ').trim();
        const markers = [...scope.querySelectorAll('*')]
          .filter(e => !e.children.length && visible(e)).map(text);
        const suffix = full.match(/(?:[\s·•.]+(?:最近学习|已完成|复习一下|未完成|未学习|学习中|进行中))+$/)?.[0] || '';
        const pending = markers.some(t => /^(未完成|未学习|学习中|进行中)$/.test(t)) || /未完成|未学习|学习中|进行中/.test(suffix);
        const done = !pending && (markers.some(t => /^(已完成|复习一下)$/.test(t)) || /已完成|复习一下/.test(suffix))
          || !!scope.querySelector('.anticon-check-circle');
        if (pick && pick.index === rows.length) {
          if (name !== pick.title || done) return false;
          const target = [...row.querySelectorAll('*')].find(e => visible(e) && text(e) === name) || row;
          if (target.closest('[download],a[target="_blank"]')) return false;
          target.click();
          return true;
        }
        rows.push({title:name, done});
        break;
      }
      if (item) break;
      row = row.parentElement;
    }
  }
  return pick ? false : rows;
}"""


def chapter_selection(acts, rows, missing=None):
    """按可见章节行匹配；同名条目只在数量一致时按章节顺序配对。"""
    def key(title):
        text = re.sub(r'[\s\u200b\ufeff]+', '', str(title or ''))
        text = re.sub(r'^(?:必学)?(?:【课件】|\[课件\])', '', text).replace('《', '').replace('》', '')
        return re.sub(r'\.(?:pptx?|pdf|docx?|rar|zip)$', '', text, flags=re.I)
    groups = {}
    for a in acts:
        groups.setdefault(key(a.get('title') or a.get('name')), []).append(a)
    by_title = {}
    for row in rows:
        title = key(re.sub(r'\s*(?:复习一下|[·•.]?\s*最近学习)\s*$', '', row.get('title') or ''))
        if title:
            by_title.setdefault(title, []).append(row)
    selected, done = set(), set()
    for title, matches in by_title.items():
        candidates = groups.get(title, [])
        if len(matches) != len(candidates):
            if missing is not None:
                missing.extend(short(r['title'], 60) for r in matches)
            continue
        for act, row in zip(candidates, matches):
            selected.add(str(act['id']))
            if row.get('done'):
                done.add(str(act['id']))
    return selected, done


def chapter_candidates(acts, rows):
    """先匹配常规活动，再从资料中补齐明确标记必学的课件。"""
    base = list({str(a['id']): a for a in required_course_activities(acts)}.values())
    missing = []
    chapter_selection(base, rows, missing)
    if not missing:
        return base
    known = {str(a['id']) for a in base}
    pool = {}
    for a in acts:
        aid = str(a['id'])
        if aid in known or _int(a.get('learnMode'), 0) == -1:
            continue
        if act_type(a) in COURSEWARE_TYPES | RESOURCE_TYPES | {'doc', 'document'}:
            pool.setdefault(aid, a)
    extra = []
    for title in dict.fromkeys(missing):
        candidates = [a for a in pool.values() if act_type(a) in COURSEWARE_TYPES or
                      re.match(r'^(?:【课件】|\[课件\])', title) or act_is_must(a)]
        match, _ = chapter_selection(candidates, [{'title': title}])
        if len(match) == 1 and missing.count(title) == 1:
            a = pool[match.pop()]
            extra.append(dict(a, sessionType='courseware'))
    return base + extra


def visible_chapters(rows):
    return [dict(id=f'row:{i}', title=row['title'], sessionType='chapter',
                 chapter_index=i, done=bool(row.get('done')))
            for i, row in enumerate(rows)]


def mark_chapter_done(rows, course):
    """用课程清单的完成记录（finishedActs / 活动 status）补判章节行是否已完成。

    平台新版章节行不再显示「已完成」文字，只在行尾渲染勾选图标；若图标也未识别到，
    仍按 /course 的完成记录与章节标题对应，跳过已学章节，避免挨个点进去确认。"""
    if not isinstance(rows, list) or not isinstance(course, dict):
        return rows
    acts = flatten_activities(course)
    if not acts:
        return rows

    def key(title):
        text = re.sub(r'[\s\u200b\ufeff]+', '', str(title or ''))
        text = re.sub(r'^(?:必学|选学)?(?:【课件】|\[课件\])', '', text).replace('《', '').replace('》', '')
        return re.sub(r'\.(?:pptx?|pdf|docx?|rar|zip)$', '', text, flags=re.I)

    groups = {}
    for a in acts:
        groups.setdefault(key(a.get('title') or a.get('name')), []).append(a)
    by_title = {}
    for row in rows:
        title = key(re.sub(r'\s*(?:复习一下|[·•.]?\s*最近学习)\s*$', '', row.get('title') or ''))
        if title:
            by_title.setdefault(title, []).append(row)
    done_ids = set()
    for title, matches in by_title.items():
        candidates = groups.get(title, [])
        if len(matches) != len(candidates):
            continue
        for act, row in zip(candidates, matches):
            if act_is_done(course, act):
                done_ids.add(id(row))
    if not done_ids:
        return rows
    return [dict(r, done=True) if id(r) in done_ids else r for r in rows]


def required_course_activities(acts):
    return [a for a in acts if _required_activity(a)]


def act_need_learn(course_data: dict, act: dict) -> bool:
    return not act_is_done(course_data, act) and _required_activity(act)


def _required_activity(act):
    if act_type(act) in RESOURCE_TYPES:
        return False
    if act.get("plus"):
        return False
    if not act_is_must(act):
        return False
    t = act_type(act)
    if t in SKIP_TYPES:
        return False
    if _int(act.get("learnMode"), 0) == -1:          # TEMP 试看模式
        return False
    return True


def activity_finished(detail, act=None) -> bool:
    """活动详情接口返回的完成判定。"""
    if not isinstance(detail, dict):
        return False
    if _int(detail.get("status"), 0) == 1:
        return True
    a = detail.get("activity")
    if isinstance(a, dict) and _int(a.get("status"), 0) == 1:
        return True
    if detail.get("finished") is True:
        return True
    if isinstance(act, dict):
        if _int(act.get("status"), 0) == 1:
            return True
        fa = detail.get("finishedActs")
        if isinstance(fa, dict) and str(act.get("id")) in fa:
            return True
    return False


def activity_type(detail, act=None) -> str:
    a = (detail or {}).get("activity") if isinstance(detail, dict) else None
    if isinstance(a, dict) and (a.get("sessionType") or a.get("type")):
        return str(a.get("sessionType") or a.get("type")).strip().lower()
    return act_type(act or {})


def activity_ext(detail) -> dict:
    a = (detail or {}).get("activity") if isinstance(detail, dict) else None
    if isinstance(a, dict) and isinstance(a.get("ext"), dict):
        return a["ext"]
    return {}


def learned_seconds(detail) -> float:
    """活动详情里平台记录的已学秒数（detail.duration）。
    注意：ext.duration 是视频/资源总时长（不是已学），不能拿来当已学进度。"""
    try:
        return _num((detail or {}).get("duration"), 0)
    except Exception:
        return 0.0


def _is_multi(q: dict) -> bool:
    typ = str(q.get("typeName") or q.get("type") or q.get("itemType") or "").lower()
    return ("multiple" in typ) or ("多选" in typ) or ("checkbox" in typ)


def option_id(o: dict) -> str:
    """选项 ID（兼容平台可能改字段名）。"""
    if not isinstance(o, dict):
        return ""
    v = o.get("id")
    if v is None or v == "":
        v = o.get("optionId") if o.get("optionId") is not None else o.get("key")
    return str(v) if v is not None else ""


def option_text(o: dict) -> str:
    """选项文字（用于题库匹配 / 页面文本对照）。"""
    if not isinstance(o, dict):
        return ""
    for k in ("content", "title", "text", "name", "label", "optionContent", "optionText"):
        v = o.get(k)
        if v is not None and str(v).strip():
            return str(v).strip()
    return ""


FASTDFS_BASE = "https://downloadres.qlteacher.com//"


def is_fastdfs_path(v) -> bool:
    """题干/选项文字是否为平台资源路径（如 2015/M00/02/16/CgAA....txt，而非真正文字）。"""
    s = str(v or "").strip()
    return bool(s) and ("/" in s) and s.lower().endswith((".txt", ".html", ".htm"))


def html_to_text(s) -> str:
    """把平台题目资源（HTML 片段，UTF-8）转成纯文字。"""
    try:
        import html as _html
        t = re.sub(r"<[^>]+>", " ", str(s or ""))
        t = _html.unescape(t)
        return re.sub(r"\s+", " ", t).strip()
    except Exception:
        return str(s or "").strip()


def normalize_question(it: dict) -> dict:
    opts = it.get("options") or []
    if not isinstance(opts, list):
        opts = []
    right = [option_id(o) for o in opts if isinstance(o, dict) and o.get("right")]
    text = ""
    for k in ("content", "title", "stem", "question", "name", "topic"):
        v = it.get(k)
        if v is not None and str(v).strip():
            text = str(v).strip()
            break
    return {
        "id": str(it.get("id") or ""),
        "type": str(it.get("typeName") or it.get("type") or it.get("itemType") or "").lower(),
        "item_type": str(it.get("itemType") or "").lower(),
        "text": text,
        "options": [o for o in opts if isinstance(o, dict)],
        "right": right,
        "workDuration": it.get("workDuration"),
    }


def exam_questions(detail) -> list:
    """从活动详情里取题目列表（排除章节说明型 section）。"""
    if not isinstance(detail, dict):
        return []
    a = detail.get("activity") or {}
    ext = a.get("ext") if isinstance(a.get("ext"), dict) else {}
    items = ext.get("examItems") or []
    out = []
    for it in items:
        if not isinstance(it, dict) or not it.get("id"):
            continue
        q = normalize_question(it)
        if q["item_type"] == "section" or q["type"] == "section":
            continue
        out.append(q)
    return out


def video_question_groups(detail) -> dict:
    """视频内嵌弹题：按 workDuration（弹出时间点，秒）分组。返回 {key(str): [question,...]}。"""
    a = (detail or {}).get("activity") if isinstance(detail, dict) else None
    if not isinstance(a, dict):
        return {}
    ext = a.get("ext") if isinstance(a.get("ext"), dict) else {}
    groups = {}
    for it in (ext.get("examItems") or []):
        if not isinstance(it, dict) or not it.get("id"):
            continue
        q = normalize_question(it)
        if q["item_type"] == "section" or q["type"] == "section":
            continue
        wd = it.get("workDuration")
        key = str(_int(wd, 0))
        groups.setdefault(key, []).append(q)
    return groups


def pick_question_key(groups: dict, t: float, done_keys=()):
    """按当前视频时间 t 选出弹窗正在显示的那组弹题（workDuration 与 t 最接近且尚未答过）。

    平台前端只在视频时间 t 恰好等于 workDuration 时弹出该组题并立即暂停视频
    （t = ceil(currentTime)，故暂停时刻与 workDuration 相差不超过 1 秒，这里留 ±1.6s 容差）。
    不能取「最早一组已到时间但没答过的题」：用户/程序拖动进度或前面某组没弹出时，
    会把旧的题当成当前弹窗的题来作答（实测判断题弹窗曾被当成前面多选题作答而失败）。
    """
    if not groups:
        return None
    done = done_keys or ()
    avail = [k for k in groups.keys() if k not in done]
    if not avail:
        return None
    tv = _num(t, 0)
    near = [(abs(_int(k, 0) - tv), -_int(k, 0), k) for k in avail if abs(_int(k, 0) - tv) <= 1.6]
    if not near:
        return None
    near.sort(key=lambda x: (x[0], x[1]))
    return near[0][2]


STAGE_NAMES = {"yey": "幼儿园", "xx": "小学", "cz": "初中", "gz": "高中"}


def build_project_code(stage: str, year="") -> str:
    """学段 + 年份 → 项目编号，如 ('cz','2026') → 'cz2026'（借鉴山东教师网学习助手）。"""
    st = str(stage or "").strip().lower()
    if st not in STAGE_NAMES:
        return ""
    y = str(year or "").strip() or str(time.localtime().tm_year)
    return f"{st}{y}"


def stage_label(project_id: str) -> str:
    s = str(project_id or "").strip().lower()
    for k, name in STAGE_NAMES.items():
        if s.startswith(k):
            return f"{name}（{s}）"
    return s or "未识别"


def qhash(s) -> str:
    """题干指纹（借鉴 exe core.js qhash：去空白标点、小写后 DJB2 哈希）。"""
    t = re.sub(r"[（）()【】\[\]、，,。.？?：:；;\"'“”‘’《》<>\s]+", "", str(s or "")).lower()
    h = 5381
    for ch in t:
        h = ((h << 5) + h + ord(ch)) & 0xFFFFFFFF
    return "q" + format(h, "x")


# 种子题库（来自 exe：交卷/弹题后可再从页面【正确答案】自动学习新题）
QL_SEED_BANK = {
    "q5c74825d": {"a": ["A", "B", "C", "D"], "q": "幼儿园老师适合运用ai的场景有哪些？"},
    "q8c1dec24": {"a": ["A"], "q": "我们与AI对话时可以用哪一个方法？（GRACE）"},
    "qdff58315": {"a": ["D"], "q": "我们可以用ai做的工作有哪些？（以上都可以）"},
    "q6749f565": {"a": ["A", "B", "C"], "q": "幼儿档案袋是？"},
    "qd34871dc": {"a": ["C"], "q": "以下说法正确的有？（AI优化研究方法）"},
}


def nz_opt(s) -> str:
    """选项文本归一：去 'A.' 前缀、空白、大小写（用于题库/接口答案按文字比对）。"""
    t = re.sub(r"^[A-Ha-h][、.．:：)）]\s*", "", str(s or ""))
    t = re.sub(r"[\s　]", "", t)
    return t.lower()


def opt_right(o) -> bool:
    if not isinstance(o, dict):
        return False
    for k in ("right", "isRight", "correct", "isCorrect"):
        if k in o:
            v = o.get(k)
            return v is True or v == 1 or v == "1" or str(v).lower() == "true"
    return False


def res_like(s) -> bool:
    """接口里的选项文字是否是资源路径（判断题 txt 等，无法与页面文字比对）。"""
    t = str(s or "").strip()
    if not t:
        return True
    if re.match(r"^\d{4}/M\d{2}/", t):
        return True
    return bool(re.search(r"\.(txt|png|jpe?g|gif|bmp|webp|mp3|mp4|docx?|pdf)$", t, re.I))


def guess_answer(q: dict, attempt: int = 0) -> list:
    """没进题库/接口无答案时的猜法：单选优先「以上都对」/最长表述，多选先全选，失败按轮换。"""
    opts = q.get("options") or []
    texts = [str((o.get("text") if isinstance(o, dict) else o) or "") for o in opts]
    n = len(texts)
    if n == 0:
        return []
    if attempt <= 0:
        all_idx = next((i for i, t in enumerate(texts) if re.search(r"以上(都|均|全部)|全都是|都对|均正确", t)), None)
        if all_idx is not None:
            return [all_idx]
        if _is_multi(q):
            return list(range(n))
        yes = next((i for i, t in enumerate(texts) if re.sub(r"[。.\s]", "", t) in ("正确", "对", "√", "是", "对的")), None)
        if re.search(r"判断", str(q.get("type") or "") + str(q.get("head") or "")) and yes is not None:
            return [yes]
        return [max(range(n), key=lambda i: len(texts[i]))]
    if _is_multi(q):
        if attempt % 2 == 1:
            return list(range(n))
        k = max(1, (attempt // 2) % n)
        return list(range(k, n)) if k else list(range(n))
    return [attempt % n]


def fit_eval_text(s, default_text: str = "", lo: int = 10, hi: int = 100) -> str:
    """评语归一到平台要求的 10~100 字（短了/长了提交按钮都是灰的）。"""
    t = re.sub(r"[\r\n\t]+", " ", str(s or "")).strip()
    if not t:
        t = str(default_text or "").strip() or "课程内容实用、讲解清晰，案例贴近日常教学，对实际工作帮助很大。"
    t = t[:hi]
    if len(t) < lo:
        t = (t + "课程内容实用、讲解清晰，案例贴近日常教学，对实际工作帮助很大。")[:hi]
    return t


def build_video_question_answers(questions: list, attempt: int = 0) -> list:
    """为视频弹题生成每题要点的选项下标列表（接口 right 标记优先，失败轮换组合）。"""
    out = []
    for q in questions or []:
        opts = q.get("options") or []
        n = len(opts)
        if n == 0:
            out.append([])
            continue
        right_idx = [i for i, o in enumerate(opts) if o.get("right")]
        if right_idx:
            if attempt <= 0:
                out.append(right_idx)
            else:
                out.append(sorted({(i + attempt) % n for i in right_idx}))
        else:
            if _is_multi(q):
                if attempt % 2 == 0:
                    out.append(list(range(n)))
                else:
                    k = max(1, (attempt // 2) % n)
                    out.append(list(range(k, n)) if k else list(range(n)))
            else:
                out.append([attempt % n])
    return out


def build_test_answers(questions: list, right_map: dict = None, attempt: int = 0, solved_map: dict = None) -> list:
    """为试卷生成提交答案（answers:[{questionId, answer}]）。

    优先级：上次交卷返还的正确答案 > 题目自带 right 标记 > 题库 等求解结果(solved_map) > 轮换猜测。
    """
    answers = []
    right_map = right_map or {}
    solved_map = solved_map or {}
    for q in questions or []:
        opts = q.get("options") or []
        ids = []
        rm = right_map.get(q.get("id"))
        if rm:
            ids = [str(x) for x in rm if x]
        if not ids:
            ids = [option_id(o) for o in opts if isinstance(o, dict) and o.get("right")]
            ids = [x for x in ids if x]
        if not ids:
            sm = solved_map.get(q.get("id"))
            if sm:
                ids = [str(x) for x in sm if x]
        if not ids and opts:
            n = len(opts)
            if _is_multi(q):
                if attempt <= 0:
                    ids = [option_id(o) for o in opts]
                else:
                    k = (attempt % n) + 1
                    ids = [option_id(o) for o in opts[:k]]
            else:
                ids = [option_id(opts[attempt % n])]
            ids = [x for x in ids if x]
        if ids and q.get("id"):
            answers.append({"questionId": q.get("id"), "answer": ",".join(ids)})
    return answers


def solve_question_indices(eng, text: str, qtype: str, option_texts: list):
    """只匹配本地题库；保留 qtype 参数以兼容原调用。"""
    from . import quiz as _quiz
    if not text or not option_texts:
        return None, ""
    opts = [(_quiz.LETTERS[i] if i < len(_quiz.LETTERS) else str(i), str(t or ""))
            for i, t in enumerate(option_texts)]
    try:
        m = _quiz.match_bank(text, opts, getattr(eng, "_bank", None) or [])
    except Exception:
        return None, ""
    return (list(m[0]), "题库") if m and m[0] else (None, "")


def parse_test_result(payload):
    """解析交卷响应 → (actStatus, {questionId: [right option ids]})。"""
    if not isinstance(payload, dict):
        return None, {}
    d = payload.get("data")
    if not isinstance(d, dict):
        d = payload
    status = d.get("actStatus")
    right_map = {}
    ans = d.get("answers")
    if isinstance(ans, dict):
        for qid, v in ans.items():
            if isinstance(v, dict) and v.get("rightAnswer"):
                ids = [x for x in str(v.get("rightAnswer")).split(",") if x]
                if ids:
                    right_map[str(qid)] = ids
    elif isinstance(ans, list):
        for v in ans:
            if isinstance(v, dict) and v.get("rightAnswer"):
                qid = str(v.get("questionId") or v.get("id") or "")
                ids = [x for x in str(v.get("rightAnswer")).split(",") if x]
                if qid and ids:
                    right_map[qid] = ids
    try:
        status = int(status) if status is not None else None
    except Exception:
        status = None
    return status, right_map


def detect_qlteacher(page, rules=None) -> bool:
    """页面 URL 或 iframe URL 命中 qlteacher 域名即视为教师教育网平台。"""
    try:
        cfg = dict(DEFAULT_CFG)
        cfg.update(((rules or {}).get("qlteacher") or {}))
        kws = [str(k).lower() for k in (cfg.get("url_keywords") or []) if str(k).strip()]
        urls = []
        try:
            urls.append(page.url or "")
        except Exception:
            pass
        try:
            for f in page.frames:
                urls.append(f.url or "")
        except Exception:
            pass
        for u in urls:
            ul = u.lower()
            if ul.startswith(("chrome-extension://", "edge-extension://", "devtools://")):
                continue
            for kw in kws:
                if kw and kw in ul:
                    return True
    except Exception:
        pass
    return False


# ============================================================
# 注入页面执行的 JS
# ============================================================

FETCH_JS = r"""(args) => {
  try {
    const opt = {method: args.method || 'GET', credentials: 'include', headers: {}};
    if (args.body !== undefined && args.body !== null) {
      opt.headers['Content-Type'] = 'application/json';
      opt.body = JSON.stringify(args.body);
    }
    return fetch(args.url, opt).then(async (r) => {
      let text = '';
      try { text = await r.text(); } catch (e) {}
      let json = null;
      try { json = JSON.parse(text); } catch (e) {}
      return {ok: r.ok, status: r.status, json: json, text: json ? '' : String(text || '').slice(0, 300)};
    }).catch((e) => ({ok: false, status: 0, error: String(e)}));
  } catch (e) {
    return Promise.resolve({ok: false, status: 0, error: String(e)});
  }
}"""

# 只读取题型标签和面板状态，不读取答案或触发页面操作。
EXAM_PANEL_JS = r"""() => {
  const text = (document.body?.innerText || '').replace(/\s+/g,'');
  const kinds = [...new Set(Array.from(text.matchAll(/[【\[](单选题|多选题|判断题)[】\]]/g), m => m[1]))];
  if (kinds.length) return kinds.join('、');
  return text.includes('标准化测试') ? '仅标题' : '';
}"""

COURSEWARE_JS = r"""() => {
  const visible = e => e.getClientRects().length && getComputedStyle(e).visibility === 'visible';
  const root = [...document.querySelectorAll('[data-courseware],.courseware,.document-viewer,.activity-content,.session-content,main,[role=main]')].find(visible);
  if (document.hidden) return null;
  const text = document.body?.innerText || '';
  if (/下载列表/.test(text) && /\.(rar|zip|7z)(?:\s|$)/i.test(text)) return 'archive';
  if (!root || [...document.querySelectorAll('[role=dialog],.el-dialog,.ant-modal')].some(visible)) return null;
  const inside = e => visible(e) && !e.closest('aside,nav,header,footer,[role=navigation],[class*=resource],[class*=material],[class*=download],[class*=sidebar],[class*=catalog]');
  if ([...root.querySelectorAll('iframe,embed,object,canvas,.pdfViewer')].some(inside)) return 'reading';
  const entries = [...root.querySelectorAll('button,a,[role=button],[data-file-name],.file-name')].filter(inside);
  const label = e => (e.innerText || e.getAttribute('aria-label') || e.title || '').trim();
  const files = entries.filter(e => /\.(pdf|pptx?|docx?)$/i.test(label(e)));
  const buttons = entries.filter(e => /^(在线预览|预览课件|打开课件|在线阅读|课件预览|预览)$/.test(label(e)));
  if (!buttons.length && !files.length) return null;
  const b = buttons[0];
  if (buttons.length !== 1 || files.length > 1 || !b.matches('button,[role=button]') ||
      b.closest('a,form,[download],[disabled],[aria-disabled=true],[data-download]') ||
      /资料|下载/.test(b.title || '') || /资料区|课程资料|拓展资源/.test(root.innerText)) return 'manual';
  b.click();
  return 'opened';
}"""

class PopupState(Enum):
    UNKNOWN = 'unknown'
    PRESENT = 'present'
    ABSENT = 'absent'


def popup_state(snapshot):
    """仅描述页面，不代表答题或活动结果。"""
    flag = snapshot.get('question') if isinstance(snapshot, dict) else None
    if flag is True:
        return PopupState.PRESENT
    if flag is False and not snapshot.get('questionLoading'):
        return PopupState.ABSENT
    return PopupState.UNKNOWN


def same_activity(url, expected):
    try:
        parsed = urlparse(url or '')
        return f'{parsed.scheme}://{parsed.netloc}{parsed.path.rstrip("/")}' == expected
    except (ValueError, TypeError, AttributeError):
        return False


_ACTIVE_QUESTION_JS = r"""() => {
  const visible = el => el.getClientRects().length > 0 &&
    getComputedStyle(el).visibility === 'visible' && !el.closest('[hidden],[aria-hidden=true]') &&
    (!el.checkVisibility || el.checkVisibility({opacityProperty:true,visibilityProperty:true}));
  const root = Array.from(document.querySelectorAll('app-learning-video-question')).find(visible);
  if (!root) return null;
  const options = root.querySelectorAll('ul > li label,ul > li .ant-radio-wrapper,ul > li .ant-checkbox-wrapper');
  return [...options].some(el => visible(el) && el.querySelector('input[type=radio],input[type=checkbox]')) ? root : null;
}"""

PAGE_STATE_JS = r"""() => {
  const vis = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    const s = getComputedStyle(el);
    return !(s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity || '1') === 0);
  };
  const txt = (el) => ((el && el.innerText) || '').replace(/\s+/g, ' ').trim();
  const vids = Array.from(document.querySelectorAll('video'));
  let v = null, best = -1;
  for (const x of vids) {
    const r = x.getBoundingClientRect();
    const a = Math.max(1, r.width * r.height);
    if (a > best) { best = a; v = x; }
  }
  let vs = null;
  if (v) {
    const d = Number(v.duration);
    vs = {
      paused: !!v.paused, ended: !!v.ended,
      t: Number(v.currentTime || 0), d: isFinite(d) ? d : 0,
      rs: Number(v.readyState || 0), muted: !!v.muted, rate: Number(v.playbackRate || 1),
      src: String(v.currentSrc || v.src || '').slice(0, 120)
    };
  }
  const question = !!(""" + _ACTIVE_QUESTION_JS + r""")();
  let videoError = 0;
  if (v && v.error && v.error.code) videoError = Number(v.error.code) || 0;
  if (!videoError) {
    const ve = document.querySelector('.prism-error,.video-error,[class*="prism-error"]');
    if (ve && vis(ve)) {
      const mm = txt(ve).match(/Error Code\s*[:：]\s*(\d+)/i);
      videoError = mm ? Number(mm[1]) : 4;
    }
  }
  const panes = Array.from(document.querySelectorAll('.ant-modal, .cdk-overlay-pane')).filter(vis);
  const modals = [];
  let errModal = '';
  for (const p of panes) {
    const t = txt(p).slice(0, 180);
    if (!t) continue;
    modals.push(t);
    if (/多个窗口|同一活动.{0,40}窗口/.test(t)) { errModal = t; break; }
    if (!errModal && /出错了|尚未完成学习进度|(?:记录|保存)学习进度失败|网络不稳定|请刷新/.test(t)) errModal = t;
  }
  const bodyText = document.body ? (document.body.innerText || '') : '';
  const clocks = Array.from(document.querySelectorAll('.count-down')).filter(vis);
  const badge = clocks.length === 1 ? txt(clocks[0]) : '';
  const pattern = /剩余(?:学习)?(?:时长|时间|学时)\s*[:：]?\s*(?:(\d{1,3})[:：])?(\d{1,3})[:：]([0-5]\d)(?!\d)/;
  const m = bodyText.match(pattern);
  const clock = badge.match(pattern);
  return {
    badgeRemaining: clock ? Number(clock[1] || 0) * 3600 + Number(clock[2]) * 60 + Number(clock[3]) : null,
    badgeDone: badge.includes('已完成') && !badge.includes('未完成') && !clock,
    replay: [...document.querySelectorAll('button[title="重播"],button[aria-label="重播"]')].some(vis),
    remaining: m ? Number(m[1] || 0) * 3600 + Number(m[2]) * 60 + Number(m[3]) : null,
    hidden: document.hidden, url: location.href, title: document.title,
    hasVideo: !!v, video: vs,
    readerReady: Array.from(document.querySelectorAll('app-learning-doc,app-learning-document,.document-viewer,.pdfViewer,.activity-content,.session-content,main,[role=main]')).some(root =>
      vis(root) && !root.closest('aside,nav,[class*=sidebar],[class*=catalog]') &&
      !root.querySelector('[aria-busy=true],.ant-spin-spinning') &&
      ([...root.querySelectorAll('iframe,embed,object,canvas,.pdfViewer')].some(e => vis(e) && !e.closest('aside,nav,[class*=sidebar],[class*=catalog]') &&
        (e.tagName !== 'IFRAME' || (e.getAttribute('src') && e.getAttribute('src') !== 'about:blank'))) ||
       (root.matches('app-learning-doc,app-learning-document,.document-viewer') && txt(root).length > 0 && !/加载中|加载失败|文档转换中/.test(txt(root))))),
    learnButton: Array.from(document.querySelectorAll('button,a,[role="button"],.ant-btn')).some(e => vis(e) && txt(e) === '点击学习'),
    questionLoading: !question && Array.from(document.querySelectorAll('app-learning-video-question')).some(e => vis(e) && !e.closest('[hidden],[aria-hidden=true]') && !!e.querySelector('label,input,.ant-spin')),
    question: question, modals: modals.slice(0, 4), errModal: errModal,
    videoError: videoError,
    timeMismatch: /学习时间和实际经过时间不符|请不要向后拖动视频/.test(bodyText),
    bodyLen: bodyText.length,
    doneHint: /已达到该活动的学习完成标准|该活动的学习已完成/.test(bodyText),
    loginHint: /立即登录|扫码登录|手机号登录|账号登录/.test(bodyText) && /登录/.test(document.title || '')
  };
}"""

CLICK_LEARN_JS = r"""expected => {
  if (document.hidden || location.origin + location.pathname.replace(/\/$/, '') !== expected) return false;
  const visible = e => e.checkVisibility({opacityProperty:true, visibilityProperty:true}) && e.getBoundingClientRect().width > 0;
  const buttons = [...document.querySelectorAll('button,a,[role="button"],.ant-btn')].filter(e =>
    visible(e) && e.innerText.trim() === '点击学习' && !e.disabled && e.getAttribute('aria-disabled') !== 'true');
  if (buttons.length !== 1) return false;
  const b = buttons[0], box = b.closest('.ant-modal,.cdk-overlay-pane,[role="dialog"],.vjs-modal-dialog');
  if (!box || b.closest('form') || b.target === '_blank' || (b.href && b.href !== location.href)) return false;
  if (/验证|签到|本人|在场|人脸|监考|考试|答题|登录|签退|打卡|确认身份/.test(box.innerText)) return false;
  const r = b.getBoundingClientRect();
  if (!b.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2))) return false;
  b.click();
  return true;
}"""

# 仅处理普通断点续播；操作前再次核对弹窗全文，避免误点切换后的提示。
RESUME_VIDEO_JS = r"""() => {
  const visible = e => e.getClientRects().length && getComputedStyle(e).visibility === 'visible' && getComputedStyle(e).opacity !== '0';
  const text = e => e.innerText.replace(/\s+/g, '');
  const videos = [...document.querySelectorAll('video')].filter(visible);
  if (document.hidden || videos.length !== 1 || !videos[0].paused || videos[0].ended ||
      [...document.querySelectorAll('app-learning-video-question')].some(visible)) return false;
  const panes = [...document.querySelectorAll('.ant-modal,.cdk-overlay-pane,[role="dialog"]')].filter(visible);
  const roots = panes.filter(e => !panes.some(p => p !== e && p.contains(e)));
  if (roots.length !== 1 || !/^(?:提示)?上次(?:播放|观看)到[:：]?(?:\d{1,3}:)?\d{1,3}:[0-5]\d[，,。]?是否继续(?:播放|观看)[？?]?(?:取消|从头播放)?继续(?:播放|观看)?(?:取消|从头播放)?$/.test(text(roots[0]))) return false;
  const buttons = [...roots[0].querySelectorAll('button,[role="button"]')].filter(e => visible(e) && !e.disabled && e.getAttribute('aria-disabled') !== 'true' && /^继续(?:播放|观看)?$/.test(text(e)));
  if (buttons.length !== 1) return false;
  buttons[0].click();
  return true;
}"""

VIDEO_DRIVE_JS = r"""(args) => {
  const vids = Array.from(document.querySelectorAll('video'));
  if (!vids.length) return {ok: false, reason: 'no_video'};
  let v = null, best = -1;
  for (const x of vids) {
    const r = x.getBoundingClientRect();
    const a = Math.max(1, r.width * r.height);
    if (a > best) { best = a; v = x; }
  }
  if (!v) return {ok: false, reason: 'no_video'};
  let changed = false;
  if (args.mute && !v.muted) {
    try { v.muted = true; changed = true; } catch (e) {}
  }
  const rate = Number(args.rate || 1);
  if (rate > 0 && Math.abs((v.playbackRate || 1) - rate) > 0.01) {
    try { v.playbackRate = rate; changed = true; } catch (e) {}
  }
  const blocked = [...document.querySelectorAll('.ant-modal,app-learning-video-question,[role=dialog]')].some(e => e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden');
  if (!document.hidden && v.paused && !v.ended && !blocked) {
    try { v.play().catch(() => {}); } catch (e) {}
  }
  return {ok: true, changed: changed};
}"""

ANSWER_VIDEO_QUESTION_JS = r"""(args) => {
  const root = document.querySelector('app-learning-video-question');
  if (!root) return {ok: false, reason: 'no_question'};
  const items = Array.from(root.querySelectorAll('ul > li'));
  const answers = args.answers || [];
  let clicked = 0;
  items.forEach((li, qi) => {
    let labels = Array.from(li.querySelectorAll('label')).filter(l => {
      const p = l.parentElement && l.parentElement.closest ? l.parentElement.closest('label') : null;
      return !p;
    });
    if (!labels.length) labels = Array.from(li.querySelectorAll('.ant-radio-wrapper, .ant-checkbox-wrapper'));
    const want = (answers[qi] || []).map(Number).filter(i => i >= 0 && i < labels.length);
    labels.forEach((lab, oi) => {
      const inp = lab.querySelector("input[type='radio'], input[type='checkbox']");
      const checked = inp ? !!inp.checked : lab.classList.contains('ant-checkbox-checked') || lab.classList.contains('ant-radio-checked');
      const wanted = want.includes(oi);
      if (wanted && !checked) { try { (inp || lab).click(); clicked++; } catch (e) {} }
      if (!wanted && checked) { try { (inp || lab).click(); } catch (e) {} }
    });
  });
  const btns = Array.from(root.querySelectorAll('button'));
  const submit = btns.find(b => (b.innerText || '').replace(/\s+/g, '').includes('提交'));
  if (submit) { try { submit.click(); } catch (e) {} }
  return {ok: true, questions: items.length, clicked: clicked, submitted: !!submit};
}"""


# ---------- 试卷页面 DOM 兜底：接口没给题目时，从页面读题、点选项、提交 ----------
_DOM_EXAM_FN = r"""
  const __vis = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    const s = getComputedStyle(el);
    return !(s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity || '1') === 0);
  };
  const __clean = (s) => String(s || '').replace(/\s+/g, ' ').trim();
  const __root = () => {
    const r = document.querySelector('app-learning-test');
    return (r && __vis(r)) ? r : document.body;
  };
  const __groups = (root) => {
    const inps = Array.from(root.querySelectorAll("input[type='radio'], input[type='checkbox']"));
    const labs = [];
    for (const inp of inps) {
      const lab = inp.closest('label') || inp.closest('.ant-radio-wrapper, .ant-checkbox-wrapper') || inp.parentElement;
      if (lab && __vis(lab) && !labs.includes(lab)) labs.push(lab);
    }
    if (labs.length < 2) return [];
    const out = [];
    const used = new Set();
    const named = inps.length > 0 && inps.every(x => x.name && String(x.name).trim());
    if (named) {
      const names = [];
      for (const inp of inps) {
        const nm = String(inp.name);
        if (!names.includes(nm)) names.push(nm);
      }
      for (const nm of names) {
        const gs = labs.filter(l => {
          const i = l.querySelector("input[type='radio'], input[type='checkbox']");
          return i && String(i.name) === nm;
        });
        if (gs.length >= 2) { gs.forEach(l => used.add(l)); out.push(gs); }
      }
    }
    for (const lab of labs) {
      if (used.has(lab)) continue;
      let holder = lab.parentElement;
      let guard = 0;
      while (holder && holder !== root && guard < 6) {
        const cnt = labs.filter(x => holder.contains(x)).length;
        if (cnt >= 2) break;
        holder = holder.parentElement; guard++;
      }
      if (!holder) holder = root;
      const gs = labs.filter(x => holder.contains(x) && !used.has(x));
      gs.forEach(l => used.add(l));
      if (gs.length >= 2) out.push(gs);
    }
    return out.map(gs => {
      const items = gs.map(l => ({lab: l, inp: l.querySelector("input[type='radio'], input[type='checkbox']") || l.querySelector('input')}));
      let holder = gs[0].parentElement || root;
      try {
        const li = gs[0].closest ? gs[0].closest('li') : null;
        if (li && li !== root && li.contains(gs[0]) && gs.every(l => li.contains(l))) holder = li;
      } catch (e) {}
      let stem = __clean(holder.innerText || '');
      for (const s of Array.from(holder.querySelectorAll('strong'))) {
        if (gs.some(l => l.contains(s))) continue;
        const t = __clean(s.innerText || '');
        if (t && t.length <= 30 && /【|题|单选|多选|判断|填空/.test(t)) stem = stem.replace(t, ' ');
      }
      for (const l of gs) {
        const t = __clean(l.innerText || '');
        if (t) stem = stem.replace(t, ' ');
      }
      stem = __clean(stem).replace(/^第?\s*\d+\s*[题\.、．\)）]\s*/, '');
      stem = __clean(stem.replace(/【正确答案】[\s\S]*$/, '')).slice(0, 300);
      const multi = items.some(x => x.inp && String(x.inp.type).toLowerCase() === 'checkbox');
      return {stem: stem, multi: multi, items: items};
    });
  };
  const __optText = (lab) => {
    let t = __clean(lab.innerText || '');
    t = t.replace(/^[A-Ha-h]\s*[\.、．:：\)）]\s*/, '');
    t = t.replace(/^[A-Ha-h]\s+/, '');
    return t.slice(0, 200);
  };
"""

DOM_EXAM_JS = "() => {\n" + _DOM_EXAM_FN + r"""
  const root = __root();
  const gs = __groups(root);
  return gs.map(g => ({
    text: g.stem,
    multi: g.multi,
    options: g.items.map(it => ({text: __optText(it.lab)}))
  }));
}"""

DOM_ANSWER_EXAM_JS = "(args) => {\n" + _DOM_EXAM_FN + r"""
  const root = __root();
  const gs = __groups(root);
  if (!gs.length) return {ok: false, reason: 'no_groups'};
  const ans = args.answers || [];
  let clicked = 0;
  gs.forEach((g, gi) => {
    const want = (ans[gi] || []).map(Number);
    g.items.forEach((it, oi) => {
      const inp = it.inp, lab = it.lab;
      const checked = inp ? !!inp.checked : false;
      const wanted = want.includes(oi);
      if (wanted && !checked) { try { (inp && __vis(inp)) ? inp.click() : lab.click(); clicked++; } catch (e) {} }
      if (!wanted && checked) { try { (inp && __vis(inp)) ? inp.click() : lab.click(); } catch (e) {} }
    });
  });
  const btns = Array.from(root.querySelectorAll('button, .ant-btn, [role="button"], a')).filter(__vis);
  const submit = btns.find(b => /交卷|提交答案|提交试卷|提交|完成答题|确定/.test(__clean(b.innerText)));
  if (submit) { try { submit.click(); } catch (e) {} }
  return {ok: true, groups: gs.length, clicked: clicked, submitted: !!submit,
          button: submit ? __clean(submit.innerText).slice(0, 12) : ''};
}"""

CONFIRM_EXAM_JS = r"""() => {
  const vis = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    const s = getComputedStyle(el);
    return !(s.display === 'none' || s.visibility === 'hidden');
  };
  const clean = (s) => String(s || '').replace(/\s+/g, ' ').trim();
  const panes = Array.from(document.querySelectorAll('.ant-modal, .ant-modal-confirm, .el-message-box, [role="dialog"], .modal')).filter(vis);
  for (const p of panes) {
    const b = Array.from(p.querySelectorAll('button')).find(x => /确定|确认|提交|交卷|是/.test(clean(x.innerText)));
    if (b) { try { b.click(); } catch (e) {} return {clicked: true, text: clean(b.innerText).slice(0, 12)}; }
  }
  return {clicked: false};
}"""

DOM_RETAKE_JS = r"""() => {
  const vis = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    const s = getComputedStyle(el);
    return !(s.display === 'none' || s.visibility === 'hidden');
  };
  const clean = (s) => String(s || '').replace(/\s+/g, ' ').trim();
  const btns = Array.from(document.querySelectorAll('button, .ant-btn, [role="button"], a')).filter(vis);
  const b = btns.find(x => /重新答题|再答一次|重做|重考|重新测试/.test(clean(x.innerText)));
  if (b) { try { b.click(); } catch (e) {} return {clicked: true, text: clean(b.innerText).slice(0, 12)}; }
  return {clicked: false};
}"""


# ---------- 章节测试题（DOM 解析 / 题库 / 猜测 / 交卷后学习正确答案），借鉴 exe quizFlow ----------
_DOM_QUIZ_FN = r"""
  const __qvis = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    const s = getComputedStyle(el);
    return !(s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity || '1') === 0);
  };
  const __qclean = (s) => String(s || '').replace(/\s+/g, ' ').trim();
  const __wrapSel = '.ant-radio-wrapper, .ant-checkbox-wrapper, label.ant-radio-wrapper, label.ant-checkbox-wrapper';
  const __quizNodes = () => {
    const map = new Map();
    for (const w of document.querySelectorAll(__wrapSel)) {
      if (!__qvis(w)) continue;
      const host = w.closest('li') || w.closest('[class*=question],[class*=subject],[class*=exam]') || (w.parentElement && w.parentElement.parentElement);
      if (!host) continue;
      if (!map.has(host)) map.set(host, []);
      map.get(host).push(w);
    }
    return [...map.entries()].filter(([, ws]) => ws.length >= 2).map(([host, ws]) => ({host, ws}));
  };
  const __quizStem = (host, ws) => {
    let head = '';
    const strong = host.querySelector('strong');
    if (strong) head = __qclean(strong.innerText || '');
    let body = '';
    try {
      const clone = host.cloneNode(true);
      clone.querySelectorAll(__wrapSel).forEach((n) => n.remove());
      body = (clone.textContent || '')
        .replace(/\s+/g, ' ')
        .replace(/【正确答案】\s*[:：]?[\sA-H,，、]*/g, ' ')
        .replace(/【(?:单选|多选|判断|不定项)(?:选择)?题?】/g, ' ')
        .replace(/^\s*\d+\s*[、.．]\s*/, ' ')
        .trim();
    } catch (e) { body = ''; }
    if (!body) {
      const lines = (host.innerText || '').split('\n').map((s) => __qclean(s)).filter(Boolean)
        .filter((l) => !ws.some((w) => (w.innerText || '').indexOf(l) >= 0));
      body = lines.join(' ');
    }
    return {head, stem: body.slice(0, 200)};
  };
"""

DOM_QUIZ_PARSE_JS = "() => {\n" + _DOM_QUIZ_FN + r"""
  return __quizNodes().map(({host, ws}, i) => {
    const {head, stem} = __quizStem(host, ws);
    const multi = /多选|不定项/.test(head) || ws[0].classList.contains('ant-checkbox-wrapper');
    const opts = ws.map((w, k) => {
      const raw = __qclean(w.innerText || '');
      const m = raw.match(/^([A-Ha-h])\s/);
      return {letter: m ? m[1].toUpperCase() : String.fromCharCode(65 + k), label: (m ? raw.slice(1) : raw).trim().slice(0, 120)};
    });
    return {i: i, head: head, stem: stem, multi: multi, opts: opts};
  }).filter((q) => q.opts.length);
}"""

DOM_QUIZ_APPLY_JS = "() => {\n" + _DOM_QUIZ_FN + r"""
  const root = document.querySelector('app-learning-test');
  const scope = (root && __qvis(root)) ? root : document.body;
  const nodes = __quizNodes();
  const want = args.answers || [];
  let clicked = 0;
  nodes.forEach(({host, ws}, qi) => {
    const letters = new Set((want[qi] || []).map(x => String(x).toUpperCase()));
    ws.forEach((w, oi) => {
      const raw = __qclean(w.innerText || '');
      const m = raw.match(/^([A-Ha-h])\s/);
      const letter = m ? m[1].toUpperCase() : String.fromCharCode(65 + oi);
      const inp = w.querySelector('input');
      const checked = !!(inp && inp.checked) || w.classList.contains('ant-checkbox-checked') || w.classList.contains('ant-radio-checked');
      if (letters.has(letter) !== checked) {
        try { (inp || w).click(); clicked++; } catch (e) { try { w.click(); } catch (e2) {} }
      }
    });
  });
  const btns = Array.from(scope.querySelectorAll('button,.ant-btn,[role="button"],a')).filter(__qvis);
  const submit = btns.find(b => /交卷|提交答案|提交试卷|提交|完成答题/.test(__qclean(b.innerText)));
  if (submit) { try { submit.click(); } catch (e) {} }
  return {ok: true, groups: nodes.length, clicked: clicked, submitted: !!submit,
          button: submit ? __qclean(submit.innerText).slice(0, 12) : ''};
}"""

DOM_QUIZ_HARVEST_JS = "() => {\n" + _DOM_QUIZ_FN + r"""
  const out = [];
  const nodes = __quizNodes();
  nodes.forEach(({host, ws}) => {
    const {head, stem} = __quizStem(host, ws);
    const t = (host.innerText || '').replace(/\s+/g, ' ');
    const m = t.match(/【正确答案】\s*[:：]?\s*([A-H](?:\s*[,，、]\s*[A-H])*)/i);
    const letters = m ? (m[1].toUpperCase().match(/[A-H]/g) || []) : [];
    const optTexts = ws.map((w) => {
      const raw = __qclean(w.innerText || '');
      const mm = raw.match(/^([A-Ha-h])\s/);
      return (mm ? raw.slice(1) : raw).trim().slice(0, 120);
    });
    out.push({stem: stem, head: head, letters: letters, optTexts: optTexts});
  });
  if (out.some(x => x.letters.length)) return out;
  const all = Array.from(document.querySelectorAll('*')).filter(e => e.children.length === 0 && /【正确答案】/.test(e.innerText || ''));
  all.forEach((e, i) => {
    const m = ((e.parentElement || {}).innerText || '').match(/【正确答案】\s*[:：]?\s*([A-H](?:\s*[,，、]\s*[A-H])*)/i);
    if (m) out.push({stem: '', head: '', letters: m[1].toUpperCase().match(/[A-H]/g) || [], optTexts: []});
  });
  return out;
}"""


# ---------- 平台弹窗处理：多窗口冲突刷新 / 学习时间不符关闭 / 404 自愈 ----------
CONFLICT_REFRESH_JS = r"""() => {
  const vis = (el) => { if (!el) return false; const r = el.getBoundingClientRect(); return r.width > 2 && r.height > 2; };
  const clean = (s) => String(s || '').replace(/\s+/g, ' ').trim();
  const btns = Array.from(document.querySelectorAll('button,a,.ant-btn,[role="button"]')).filter(vis);
  let b = btns.find(x => /点\s*击\s*刷\s*新|立即刷新|刷新页面/.test(clean(x.innerText)));
  if (!b) {
    const leaf = Array.from(document.querySelectorAll('body *')).find(e => e.children.length === 0 && /^(点\s*击\s*刷\s*新|立即刷新|刷新页面)$/.test(clean(e.innerText)));
    if (leaf) b = leaf.closest('button,a,[role="button"],[class*=btn]') || leaf;
  }
  if (b) { try { b.click(); return true; } catch (e) {} }
  return false;
}"""

MISMATCH_CLOSE_JS = r"""() => {
  const vis = (el) => { if (!el) return false; const r = el.getBoundingClientRect(); const s = getComputedStyle(el); return r.width > 4 && r.height > 4 && s.display !== 'none' && s.visibility !== 'hidden' && s.opacity !== '0'; };
  const clean = (s) => String(s || '').replace(/\s+/g, ' ').trim();
  const panes = Array.from(document.querySelectorAll('.ant-modal,.ant-modal-wrap,.ant-modal-content,[class*=modal],[class*=dialog],nz-modal-container')).filter(vis);
  for (const p of panes) {
    if (!/学习时间和实际经过时间不符|请不要向后拖动视频/.test(p.innerText || '')) continue;
    const b = Array.from(p.querySelectorAll('button,a,.ant-btn,[role="button"]')).find(x => vis(x) && /关\s*闭|确\s*定|知\s*道\s*了|取\s*消/.test(clean(x.innerText)));
    if (b) { try { b.click(); } catch (e) {} return {closed: true, text: clean(p.innerText).slice(0, 80)}; }
    return {closed: false, text: clean(p.innerText).slice(0, 80)};
  }
  return {closed: false, text: ''};
}"""


# ---------- 课程评价（5 星 + 评语 10~100 字 + 提交验证），借鉴 exe tryEvaluate ----------
EVAL_OPEN_JS = r"""() => {
  const vis = (el) => { if (!el) return false; const r = el.getBoundingClientRect(); return r.width > 2 && r.height > 2; };
  const clean = (s) => String(s || '').replace(/\s+/g, ' ').trim();
  const findModal = () => Array.from(document.querySelectorAll('.ant-modal')).find(m => vis(m) && /点评|我要评价|评分/.test(m.innerText || '')) || null;
  if (findModal()) return {modal: true, clicked: false, entry: true};
  const all = Array.from(document.querySelectorAll('.menu-item, .ant-menu-item, button, a, span')).filter(vis);
  let entry = all.find(x => clean(x.innerText) === '评价');
  if (!entry) entry = all.find(x => /^(评价|去评价|课程评价|立即评价)$/.test(clean(x.innerText)));
  if (!entry) return {modal: false, clicked: false, entry: false};
  try { entry.click(); } catch (e) {}
  return {modal: false, clicked: true, entry: true};
}"""

EVAL_STATE_JS = r"""() => {
  const vis = (el) => { if (!el) return false; const r = el.getBoundingClientRect(); return r.width > 2 && r.height > 2; };
  const clean = (s) => String(s || '').replace(/\s+/g, ' ').trim();
  const modal = Array.from(document.querySelectorAll('.ant-modal')).find(m => vis(m) && /点评|我要评价|评分/.test(m.innerText || ''));
  if (!modal) return {modal: false};
  const stars = modal.querySelectorAll('ul.ant-rate > li.ant-rate-star-full').length;
  const lis = modal.querySelectorAll('ul.ant-rate > li');
  const bs = Array.from(modal.querySelectorAll('button')).filter(b => /^(提交|提交评价|发表|发表评价)$/.test(clean(b.innerText)));
  const sub = bs.find(b => /ant-btn-primary/.test(b.className)) || bs[0] || null;
  return {modal: true, stars: stars, starCount: lis.length, hasTextarea: !!modal.querySelector('textarea'),
          hasSubmit: !!sub, disabled: sub ? !!sub.disabled : true,
          success: /成功|已评价|感谢/.test(modal.innerText || '')};
}"""

EVAL_RATE_JS = r"""(args) => {
  const vis = (el) => { if (!el) return false; const r = el.getBoundingClientRect(); return r.width > 2 && r.height > 2; };
  const modal = Array.from(document.querySelectorAll('.ant-modal')).find(m => vis(m) && /点评|我要评价|评分/.test(m.innerText || ''));
  if (!modal) return {ok: false, stars: 0};
  const n = args.n || 5;
  const lis = Array.from(modal.querySelectorAll('ul.ant-rate > li'));
  if (!lis.length) return {ok: false, stars: 0};
  const li = lis[Math.min(n, lis.length) - 1];
  const target = li.querySelector('.ant-rate-star-second') || li;
  try {
    const r = target.getBoundingClientRect();
    const x = r.left + Math.max(2, r.width * 0.75), y = r.top + r.height / 2;
    const opt = {bubbles: true, cancelable: true, view: window, clientX: x, clientY: y, button: 0};
    target.dispatchEvent(new PointerEvent('pointerover', opt));
    target.dispatchEvent(new MouseEvent('mouseover', opt));
    target.dispatchEvent(new PointerEvent('pointerdown', opt));
    target.dispatchEvent(new MouseEvent('mousedown', opt));
    target.dispatchEvent(new PointerEvent('pointerup', opt));
    target.dispatchEvent(new MouseEvent('mouseup', opt));
    target.dispatchEvent(new MouseEvent('click', opt));
  } catch (e) {}
  let full = modal.querySelectorAll('ul.ant-rate > li.ant-rate-star-full').length;
  if (full < n) { try { target.click(); } catch (e) {} }
  full = modal.querySelectorAll('ul.ant-rate > li.ant-rate-star-full').length;
  return {ok: true, stars: full};
}"""

EVAL_FILL_JS = r"""(args) => {
  const vis = (el) => { if (!el) return false; const r = el.getBoundingClientRect(); return r.width > 2 && r.height > 2; };
  const modal = Array.from(document.querySelectorAll('.ant-modal')).find(m => vis(m) && /点评|我要评价|评分/.test(m.innerText || ''));
  if (!modal) return {ok: false, reason: 'no_modal'};
  const ta = modal.querySelector('textarea');
  if (!ta) return {ok: false, reason: 'no_textarea'};
  const text = String(args.text || '');
  try {
    const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value').set;
    setter.call(ta, text);
  } catch (e) { ta.value = text; }
  ta.dispatchEvent(new Event('input', {bubbles: true}));
  ta.dispatchEvent(new Event('change', {bubbles: true}));
  return {ok: true, length: Array.from(text).length};
}"""

EVAL_SUBMIT_JS = r"""() => {
  const vis = (el) => { if (!el) return false; const r = el.getBoundingClientRect(); return r.width > 2 && r.height > 2; };
  const clean = (s) => String(s || '').replace(/\s+/g, ' ').trim();
  const modal = Array.from(document.querySelectorAll('.ant-modal')).find(m => vis(m) && /点评|我要评价|评分/.test(m.innerText || ''));
  if (!modal) return {ok: false, reason: 'no_modal'};
  const bs = Array.from(modal.querySelectorAll('button')).filter(b => /^(提交|提交评价|发表|发表评价)$/.test(clean(b.innerText)));
  const sub = bs.find(b => /ant-btn-primary/.test(b.className)) || bs[0];
  if (!sub) return {ok: false, reason: 'no_button'};
  if (sub.disabled) return {ok: false, reason: 'disabled'};
  try { sub.click(); return {ok: true}; } catch (e) { return {ok: false, reason: 'click_fail'}; }
}"""

EVAL_TIP_JS = r"""() => {
  const clean = (s) => String(s || '').replace(/\s+/g, ' ').trim();
  return Array.from(document.querySelectorAll('.ant-message-notice-content, .ant-message span, .ant-notification-notice-message'))
    .map(e => clean(e.innerText)).filter(Boolean).join(' / ').slice(0, 120);
}"""


# ---------- 平台登录态（localStorage.user / JWT），借鉴 exe readPlatformUser ----------
PLATFORM_USER_JS = r"""() => {
  try {
    let u = null;
    try { u = JSON.parse(localStorage.getItem('user') || 'null'); } catch (e) {}
    const tok = localStorage.getItem('qlt_token') || '';
    let exp = 0;
    if (tok && tok.split('.').length >= 2) {
      try {
        const p = JSON.parse(decodeURIComponent(escape(atob(tok.split('.')[1].replace(/-/g, '+').replace(/_/g, '/')))));
        exp = Number(p.exp || 0) * (p.exp > 1e12 ? 1 : 1000);
      } catch (e) {}
    }
    if (!u || typeof u !== 'object') return {ok: false, token: !!tok, expired: !!(exp && exp < Date.now())};
    return {ok: true, id: String(u.id || u.userId || ''), name: String(u.name || u.realName || u.nickName || u.loginName || ''),
            loginName: String(u.loginName || ''), phone: String(u.phone || ''),
            token: !!tok, expired: !!(exp && exp < Date.now())};
  } catch (e) { return {ok: false, token: false, expired: false}; }
}"""


# ============================================================
# 专用适配
# ============================================================
class QlteacherSite:
    def __init__(self, url: str, rules: dict = None):
        self.url = (url or "").strip()
        self.rules = rules or {}
        self._rules_ql = dict((self.rules.get("qlteacher") or {}))
        self.cfg = dict(DEFAULT_CFG)
        self.cfg.update(self._rules_ql)
        self.project_id = parse_project_id(self.url)
        self._player_origin = "https://player.qlteacher.com"
        self._stall_rounds = 0
        self._fetch_fail = 0
        self._video_clicked = {}
        self._lesson_fail = {}
        self._proj = {}            # {"total": 项目课程总数, "done": 已完成课程数}
        self._lesson_ctx = {}      # 当前课程/活动进度上下文（界面进度条）
        self._pending_manual_items = {}
        self._today = {"acts": 0, "courses": 0}
        self._v_fail_streak = 0
        self._conflict_n = {}
        self._platform_uid = None
        self._eval_done = set()
        self._mismatch_at = 0.0
        self._pending_eval = set()
        self._activity_cache = {}      # (token, aid) -> 首次活动详情响应体（bytes）
        self._guard_routes = set()     # 已挂载详情去重路由的 context id

    # ---------------- 借鉴 exe 的持久状态：坏课/坏节/题库/登录账号 ----------------
    def _ql_state(self, eng) -> dict:
        try:
            st = eng.store.data.get("ql_state")
            if isinstance(st, dict):
                return st
        except Exception:
            pass
        return {}

    def _save_ql(self, eng, **kw):
        try:
            st = dict(self._ql_state(eng))
            st.update(kw)
            cur = eng.store.data.get("status") or "running"
            eng.store.set_status(cur, ql_state=st)
        except Exception:
            pass

    def _bad_course_active(self, eng, lesson) -> bool:
        key = str(lesson.get("id") or lesson.get("name") or "")
        bad = (self._ql_state(eng).get("bad_courses") or {})
        ts = _num(bad.get(key), 0)
        return bool(ts and time.time() - ts < 3 * 86400)

    def _mark_bad_course(self, eng, lesson):
        key = str(lesson.get("id") or lesson.get("name") or "")
        if not key:
            return
        bad = dict(self._ql_state(eng).get("bad_courses") or {})
        bad[key] = time.time()
        # 清理超过 7 天的旧记录
        now = time.time()
        bad = {k: v for k, v in bad.items() if now - _num(v, 0) < 7 * 86400}
        self._save_ql(eng, bad_courses=bad)

    def _bad_section_active(self, eng, course, title) -> bool:
        key = f"{course}|{title}"
        bad = (self._ql_state(eng).get("bad_sections") or {})
        ts = _num(bad.get(key), 0)
        return bool(ts and time.time() - ts < 6 * 3600)

    def _mark_bad_section(self, eng, course, title):
        bad = dict(self._ql_state(eng).get("bad_sections") or {})
        bad[f"{course}|{title}"] = time.time()
        now = time.time()
        bad = {k: v for k, v in bad.items() if now - _num(v, 0) < 24 * 3600}
        self._save_ql(eng, bad_sections=bad)

    def _quiz_bank(self, eng) -> dict:
        bank = {k: dict(v) for k, v in QL_SEED_BANK.items()}
        try:
            raw = eng.store.data.get("ql_quiz_bank")
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if isinstance(v, dict) and str(v.get("q") or "").strip():
                        bank[k] = v
        except Exception:
            pass
        return bank

    def _quiz_bank_save(self, eng, bank):
        try:
            raw = {k: v for k, v in bank.items() if k not in QL_SEED_BANK and isinstance(v, dict)}
            cur = eng.store.data.get("status") or "running"
            eng.store.set_status(cur, ql_quiz_bank=raw)
        except Exception:
            pass

    def _count_once(self, lid, aid=None):
        day = time.strftime('%Y-%m-%d')
        if getattr(self, '_count_day', None) != day:
            self._count_day = day
            self._counted = {'courses': set(), 'acts': set()}
            self._today = {'courses': 0, 'acts': 0}
        kind = 'courses' if aid is None else 'acts'
        self._counted[kind].add((self.project_id, lid, aid))
        self._today[kind] = len(self._counted[kind])

    async def _read_platform_user(self, eng, page):
        try:
            return await eng._eval(page.main_frame, PLATFORM_USER_JS, default=None)
        except Exception:
            return None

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

    def _emit_progress(self, eng, sub_pct=None):
        """按「项目已完成课程数 + 当前课程内部活动进度」折算整体进度上报界面。
        当前课程进度 = (已完成活动数 + 当前活动进度) / 待学活动总数；
        项目整体进度 = (项目已完成课程数 + 当前课程进度) / 项目课程总数。

        整门课程完成后会立即把该课程计入 _proj['done']（见 _finish_lesson_progress），
        否则要等下一轮重新拉课程清单才更新，界面进度会长时间停住甚至回退。"""
        proj = self._proj if isinstance(getattr(self, "_proj", None), dict) else {}
        total_l = int(proj.get("total") or 0)
        base_done = int(proj.get("done") or 0)
        ctx = self._lesson_ctx if isinstance(getattr(self, "_lesson_ctx", None), dict) else {}
        total_a = int(ctx.get("total") or 0)
        done_a = int(ctx.get("done") or 0)
        sub = self._clamp_pct(sub_pct)
        course_frac = 0.0
        if total_a > 0:
            course_frac = min(1.0, (min(done_a, total_a) + sub / 100.0) / total_a)
        elif ctx.get("finished") is True:
            course_frac = 1.0
        if total_l > 0:
            overall = min(1.0, (base_done + course_frac) / total_l) * 100.0
        elif total_a > 0:
            overall = course_frac * 100.0
        else:
            return
        # 统计卡：总课程数量 / 已完成课程 / 剩余课程（测试题按已完成的题/测验计）
        try:
            if total_l > 0:
                eng.report_stats(total=total_l, course=min(base_done, total_l))
        except Exception:
            pass
        name = short(ctx.get("name") or "", 22)
        idx = int(ctx.get("idx") or 0)
        if total_a > 0 and name:
            if ctx.get("finished") is True:
                detail = f"当前课程《{name}》已完成（{min(done_a or total_a, total_a)}/{total_a} 个活动）"
            elif sub_pct is not None and done_a < total_a:
                detail = f"当前课程《{name}》活动 {max(1, min(idx, total_a))}/{total_a} · 进度 {int(sub)}%"
            elif done_a >= total_a:
                detail = f"当前课程《{name}》全部活动已学完，等待平台确认整课完成"
            else:
                detail = f"当前课程《{name}》· 已完成 {min(done_a, total_a)}/{total_a} 个活动"
        elif total_l > 0:
            detail = f"课程清单 · 已完成 {base_done}/{total_l} 门课程"
        else:
            detail = ""
        # 整门课程完成（finished=True）时即使还没跑完整个项目，也把这门课的 100% 计入进度。
        all_done = total_l > 0 and base_done >= total_l and (total_a == 0 or done_a >= total_a or ctx.get("finished") is True)
        self._report_progress(eng, overall, detail, done=all_done)

    def _finish_lesson_progress(self, eng, lid, name, done_a, total_a):
        """一门课程已确认完成：立即把它计入项目已完成课程数并上报，避免界面进度滞后/回退。

        外层 run() 一轮里会连续跑多门课，只有回到 while 顶部重新拉课程清单才会刷新
        _proj['done']；这里先用本地已确认结果推进，下一轮清单刷新时以平台数据为准（重复计入会被去重）。
        """
        try:
            key = str(lid or "")
            counted = getattr(self, "_proj_counted_ids", None)
            if not isinstance(counted, set):
                counted = set()
                self._proj_counted_ids = counted
            if key and key in counted:
                return
            if key:
                counted.add(key)
            proj = self._proj if isinstance(getattr(self, "_proj", None), dict) else {}
            total_l = int(proj.get("total") or 0)
            base_done = int(proj.get("done") or 0)
            if total_l > 0:
                self._proj = dict(proj, done=min(total_l, base_done + 1))
            if isinstance(getattr(self, "_lesson_ctx", None), dict):
                self._lesson_ctx["done"] = max(1, int(self._lesson_ctx.get("done") or 0), int(total_a or 0))
                self._lesson_ctx["finished"] = True
            self._emit_progress(eng, sub_pct=100.0)
        except Exception:
            pass

    # ---------------- 日志/状态小工具 ----------------
    @staticmethod
    def _log(eng, level, msg):
        try:
            eng.log(level, msg)
        except Exception:
            pass

    @staticmethod
    def _stop(eng) -> bool:
        try:
            return eng.stop_event.is_set()
        except Exception:
            return True

    def _opt(self, eng, setting_key: str, cfg_key: str, default=None):
        """取可调项：rules.json 里**显式改过**的 qlteacher 项优先，其次界面设置（settings），最后内置默认。

        rules.json 由程序自动生成时各字段与内置默认相同，视为“未改过”，此时以界面下拉框设置为准；
        若你手动把 rules.json 的 monitor / monitor_interval / exam_mode 改成其它值，则以 rules.json 为准（不用改代码）。
        """
        cfg_val = self.cfg.get(cfg_key, DEFAULT_CFG.get(cfg_key, default))
        # 旧版本生成的规则文件可能保留默认关闭值，不能覆盖用户在界面上的明确选择。
        if cfg_key in ('auto_eval', 'eval_text', 'exam_mode'):
            value = (getattr(eng, 'settings', None) or {}).get(setting_key)
            if value is not None:
                return value
        if cfg_key in self._rules_ql and cfg_val != DEFAULT_CFG.get(cfg_key):
            return cfg_val
        try:
            s = eng.settings
            if setting_key and setting_key in s and s.get(setting_key) is not None:
                return s.get(setting_key)
        except Exception:
            pass
        return cfg_val

    # ---------------- 页面/接口 ----------------
    @staticmethod
    def _host(url: str) -> str:
        try:
            return (urlparse(url or "").hostname or "").lower()
        except Exception:
            return ""

    def _on_site(self, url: str) -> bool:
        h = self._host(url)
        kws = [str(k).lower() for k in (self.cfg.get("url_keywords") or ["qlteacher.com"])]
        return any(k in h for k in kws)

    def _is_login_host(self, url: str) -> bool:
        h = self._host(url)
        if not h:
            return False
        if "qlteacher" in h:
            labels = h.split(".")
            if any(lbl in ("passport", "account", "sso", "login", "auth", "cas", "uc") for lbl in labels):
                return True
            if h.startswith("id."):
                return True
        return "/login" in (url or "").lower() and "qlteacher" in h

    async def _goto(self, eng, page, url: str):
        # 页面整体跳转/重载后必须重新获取活动详情：旧的 actToken 已被平台换发，
        # 若继续返回缓存里的旧响应，页面用旧令牌上报会被判「同一活动多窗口」。
        self._activity_cache.clear()
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            self._log(eng, "warn", f"页面打开较慢（继续等待）：{short(str(e), 80)}")
            if _is_net_error(e):
                await _eng_wait_network(eng, str(e))
        await eng._sleep(0.8)

    async def _api(self, eng, page, method: str, url: str, body=None):
        """在页面上下文里发同源请求（自动带登录 Cookie）。返回 (json|None, err_text)。"""
        try:
            frame = page.main_frame
        except Exception:
            return None, "no_frame"
        res = await eng._eval(frame, FETCH_JS, {"method": method, "url": url, "body": body}, default=None)
        if not isinstance(res, dict):
            return None, "no_response"
        j = res.get("json")
        if isinstance(j, dict):
            return j, ""
        return None, res.get("error") or res.get("text") or f"HTTP {res.get('status')}"

    def _api_code(self, j) -> int:
        try:
            return int((j or {}).get("code") or 0)
        except Exception:
            return 0

    async def _api_json(self, eng, page, method: str, url: str, body=None):
        j, err = await self._api(eng, page, method, url, body)
        if j is None:
            return None, err
        return j, ""

    # ---------------- 登录（手动） ----------------
    async def _ensure_login(self, eng, page) -> bool:
        """打开课程页并等待用户手动登录；不自动填写账号密码/验证码。

        兼容登录后的两种跳转：
        - 登录完成后被带到主站（如 www.qlteacher.com）而不是课程页：自动回到课程页再校验登录态；
        - 登录在其它标签页完成：自动切换到已打开的目标课程页。
        """
        target_host = self._host(self.url)
        if self._is_login_host(page.url or ""):
            pass
        elif self._host(page.url or "") != target_host or "/project/" not in (page.url or ""):
            await self._goto(eng, page, self.url)

        last_remind = 0.0
        waited = False
        html_fail = 0
        while not self._stop(eng):
            if eng.pause_event.is_set():
                await eng._wait_if_paused()
            # 若用户在新标签页里登录并停在课程页，切到那个页面校验
            try:
                for p in eng._pages():
                    if p is page:
                        continue
                    try:
                        if p.is_closed():
                            continue
                        pu = p.url or ""
                    except Exception:
                        continue
                    if self._host(pu) == target_host and "/project/" in pu:
                        page = p
                        try:
                            eng._active_page = p
                        except Exception:
                            pass
                        break
            except Exception:
                pass

            url = page.url or ""
            if self._is_login_host(url):
                html_fail = 0
                if not waited or time.time() - last_remind > 25:
                    waited = True
                    last_remind = time.time()
                    eng._set_status("等待手动登录")
                    self._log(eng, "warn", "需要登录：请在浏览器窗口中手动登录（扫码 / 验证码 / 账号密码均可），登录成功后程序自动继续")
                await eng._sleep(2.0)
                continue

            host = self._host(url)
            if host != target_host or "/project/" not in url:
                # 登录后可能被带到 www.qlteacher.com 等其它 qlteacher 页面：
                # 回到课程页再判断（未登录会再跳转登录页，仍由上面的分支等待）。
                if self._on_site(url):
                    if not waited or time.time() - last_remind > 25:
                        waited = True
                        last_remind = time.time()
                        eng._set_status("等待手动登录")
                        self._log(eng, "warn", "需要登录：请在浏览器窗口中手动登录（扫码 / 验证码 / 账号密码均可），登录成功后程序自动继续")
                    self._log(eng, "info", f"当前在 {short(url, 60)}，正在返回课程页校验登录态…")
                    await self._goto(eng, page, self.url)
                    await eng._sleep(0.8)
                else:
                    # 被带到其它站点：稍等后也回到课程页
                    await self._goto(eng, page, self.url)
                    await eng._sleep(1.0)
                continue

            # 已在目标课程页：调用课程清单接口判断登录态
            api_url = self.cfg["api_lessons"].format(project_id=quote(self.project_id, safe=""))
            j, err = await self._api_json(eng, page, "GET", api_url)
            if j is not None and self._api_code(j) == 200:
                self._log(eng, "success", "登录状态有效（手动登录完成）")
                eng._set_status("运行中")
                return True
            msg = (j or {}).get("msg") if isinstance(j, dict) else err
            msg_s = str(msg or "")
            if "<!doctype" in msg_s.lower() or "<html" in msg_s.lower():
                html_fail += 1
                # 页面地址已是课程页但接口仍返回 HTML：可能是登录后的旧页面状态，刷新一次再校验
                if html_fail >= 3:
                    html_fail = 0
                    self._log(eng, "info", "课程页登录状态未刷新，重新加载课程页…")
                    await self._goto(eng, page, self.url)
                    await eng._sleep(1.0)
                    continue
            else:
                html_fail = 0
            if not waited or time.time() - last_remind > 25:
                waited = True
                last_remind = time.time()
                eng._set_status("等待手动登录")
                self._log(eng, "warn", f"需要登录：请在浏览器窗口中手动登录，登录成功后程序自动继续（{short(msg_s or '未登录', 40)}）")
            await eng._sleep(2.0)
        return False

    async def _logged_out(self, eng, page) -> bool:
        api_url = self.cfg["api_lessons"].format(project_id=quote(self.project_id, safe=""))
        j, _ = await self._api_json(eng, page, "GET", api_url)
        if j is not None and self._api_code(j) in (401, 403):
            return True
        return self._is_login_host(page.url or "")

    # ---------------- 课程清单 ----------------
    async def _fetch_lessons(self, eng, page):
        api_url = self.cfg["api_lessons"].format(project_id=quote(self.project_id, safe=""))
        j, err = await self._api_json(eng, page, "GET", api_url)
        if j is None:
            self._log(eng, "warn", f"读取课程清单失败：{short(err, 90)}")
            return None
        code = self._api_code(j)
        if code != 200:
            self._log(eng, "warn", f"读取课程清单返回异常：code={code} {short((j or {}).get('msg'), 70)}")
            return None
        lessons = collect_lessons(j.get("data"))
        return lessons

    async def _goto_course_page(self, eng, page):
        url = page.url or ""
        # 已经在课程列表页（yxjc 域名 + /project/）时不必重复加载
        if self._on_site(url) and not self._is_login_host(url) and "/project/" in url and "/learning/" not in url:
            return
        if self._is_login_host(url):
            return
        await self._goto(eng, page, self.url)

    # ---------------- 播放器接口 ----------------
    def _learn_api(self, token: str, tail: str) -> str:
        return f"{self.cfg['api_learning'].rstrip('/')}/{token}{tail}"

    async def _fetch_course_json(self, eng, page, token: str):
        j, _ = await self._api_json(eng, page, "GET", self._learn_api(token, "/course"))
        if j is not None and self._api_code(j) == 200 and isinstance(j.get("data"), dict):
            return j["data"]
        return None

    async def _wait_course(self, eng, page, token: str, tries: int = 18):
        for _ in range(tries):
            if self._stop(eng):
                return None
            if self._is_login_host(page.url or ""):
                return None
            c = await self._fetch_course_json(eng, page, token)
            if c is not None:
                return c
            if not await eng._sleep(1.0):
                return None
        return None

    async def _get_activity(self, eng, page, token: str, aid: str):
        j, err = await self._api_json(eng, page, "GET", self._learn_api(token, f"/activity/{aid}"))
        if j is not None and self._api_code(j) == 200 and isinstance(j.get("data"), dict):
            return j["data"]
        return None

    async def _fetch_fastdfs_text(self, req, cache: dict, path: str) -> str:
        p = str(path or "").strip()
        if p in cache:
            return cache[p]
        t = ""
        try:
            r = await req.get(FASTDFS_BASE + p.lstrip("/"), timeout=15000)
            if r.ok:
                t = html_to_text(await r.text())
        except Exception:
            t = ""
        cache[p] = t
        return t

    async def _resolve_fastdfs_texts(self, eng, page, questions) -> int:
        """题库 兜底前：把仍是平台资源路径（fastdfs 如 2015/M00/...txt）的题干/选项拉成纯文字。

        平台 examItems 里的 title 只是资源路径，前端再用 getTxtContent 拉成 <p>…</p> 显示；
        这里直接从资源站取文字回填到 question["text"] / option["content"]，否则题库 拿到的是一串路径。
        """
        try:
            req = page.context.request
        except Exception:
            return 0
        cache = {}
        n = 0
        for q in questions or []:
            if not isinstance(q, dict) or q.get("right"):
                continue
            if is_fastdfs_path(q.get("text")):
                t = await self._fetch_fastdfs_text(req, cache, q.get("text"))
                if t:
                    q["text"] = t
                    n += 1
            for o in (q.get("options") or []):
                if not isinstance(o, dict):
                    continue
                cur = option_text(o)
                if not is_fastdfs_path(cur):
                    continue
                t = await self._fetch_fastdfs_text(req, cache, cur)
                if t:
                    o["content"] = t
                    n += 1
        return n

    # ---------------- 主流程 ----------------
    async def run(self, eng):
        page = await eng._current_page()
        if page is None:
            return "error"
        self._log(eng, "info", "原生计时模式：视频和文档不轮询活动详情，进度由网页保存；请保持学习页在前台。")

        if not self.project_id:
            self.project_id = parse_project_id(page.url or "") or str(eng.settings.get("ql_project_id") or "").strip()
        if not self.project_id:
            # 借鉴 exe：按界面所选学段 + 年份自动拼项目编号（如 初中 + 2026 → cz2026）
            stage = str(eng.settings.get("ql_stage") or "auto").strip().lower()
            code = build_project_code(stage, eng.settings.get("ql_year") or "")
            if code:
                self.project_id = code
                self.url = f"https://yxjc.qlteacher.com/project/{code}/lesson/learn"
        if not self.project_id:
            self._log(eng, "error", "无法识别项目编号：请填写形如 https://yxjc.qlteacher.com/project/cz2026/lesson/learn 的课程页网址，或在界面选择学段")
            eng._set_status("出错")
            return "error"

        self._log(eng, "info", "已识别为教师教育网（山东省教师教育网 / 智慧学习平台），启用专用学习流程")
        self._log(eng, "info", f"学段：{stage_label(self.project_id)}｜项目编号：{self.project_id}｜课程页：{short(self.url, 90)}")
        exam_mode = str(self._opt(eng, "ql_exam_mode", "exam_mode", "auto")).lower()
        auto_eval = bool(self._opt(eng, "ql_auto_eval", "auto_eval", True))
        self._log(eng, "info", f"学习参数：倍速={_num(eng.settings.get('playback_rate'), 1.0):g}×，静音={bool(eng.settings.get('mute', True))}，"
                              f"测试题/视频弹题={'自动作答（接口答案+题库+组合尝试）' if exam_mode != 'manual' else '人工完成'}，"
                              f"课程评价={'自动 5 星+评语' if auto_eval else '关闭'}，"
                              f"自动监测={'开' if self._opt(eng, 'ql_monitor', 'monitor', False) else '关'}")

        if not await self._ensure_login(eng, page):
            return "stopped" if self._stop(eng) else "error"

        # 登录态读取（借鉴 exe）：记录当前平台账号，运行中若平台换号则自动暂停
        uinfo = await self._read_platform_user(eng, page)
        if isinstance(uinfo, dict) and uinfo.get("ok"):
            self._platform_uid = uinfo.get("id") or uinfo.get("name") or ""
            self._log(eng, "info", f"当前平台账号：{uinfo.get('name') or '未命名'}"
                                   f"（登录名 {uinfo.get('loginName') or '-'}）"
                                   + ("，登录凭证已过期请重新登录" if uinfo.get("expired") else ""))
        elif isinstance(uinfo, dict) and uinfo.get("expired"):
            self._log(eng, "warn", "平台登录凭证（qlt_token）已过期，如学习异常请退出并重新登录")

        attempted_courses = set()
        self._pending_manual_items = {}
        while not self._stop(eng):
            if eng.pause_event.is_set():
                await eng._wait_if_paused()
            page = await eng._current_page()
            if page is None:
                await eng._sleep(1.0)
                continue
            await self._goto_course_page(eng, page)
            if "/exception/404" in (page.url or ""):
                # 借鉴 exe recoverFromException：异常页自愈，回到课程页
                self._log(eng, "warn", "平台跳到 /exception/404 异常页，已尝试返回课程列表")
                await self._goto(eng, page, self.url)
            # 平台换号检测（借鉴 exe syncPlatformUser）：账号变了先暂停，避免串号学习
            try:
                ui2 = await self._read_platform_user(eng, page)
                uid2 = (ui2 or {}).get("id") or (ui2 or {}).get("name") or "" if isinstance(ui2, dict) and ui2.get("ok") else ""
                if self._platform_uid and uid2 and uid2 != self._platform_uid:
                    self._log(eng, "warn", f"检测到平台账号已切换（{self._platform_uid} → {uid2}），已暂停，请确认后点「继续」")
                    self._platform_uid = uid2
                    if not await self._hold_player(eng, "平台账号已切换，请确认当前账号"):
                        break
            except Exception:
                pass
            if await self._logged_out(eng, page):
                self._log(eng, "warn", "登录状态已失效，等待重新登录…")
                if not await self._ensure_login(eng, page):
                    break
                continue

            lessons = await self._fetch_lessons(eng, page)
            if lessons is None:
                if not await _eng_network_ok(eng):
                    # 断网导致读不到课程清单：等网络恢复再读，不计为失败（否则断网 1 分钟就会误报错退出）
                    if not await _eng_wait_network(eng, "读取课程清单失败"):
                        break
                    continue
                self._fetch_fail += 1
                if self._fetch_fail >= 12:
                    self._log(eng, "error", "连续多次读取课程清单失败（项目编号可能不对、接口已改版或账号无权限），已停止")
                    eng._set_status("出错")
                    return "error"
                if not await self._sleep_retry(eng, 5.0):
                    break
                continue
            self._fetch_fail = 0

            finished_statuses = self.cfg.get("finished_statuses") or [1, 2]
            # 界面进度条：项目课程整体进度
            completed = [l for l in lessons if lesson_done(l, finished_statuses)]
            for item in completed:
                cid = str(item.get('id') or '')
                if cid and cid in attempted_courses:
                    self._count_once(cid)
                    # 仅记录本轮进入且已由平台列表确认完成的课程，历史已完成项不补记。
                    self._mark_course(eng, item, item.get('name') or item.get('title') or cid)
                    attempted_courses.discard(cid)
            # 本地已确认整课完成、但平台清单状态还没刷新的课程：既不能因为清单滞后把进度退回去，
            # 也不能在下一轮又被当成待学课程重新进入（会重复打开播放页并触发活动详情请求，易被判多窗口）。
            confirmed_ids = {str(l.get('id') or '') for l in completed if str(l.get('id') or '')}
            known_ids = {str(l.get('id') or '') for l in lessons if str(l.get('id') or '')}
            local_done_ids = {i for i in (getattr(self, '_proj_counted_ids', None) or set())
                              if i and i in known_ids and i not in confirmed_ids}
            done_count = len(confirmed_ids) + len(local_done_ids)
            self._proj = {'total': len(lessons), 'done': min(len(lessons), done_count)}
            self._proj_counted_ids = confirmed_ids | local_done_ids
            self._lesson_ctx = {}
            self._emit_progress(eng)
            completed = completed + [l for l in lessons if str(l.get('id') or '') in local_done_ids]
            todo_all = [l for l in lessons
                        if lesson_need_learn(l, finished_statuses) and str(l.get('id') or '') not in local_done_ids]
            # 借鉴 exe badCourses：3 天内打不开/异常过的课程先跳过，避免死循环撞同一门课
            bad_skip = [l for l in todo_all if self._bad_course_active(eng, l)]
            todo = [l for l in todo_all if not self._bad_course_active(eng, l)]
            if bad_skip:
                self._log(eng, "warn", f"有 {len(bad_skip)} 门课程在坏课黑名单内（3 天内不再尝试）："
                                       + "、".join(short(l.get('name') or l.get('id'), 22) for l in bad_skip[:5]))
            blocked = len(lessons) - len(completed) - len(todo_all)
            self._log(eng, 'info', f'课程清单：共 {len(lessons)} 门，已完成 {len(completed)} 门，待学 {len(todo_all)} 门，暂不可学 {blocked} 门')
            for l in lessons:
                st = lesson_status(l)
                mark = "✔" if lesson_done(l, finished_statuses) else "·"
                self._log(eng, "info", f"  {mark} [{STATUS_CN.get(st, str(st))}] {short(l.get('name') or l.get('id'), 52)}")

            if len(completed) == len(lessons) and lessons:
                self._log(eng, "success", f"本项目全部课程已学完（共 {len(lessons)} 门）")
                if not await self._monitor_wait(eng, page):
                    return "completed" if not self._stop(eng) else "stopped"
                continue
            if not todo:
                self._log(eng, 'warn', f'暂无可推进课程：暂不可学 {blocked} 门，异常暂跳 {len(bad_skip)} 门，未计入完成')
                if not await self._monitor_wait(eng, page, all_done=False):
                    return "stopped"
                continue

            progressed = False
            for lesson in todo:
                if self._stop(eng):
                    break
                if eng.pause_event.is_set():
                    await eng._wait_if_paused()
                if self._stop(eng):
                    return "stopped"
                try:
                    attempted_courses.add(str(lesson.get('id') or ''))
                    ok = await self._study_lesson(eng, page, lesson)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    self._log(eng, "warn", f"课程处理异常（稍后重试）：{type(e).__name__}: {short(str(e), 100)}")
                    ok = False
                if ok:
                    progressed = True
                # 借鉴 exe recoverFromException：课程页跳到 /exception/404 时记坏课 3 天，回课程列表
                try:
                    if "/exception/404" in (page.url or ""):
                        self._log(eng, "warn", f"课程页异常（/exception/404），记为坏课 3 天内跳过：{short(lesson.get('name') or lesson.get('id'), 40)}")
                        self._mark_bad_course(eng, lesson)
                        await self._goto(eng, page, self.url)
                except Exception:
                    pass

            if self._stop(eng):
                return "stopped"
            if not progressed:
                if self._pending_exam_list() and not self._stop(eng):
                    # 仍有未完成的测试题或视频弹题：暂停提醒，列出待完成清单。
                    await self._remind_manual_exams(eng, page)
                    if self._stop(eng):
                        return "stopped"
                    self._stall_rounds = 0
                    continue
                self._stall_rounds += 1
                if self._stall_rounds >= 2:
                    self._log(eng, "warn", "连续未取得进展：可能有课程需人工处理（如结业考试/人脸识别/资源下载）或页面已改版；稍后自动重试")
                    self._stall_rounds = 0
                    if not await self._monitor_wait(eng, page, all_done=False):
                        return "stopped"
                else:
                    if not await self._sleep_retry(eng, 3.0):
                        break
            else:
                self._stall_rounds = 0
        return "stopped"

    async def _sleep_retry(self, eng, sec: float) -> bool:
        left = sec
        while left > 0 and not self._stop(eng):
            if eng.pause_event.is_set():
                await eng._wait_if_paused()
            await asyncio.sleep(min(1.0, left))
            left -= 1.0
        return not self._stop(eng)

    async def _monitor_wait(self, eng, page, all_done: bool = True) -> bool:
        """等待下一次检查（全部学完后的自动监测 / 有课程卡住时的等待重试）。返回 False 表示结束运行。"""
        monitor = self._opt(eng, "ql_monitor", "monitor", False)
        if isinstance(monitor, str):  # 兼容 rules.json 手写成字符串
            monitor = monitor.strip().lower() not in ("0", "false", "no", "off", "关", "关闭", "")
        try:
            interval = float(self._opt(eng, "ql_monitor_interval", "monitor_interval", 600) or 0)
        except Exception:
            interval = 600.0
        if not monitor or interval <= 0:
            if all_done:
                await eng._finish_completed()
            else:
                # 仍有课程没学完，只是当前无法自动推进：按已停止结束，不误报「已完成」
                self._log(eng, "warn", "仍有课程未完成，且当前没有可自动推进的活动，已结束本次运行（可稍后重新点「开始学习」或人工处理）")
                try:
                    eng.store.set_status("paused")
                except Exception:
                    pass
            return False
        if all_done:
            if eng.store.data.get("status") != "completed":
                await eng._finish_completed()
            eng._set_status("监测中")
            try:
                eng.store.set_status("completed")
            except Exception:
                pass
            self._log(eng, "info", f"进入自动监测：每 {int(interval)} 秒重新检查是否有新课程/新课次（点「停止」可结束）")
        else:
            eng._set_status("等待重试")
            self._log(eng, "warn", f"暂无可自动推进的课程（可能有课程需人工处理或平台限制），{int(interval)} 秒后自动重试（点「停止」可结束）")
        waited = 0.0
        remind = 0.0
        while waited < interval and not self._stop(eng):
            if eng.pause_event.is_set():
                await eng._wait_if_paused()
            await asyncio.sleep(1.0)
            waited += 1.0
            if waited - remind >= 300:
                remind = waited
                if all_done:
                    self._log(eng, "info", f"仍在监测新课程…（已等待 {int(waited)} 秒）")
                else:
                    self._log(eng, "info", f"仍在等待重试…（已等待 {int(waited)} 秒，如课程需人工完成请在浏览器中处理）")
        return not self._stop(eng)

    # ---------------- 单门课程 ----------------
    async def _study_lesson(self, eng, page, lesson: dict) -> bool:
        lid = str(lesson.get("id") or "")
        name = lesson.get("name") or lesson.get("title") or lid
        self._current_course_name = name
        st = lesson_status(lesson)
        eng._set_status(f"课程：{short(name, 14)}")
        self._log(eng, "info", "──────────────────────────────────────────")
        self._log(eng, "info", f"进入课程：{short(name, 60)}（当前状态：{STATUS_CN.get(st, str(st))}）")

        # 相对接口必须在项目站调用，不能在播放器站调用（包括上门课提前返回）。
        await self._goto_course_page(eng, page)
        if self._is_login_host(page.url or ""):
            if not await self._ensure_login(eng, page):
                return False
            await self._goto_course_page(eng, page)
        if self._stop(eng) or urlparse(page.url or '')[:2] != urlparse(self.url)[:2]:
            self._log(eng, 'warn', '未返回课程列表站点，未请求学习地址')
            return False

        # 1) 取学习地址
        api_url = self.cfg["api_learning_url"].format(project_id=quote(self.project_id, safe=""), lesson_id=quote(lid, safe=""))
        j, err = await self._api_json(eng, page, "GET", api_url)
        if j is None or self._api_code(j) != 200 or not j.get("data"):
            code = self._api_code(j) if isinstance(j, dict) else 0
            msg = (j or {}).get("msg") if isinstance(j, dict) else err
            self._log(eng, "warn", f"获取学习地址失败：code={code} {short(str(msg or err), 80)}")
            if code in (401, 403):
                self._log(eng, "warn", "登录状态已失效，等待重新登录…")
                await self._ensure_login(eng, page)
            return False

        learn_url = str(j.get("data") or "")
        origin, token, _path = parse_learning_url(learn_url)
        if not token:
            self._log(eng, "warn", f"学习地址格式无法识别（接口返回格式可能已变化）：{short(learn_url, 90)}")
            return False
        if origin:
            self._player_origin = origin
        self._log(eng, "info", f"课程播放器：{self._player_origin}")

        # 不关闭其他标签。只对同一播放器、同一课程的重复页面提示人工处理。
        while self._duplicate_player(eng, page, token):
            if not await self._hold_player(eng, "同一课程已有学习窗口，请先关闭重复页"):
                return False
        await self._goto(eng, page, learn_url)
        course = await self._wait_course(eng, page, token)
        if course is None:
            if self._is_login_host(page.url or ""):
                self._log(eng, "warn", "打开课程时跳转到登录页，等待重新登录…")
                await self._ensure_login(eng, page)
            elif await self._logged_out(eng, page):
                self._log(eng, "warn", "登录状态已失效，等待重新登录…")
                await self._ensure_login(eng, page)
            else:
                self._log(eng, "warn", "课程数据加载失败（稍后重试）")
            return False

        acts = []
        chapter_done = set()
        if course.get('finished') is not True:
            # 仅在目录页读取，播放期间不扫描、不查清单。资料区也可能带 mustLearn。
            rows = []
            for attempt in range(17):
                if self._stop(eng) or page.is_closed():
                    return False
                rows = await eng._eval(page.main_frame, CHAPTER_ROWS_JS, default=[]) or []
                if isinstance(rows, list) and rows:
                    break
                if attempt < 16:
                    await eng._sleep(0.5)
            else:
                self._log(eng, 'warn', '未识别到「课程章节」中的可学习条目，不按资料清单启动学习，请检查课程页')
                return False
            before_done = sum(1 for r in rows if r.get('done'))
            rows = mark_chapter_done(rows, course)
            acts = visible_chapters(rows)
            chapter_done = {a['id'] for a in acts if a['done']}
            self._log(eng, 'info', f'课程章节：网页可见 {len(acts)} 项，已完成 {len(chapter_done)} 项'
                      + (f'（按平台记录补判 {len(chapter_done) - before_done} 项）' if len(chapter_done) > before_done else ''))
        target = [a for a in acts if not a['done']]
        # 借鉴 exe badSections：6 小时内打不开的视频节先跳过，避免反复撞同一节
        bad_here = [a for a in target if self._bad_section_active(eng, name, a['title'])]
        if bad_here:
            self._log(eng, "warn", f"有 {len(bad_here)} 节在坏节黑名单内（6 小时内不再尝试），先跳过："
                                   + "、".join(short(a['title'], 22) for a in bad_here[:5]))
            target = [a for a in target if not self._bad_section_active(eng, name, a['title'])]

        if not target:
            if course.get("finished") is True:
                self._log(eng, "success", f"课程已无未完成活动：{short(name, 46)}")
                self._mark_course(eng, lesson, name)
                self._lesson_ctx = {"name": short(name, 22), "total": 1, "done": 1, "idx": 1}
                self._finish_lesson_progress(eng, lid, name, 1, 1)
                await self._try_evaluate(eng, page, lesson, name)
                return True
            if bad_here:
                self._log(eng, "warn", f"剩余 {len(bad_here)} 节视频在坏节黑名单内，稍后再试：{short(name, 46)}")
                return False
            # 课程还没被平台判定完成，但找不到可自动学习的必学活动（可能只有资源下载/作业/试看活动，或平台规则变化）。
            # 不能当成功反复进入（会死循环刷接口），返回 False 交给外层「无进展 → 等待重试 / 人工处理」。
            self._log(eng, "warn", f"课程没有可自动学习的未完成活动，但平台仍显示未学完（可能需要人工处理或平台规则变化）：{short(name, 46)}")
            return False

        todo_types = {}
        for a in target:
            t = act_type(a) or "未知"
            todo_types[t] = todo_types.get(t, 0) + 1
        self._log(eng, "info", f"待学活动 {len(target)}/{len(acts)} 个：" +
                  "、".join(f"{TYPE_CN.get(k, k)}×{v}" for k, v in todo_types.items()))

        # 界面进度条：当前课程待学活动进度
        self._lesson_ctx = {"name": short(name, 22), "total": len(target), "done": 0, "idx": 0}
        self._emit_progress(eng)

        # 同一次课程内按活动 ID 去重。日志已学与平台认定分开统计。
        logged_ids = set()
        pending_ids = set()
        for i, act in enumerate(target, 1):
            if self._stop(eng):
                break
            if eng.pause_event.is_set():
                await eng._wait_if_paused()
            try:
                opened = await self._open_required_row(eng, page, token, act, course)
            except Exception as exc:
                self._log(eng, 'warn', f'打开章节行失败：{type(exc).__name__}')
                opened = None
            if not opened:
                self._log(eng, 'warn', f"章节行未能安全打开，请人工核实：{act['title']}")
                break
            act.update(opened)
            aid = str(act['id'])
            title = act['title']
            typ = act_type(act)
            self._lesson_ctx["idx"] = i
            self._emit_progress(eng)
            eng._set_status(f"{short(name, 10)} · {short(title, 12)}")
            self._log(eng, "info", f"[{i}/{len(target)}] {TYPE_CN.get(typ, typ or '活动')}：{short(title, 52)}")
            try:
                ok = await self._study_activity(eng, page, token, act, course)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self._log(eng, "warn", f"活动处理异常（稍后重试）：{type(e).__name__}: {short(str(e), 100)}")
                ok = False
            if ok:
                logged_ids.add(aid)
                pending_ids.discard(aid)
                self._count_once(lid, aid)
                self._log(eng, "success", f"[{i}/{len(target)}] 已完成：{short(title, 52)}")
                self._mark_activity(eng, token, act, title)
                self._lesson_ctx['done'] = len(logged_ids - pending_ids)
                self._emit_progress(eng)
            elif ok is None and not self._stop(eng):
                if aid not in logged_ids:
                    pending_ids.add(aid)
                    logged_ids.add(aid)
                self._lesson_ctx['done'] = len(logged_ids - pending_ids)
                self._emit_progress(eng)
                reason = '页面剩余未显示' if typ == 'video' else '已返回课程目录'
                self._log(eng, "info", f"[{i}/{len(target)}] {reason}，继续下一项，平台记录待确认：{short(title, 52)}")
            elif not self._stop(eng):
                self._log(eng, "warn", f"[{i}/{len(target)}] 未完成：{short(title, 52)}（将在下一轮重试）")

        # 借鉴 exe finishCourse：整课完成后自动 5 星评价（并记录今日统计）
        finished_now = False
        try:
            cj = await self._fetch_course_json(eng, page, token)
            finished_now = bool(isinstance(cj, dict) and cj.get("finished") is True)
        except Exception:
            pass
        if finished_now and not self._stop(eng) and not page.is_closed():
            pending_ids.clear()
            self._log(eng, "success", f"《{short(name, 40)}》全部章节已完成")
            self._count_once(lid)
            self._finish_lesson_progress(eng, lid, name, len(logged_ids), len(target))
            await self._try_evaluate(eng, page, lesson, name)

        # 3) 刷新课程状态
        total_ids = {str(a['id']) for a in target}
        self._log(eng, 'info', f'课程进度（本轮日志）：已学 {len(logged_ids)}/{len(total_ids)} 项，'
                  f'明确完成 {len(logged_ids - pending_ids)} 项，换项待确认 {len(pending_ids)} 项（{short(name, 46)}）')
        # 整课结果由外层课程列表确认，不用章节行临时 ID 对照平台活动 ID。
        if (not self._stop(eng)
                and not page.is_closed() and not eng.pause_event.is_set()):
            await self._goto_course_page(eng, page)
        # 仅换项不代表平台取得新进展，避免触发外层反复重学。
        return bool(logged_ids - pending_ids)

    def _mark_activity(self, eng, token, act, title):
        try:
            kind = "video"
            t = act_type(act)
            if t in EXAM_TYPES:
                kind = "quiz"
            elif t in TIMED_TYPES:
                kind = "reading"
            eng.store.mark(kind, f"ql:{token}:{act.get('id')}", title)
            eng._emit_stats()
        except Exception:
            pass

    def _mark_course(self, eng, lesson, name):
        try:
            eng.store.mark("course", f"ql:{lesson.get('id')}", name)
            eng._emit_stats()
        except Exception:
            pass

    async def _open_required_row(self, eng, page, token, row, course):
        # 单页应用可能在点击返回之前就加载完详情。仅暂存本次点击的响应，
        # 等路由给出真实活动 ID 后再匹配；不发新请求，不把响应写入进度。
        directory = f'{self._player_origin}/learning/{token}'
        if self._stop(eng) or page.is_closed() or self._duplicate_player(eng, page, token):
            return None
        early = {}
        prefix = self._learn_api(token, '/activity/')

        def capture(response):
            u = urlparse(response.url)
            if (f'{u.scheme}://{u.netloc}' == self._player_origin and u.path.startswith(prefix)
                    and response.status == 200 and response.request.method == 'GET'):
                key = u.path[len(prefix):]
                if re.fullmatch(r'[\w-]+', key):
                    early[key] = response

        page.on('response', capture)
        try:
            opened = await self._click_required_row(eng, page, token, row, course)
            if opened and act_type(opened) in TIMED_TYPES | {'video'} and opened['id'] in early:
                opened['_early_response'] = early[opened['id']]
            return opened
        finally:
            page.remove_listener('response', capture)

    async def _click_required_row(self, eng, page, token, row, course):
        directory = f'{self._player_origin}/learning/{token}'
        def interrupted():
            return self._stop(eng) or eng.pause_event.is_set() or page.is_closed() or self._duplicate_player(eng, page, token)

        if interrupted():
            return None
        before = page.url.split('?')[0].split('#')[0].rstrip('/')
        clicked = False
        if before != directory:
            if not before.startswith(directory + '/'):
                return None
            # 抽屉只接受唯一同名项，未展开或同名有歧义则退回目录按位置核对。
            pick = {'drawer': True, 'title': row['title']}
            clicked = await eng._eval(page.main_frame, CHAPTER_ROWS_JS, pick, default=False)
            if clicked == 'opening':
                await eng._sleep(1.3)
                if interrupted() or not same_activity(page.url, before):
                    return None
                clicked = await eng._eval(page.main_frame, CHAPTER_ROWS_JS, dict(pick, opened=True), default=False)
            if clicked is True:
                for _ in range(15):
                    if interrupted():
                        return None
                    if not same_activity(page.url, before):
                        break
                    await eng._sleep(0.6)
                clicked = not same_activity(page.url, before)
            if clicked is not True:
                if interrupted() or not same_activity(page.url, before):
                    return None
                await self._goto(eng, page, directory)
        if clicked is not True:
            for _ in range(12):
                if interrupted() or not same_activity(page.url, directory):
                    return None
                if await page.main_frame.evaluate(CHAPTER_ROWS_JS, {'index':row['chapter_index'], 'title':row['title']}) is True:
                    break
                await eng._sleep(0.5)
            else:
                return None
        for _ in range(20):
            if self._stop(eng) or page.is_closed():
                return None
            origin, current, path = parse_learning_url(page.url)
            if origin != self._player_origin or current != token:
                return None
            match = re.fullmatch(r'/learning/[^/]+/([\w-]+)/?', path)
            if match:
                aid = match.group(1)
                # 点击后只按网页实际打开的 ID 取类型，不用清单筛选章节行。
                meta = next((a for a in flatten_activities(course) if str(a['id']) == aid), {})
                kind = act_type(meta)
                if kind in RESOURCE_TYPES or (not kind and row['title'].startswith(('【课件】','[课件]'))):
                    kind = 'courseware'
                if not kind:
                    return None
                return dict(meta, id=aid, title=row['title'], sessionType=kind)
            await eng._sleep(0.25)
        return None

    # ---------------- 单个活动 ----------------
    async def _install_activity_guard(self, eng):
        """拦截播放页对「当前活动详情」的重复 GET。

        平台每收到一次 GET /activity/{id} 就换发新的 actToken，页面仍用旧令牌上报
        会被判「同一活动打开了多个窗口」（code 20110）。页面自己（如切标签页触发路由
        重新取数）可能再次请求详情，这里把第一次响应缓存下来，后续同一活动的请求
        直接返回缓存，不再打到平台，令牌因此保持不变。

        注意：缓存只对「同一次页面加载」有效。整页跳转/刷新（_goto、page.reload、
        点「点击刷新」）后平台已换发新令牌，必须先清空缓存，否则页面拿到旧响应、
        用失效令牌上报，会再次被判多窗口。"""
        ctx = getattr(eng, '_context', None)
        if ctx is None or id(ctx) in self._guard_routes:
            return
        self._guard_routes.add(id(ctx))
        pattern = re.compile(r"https://player\.qlteacher\.com/api/learning/([^/]+)/activity/([^/?#]+)")

        async def handler(route, request):
            try:
                if request.method != "GET":
                    await route.continue_()
                    return
                m = pattern.search(request.url)
                if not m:
                    await route.continue_()
                    return
                key = (m.group(1), m.group(2))
                cached = self._activity_cache.get(key)
                if cached is not None:
                    await route.fulfill(status=200, content_type="application/json",
                                        body=cached, headers={"cache-control": "no-store"})
                    return
                resp = await route.fetch()
                body = await resp.body()
                if resp.status == 200 and body:
                    # 只缓存带有效 actToken 的成功响应；空响应缓存下来会让页面永远拿不到令牌。
                    if b'actToken' in body:
                        self._activity_cache[key] = body
                await route.fulfill(response=resp)
            except Exception:
                try:
                    await route.continue_()
                except Exception:
                    pass

        try:
            await ctx.route(pattern, handler)
        except Exception as e:
            self._guard_routes.discard(id(ctx))
            self._log(eng, "warn", f"活动详情去重保护未挂载（不影响学习）：{short(str(e), 60)}")

    async def _study_activity(self, eng, page, token, act, course) -> bool:
        await self._install_activity_guard(eng)
        aid = str(act.get("id"))
        typ = act_type(act)
        if typ == "video" or typ in TIMED_TYPES:
            # 进入前不发详情请求。只复用当前页面自己加载的这一个活动的响应。
            path = self._learn_api(token, f"/activity/{aid}")
            while self._duplicate_player(eng, page, token):
                if not await self._hold_player(eng, '切换活动前发现同一课程的重复页，请关闭重复页'):
                    return False
            response = act.pop('_early_response', None)
            if not same_activity(page.url, f'{self._player_origin}/learning/{token}/{aid}'):
                response = None
            loads = int(response is not None)

            def capture(r):
                nonlocal response, loads
                u = urlparse(r.url)
                if (f'{u.scheme}://{u.netloc}' == self._player_origin and u.path == path
                        and r.request.method == "GET" and r.status == 200):
                    response = r
                    loads += 1
                    if loads > 1:
                        self._log(eng, 'warn', f'当前页第 {loads} 次加载同一活动详情（仅观察网页响应）')

            page.on("response", capture)
            try:
                await self._goto_activity(eng, page, token, aid)
                await eng._sleep(1.2)
                for _ in range(10):
                    if response is not None or self._stop(eng):
                        break
                    await eng._sleep(0.25)
                if self._stop(eng):
                    return False
                detail = {"activity": act}
                if response is not None:
                    try:
                        payload = await asyncio.wait_for(response.json(), timeout=4)
                        if self._api_code(payload) == 200 and isinstance(payload.get('data'), dict):
                            data = payload['data']
                            actual = (data.get('activity') or {}).get('id')
                            if actual is None or str(actual) == aid:
                                detail = data
                            else:
                                self._log(eng, 'warn', '活动详情编号不符，已忽略该响应')
                    except Exception:
                        self._log(eng, 'warn', '未读到页面活动数据，改用网页状态核对。')
                elif typ == 'video' or typ in DOCUMENT_TYPES:
                    self._log(eng, 'info', '尚未捕获当前活动详情，先观察网页状态')
                if self._stop(eng) or page.is_closed():
                    return False
                if typ in (TEXT_TYPES | COURSEWARE_TYPES) and max(_num(activity_ext(d).get('studyTime'), 0) for d in (detail, {'activity': act})) <= 0:
                    # 无时长图文和课件共用原生加载流程，不操作附件。
                    kind = '课件' if typ in COURSEWARE_TYPES else '图文'
                    if eng.pause_event.is_set():
                        await eng._wait_if_paused()
                    if self._stop(eng) or page.is_closed():
                        return False
                    course_url = f'{self._player_origin}/learning/{token}'
                    current = page.url.split('?', 1)[0].split('#', 1)[0].rstrip('/')
                    if current == f'{course_url}/{aid}':
                        self._log(eng, 'info', f'无时长{kind}已打开，返回课程目录')
                        await self._goto(eng, page, course_url)
                    elif current != course_url:
                        return False
                    if self._stop(eng) or page.is_closed() or page.url.split('?', 1)[0].split('#', 1)[0].rstrip('/') != course_url:
                        return False
                    return True if activity_finished(detail, act) else None
                if activity_finished(detail, act):
                    return True
                if typ == "video":
                    return await self._study_video(eng, page, token, aid, detail, act)
                return await self._study_timed(eng, page, token, aid, detail, act, typ)
            finally:
                page.remove_listener("response", capture)

        detail = await self._get_activity(eng, page, token, aid)
        if detail is None:
            if self._is_login_host(page.url or ""):
                self._log(eng, "warn", "登录状态已失效，等待重新登录…")
                await self._ensure_login(eng, page)
            else:
                self._log(eng, "warn", "读取活动详情失败（稍后重试）")
            return False
        if activity_finished(detail, act):
            return True

        typ = activity_type(detail, act)
        await self._goto_activity(eng, page, token, aid)
        # 进活动页后页面组件会重新拉一次活动详情，稍等挂载
        await eng._sleep(1.2)

        if typ == "video":
            return await self._study_video(eng, page, token, aid, detail, act)
        if typ in TIMED_TYPES:
            return await self._study_timed(eng, page, token, aid, detail, act, typ)
        if typ in EXAM_TYPES:
            return await self._study_exam(eng, page, token, aid, detail, act)
        if typ in RESOURCE_TYPES:
            self._log(eng, "warn", "资源下载类活动需逐项点击下载才计时，暂不自动处理（通常不是必学；如为必学请手动点击或反馈）")
            return False
        self._log(eng, "warn", f"未识别的活动类型「{typ or '空'}」，跳过（平台若新增类型，请在 site_qlteacher.py 中补充处理）")
        return False

    async def _goto_activity(self, eng, page, token, aid, force: bool = False):
        url = f"{self._player_origin}/learning/{token}/{aid}"
        cur = page.url or ""
        if not force and cur.split('?', 1)[0].split('#', 1)[0].rstrip('/') == url:
            return
        await self._goto(eng, page, url)

    # ---------- 同一活动多窗口冲突 ----------
    @staticmethod
    def _is_multi_window_tip(text) -> bool:
        s = str(text or "")
        return ("多个窗口" in s) or ("同一活动" in s and "窗口" in s)

    def _duplicate_player(self, eng, page, token):
        pages = getattr(getattr(eng, '_context', None), 'pages', ())
        if not pages:
            return False
        host = urlparse(self._player_origin).netloc
        for p in pages:
            if p is page or p.is_closed():
                continue
            u = urlparse(p.url or "")
            if u.netloc == host and u.path.split("/")[1:3] == ["learning", token]:
                return True
        return False

    async def _hold_player(self, eng, reason):
        # 不能只 return False：外层会自动切换活动，结束引擎还会关闭浏览器。
        self._log(eng, "warn", f"{reason}。已暂停，未自动刷新或切换课程。请处理页面后点软件的「继续」。")
        eng.set_paused(True)
        await eng._wait_if_paused()
        return not self._stop(eng)

    async def _confirmed(self, eng, page, token, aid):
        course = await self._fetch_course_json(eng, page, token)
        if not course:
            return False
        current = next((a for a in flatten_activities(course) if str(a.get("id")) == aid), {"id": aid})
        return act_is_done(course, current)

    async def _activity_done(self, eng, page, token, aid, act=None) -> bool:
        """只读课程清单确认活动是否已完成，绝不请求 /activity/{id}。

        平台每收到一次活动详情 GET 就会换发新的 actToken，页面仍用旧令牌上报
        就会被判「同一活动打开了多个窗口」（code 20110）。因此播放/等待期间
        只用 /course 的 finishedActs 判断完成，避免打断正在计时的页面。"""
        course = await self._fetch_course_json(eng, page, token)
        if not course:
            return False
        current = next((a for a in flatten_activities(course) if str(a.get("id")) == aid), act or {"id": aid})
        return act_is_done(course, current)

    # ---------- 视频 ----------
    async def _study_video(self, eng, page, token, aid, detail, act) -> bool:
        a = detail.get("activity") or {}
        ext = activity_ext(detail)
        study = _num(ext.get("studyTime"), 0)
        learned = learned_seconds(detail)                   # 平台记录已学秒数（detail.duration）
        vdur = _num(ext.get("duration"), 0)                # 视频总时长（ext.duration），不是已学
        dur_txt = f"，视频时长 {fmt_duration(vdur)}" if vdur > 0 else ""
        target = fmt_duration(study) if study > 0 else "以页面为准"
        saved = fmt_duration(learned) if detail.get("duration") is not None else "未返回"
        self._log(eng, "info", f"视频要求学时 {target}，平台已学 {saved}{dur_txt}，1× 静音，网页原生计时")
        return await self._watch_player(eng, page, token, aid, detail, act, "video")

    async def _watch_player(self, eng, page, token, aid, detail, act, typ):
        """视频和文档共用观察逻辑；只在可能完成时查课程清单，不重新申请活动详情。"""
        ctx = self._new_player_ctx(eng, page, token, aid, detail, act, typ)
        while not self._stop(eng):
            if eng.pause_event.is_set():
                await eng._wait_if_paused()
                ctx.last_change = time.monotonic()
                if self._stop(eng):
                    return False
            if page.is_closed():
                return False
            # 仅检查本浏览器已知标签，不发请求，不主动关闭其他页面。
            if self._duplicate_player(eng, page, token):
                if not await self._hold_player(eng, '播放期间发现同一课程的重复页，请关闭重复页'):
                    return False
                ctx.last_change = time.monotonic()
                continue
            st = await eng._eval(page.main_frame, PAGE_STATE_JS, default=None)
            now = time.monotonic()
            observed = popup_state(st)
            if observed != PopupState.ABSENT or st.get('errModal') or st.get('loginHint') or st.get('hidden'):
                ctx.playing_since = None
                ctx.done_streak = 0
            if self._stop(eng) or page.is_closed():
                return False
            if eng.pause_event.is_set():
                continue
            if ctx.is_doc and same_activity(page.url, f'{self._player_origin}/learning/{token}'):
                self._log(eng, 'info', '文档已返回目录，等待平台确认')
                return None
            if (typ == 'video' or ctx.is_doc) and isinstance(st, dict) and not st.get('loginHint') and not self._is_login_host(page.url or ''):
                if not same_activity(st.get('url'), ctx.expected_url) or not same_activity(page.url, ctx.expected_url):
                    ctx.done_streak = ctx.reader_streak = 0
                    if not await self._hold_player(eng, f'活动页面已变化，请返回原{ctx.name}'):
                        return False
                    continue
            if ctx.is_doc and (observed != PopupState.ABSENT or st.get('hidden') or st.get('errModal') or st.get('loginHint')):
                ctx.reader_streak = 0
            if observed == PopupState.UNKNOWN:
                if now - ctx.last_change > 90:
                    if not await self._hold_player(eng, "暂时无法读取活动页面"):
                        return False
                    ctx.last_change = time.monotonic()
                await eng._sleep(1.0)
                continue
            vid = (st.get('video') or {}) if typ == 'video' else {}
            t, duration = _num(vid.get('t'), 0), _num(vid.get('d'), 0)
            remaining = st.get('remaining')
            if ctx.is_doc and st.get('badgeRemaining') is not None:
                remaining = st['badgeRemaining']
            tip = str(st.get("errModal") or "")
            # 人工接管后只复用现有页面快照，禁止旧重试、关题、刷新及播放控制。
            if typ != 'video' and observed == PopupState.PRESENT and not tip and not st.get('loginHint'):
                if not await self._hold_player(eng, f'{ctx.name}页面出现弹窗，请核实当前活动并手动处理'):
                    return False
                ctx.last_change = time.monotonic()
                continue
            if typ == 'video' and observed == PopupState.PRESENT and not st.get('loginHint') and not self._is_login_host(page.url or ''):
                if not ctx.popup_open:
                    ctx.popup_open = True
                    ctx.popup_since = now
                    self._register_deferred_exam(token, aid, f"{act.get('title') or '视频'} · 视频弹题", key=ctx.popup_key)
                    if ctx.exam_mode == 'manual':
                        self._log(eng, 'warn', '识别到视频弹题，等待手动完成')
                        getattr(eng, '_set_status', lambda _: None)('等待手动完成视频弹题')
                if now - ctx.popup_since >= 600:
                    if not await self._hold_player(eng, '弹题已等待 10 分钟，请检查页面后继续'):
                        return False
                    ctx.popup_since = time.monotonic()
                    continue
                if ctx.exam_mode != 'manual' and not tip and not st.get('hidden'):
                    if ctx.q_state.get('awaiting'):
                        # 页面可能还在处理上一次操作。短暂等待，不重试、不关闭弹窗。
                        outcome = 'observe' if now < ctx.q_state['observe_until'] else 'wait'
                        reason = '弹窗仍在，平台结果未确认'
                    else:
                        outcome = await self._answer_video_question(eng, page, detail, t, ctx.q_state)
                        reason = ctx.q_state.get('reason', '无法确认弹题状态')
                        ctx.q_state['awaiting'] = True
                        ctx.q_state['observe_until'] = time.monotonic() + 5
                        if outcome == 'observe':
                            self._log(eng, 'success', f'视频弹题已自动作答并提交（{ctx.q_state.get("answered", 1)} 题，弹题时间点 {t:.0f}s）')
                            self._log(eng, 'info', '等待网页更新弹题状态，不重复提交')
                    if outcome == 'wait':
                        ctx.exam_mode = 'manual'
                        self._log(eng, 'warn', f'{reason}；已转人工，本活动不再自动操作题目，请手动处理')
                        getattr(eng, '_set_status', lambda _: None)('等待手动完成视频弹题')
                ctx.last_change = time.monotonic()
                await eng._sleep(1.0)
                continue
            if ctx.popup_open and st.get('hidden') and not tip and not st.get('loginHint'):
                await eng._sleep(1.0)
                continue
            if ctx.popup_open and observed == PopupState.ABSENT and not (tip or st.get('loginHint') or st.get('hidden')):
                if not (st.get('hasVideo') or st.get('doneHint') or st.get('badgeDone')):
                    if now - ctx.last_change > 90:
                        if not await self._hold_player(eng, '弹题后未恢复播放器，请检查页面'):
                            return False
                        ctx.last_change = time.monotonic()
                    await eng._sleep(1.0)
                    continue
                ctx.popup_open = False
                ctx.exam_mode = str(self._opt(eng, 'ql_exam_mode', 'exam_mode', 'auto')).lower()
                ctx.load_since = ctx.next_drive = now
                ctx.q_state['awaiting'] = False
                self._log(eng, 'info', '弹窗已消失，继续观察；尚未确认活动完成')
                getattr(eng, '_set_status', lambda _: None)('运行中')
                ctx.last_change = now
                ctx.started = False
            if self._is_multi_window_tip(tip):
                self._log(eng, 'warn', f'平台提示冲突：本次观察 {fmt_duration(now - ctx.start)}，'
                          '当前浏览器未检测到同课程重复页，其他浏览器或设备状态未知')
            if (typ == 'video' and not ctx.learn_clicked and st.get('learnButton')
                    and not (st.get('loginHint') or st.get('hidden') or st.get('question'))
                    and not tip
                    and not self._duplicate_player(eng, page, token)):
                result = await self._click_learn_and_wait(eng, page, token, aid, ctx)
                if result is _HANDLED:
                    ctx.last_change = time.monotonic()
                    continue
                if result is not None:
                    return result
                ctx.last_change = time.monotonic()
                continue
            if st.get("timeMismatch") or ("学习时间和实际经过时间不符" in tip):
                await self._handle_time_mismatch(eng, page)
                ctx.last_change = time.monotonic()
                await eng._sleep(2.0)
                continue
            if tip and self._is_multi_window_tip(tip):
                result = await self._handle_multi_window_tip(eng, page, token, aid, ctx, tip, now, remaining)
                if result is _HANDLED:
                    continue
                return result
            if tip:
                reason = "页面提示"
                if not await self._hold_player(eng, f"{reason}（{fmt_duration(t)}）：{short(tip, 90)}"):
                    return False
                ctx.last_change = time.monotonic()
                ctx.started = False
                continue
            if st.get("loginHint") or self._is_login_host(page.url or ""):
                if not await self._hold_player(eng, "请手动登录并返回当前活动"):
                    return False
                continue
            if ctx.is_doc:
                result = await self._handle_doc_reader(eng, page, token, aid, st, now, remaining, ctx)
                if result is _HANDLED:
                    return None
                if result is False:
                    return False
            if typ == 'video' and not st.get('doneHint'):
                result = await self._handle_broken_video(eng, page, token, aid, act, st, now, duration, ctx)
                if result is _HANDLED:
                    continue
                if result is not None:
                    return result
            if not st.get("modals"):
                ctx.resume_attempted = False
            elif (typ == "video" and not ctx.resume_attempted and vid.get("paused") and not vid.get("ended")
                  and not st.get("hidden") and any("上次" in m for m in st["modals"])):
                ctx.resume_attempted = True
                if await eng._eval(page.main_frame, RESUME_VIDEO_JS, default=False):
                    self._log(eng, "info", "已点击断点续播，等待播放器恢复")
                    await eng._sleep(1.0)
                    continue

            if typ == 'video':
                result, remaining = await self._handle_video_clock(eng, page, token, aid, st, vid, now, t, remaining, ctx)
                if result is not None:
                    return result
            initializing = (typ == "video" and not ctx.saw_positive and now - ctx.start < 15
                            and not st.get("doneHint") and not vid.get("ended")
                            and (remaining == 0 or (ctx.initial_zero_logged and remaining is None)))
            if initializing:
                if not ctx.initial_zero_logged:
                    self._log(eng, "info", "视频倒计时初始化中，暂不核对课程清单")
                    ctx.initial_zero_logged = True
                remaining = None
            value = (int(t), remaining)
            if value != ctx.last_value:
                ctx.last_change, ctx.last_value = now, value
            if now >= ctx.next_log and (duration or remaining is not None):
                pos = f"播放位置 {fmt_duration(t)} / {fmt_duration(duration)}" if duration else ctx.name
                left = fmt_duration(remaining) if remaining is not None else "未显示"
                if typ == "video" and remaining is None and (initializing or (not ctx.saw_positive and now - ctx.start < 15)):
                    left = "初始化中"
                elif typ == "video" and remaining is None and not ctx.saw_positive and (vid.get('paused') or vid.get('ended')):
                    left = "播放器已停止，未取得倒计时"
                self._log(eng, "info", f"{pos}，页面剩余 {left}")
                # 角标暂缺不是完成信号，保持当前活动，停滞时由下方逻辑暂停。
                ctx.next_log = now + 60
            if ctx.study > 0 and remaining is not None:
                pct = (ctx.study - remaining) * 100 / ctx.study
            else:
                pct = t * 100 / duration if duration > 0 else 0
            pct = max(0, min(99, int(pct)))
            if pct != ctx.last_pct:
                self._emit_progress(eng, sub_pct=pct)
                ctx.last_pct = pct

            ended = vid.get("ended")
            ready = st.get('doneHint') or remaining == 0 or ended or (remaining is None and now >= ctx.due)
            if ctx.is_doc:
                ready = (ready or st.get('badgeDone') or (ctx.untimed and now - ctx.start >= 5)) if not st.get('hidden') and not st.get('modals') else False
            if typ == 'video' and ended and ctx.ended_at is not None and now - ctx.ended_at < 4:
                await eng._sleep(1.0)
                continue
            if typ == 'video' and not initializing and not st.get('hidden') and not st.get('modals'):
                # 计时消失、归零和片尾只触发平台复核，不作为完成凭据。
                # 停滞（进度 90 秒不变）不再触发完成复核：可能只是暂停或缓冲。
                near_exit = (remaining is None and ctx.last_value is not None and ctx.last_value[1] in (1, 2, 3)
                             and ctx.last_value[0] != int(t))
                if near_exit or ((ended or remaining == 0) and now >= max(ctx.next_check, ctx.due)):
                    try:
                        confirmed = await self._confirmed(eng, page, token, aid)
                    except Exception:
                        confirmed = False
                    if confirmed and same_activity(page.url, ctx.expected_url) and not self._stop(eng):
                        self._clear_deferred_exam(token, aid, key=ctx.popup_key)
                        self._emit_progress(eng, sub_pct=100.0)
                        self._log(eng, 'success', '视频学习已达标（课程清单已确认）')
                        self._v_fail_streak = 0
                        return True
                    ctx.next_check = now + 15
            if typ != 'video' and not initializing and ready and now >= ctx.next_check:
                self._log(eng, "info", '核对课程清单：' + ('课件' if typ in COURSEWARE_TYPES else ctx.name))
                if await self._confirmed(eng, page, token, aid):
                    self._emit_progress(eng, sub_pct=100.0)
                    self._log(eng, "success", f"{ctx.name}学习已达标（课程清单已确认）")
                    return True
                if ctx.is_doc:
                    ctx.doc_checked = True
                ctx.next_check = now + (15 if ended or remaining == 0 or st.get('doneHint') or (ctx.is_doc and st.get('badgeDone')) else 60)
            if now - ctx.last_change >= (90 if typ == "video" or remaining is not None else max(180, ctx.study + 90)):
                reason = ('未确认文档阅读完成，请检查阅读区、翻页要求及平台记录' if ctx.is_doc else
                          '页面进度未变化，尚未确认完成，请检查播放和网络状态')
                if not await self._hold_player(eng, reason):
                    return False
                ctx.last_change = time.monotonic()
                ctx.next_check = ctx.last_change
                continue
            # 仅在当前活动前台、无弹窗且未暂停时恢复原速；不修改播放位置。
            if (typ == 'video' and duration > 0 and not ended and not st.get('hidden') and not st.get('modals')
                    and not eng.pause_event.is_set() and not self._stop(eng) and same_activity(page.url, ctx.expected_url)
                    and (not ctx.started or (now >= ctx.next_drive and (vid.get('paused') or _num(vid.get('rate'), 1) != 1)))):
                ctx.started = True
                ctx.next_drive = now + 3
                await eng._eval(page.main_frame, VIDEO_DRIVE_JS, {"mute": True, "rate": 1}, default=None)
            await eng._sleep(1.0)
        return False

    def _new_player_ctx(self, eng, page, token, aid, detail, act, typ):
        """观察循环的可变状态集中管理，避免散落的局部变量。"""
        is_doc = typ in DOCUMENT_TYPES
        study = _num(activity_ext(detail).get('studyTime'), 0)
        if is_doc:
            study = max(study, _num(activity_ext({'activity': act}).get('studyTime'), 0))
        learned = learned_seconds(detail)
        start = time.monotonic()
        ctx = SimpleNamespace(
            is_doc=is_doc, study=study, name=TYPE_CN.get(typ, "活动"),
            reader_streak=0, doc_clock_seen=False, doc_checked=False, doc_hint_seen=False,
            untimed=False, start=start, last_change=start, last_value=None,
            next_log=start, next_check=start, saw_positive=False, saw_clock=False,
            popup_open=False, popup_key=f'popup:{token}:{aid}',
            expected_url=f'{self._player_origin}/learning/{token}/{aid}',
            done_streak=0, ended_at=None, learn_clicked=False, initial_zero_logged=False,
            resume_attempted=False,
            due=start + max(1, study - learned) if study else start + 90,
            last_pct=-1, started=False, load_start=start, load_since=start,
            reload_attempted=False, playing_since=None, next_drive=start,
            conflict_key=(token, aid), popup_since=None,
            q_state={"attempts": {}, "skip": set()},
            exam_mode=str(self._opt(eng, "ql_exam_mode", "exam_mode", "auto")).lower(),
        )
        return ctx

    async def _click_learn_and_wait(self, eng, page, token, aid, ctx):
        """点击「点击学习」并等待视频恢复。返回 _HANDLED 表示调用方 continue，
        返回 False 表示立即结束观察；未点击返回 None。"""
        expected = f'{self._player_origin}/learning/{token}/{aid}'
        if await eng._eval(page.main_frame, CLICK_LEARN_JS, expected, default=False):
            ctx.learn_clicked = ctx.started = True
            self._log(eng, 'info', '已直接点击「点击学习」，等待网页自动播放')
            previous = None
            for _ in range(10):
                await eng._sleep(1.0)
                if self._stop(eng) or page.is_closed():
                    return False
                if eng.pause_event.is_set():
                    break
                sample = await eng._eval(page.main_frame, PAGE_STATE_JS, default=None) or {}
                if not sample:
                    continue
                url = urlparse(sample.get('url') or '')
                if f'{url.scheme}://{url.netloc}{url.path.rstrip("/")}' != expected:
                    if not await self._hold_player(eng, '活动页面已变化，请返回原视频'):
                        return False
                    break
                if sample.get('loginHint') or sample.get('question'):
                    break
                v = sample.get('video') or {}
                pos = _num(v.get('t'), 0)
                if not sample.get('errModal') and v.get('paused') is False and not v.get('ended'):
                    if previous is not None and pos > previous:
                        self._log(eng, 'info', '视频播放位置已前进，继续观察平台记录')
                        break
                    previous = pos
                else:
                    previous = None
            else:
                if not await self._hold_player(eng, '点击学习后未确认视频恢复，请检查当前活动'):
                    return False
            return _HANDLED
        return None

    async def _handle_time_mismatch(self, eng, page):
        """平台读秒校验不通过时关闭提示（无返回值，调用方固定等待 2 秒）。"""
        # 借鉴 exe handleTimeMismatch：平台读秒校验不通过，关闭提示并放慢节奏
        nowt = time.time()
        if nowt - self._mismatch_at > 120:
            self._mismatch_at = nowt
            await eng._eval(page.main_frame, MISMATCH_CLOSE_JS, default=None)
            self._log(eng, "warn", "平台判定「学习时间和实际经过时间不符」，已关闭提示；请把学习页保持在前台，不要切走或最小化")

    async def _handle_multi_window_tip(self, eng, page, token, aid, ctx, tip, now, remaining):
        """多窗口冲突处理。返回 _HANDLED=本轮 continue，True/False=结束观察。"""
        # 借鉴 exe handleConflict：自动点「点击刷新」恢复，最多 2 次，超过则暂停等人工
        # 冲突提示出现时，先看平台是否已把本活动记为完成（角标归零/临近结束时）。
        near_done = (ctx.last_value is not None and ctx.last_value[1] in (0, 1, 2, 3)
                     and (ctx.saw_positive or ctx.saw_clock)) or (
            remaining is None and (ctx.saw_positive or ctx.saw_clock))
        if near_done:
            try:
                if await self._confirmed(eng, page, token, aid):
                    self._clear_deferred_exam(token, aid, key=ctx.popup_key)
                    return True
            except Exception:
                self._log(eng, 'warn', '片尾冲突，平台完成记录暂时不可用')
        n = self._conflict_n.get(ctx.conflict_key, 0) + 1
        self._conflict_n[ctx.conflict_key] = n
        if n <= 2:
            self._log(eng, "warn", f"平台提示「同一活动打开了多个窗口」（第 {n} 次），自动刷新本页恢复")
            await eng._sleep(1.5)
            if self._stop(eng) or page.is_closed() or not same_activity(page.url, ctx.expected_url):
                return False
            if eng.pause_event.is_set():
                return _HANDLED
            clicked = await eng._eval(page.main_frame, CONFLICT_REFRESH_JS, default=False)
            # 刷新后页面会重新申请活动详情（换发新 actToken）：必须清掉旧缓存，
            # 否则页面拿到旧响应、用已失效的 actToken 上报，会被再次判多窗口。
            self._activity_cache.clear()
            if not clicked:
                try:
                    await page.reload(wait_until="domcontentloaded", timeout=60000)
                except Exception:
                    pass
            await eng._sleep(1.0)
            ctx.started = False
            ctx.learn_clicked = False
            ctx.done_streak = 0
            ctx.saw_clock = ctx.saw_positive = False
            ctx.ended_at = None
            ctx.load_start = ctx.load_since = ctx.last_change = time.monotonic()
            return _HANDLED
        self._log(eng, "warn", f"平台多次提示多窗口冲突（第 {n} 次），已暂停，请先关闭其它正在播放本课的窗口或设备")
        if not await self._hold_player(eng, "多次被判定为同一活动多窗口学习，请关闭其它学习窗口/设备后点「继续」"):
            return False
        self._conflict_n.pop(ctx.conflict_key, None)
        ctx.last_change = time.monotonic()
        ctx.started = False
        return _HANDLED

    async def _handle_doc_reader(self, eng, page, token, aid, st, now, remaining, ctx):
        """文档阅读区状态维护。返回 _HANDLED=已返回目录(None)，False=结束观察，None=继续向下。"""
        # 不用视频位置/片尾推断阅读进度。倒计时曾出现后，即使短暂消失也不能按无时长返回。
        ctx.doc_clock_seen |= remaining is not None
        ctx.untimed = ctx.study <= 0 and not ctx.doc_clock_seen
        if st.get('hidden') or st.get('modals') or st.get('timeMismatch'):
            ctx.reader_streak = 0
        else:
            ctx.reader_streak = ctx.reader_streak + 1 if st.get('readerReady') else 0
            if (st.get('badgeDone') or st.get('doneHint')) and not ctx.doc_hint_seen:
                ctx.doc_hint_seen = True
                ctx.next_check = now
            if ctx.untimed and ctx.doc_checked and ctx.reader_streak >= 3 and now >= ctx.start + 6 and now < ctx.next_check:
                if not self._stop(eng) and not eng.pause_event.is_set() and same_activity(page.url, ctx.expected_url):
                    directory = f'{self._player_origin}/learning/{token}'
                    self._log(eng, 'info', '文档阅读区已加载，未显示计时要求；返回目录，完成状态待平台确认')
                    await self._goto(eng, page, directory)
                    if self._stop(eng) or page.is_closed() or not same_activity(page.url, directory):
                        return False
                    return _HANDLED
        return None

    async def _handle_broken_video(self, eng, page, token, aid, act, st, now, duration, ctx):
        """视频加载异常（Error Code / 75 秒无时长）处理。
        返回 _HANDLED=本轮 continue，False=结束观察，None=继续向下。"""
        # 借鉴 exe handleBrokenSection：视频 Error Code 4 / 75 秒无时长 → 刷新一次，仍失败记坏节跳过
        video_error = _int(st.get("videoError"), 0)
        broken = video_error > 0
        if duration > 0 or st.get('hidden') or st.get('modals'):
            ctx.load_since = now
        no_dur = (duration <= 0 and now - ctx.load_since >= 75 and not st.get('replay') and not st.get('question')
                  and not st.get('loginHint') and not st.get('modals'))
        if broken or no_dur:
            if st.get('hidden') or st.get('modals'):
                await eng._sleep(1.0)
                return _HANDLED
            why = f"播放器报 Error Code {video_error}" if broken else "视频 75 秒仍为 0 秒，没加载出时长"
            if not ctx.reload_attempted:
                ctx.reload_attempted = True
                self._log(eng, "warn", f"⚠️ {why}，视频没加载出来，先刷新重试一次")
                try:
                    self._activity_cache.clear()
                    await page.reload(wait_until="domcontentloaded", timeout=60000)
                except Exception:
                    pass
                await eng._sleep(2.0)
                ctx.started = False
                ctx.learn_clicked = False
                ctx.load_start = ctx.load_since = ctx.last_change = time.monotonic()
                ctx.saw_clock = ctx.saw_positive = False
                ctx.done_streak = 0
                ctx.ended_at = None
                return _HANDLED
            self._v_fail_streak += 1
            sec_title = act.get('title') or ctx.name
            course_name = getattr(self, "_current_course_name", "") or ""
            self._mark_bad_section(eng, course_name, sec_title)
            self._log(eng, "warn", f"⚠️ 刷新后仍然打不开（{why}），这一节先跳过（6 小时内不再试）：{short(sec_title, 40)}")
            self._log(eng, "warn", "视频地址打不开与账号无关，通常是本机网络/安全软件/加速器拦了视频域名；网络好些后会自动补学")
            if self._v_fail_streak >= 3:
                self._v_fail_streak = 0
                if not await self._hold_player(eng, "连续 3 节视频都加载失败，基本可以确定是本机网络问题，请检查网络（或关掉安全软件）后点「继续」"):
                    return False
            return False
        return None

    async def _handle_video_clock(self, eng, page, token, aid, st, vid, now, t, remaining, ctx):
        """视频角标/倒计时处理。返回 (结果, 生效的 remaining)：结果为 None 表示继续，
        True 表示确认完成；remaining 回传给调用方（视频分支以 badgeRemaining 为准）。"""
        # 视频只认当前活动唯一可见的角标，文档仍按原规则读取。
        remaining = st.get('badgeRemaining')
        near_exit = (remaining is None and ctx.last_value is not None and ctx.last_value[1] in (1, 2, 3)
                     and ctx.last_value[0] != int(t))
        # 倒计时从有到无：只复核一次，不立刻判完成。
        if (remaining is None and ctx.last_value is not None and ctx.last_value[1] is not None
                and ctx.last_value[1] > 0 and now >= ctx.next_check and ctx.last_value[1] in (1, 2, 3)) or (
                remaining is not None and 0 < remaining <= 3 and now >= ctx.next_check):
            try:
                done_now = await self._confirmed(eng, page, token, aid)
            except Exception:
                done_now = False
            if done_now and same_activity(page.url, ctx.expected_url) and not self._stop(eng):
                self._clear_deferred_exam(token, aid, key=ctx.popup_key)
                self._emit_progress(eng, sub_pct=100.0)
                self._log(eng, 'success', '视频学习已达标（课程清单已确认）')
                self._v_fail_streak = 0
                return True, remaining
            ctx.next_check = now + 15
            self._log(eng, 'info', '页面剩余时间临近结束，等待平台确认')
        ctx.saw_clock |= remaining is not None
        ctx.done_streak = ctx.done_streak + 1 if st.get('badgeDone') else 0
        playing = vid.get('paused') is False and t > 1
        if playing and not st.get('hidden'):
            self._v_fail_streak = 0
            if ctx.playing_since is None:
                ctx.playing_since = now
            if now - ctx.playing_since >= 65:
                self._conflict_n.pop(ctx.conflict_key, None)
        else:
            ctx.playing_since = None
        stable = ctx.done_streak >= 5 and (playing or now - ctx.load_start >= 25)
        tail_confirmed = vid.get('ended') and ctx.ended_at is not None and now - ctx.ended_at >= 4
        if st.get('doneHint') or (ctx.done_streak and (ctx.saw_clock or stable or tail_confirmed)):
            self._v_fail_streak = 0
            self._emit_progress(eng, sub_pct=100.0)
            self._clear_deferred_exam(token, aid, key=ctx.popup_key)
            self._log(eng, 'success', '视频角标已确认完成' if ctx.done_streak else '网页已提示视频学习达标')
            return True, remaining
        if vid.get('ended') and ctx.ended_at is None:
            ctx.ended_at = now
            self._log(eng, 'info', '已到片尾，等待网页确认完成')
        if remaining is not None and remaining > 0:
            ctx.saw_positive = True
        return None, remaining


    # ---------- 图文/文档/链接（页面自动计时） ----------
    async def _study_timed(self, eng, page, token, aid, detail, act, typ: str) -> bool:
        name = TYPE_CN.get(typ, "计时")
        ext = activity_ext(detail)
        study = _num(ext.get("studyTime"), 0)
        if typ in DOCUMENT_TYPES:
            study = max(study, _num(activity_ext({'activity': act}).get('studyTime'), 0))
        already = learned_seconds(detail)
        target = fmt_duration(study) if study > 0 else "以页面为准"
        saved = fmt_duration(already) if detail.get("duration") is not None else "未返回"
        if typ in COURSEWARE_TYPES:
            name = "课件"
        self._log(eng, "info", f"{name}学习要求 {target}，平台已学 {saved}（网页原生计时）")
        if act_is_must(act) and not act.get("plus") and act_type(act) not in RESOURCE_TYPES:
            for attempt in range(3):
                if self._stop(eng) or page.is_closed():
                    return False
                origin, current, path = parse_learning_url(page.url)
                if eng.pause_event.is_set() or origin != self._player_origin or current != token:
                    break
                if path.rstrip('/') != f'/learning/{token}/{aid}':
                    break
                mode = await eng._eval(page.main_frame, COURSEWARE_JS, default=None)
                if mode == 'manual':
                    if not await self._hold_player(eng, '检测到课件，请手动打开对应文件阅读，不必下载资料'):
                        return False
                    break
                if mode in ('opened', 'reading'):
                    msg = '已点击课件预览' if mode == 'opened' else '检测到阅读窗口'
                    self._log(eng, 'info', msg + '，如需翻页请手动操作；完成状态以平台为准')
                    break
                if attempt < 2:
                    await eng._sleep(0.5)
        return await self._watch_player(eng, page, token, aid, detail, act, typ)

    # ---------- 测试/考试 ----------
    async def _exam_panel_status(self, eng, page, token, aid):
        status = '未检测到可见题型，可能尚未加载'
        for attempt in range(3):
            if self._stop(eng) or page.is_closed() or eng.pause_event.is_set():
                return '检测中止'
            origin, current, path = parse_learning_url(page.url)
            if origin != self._player_origin or current != token or path.rstrip('/') != f'/learning/{token}/{aid}':
                return '当前页面与测试活动不一致'
            for frame in list(page.frames):
                try:
                    nested = frame != page.main_frame
                    if nested and not await (await frame.frame_element()).is_visible():
                        continue
                    result = await asyncio.wait_for(eng._eval(frame, EXAM_PANEL_JS, default=None), timeout=1.5)
                except Exception:
                    continue  # 动态嵌入页可能在读取时被替换
                if result == '仅标题':
                    status = '已显示标准化测试标题，尚未读到题型'
                elif isinstance(result, str) and result:
                    return ('嵌入页面' if nested else '主页面') + '已显示：' + result
            if attempt < 2:
                await eng._sleep(0.6)
        return status

    def _register_deferred_exam(self, token, aid, title, key=None):
        """登记未完成的测试题/视频弹题；平台确认完成后移除。"""
        items = getattr(self, "_pending_manual_items", None)
        if items is None:
            items = self._pending_manual_items = {}
        key = str(key or f"{token}:{aid}")
        items[key] = {"key": key, "token": token, "aid": aid, "title": title or "测试题"}

    def _clear_deferred_exam(self, token, aid, key=None):
        items = getattr(self, "_pending_manual_items", None) or {}
        items.pop(str(key or f"{token}:{aid}"), None)

    def _pending_exam_list(self):
        return list((getattr(self, "_pending_manual_items", None) or {}).values())

    async def _remind_manual_exams(self, eng, page):
        """汇总当前尚未完成的测试题/视频弹题，等待用户手动作答后继续。"""
        items = self._pending_exam_list()
        if not items:
            return
        names = "；".join(short(it.get("title") or "", 26) for it in items[:10])
        more = f" 等共 {len(items)} 个" if len(items) > 10 else ""
        self._log(eng, "warn", f"仍有 {len(items)} 个题目未自动完成：{names}{more}")
        self._log(eng, "info", "请在浏览器中手动完成题目，点软件「继续」后将核对题目状态并接着学习。")
        await self._hold_player(eng, "测试题/视频弹题待手动完成，完成后点「继续」继续学习")

    async def _solve_items(self, eng, items) -> dict:
        """items: [(key(str), text, multi(bool), [选项文字])] → {key: [选项下标]}。

        先用本机题库（含 exe 学到的题库）匹配；没有结果就返回空。
        """
        solved = {}
        try:
            qbank = self._quiz_bank(eng)
        except Exception:
            qbank = {}
        for key, text, multi, texts in (items or []):
            if not text or not texts or not any(str(t or "").strip() for t in texts):
                continue
            # exe 题库：按题干指纹 qhash 查答案字母，再按选项文字/字母还原为下标
            try:
                rec = qbank.get(qhash(text))
            except Exception:
                rec = None
            if isinstance(rec, dict) and rec.get("a"):
                letters = [str(x).upper() for x in rec.get("a") or []]
                idx = []
                al = rec.get("al") or []
                if al:
                    for t in al:
                        nt = nz_opt(t)
                        k = next((i for i, s in enumerate(texts) if nz_opt(s) == nt), None)
                        if k is not None:
                            idx.append(k)
                if not idx:
                    idx = [ord(c) - 65 for c in letters if "A" <= c <= "Z" and ord(c) - 65 < len(texts)]
                if idx:
                    solved[key] = idx
                    self._log(eng, "info", f"题库作答：{short(text, 26)} → {','.join(chr(65 + i) for i in idx if i < 26)}")
                    continue
            try:
                idx, src = await asyncio.to_thread(
                    solve_question_indices, eng, text, "checkbox" if multi else "radio",
                    [str(t or "") for t in texts])
            except Exception as e:
                idx, src = None, ""
            if idx:
                idx = [i for i in idx if isinstance(i, int) and 0 <= i < len(texts)]
                if idx:
                    solved[key] = idx
                    letters = ",".join(chr(65 + i) if i < 26 else str(i) for i in idx)
                    self._log(eng, "info", f"{src}作答：{short(text, 26)} → {letters}")
        return solved

    async def _study_exam(self, eng, page, token, aid, detail, act) -> bool:
        """章节测试题：auto=自动作答（接口提交→DOM 题库/猜测→人工兜底），manual=人工完成。"""
        qs = exam_questions(detail)
        title = short((detail.get("activity") or {}).get("title") or act.get("title"), 40)
        mode = str(self._opt(eng, "ql_exam_mode", "exam_mode", "auto")).lower()
        self._register_deferred_exam(token, aid, title)
        if mode == "manual":
            self._log(eng, "info", f"测试「{title}」按设置人工完成：请在浏览器中手动作答，提交后程序自动继续…")
            ok = await self._wait_manual_done(eng, page, token, aid, act, title)
            if ok:
                self._clear_deferred_exam(token, aid)
            return ok

        if qs:
            self._log(eng, "info", f"测试「{title}」共 {len(qs)} 题，开始自动作答")
            # 题目/选项文字是平台资源路径（fastdfs）时先拉成文字，题库 才能匹配
            if any(not (q.get("right") or []) for q in qs):
                try:
                    got = await self._resolve_fastdfs_texts(eng, page, qs)
                    if got:
                        self._log(eng, "info", f"已获取 {got} 条题目文字（平台题目资源）")
                except Exception:
                    pass
            solved_pick = await self._solve_items(eng, [
                (q.get("id"), q.get("text") or "", _is_multi(q), [option_text(o) for o in (q.get("options") or [])])
                for q in qs if not (q.get("right") or [])
            ])
            solved_map = {}
            for q in qs:
                idx = solved_pick.get(q.get("id"))
                if not idx:
                    continue
                opts = q.get("options") or []
                ids = [option_id(opts[i]) for i in idx if 0 <= i < len(opts)]
                ids = [x for x in ids if x]
                if ids:
                    solved_map[q.get("id")] = ids

            right_map = {}
            for attempt in range(1, 6):
                if self._stop(eng):
                    return False
                answers = build_test_answers(qs, right_map, attempt - 1, solved_map)
                if not answers:
                    break
                body = {"token": token, "activityId": aid, "answers": answers}
                j, err = await self._api_json(eng, page, "POST", self._learn_api(token, "/test"), body)
                if j is None or self._api_code(j) != 200:
                    msg = (j or {}).get("msg") if isinstance(j, dict) else err
                    self._log(eng, "warn", f"提交试卷失败：{short(str(msg or err), 90)}")
                    await eng._sleep(2.0)
                    continue
                status, rm = parse_test_result(j)
                if status == 1:
                    self._clear_deferred_exam(token, aid)
                    self._log(eng, "success", f"测试「{title}」已提交并通过（第 {attempt} 次提交）")
                    return True
                if not rm:
                    fixed_all = all(bool(q.get("right") or []) or bool(solved_map.get(q.get("id"))) for q in qs)
                    if fixed_all:
                        self._log(eng, "warn", f"测试已提交但未达标（actStatus={status}），平台未返回正确答案，无法自动纠正")
                        break
                    self._log(eng, "warn", f"测试已提交但未达标（actStatus={status}），换一组答案重试…")
                    await eng._sleep(1.5)
                    continue
                changed = False
                for k, v in rm.items():
                    if right_map.get(k) != v:
                        right_map[k] = v
                        changed = True
                if not changed:
                    break
                self._log(eng, "info", f"已拿到正确答案，按正确答案重新提交（第 {attempt + 1} 次）…")
                await eng._sleep(1.0)
            self._log(eng, "warn", f"测试「{title}」接口自动作答未通过，改为从页面 DOM 自动作答…")
        else:
            self._log(eng, "info", f"测试「{title}」接口未返回题目，改为从页面识别题目（DOM 兜底）…")

        dom_res = await self._study_exam_dom(eng, page, token, aid, act, title)
        if dom_res is True:
            self._clear_deferred_exam(token, aid)
            return True
        self._log(eng, "warn", f"测试「{title}」自动作答未完成，转为人工完成，完成后程序自动继续…")
        ok = await self._wait_manual_done(eng, page, token, aid, act, title)
        if ok:
            self._clear_deferred_exam(token, aid)
        return ok

    async def _study_exam_dom(self, eng, page, token, aid, act, title):
        """接口没返回题目/接口提交未过时的兜底：从页面 DOM 读题 → 题库 或轮换猜 → 点选项提交 → 学习正确答案重试。

        返回 True/False；页面上也识别不到题目时返回 None（由调用方转人工）。
        """
        groups = await eng._eval(page.main_frame, DOM_EXAM_JS, default=None)
        if not isinstance(groups, list) or not groups:
            return None
        groups = [g for g in groups if isinstance(g, dict) and g.get("options")]
        if not groups:
            return None
        self._log(eng, "info", f"页面识别到测试题：共 {len(groups)} 题")

        picked = await self._solve_items(eng, [
            (str(gi), str(g.get("text") or ""), bool(g.get("multi")),
             [str(o.get("text") or "") for o in (g.get("options") or []) if isinstance(o, dict)])
            for gi, g in enumerate(groups)
        ])

        for attempt in range(1, 4):
            if self._stop(eng):
                return False
            ans = []
            for gi, g in enumerate(groups):
                n = max(1, len(g.get("options") or []))
                if str(gi) in picked:
                    ans.append(sorted(picked[str(gi)]))
                elif g.get("multi"):
                    ans.append(list(range(n)) if attempt == 1 else list(range(max(1, n - (attempt - 1)))))
                else:
                    ans.append([(attempt - 1) % n])
            res = await eng._eval(page.main_frame, DOM_ANSWER_EXAM_JS, {"answers": ans}, default=None)
            if not isinstance(res, dict) or not res.get("ok"):
                reason = res.get("reason") if isinstance(res, dict) else "无响应"
                self._log(eng, "warn", f"页面答题脚本未生效（{short(reason, 50)}），改为人工完成")
                break
            self._log(eng, "info", f"已在页面作答并点击「{res.get('button') or '提交'}」（第 {attempt} 次，DOM 兜底）")
            await eng._sleep(1.2)
            cf = await eng._eval(page.main_frame, CONFIRM_EXAM_JS, default=None)
            if isinstance(cf, dict) and cf.get("clicked"):
                self._log(eng, "info", f"已点击确认弹窗「{short(cf.get('text'), 10)}」")
            await eng._sleep(1.5)
            # 交卷后平台会把【正确答案】印在题下：顺手学进本机题库，下次直接答对
            try:
                hv = await eng._eval(page.main_frame, DOM_QUIZ_HARVEST_JS, default=None)
                if isinstance(hv, list) and hv:
                    bank = self._quiz_bank(eng)
                    learned = 0
                    for item in hv:
                        if not isinstance(item, dict):
                            continue
                        stem = str(item.get("stem") or "").strip()
                        letters = [str(x).upper() for x in (item.get("letters") or []) if str(x).strip()]
                        if not stem or not letters:
                            continue
                        k = qhash(stem)
                        if bank.get(k) and bank[k].get("a") == letters:
                            continue
                        opt_texts = item.get("optTexts") or []
                        al = [opt_texts[ord(c) - 65] for c in letters if "A" <= c <= "Z" and ord(c) - 65 < len(opt_texts)]
                        bank[k] = {"q": stem, "a": letters, "al": al, "t": time.time()}
                        learned += 1
                    if learned:
                        self._quiz_bank_save(eng, bank)
                        self._log(eng, "info", f"已从页面解析学到 {learned} 道题的正确答案，存入本机题库")
            except Exception:
                pass
            d2 = await self._activity_done(eng, page, token, aid, act)
            if d2:
                self._log(eng, "success", f"测试「{title}」已提交并通过（第 {attempt} 次，DOM 兜底）")
                return True
            rt = await eng._eval(page.main_frame, DOM_RETAKE_JS, default=None)
            if isinstance(rt, dict) and rt.get("clicked"):
                self._log(eng, "info", f"已点击「{short(rt.get('text'), 10)}」重新作答…")
                await eng._sleep(1.5)
            else:
                await eng._sleep(1.0)
        return False

    async def _wait_manual_done(self, eng, page, token, aid, act, title) -> bool:
        """等用户手动完成当前活动（轮询接口状态），最长 40 分钟。"""
        panel = await self._exam_panel_status(eng, page, token, aid)
        self._log(eng, 'info', f'测试「{title}」活动 {aid}：{panel}；等待平台确认。')
        deadline = time.time() + 2400
        last_note = 0.0
        while not self._stop(eng):
            if eng.pause_event.is_set():
                await eng._wait_if_paused()
            if self._stop(eng) or page.is_closed():
                return False
            if time.time() > deadline:
                self._log(eng, "warn", f"等待人工完成「{short(title, 30)}」超时，稍后重试")
                return False
            if await self._activity_done(eng, page, token, aid, act):
                self._log(eng, "success", f"平台已确认测试完成：{short(title, 40)}（活动 {aid}）")
                return True
            if time.time() - last_note > 30:
                last_note = time.time()
                self._log(eng, "info", f"等待在页面中手动完成「{short(title, 30)}」…（完成后自动继续）")
            await eng._sleep(3.0)
        return False

    # ---------- 视频中途弹题（借鉴 exe popupQuizFlow / waitPopupManual） ----------
    async def _answer_video_question(self, eng, page, detail, t: float, q_state: dict):
        """操作后回主循环重新观察；无法确认时转人工，不关闭弹窗。"""
        groups = video_question_groups(detail)
        if not groups:
            q_state['reason'] = '网页已显示弹题，但当前活动数据中未读到题目'
            return 'wait'
        key = pick_question_key(groups, t, q_state['skip'])
        if key is None:
            q_state['reason'] = '无法确认当前弹题与活动数据的对应关系'
            return 'wait'
        qs = groups.get(key) or []
        attempt = q_state["attempts"].get(key, 0)
        ans = build_video_question_answers(qs, attempt)
        res = await eng._eval(page.main_frame, ANSWER_VIDEO_QUESTION_JS, {"answers": ans}, default=None)
        if not isinstance(res, dict) or not res.get('ok') or not res.get('submitted'):
            return 'wait'
        q_state['attempts'][key] = attempt + 1
        q_state['answered'] = len(qs)
        # 请求是否被平台接受未知，不重复提交。下次仍见题目时由人工接管。
        q_state['skip'].add(key)
        return 'observe'

    # ---------- 课程评价（5 星 + 评语 10~100 字 + 提交验证），借鉴 exe tryEvaluate ----------
    async def _try_evaluate(self, eng, page, lesson, course_name):
        auto = self._opt(eng, "ql_auto_eval", "auto_eval", True)
        if isinstance(auto, str):
            auto = auto.strip().lower() not in ("0", "false", "no", "off", "关", "关闭", "")
        if not auto:
            return False
        key = str(lesson.get("id") or course_name)
        if key in self._eval_done:
            return False
        try:
            if self._stop(eng) or page.is_closed():
                return False
            r = await eng._eval(page.main_frame, EVAL_OPEN_JS, default=None)
            if not isinstance(r, dict) or not r.get("entry"):
                self._log(eng, "info", "未找到「评价」入口，跳过课程评价（学时照常记录）")
                self._eval_done.add(key)
                return False
            st = {"modal": True} if r.get("modal") else None
            if not r.get("modal"):
                for _ in range(16):
                    await eng._sleep(0.4)
                    if self._stop(eng) or page.is_closed():
                        return False
                    st = await eng._eval(page.main_frame, EVAL_STATE_JS, default=None)
                    if isinstance(st, dict) and st.get("modal"):
                        break
            if not isinstance(st, dict) or not st.get("modal"):
                self._log(eng, "info", "点了「评价」但评价框没出来（可能这门课已评过），跳过")
                self._eval_done.add(key)
                return False
            stars = 0
            for _ in range(2):
                rr = await eng._eval(page.main_frame, EVAL_RATE_JS, {"n": 5}, default=None)
                stars = _int((rr or {}).get("stars"), 0) if isinstance(rr, dict) else 0
                if stars >= 5:
                    break
                await eng._sleep(0.3)
            if stars < 5:
                self._log(eng, "warn", f"课程评价星级只点到 {stars}/5，未提交（评分不足按钮点不动）")
                return False
            text = fit_eval_text(self._opt(eng, "ql_eval_text", "eval_text", ""), "")
            await eng._eval(page.main_frame, EVAL_FILL_JS, {"text": text}, default=None)
            await eng._sleep(0.7)
            btn_ok = False
            for _ in range(12):
                ss = await eng._eval(page.main_frame, EVAL_STATE_JS, default=None)
                if isinstance(ss, dict) and ss.get("hasSubmit") and not ss.get("disabled"):
                    btn_ok = True
                    break
                await eng._sleep(0.3)
            if not btn_ok:
                self._log(eng, "warn", f"评价提交按钮仍为灰色（评分 {stars} 分、评语 {len(text)} 字），本次未提交")
                return False
            sr = await eng._eval(page.main_frame, EVAL_SUBMIT_JS, default=None)
            if not (isinstance(sr, dict) and sr.get("ok")):
                self._log(eng, "warn", "评价提交按钮点击失败，本次未提交")
                return False
            ok = False
            for _ in range(15):
                await eng._sleep(0.4)
                ss = await eng._eval(page.main_frame, EVAL_STATE_JS, default=None)
                if isinstance(ss, dict) and (ss.get("modal") is False or ss.get("success")):
                    ok = True
                    break
            tip = await eng._eval(page.main_frame, EVAL_TIP_JS, default="") or ""
            if ok:
                self._eval_done.add(key)
                self._log(eng, "success", f"已提交 5 星评价（评语 {len(text)} 字）" + (f"，平台提示：{short(str(tip), 60)}" if tip else ""))
            else:
                self._log(eng, "warn", "点了提交但评价框没关，可能没成功（下次进这门课会再试一次）")
            await eng._sleep(0.8)
            return ok
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self._log(eng, "warn", f"课程评价环节异常，已跳过：{type(e).__name__}: {short(str(e), 80)}")
            return False

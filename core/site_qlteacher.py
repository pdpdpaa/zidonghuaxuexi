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
    "exam_mode": "auto",                                # auto=忽略测试题（不自动作答，看完视频/课件后提醒手动完成） / manual=人工完成（遇考试暂停）
    "finished_statuses": [1, 2],                        # yxjc 课程：1 已完成 / 2 超时完成
}

SKIP_TYPES = {"homework", "assignment"}                 # 作业/任务类，平台自身也会从学习活动里过滤
COURSEWARE_TYPES = {"courseware", "ppt", "pptx", "pdf", "docx", "slides"}
TEXT_TYPES = {"teletext", "txt", "text"}
TIMED_TYPES = TEXT_TYPES | {"doc", "document", "link"} | COURSEWARE_TYPES
EXAM_TYPES = {"exam", "test", "testpaper"}
RESOURCE_TYPES = {"resource"}
# 测试题已忽略（不自动作答）：继续视频/课件，全部看完后统一提醒手动完成
EXAM_SKIPPED = object()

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


CHAPTER_ROWS_JS = r"""() => {
  const visible = e => e.getClientRects().length && getComputedStyle(e).visibility === 'visible';
  const text = e => (e.innerText || '').trim();
  const labels = [...document.querySelectorAll('body *')].filter(e => !e.children.length && visible(e));
  const heading = labels.find(e => text(e) === '课程章节');
  if (!heading) return [];
  const rows = [];
  for (const badge of labels) {
    if (text(badge) !== '必学' || !(heading.compareDocumentPosition(badge) & 4)) continue;
    let row = badge.parentElement;
    while (row && row !== document.body) {
      const raw = text(row);
      if (raw.includes('课程章节') || raw.split('必学').length > 2) break;
      const title = raw.replace(/^必学\s*/, '').replace(/\s*(已完成|未完成|未学习|学习中|进行中)$/, '').trim();
      if (title) {
        rows.push({title, done:/已完成$/.test(raw)});
        break;
      }
      row = row.parentElement;
    }
  }
  return rows;
}"""


def chapter_selection(acts, rows, missing=None):
    """按可见必学行匹配；同名条目只在数量一致时按章节顺序配对。"""
    def key(title):
        text = re.sub(r'[\s\u200b\ufeff]+', '', str(title or ''))
        return re.sub(r'^(?:【课件】|\[课件\])', '', text).replace('《', '').replace('》', '')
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
    base = required_course_activities(acts)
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
    """选项文字（用于题库匹配 / AI 作答 / 页面文本对照）。"""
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


def build_video_question_answers(questions: list, attempt: int = 0) -> list:
    """为视频弹题生成每题要点的选项下标列表。

    平台在 video 弹题数据里直接下发选项 right 标记，优先使用；
    没有标记或连续提交失败时按 attempt 轮换组合重试。
    """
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
                # 已用 right 标记仍失败：轮换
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

    优先级：上次交卷返还的正确答案 > 题目自带 right 标记 > 题库/AI 等求解结果(solved_map) > 轮换猜测。
    （right 标记是平台下发的最权威答案，不能被题库/AI 结果覆盖。）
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


def solve_question_indices(eng, text: str, qtype: str, option_texts: list, ai_errors: list = None):
    """用本地题库 / OpenAI 兼容 AI 为一道题选答案，返回 (选项下标列表或 None, 来源说明)。

    遵循界面「答题来源」设置：题库优先 + AI兜底 / 仅题库 / 仅AI；AI 未配置完整时自动跳过（不报错、不阻塞）。
    """
    from . import quiz as _quiz
    src = str(((eng.settings or {}) if hasattr(eng, "settings") else {}).get("quiz_source") or "题库优先 + AI兜底")
    texts = [str(t or "") for t in (option_texts or [])]
    if not texts:
        return None, ""
    opts = [((_quiz.LETTERS[i] if i < len(_quiz.LETTERS) else str(i)), texts[i]) for i in range(len(texts))]
    if src != "仅AI" and text:
        try:
            bank = list(getattr(eng, "_bank", None) or [])
            m = _quiz.match_bank(text, opts, bank)
        except Exception:
            m = None
        if m and m[0]:
            return list(m[0]), "题库"
    if src != "仅题库":
        s = (getattr(eng, "settings", None) or {})
        if str(s.get("ai_base_url") or "").strip() and str(s.get("ai_api_key") or "").strip() and str(s.get("ai_model") or "").strip():
            try:
                idx = _quiz.ask_ai(s, text, qtype, opts)
                if idx:
                    return list(idx), "AI"
            except Exception as e:
                if ai_errors is not None:
                    ai_errors.append(str(e))
    return None, ""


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

_ACTIVE_QUESTION_JS = r"""() => {
  const visible = el => el.getClientRects().length > 0 &&
    getComputedStyle(el).visibility === 'visible' && !el.closest('[hidden],[aria-hidden=true]') &&
    (!el.checkVisibility || el.checkVisibility({opacityProperty:true,visibilityProperty:true}));
  const root = document.querySelector('app-learning-video-question');
  if (!root || !visible(root)) return null;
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
  const m = bodyText.match(/剩余(?:学习)?(?:时长|时间|学时)\s*[:：]?\s*(?:(\d{1,3})[:：])?(\d{1,3})[:：]([0-5]\d)(?!\d)/);
  return {
    remaining: m ? Number(m[1] || 0) * 3600 + Number(m[2]) * 60 + Number(m[3]) : null,
    hidden: document.hidden, url: location.href, title: document.title,
    hasVideo: !!v, video: vs,
    learnButton: Array.from(document.querySelectorAll('button,a,[role="button"],.ant-btn')).some(e => vis(e) && txt(e) === '点击学习'),
    question: question, modals: modals.slice(0, 4), errModal: errModal,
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
  if (!document.hidden && v.paused && !v.ended && !document.querySelector('.ant-modal, app-learning-video-question')) {
    try { v.play().catch(() => {}); } catch (e) {}
  }
  return {ok: true, changed: changed};
}"""

ANSWER_VIDEO_QUESTION_JS = r"""(args) => {
  const root = (""" + _ACTIVE_QUESTION_JS + r""")();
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
  if (!submit || submit.disabled || !submit.getClientRects().length || submit.getAttribute('aria-disabled') === 'true' || getComputedStyle(submit).visibility !== 'visible') return {ok:false, submitted:false};
  try { submit.click(); } catch (e) { return {ok:false, submitted:false}; }
  return {ok:true, questions:items.length, clicked, submitted:true};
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
      // 题干通常在题目 <li> 的头部（如 li > div.d-flex > strong(题型) + div(题干)），
      // 选项 label 的父级只是选项容器，拿它取不到题干，所以优先用包含全部选项的 <li> 作题目容器
      let holder = gs[0].parentElement || root;
      try {
        const li = gs[0].closest ? gs[0].closest('li') : null;
        if (li && li !== root && li.contains(gs[0]) && gs.every(l => li.contains(l))) holder = li;
      } catch (e) {}
      let stem = __clean(holder.innerText || '');
      // 去掉题型标签（strong 里的 "1、 【多选题】" 之类）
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
      // 已完成/已公布答案的页面会在题干后带「【正确答案】:A,B」等，去掉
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
        项目整体进度 = (项目已完成课程数 + 当前课程进度) / 项目课程总数。"""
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
            if sub_pct is not None and done_a < total_a:
                detail = f"当前课程《{name}》活动 {max(1, min(idx, total_a))}/{total_a} · 进度 {int(sub)}%"
            else:
                detail = f"当前课程《{name}》· 已完成 {min(done_a, total_a)}/{total_a} 个活动"
        elif total_l > 0:
            detail = f"课程清单 · 已完成 {base_done}/{total_l} 门课程"
        else:
            detail = ""
        self._report_progress(eng, overall, detail,
                              done=(total_l > 0 and base_done >= total_l and (total_a == 0 or done_a >= total_a)))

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
        """题库/AI 兜底前：把仍是平台资源路径（fastdfs 如 2015/M00/...txt）的题干/选项拉成纯文字。

        平台 examItems 里的 title 只是资源路径，前端再用 getTxtContent 拉成 <p>…</p> 显示；
        这里直接从资源站取文字回填到 question["text"] / option["content"]，否则题库/AI 拿到的是一串路径。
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
            self._log(eng, "error", "无法识别项目编号：请填写形如 https://yxjc.qlteacher.com/project/cz2026/lesson/learn 的课程页网址")
            eng._set_status("出错")
            return "error"

        self._log(eng, "info", "已识别为教师教育网（山东省教师教育网 / 智慧学习平台），启用专用学习流程")
        self._log(eng, "info", f"项目编号：{self.project_id}｜课程页：{short(self.url, 90)}")
        emode = str(self._opt(eng, 'ql_exam_mode', 'exam_mode', 'auto')).lower()
        self._log(eng, "info", f"学习参数：倍速={_num(eng.settings.get('playback_rate'), 1.0):g}×，静音={bool(eng.settings.get('mute', True))}，"
                              f"考试处理={'人工完成（遇考试暂停）' if emode == 'manual' else '忽略测试题（不自动作答，看完视频/课件后提醒手动完成）'}，"
                              f"自动监测={'开' if self._opt(eng, 'ql_monitor', 'monitor', False) else '关'}")

        if not await self._ensure_login(eng, page):
            return "stopped" if self._stop(eng) else "error"

        # 第一轮先只学视频/课件（跳过全部测试题），全部看完后再统一处理测试题
        defer_exams = True
        while not self._stop(eng):
            if eng.pause_event.is_set():
                await eng._wait_if_paused()
            page = await eng._current_page()
            if page is None:
                await eng._sleep(1.0)
                continue
            await self._goto_course_page(eng, page)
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
            todo = [l for l in lessons if lesson_need_learn(l, finished_statuses)]
            # 界面进度条：项目课程整体进度
            self._proj = {"total": len(lessons), "done": max(0, len(lessons) - len(todo))}
            self._lesson_ctx = {}
            self._emit_progress(eng)
            self._log(eng, "info", f"课程清单：共 {len(lessons)} 门，已完成 {len(lessons) - len(todo)} 门，待学 {len(todo)} 门")
            for l in lessons:
                st = lesson_status(l)
                mark = "✔" if lesson_done(l, finished_statuses) else "·"
                self._log(eng, "info", f"  {mark} [{STATUS_CN.get(st, str(st))}] {short(l.get('name') or l.get('id'), 52)}")

            if not todo:
                self._log(eng, "success", f"本项目全部课程已学完（共 {len(lessons)} 门）")
                if not await self._monitor_wait(eng, page):
                    return "completed" if not self._stop(eng) else "stopped"
                continue

            progressed = False
            self._deferred_exam_count = 0
            self._deferred_exam_items = []
            self._nonexam_attempted = 0
            only_exams_verified = True
            for lesson in todo:
                if self._stop(eng):
                    break
                if eng.pause_event.is_set():
                    await eng._wait_if_paused()
                if self._stop(eng):
                    return "stopped"
                self._lesson_exams_only = False
                try:
                    ok = await self._study_lesson(eng, page, lesson, defer_exams=defer_exams)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    self._log(eng, "warn", f"课程处理异常（稍后重试）：{type(e).__name__}: {short(str(e), 100)}")
                    ok = False
                if ok:
                    progressed = True
                if not self._lesson_exams_only:
                    only_exams_verified = False

            if self._stop(eng):
                return "stopped"
            if not progressed:
                if only_exams_verified and self._deferred_exam_count and not self._nonexam_attempted:
                    # 视频/课件已全部看完，只剩被忽略的测试题：只提醒手动完成（暂停保持浏览器，不答不催）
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
    async def _study_lesson(self, eng, page, lesson: dict, defer_exams: bool = False) -> bool:
        lid = str(lesson.get("id") or "")
        name = lesson.get("name") or lesson.get("title") or lid
        st = lesson_status(lesson)
        eng._set_status(f"课程：{short(name, 14)}")
        self._log(eng, "info", "──────────────────────────────────────────")
        self._log(eng, "info", f"进入课程：{short(name, 60)}（当前状态：{STATUS_CN.get(st, str(st))}）")

        if not self._on_site(page.url or "") or self._is_login_host(page.url or ""):
            await self._goto_course_page(eng, page)
        if self._is_login_host(page.url or ""):
            if not await self._ensure_login(eng, page):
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
        self._log(eng, "info", f"学习地址：{short(learn_url, 100)}")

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

        all_acts = flatten_activities(course)
        acts = required_course_activities(all_acts)
        chapter_done = set()
        if course.get('finished') is not True and (acts or any(
                act_type(a) in COURSEWARE_TYPES | RESOURCE_TYPES | {'doc', 'document'} for a in all_acts)):
            # 仅在目录页读取，播放期间不扫描、不查清单。资料区也可能带 mustLearn。
            rows = []
            for attempt in range(4):
                if self._stop(eng) or page.is_closed():
                    return False
                rows = await eng._eval(page.main_frame, CHAPTER_ROWS_JS, default=[]) or []
                if isinstance(rows, list) and rows:
                    break
                if attempt < 3:
                    await eng._sleep(0.5)
            else:
                self._log(eng, 'warn', '未识别到「课程章节」中的必学标记，不按资料清单启动学习，请检查课程页')
                return False
            missing = []
            acts = chapter_candidates(all_acts, rows)
            chapter_ids, chapter_done = chapter_selection(acts, rows, missing)
            for title in missing:
                self._log(eng, 'warn', f'必学章节未唯一匹配：{title}')
            if not chapter_ids:
                self._log(eng, 'warn', '章节必学项与活动清单无法匹配，未打开任何资料')
                return False
            if len(chapter_ids) != len(rows):
                self._log(eng, 'warn', f'章节必学行 {len(rows)} 条，匹配 {len(chapter_ids)} 条，未匹配项请人工核实')
            self._log(eng, 'info', f'课程章节：匹配必学 {len(chapter_ids)} 项，排除未匹配活动 {len(acts)-len(chapter_ids)} 项')
            acts = [a for a in acts if str(a['id']) in chapter_ids]
        target = [a for a in acts if str(a['id']) not in chapter_done and not act_is_done(course, a)]

        if not target:
            if course.get("finished") is True:
                self._log(eng, "success", f"课程已无未完成活动：{short(name, 46)}")
                self._mark_course(eng, lesson, name)
                self._lesson_ctx = {"name": short(name, 22), "total": 1, "done": 1, "idx": 1}
                self._emit_progress(eng, sub_pct=100.0)
                return True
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
        done_after = 0
        last_played_type = None
        skipped_here = 0
        deferred_here = 0
        for i, act in enumerate(target, 1):
            if self._stop(eng):
                break
            if eng.pause_event.is_set():
                await eng._wait_if_paused()
            aid = str(act.get("id"))
            title = act.get("title") or act.get("name") or aid
            typ = act_type(act)
            if typ in EXAM_TYPES and defer_exams and str(self._opt(eng, "ql_exam_mode", "exam_mode", "auto")).lower() != "manual":
                # 自动模式：忽略全部测试题，优先看完视频/课件；看完后统一提醒手动完成
                deferred_here += 1
                self._register_deferred_exam(token, aid, title)
                self._log(eng, "info", f"[{i}/{len(target)}] 测试题：{short(title, 52)}（已忽略，不自动作答；看完视频/课件后提醒手动完成）")
                continue
            if typ not in EXAM_TYPES:
                self._nonexam_attempted = getattr(self, "_nonexam_attempted", 0) + 1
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
            # 跳过的独立测试不改变最后实际播放的活动类型。
            if ok is not EXAM_SKIPPED:
                last_played_type = typ
            if ok is EXAM_SKIPPED:
                if typ not in EXAM_TYPES:
                    self._nonexam_attempted -= 1
                skipped_here += 1
                if not self._stop(eng):
                    self._log(eng, "info", f"[{i}/{len(target)}] 已跳过该考试，先继续下一项：{short(title, 52)}")
            elif ok:
                logged_ids.add(aid)
                pending_ids.discard(aid)
                done_after = len(logged_ids)
                self._log(eng, "success", f"[{i}/{len(target)}] 已完成：{short(title, 52)}")
                self._mark_activity(eng, token, act, title)
                self._lesson_ctx["done"] = done_after
                self._emit_progress(eng)
            elif ok is None and not self._stop(eng):
                if aid not in logged_ids:
                    pending_ids.add(aid)
                    logged_ids.add(aid)
                done_after = len(logged_ids)
                self._lesson_ctx['done'] = done_after
                self._emit_progress(eng)
                reason = '页面剩余未显示' if typ == 'video' else '已返回课程目录'
                self._log(eng, "info", f"[{i}/{len(target)}] {reason}，继续下一项，平台记录待确认：{short(title, 52)}")
            elif not self._stop(eng):
                self._log(eng, "warn", f"[{i}/{len(target)}] 未完成：{short(title, 52)}（将在下一轮重试）")

        # 3) 刷新课程状态
        if done_after == 0 and (skipped_here or deferred_here) and not self._stop(eng):
            self._log(eng, "info", f"本课程剩余 {skipped_here + deferred_here} 个测试题已忽略（不自动作答），待视频/课件全部看完后提醒手动完成：{short(name, 46)}")
        total_ids = {str(a['id']) for a in target}
        self._log(eng, 'info', f'课程进度（本轮日志）：已学 {len(logged_ids)}/{len(total_ids)} 项，'
                  f'明确完成 {len(logged_ids - pending_ids)} 项，换项待确认 {len(pending_ids)} 项（{short(name, 46)}）')
        course2 = await self._fetch_course_json(eng, page, token)
        if course2 is not None:
            acts2 = flatten_activities(course2)
            ids = {str(a['id']) for a in acts}
            plain = [a for a in acts2 if str(a['id']) in ids]
            done2 = sum(1 for a in plain if str(a['id']) in chapter_done or act_is_done(course2, a))
            all_done = course2.get("finished") is True
            self._log(eng, "success" if all_done else "info",
                      f"平台记录（仅供对照）：必学项已确认 {done2}/{len(plain)}（{short(name, 46)}）")
            if all_done:
                self._mark_course(eng, lesson, name)
        if (last_played_type == "video" and not self._stop(eng)
                and not page.is_closed() and not eng.pause_event.is_set()):
            await self._goto_course_page(eng, page)
        self._lesson_exams_only = (skipped_here + deferred_here == len(target)
                                   and not self._stop(eng) and not page.is_closed())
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

    # ---------------- 单个活动 ----------------
    async def _study_activity(self, eng, page, token, act, course) -> bool:
        aid = str(act.get("id"))
        typ = act_type(act)
        if typ == "video" or typ in TIMED_TYPES:
            # 进入前不发详情请求。只复用当前页面自己加载的这一个活动的响应。
            path = self._learn_api(token, f"/activity/{aid}")
            while self._duplicate_player(eng, page, token):
                if not await self._hold_player(eng, '切换活动前发现同一课程的重复页，请关闭重复页'):
                    return False
            response = None
            loads = 0

            def capture(r):
                nonlocal response, loads
                u = urlparse(r.url)
                if (u.netloc == urlparse(self._player_origin).netloc and u.path == path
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
                        if self._api_code(payload) == 200 and isinstance(payload.get("data"), dict):
                            detail = payload["data"]
                    except Exception:
                        self._log(eng, "warn", "未读到页面活动数据，改用页面倒计时和课程清单核对。")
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
        study = _num(activity_ext(detail).get("studyTime"), 0)
        learned = learned_seconds(detail)
        name = TYPE_CN.get(typ, "活动")
        start = time.monotonic()
        last_change = start
        last_value = None
        next_log = start
        next_check = start
        saw_positive = False
        learn_clicked = False
        initial_zero_logged = False
        resume_attempted = False
        due = start + max(1, study - learned) if study else start + 90
        last_pct = -1
        started = False
        # 教师教育网只记已完成的活动；续播位置完全交给网页，不写本地时间断点。

        while not self._stop(eng):
            if eng.pause_event.is_set():
                await eng._wait_if_paused()
                last_change = time.monotonic()
                if self._stop(eng):
                    return False
            if page.is_closed():
                return False
            # 仅检查本浏览器已知标签，不发请求，不主动关闭其他页面。
            if self._duplicate_player(eng, page, token):
                if not await self._hold_player(eng, '播放期间发现同一课程的重复页，请关闭重复页'):
                    return False
                last_change = time.monotonic()
                continue
            st = await eng._eval(page.main_frame, PAGE_STATE_JS, default=None)
            now = time.monotonic()
            if not isinstance(st, dict):
                if now - last_change > 90:
                    if not await self._hold_player(eng, "暂时无法读取活动页面"):
                        return False
                    last_change = time.monotonic()
                await eng._sleep(1.0)
                continue
            vid = st.get("video") or {}
            t, duration = _num(vid.get("t"), 0), _num(vid.get("d"), 0)
            remaining = st.get("remaining")
            tip = str(st.get("errModal") or "")
            if self._is_multi_window_tip(tip):
                self._log(eng, 'warn', f'平台提示冲突：本次观察 {fmt_duration(now - start)}，'
                          '当前浏览器未检测到同课程重复页，其他浏览器或设备状态未知')
            if (typ == 'video' and not learn_clicked and st.get('learnButton')
                    and not (st.get('loginHint') or st.get('hidden') or st.get('question'))
                    and not tip
                    and not self._duplicate_player(eng, page, token)):
                expected = f'{self._player_origin}/learning/{token}/{aid}'
                if await eng._eval(page.main_frame, CLICK_LEARN_JS, expected, default=False):
                    learn_clicked = started = True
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
                    last_change = time.monotonic()
                    continue
            if tip:
                reason = "多窗口冲突" if self._is_multi_window_tip(tip) else "页面提示"
                if not await self._hold_player(eng, f"{reason}（{fmt_duration(t)}）：{short(tip, 90)}"):
                    return False
                last_change = time.monotonic()
                started = False
                continue
            if st.get("loginHint") or self._is_login_host(page.url or ""):
                if not await self._hold_player(eng, "请手动登录并返回当前活动"):
                    return False
                continue
            if st.get("question"):
                # 题目交给用户处理，不选择、提交、重试或关闭。
                if not await self._hold_player(eng, "网页显示题目，请手动处理"):
                    return False
                last_change = time.monotonic()
                await eng._sleep(1.0)
                continue

            if not st.get("modals"):
                resume_attempted = False
            elif (typ == "video" and not resume_attempted and vid.get("paused") and not vid.get("ended")
                  and not st.get("hidden") and any("上次" in m for m in st["modals"])):
                resume_attempted = True
                if await eng._eval(page.main_frame, RESUME_VIDEO_JS, default=False):
                    self._log(eng, "info", "已点击断点续播，等待播放器恢复")
                    await eng._sleep(1.0)
                    continue

            if typ == 'video' and remaining is not None and remaining > 0:
                saw_positive = True
            initializing = (typ == "video" and not saw_positive and now - start < 15
                            and not st.get("doneHint") and not vid.get("ended")
                            and (remaining == 0 or (initial_zero_logged and remaining is None)))
            if initializing:
                if not initial_zero_logged:
                    self._log(eng, "info", "视频倒计时初始化中，暂不核对课程清单")
                    initial_zero_logged = True
                remaining = None
            value = (int(t), remaining)
            if value != last_value:
                last_change, last_value = now, value
            if now >= next_log and (duration or remaining is not None):
                pos = f"播放位置 {fmt_duration(t)} / {fmt_duration(duration)}" if duration else name
                left = fmt_duration(remaining) if remaining is not None else "未显示"
                if typ == "video" and remaining is None and (initializing or (not saw_positive and now - start < 15)):
                    left = "初始化中"
                elif typ == "video" and remaining is None and not saw_positive and (vid.get('paused') or vid.get('ended')):
                    left = "播放器已停止，未取得倒计时"
                self._log(eng, "info", f"{pos}，页面剩余 {left}")
                if typ == "video" and left == "未显示":
                    return None  # 仅按本次日志换项，不重读页面，整课统一核对。
                next_log = now + 60
            if study > 0 and remaining is not None:
                pct = (study - remaining) * 100 / study
            else:
                pct = t * 100 / duration if duration > 0 else 0
            pct = max(0, min(99, int(pct)))
            if pct != last_pct:
                self._emit_progress(eng, sub_pct=pct)
                last_pct = pct

            ended = vid.get("ended")
            ready = st.get("doneHint") or remaining == 0 or ended or (remaining is None and now >= due)
            if typ == 'video' and st.get('doneHint'):
                self._emit_progress(eng, sub_pct=100.0)
                self._log(eng, 'success', '网页已提示视频学习达标')
                return True
            if typ != 'video' and not initializing and ready and now >= next_check:
                self._log(eng, "info", '核对课程清单：' + ('课件' if typ in COURSEWARE_TYPES else name))
                if await self._confirmed(eng, page, token, aid):
                    self._emit_progress(eng, sub_pct=100.0)
                    self._log(eng, "success", f"{name}学习已达标（课程清单已确认）")
                    return True
                next_check = now + (15 if ended or remaining == 0 or st.get("doneHint") else 60)
            if now - last_change >= (90 if typ == "video" or remaining is not None else max(180, study + 90)):
                if not await self._hold_player(eng, "页面进度未变化，尚未确认完成，请检查播放和网络状态"):
                    return False
                last_change = time.monotonic()
                next_check = last_change
                continue
            # 只在首次挂载时启动播放器，尊重网页暂停、切后台和用户暂停；不跳播或从头重播。
            if (typ == "video" and not started and duration > 0 and not ended
                    and not st.get("hidden") and not st.get("modals")):
                started = True
                await eng._eval(page.main_frame, VIDEO_DRIVE_JS, {"mute": True, "rate": 1}, default=None)
            await eng._sleep(1.0)
        return False

    async def _dismiss_video_question(self, eng, page) -> bool:
        """弹题缺少数据/多次提交仍不过时，尝试点弹窗内的「关闭/取消/跳过」按钮（找不到返回 False）。"""
        try:
            r = await eng._eval(
                page.main_frame,
                "() => { const r=document.querySelector('app-learning-video-question'); if(!r) return {ok:true}; "
                "const b=Array.from(r.querySelectorAll('button')).find(x=>/关闭|取消|跳过/.test(x.innerText||'')); "
                "if(b){ try{b.click();}catch(e){} return {ok:true, clicked:true}; } "
                "const x=r.querySelector('.ant-modal-close,[class*=\"close\"]'); "
                "if(x){ try{x.click();}catch(e){} return {ok:true, clicked:true}; } "
                "return {ok:false}; }",
                default=None)
            return bool(isinstance(r, dict) and r.get("ok"))
        except Exception:
            return False

    async def _answer_video_question(self, eng, page, detail, t: float, q_state: dict) -> bool:
        q_state.setdefault("done", set())
        if q_state.get('pending_submit'):
            return False
        q_state.setdefault("attempts", {})
        q_state.setdefault("skip", set())
        q_state.setdefault("last_dismiss", 0.0)
        skip = q_state["skip"]
        groups = video_question_groups(detail)
        if not groups:
            # 接口没下发题目数据：无法作答，隔 20 秒最多尝试一次关闭弹窗，避免空提交/刷日志
            if time.time() - q_state["last_dismiss"] > 20:
                q_state["last_dismiss"] = time.time()
                if await self._dismiss_video_question(eng, page):
                    self._log(eng, "warn", "视频弹题缺少题目数据，已尝试关闭弹窗（如仍卡住请人工处理）")
                else:
                    self._log(eng, "warn", "视频弹题缺少题目数据且找不到关闭按钮（等待弹窗自动消失或请人工处理）")
            return False
        key = pick_question_key(groups, t, q_state["done"] | skip)
        if key is None:
            # 该时间点之前的题都处理过了（答过/已跳过），弹窗却还在：只尝试关闭，不再重复提交
            if time.time() - q_state["last_dismiss"] > 20:
                q_state["last_dismiss"] = time.time()
                await self._dismiss_video_question(eng, page)
            return False
        qs = groups.get(key) or []
        attempt = q_state["attempts"].get(key, 0)
        ans = build_video_question_answers(qs, attempt)
        res = await eng._eval(page.main_frame, ANSWER_VIDEO_QUESTION_JS, {"answers": ans}, default=None)
        if not isinstance(res, dict) or not res.get('ok') or not res.get('submitted'):
            return False
        q_state['done'].add(key)
        q_state['pending_submit'] = True
        self._log(eng, 'info', '已点击视频弹题提交，结果以网页为准')
        await eng._sleep(1.6)
        return True

    # ---------- 图文/文档/链接（页面自动计时） ----------
    async def _study_timed(self, eng, page, token, aid, detail, act, typ: str) -> bool:
        name = TYPE_CN.get(typ, "计时")
        ext = activity_ext(detail)
        study = _num(ext.get("studyTime"), 0)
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
    async def _solve_items(self, eng, items) -> dict:
        """items: [(key(str), text, multi(bool), [选项文字])] → {key: [选项下标]}。

        先用本地题库匹配，再用（已配置的）AI 兜底；都没有结果就返回空，由调用方按 right 标记 / 轮换猜。
        """
        solved = {}
        ai_err = []
        for key, text, multi, texts in (items or []):
            if not text or not texts or not any(str(t or "").strip() for t in texts):
                continue
            try:
                idx, src = await asyncio.to_thread(
                    solve_question_indices, eng, text, "checkbox" if multi else "radio",
                    [str(t or "") for t in texts], ai_err)
            except Exception as e:
                idx, src = None, ""
                ai_err.append(f"{type(e).__name__}: {e}")
            if idx:
                idx = [i for i in idx if isinstance(i, int) and 0 <= i < len(texts)]
                if idx:
                    solved[key] = idx
                    letters = ",".join(chr(65 + i) if i < 26 else str(i) for i in idx)
                    self._log(eng, "info", f"{src}作答：{short(text, 26)} → {letters}")
        if ai_err:
            self._log(eng, "warn", f"AI 作答失败（已跳过，继续用其他方式）：{short(ai_err[0], 80)}")
        return solved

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

    def _register_deferred_exam(self, token, aid, title):
        """登记本轮被忽略的测试题（供看完视频/课件后统一提醒手动完成）。"""
        items = getattr(self, "_deferred_exam_items", None)
        if items is None:
            items = self._deferred_exam_items = []
        key = f"{token}:{aid}"
        if not any(str(it.get("key")) == key for it in items):
            items.append({"key": key, "token": token, "aid": aid, "title": title or "测试题"})
            self._deferred_exam_count = getattr(self, "_deferred_exam_count", 0) + 1

    async def _remind_manual_exams(self, eng, page):
        """视频/课件全部看完后：只提醒手动完成测试题，不自动作答、不轮询等待。"""
        items = getattr(self, "_deferred_exam_items", []) or []
        reminded = getattr(self, "_reminded_exam_keys", None)
        if reminded is None:
            reminded = self._reminded_exam_keys = set()
        pending = [it for it in items if str(it.get("key")) not in reminded]
        if not pending:
            # 已经提醒过（用户点「继续」但尚未做完）：只静默暂停等待，不重复刷日志、不反复跳转页面
            self._log(eng, "info", f"仍有 {len(items)} 个测试题待手动完成（不自动作答），已暂停等待")
            await self._hold_player(eng, "测试题不自动作答，请手动完成后点「继续」复查，或点「停止」结束")
            return
        names = "；".join(short(it.get("title") or "", 26) for it in pending[:8])
        more = f" 等共 {len(pending)} 个" if len(pending) > 8 else ""
        self._log(eng, "warn", f"视频/课件已全部看完；测试题不自动作答，请手动完成：{names}{more}")
        for it in pending:
            reminded.add(str(it.get("key")))
        await self._hold_player(eng, "测试题不自动作答，请手动完成后点「继续」复查，或点「停止」结束")

    async def _study_exam(self, eng, page, token, aid, detail, act) -> bool:
        title = short((detail.get("activity") or {}).get("title") or act.get("title"), 40)
        mode = str(self._opt(eng, "ql_exam_mode", "exam_mode", "auto")).lower()
        if mode == "manual":
            self._log(eng, "info", "按设置「人工完成」：请在浏览器中手动作答，提交后程序自动继续…")
            return await self._wait_manual_done(eng, page, token, aid, act, title)
        # 自动模式：直接忽略测试题（不自动作答、不等待），继续视频/课件；看完后统一提醒手动完成
        self._register_deferred_exam(token, aid, title)
        self._log(eng, "info", f"已跳过测试题：{title}")
        return EXAM_SKIPPED

    async def _study_exam_dom(self, eng, page, token, aid, act, title):
        """接口没返回题目时的兜底：从页面 DOM 读题 → 题库/AI 作答或轮换猜 → 点选项并提交。

        返回 True/False；页面上也识别不到题目时返回 None（由调用方转人工）。
        """
        groups = await eng._eval(page.main_frame, DOM_EXAM_JS, default=None)
        if not isinstance(groups, list) or not groups:
            return None
        groups = [g for g in groups if isinstance(g, dict) and g.get("options")]
        if not groups:
            return None
        self._log(eng, "info", f"接口未返回题目，改为从页面识别题目（DOM 兜底）：共 {len(groups)} 题")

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
                if gi in picked:
                    ans.append(sorted(picked[gi]))
                elif g.get("multi"):
                    ans.append(list(range(n)) if attempt == 1 else list(range(max(1, n - (attempt - 1)))))
                else:
                    ans.append([(attempt - 1) % n])
            res = await eng._eval(page.main_frame, DOM_ANSWER_EXAM_JS, {"answers": ans}, default=None)
            if not isinstance(res, dict) or not res.get("ok"):
                reason = res.get("reason") if isinstance(res, dict) else "无响应"
                self._log(eng, "warn", f"页面答题脚本未生效（{short(reason, 50)}），跳过该考试")
                break
            self._log(eng, "info", f"已在页面作答并点击「{res.get('button') or '提交'}」（第 {attempt} 次，DOM 兜底）")
            await eng._sleep(1.2)
            cf = await eng._eval(page.main_frame, CONFIRM_EXAM_JS, default=None)
            if isinstance(cf, dict) and cf.get("clicked"):
                self._log(eng, "info", f"已点击确认弹窗「{short(cf.get('text'), 10)}」")
            await eng._sleep(1.5)
            d2 = await self._get_activity(eng, page, token, aid)
            if d2 is not None and activity_finished(d2, act):
                self._log(eng, "success", f"测试「{title}」已提交并通过（第 {attempt} 次，DOM 兜底）")
                return True
            rt = await eng._eval(page.main_frame, DOM_RETAKE_JS, default=None)
            if isinstance(rt, dict) and rt.get("clicked"):
                self._log(eng, "info", f"已点击「{short(rt.get('text'), 10)}」重新作答…")
                await eng._sleep(1.5)
            else:
                await eng._sleep(1.0)
        self._register_deferred_exam(token, aid, title)
        self._log(eng, "warn", "测试题页面作答未通过：已忽略，稍后提醒手动完成")
        return EXAM_SKIPPED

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
            d = await self._get_activity(eng, page, token, aid)
            observed = (d.get('activity') or {}).get('id') if isinstance(d, dict) and isinstance(d.get('activity'), dict) else None
            if (observed is None or str(observed) == str(aid)) and activity_finished(d, act):
                self._log(eng, "success", f"平台已确认测试完成：{short(title, 40)}（活动 {aid}）")
                return True
            if time.time() - last_note > 30:
                last_note = time.time()
                self._log(eng, "info", f"等待在页面中手动完成「{short(title, 30)}」…（完成后自动继续）")
            await eng._sleep(3.0)
        return False

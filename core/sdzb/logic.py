# -*- coding: utf-8 -*-
"""淄博继续教育（yxlearning）纯逻辑：年度解析、班级/视频归一化、筛选、完成判定、跨次状态。

平台接口结论（2026-12-31 实测，详见根目录《淄博模块开发与维护文档.md》）：
- 接口前缀 /train/，返回 {respCode, respDesc, attribute}；
- 「我的学习」find-my-study-info.gson：respCode==200 且 attribute.list 非空才是已登录；
  未登录/会话失效返回 402 空体（get-account-info 会误报 200，不能用来判登录）；
- 班级详情 my-class.gson：attribute.data.myClassCourseRPList[].videoRPs[]；
- 视频完成判定：watchTimeLength >= learnRate（平台不写 completeTime）；
- 弹题：所有视频 videoPopup=0，当前平台不弹题（预取题库仅预留）。
"""
from __future__ import annotations

import json
import time
from datetime import datetime

from . import paths

PLATFORM_ORDER = ["gxk", "zyk"]
PLATFORM_NAMES = {"gxk": "公需课", "zyk": "专业课"}
STATE_KEEP_DAYS = 14
STATE_FAIL_SKIP = 5          # 同一视频连续失败达到上限则跳过（未学完的视频尽量不跳过，阈值 5 次）
# 平台单页最多返回 60 个班级；超过时按 pageNo 继续翻页（正常账号只有 4 个班）
STUDY_PAGE_SIZE = 60
STUDY_MAX_PAGES = 20

YEAR_MODE_FULL = "full"
YEAR_MODE_YEAR = "year"


# ============================================================
# 年度解析（与淄博独立脚本一致：只输出年份数字，不写死年份）
# ============================================================
def detect_year() -> str:
    """系统年份（默认年度，不写死：运行时取系统时间，2026 → 2027 自动跟随）。"""
    return str(datetime.now().year)


def parse_years(arg):
    """--year 解析：
      full / all / *   → None（全学模式：所有年度）
      2026 / 2026,2025 → 指定年份集合（输入哪年学哪年）
      auto / current   → {系统年份}（默认，今年模式）
      last             → {系统年份 - 1}
    非法值忽略；全部非法时返回 None（全学）。
    """
    s = str(arg or "").strip().lower()
    if not s or s in ("all", "*", "full", "全学", "全学模式"):
        return None
    cy = int(detect_year())
    out = set()
    for x in s.split(","):
        x = x.strip()
        if not x:
            continue
        if x in ("auto", "current", "this", "now", "今年", "今年模式"):
            out.add(str(cy))
        elif x in ("last", "prev"):
            out.add(str(cy - 1))
        elif x.isdigit() and len(x) == 4:
            out.add(x)
    return out or None


def resolve_year_choice(mode: str, year: str = "") -> str:
    """把「全学模式 / 今年模式 + 年份」解析成 --year 取值。

    - 全学模式（full）：返回 "all"
    - 今年模式（year）：返回 year（4 位数字）；不给则用系统年份
    """
    m = str(mode or "").strip().lower()
    if m in ("full", "all", "全学", "全学模式"):
        return "all"
    y = str(year or "").strip()
    if y:
        if not (y.isdigit() and len(y) == 4):
            raise ValueError(f"年份必须是 4 位数字：{y}")
        return y
    return detect_year()


def year_label(year) -> str:
    """年份显示标签：只显示年份数字（如 2026）。"""
    return str(year or "")


# ============================================================
# 数据归一化
# ============================================================
def _as_int(v, default: int = 0) -> int:
    if isinstance(v, bool):
        return default
    try:
        return int(v)
    except (TypeError, ValueError, OverflowError):
        return default


def _as_float(v, default: float = 0.0) -> float:
    if isinstance(v, bool):
        return default
    try:
        f = float(v)
    except (TypeError, ValueError, OverflowError):
        return default
    if f != f or f in (float("inf"), float("-inf")):
        return default
    return f


def norm_class(item: dict, platform: str) -> dict:
    """把「我的学习」列表项归一成统一结构。"""
    if not isinstance(item, dict):
        item = {}
    ce = item.get("classEntity") if isinstance(item.get("classEntity"), dict) else {}
    year = str(ce.get("year") or item.get("year") or "")
    name = str(ce.get("className") or item.get("className") or "")
    total = _as_int(item.get("totalTimeLength"), 0)
    speed = _as_float(item.get("studySpeed"), 0.0)
    watch = _as_int(item.get("watchTimeLength"), 0)
    if watch <= 0 and total > 0 and speed > 0:
        # 列表里的 watchTimeLength 常为 0，用百分比估算
        watch = int(round(total * speed / 100.0))
    return {
        "platform": platform,
        "platform_name": PLATFORM_NAMES.get(platform, platform),
        "myClassId": str(item.get("myClassId") or ""),
        "className": name,
        "year": year,
        "studySpeed": round(speed, 2),
        "isPass": _as_int(item.get("isPass"), 0),
        "studyStatus": _as_int(item.get("studyStatus"), 0),
        "watchTimeLength": watch,
        "totalTimeLength": total,
        "watchEstimated": _as_int(item.get("watchTimeLength"), 0) <= 0 and watch > 0,
    }


def video_done(v: dict) -> bool:
    """视频是否已完成：completeTime 有值，或 watchTimeLength >= learnRate（平台不写 completeTime）。"""
    if not isinstance(v, dict):
        return False
    dur = _as_int(v.get("learnRate"), 0) or _as_int(v.get("duration"), 0)
    watch = _as_int(v.get("watchTimeLength"), 0)
    return bool(v.get("completeTime")) or (dur > 0 and watch >= dur)


def norm_class_detail(data: dict) -> dict:
    """把 my-class.gson 的 data 归一成 {courses:[{name, myClassCourseId, videos:[...]}]}。"""
    if not isinstance(data, dict):
        data = {}
    out = {
        "className": str(data.get("className") or ""),
        "year": str(data.get("year") or ""),
        "isPass": _as_int(data.get("isPass"), 0),
        "studySpeed": _as_float(data.get("studySpeed"), 0.0),
        "courses": [],
    }
    for c in (data.get("myClassCourseRPList") or []):
        if not isinstance(c, dict):
            continue
        vids = []
        for v in (c.get("videoRPs") or []):
            if not isinstance(v, dict):
                continue
            dur = _as_int(v.get("learnRate"), 0) or _as_int(v.get("duration"), 0)
            watch = _as_int(v.get("watchTimeLength"), 0)
            done = video_done(v)
            vids.append({
                "myClassCourseVideoId": str(v.get("myClassCourseVideoId") or ""),
                "videoId": str(v.get("videoId") or ""),
                "videoName": str(v.get("videoName") or ""),
                "watchTimeLength": watch,
                "learnRate": dur,
                "duration": _as_int(v.get("duration"), 0),
                "completeTime": v.get("completeTime"),
                "done": done,
                "pending": not done,
                "hasQuestion": _as_int(v.get("hasQuestion"), 0),
                "videoPopup": _as_int(v.get("videoPopup"), 0),
                "popupSetting": _as_int(v.get("popupSetting"), 0),
                "learnSpeed": _as_float(v.get("learnSpeed"), 0.0),
                "sort": _as_int(v.get("sort"), 0),
            })
        vids.sort(key=lambda x: x["sort"])
        out["courses"].append({
            "myClassCourseId": str(c.get("myClassCourseId") or ""),
            "courseName": str(c.get("courseName") or ""),
            "watchTimeLength": _as_int(c.get("watchTimeLength"), 0),
            "totalTimeLength": _as_int(c.get("totalTimeLength"), 0),
            "videos": vids,
        })
    return out


def all_videos(detail: dict) -> list:
    if not isinstance(detail, dict):
        return []
    return [v for c in (detail.get("courses") or []) for v in (c.get("videos") or [])]


def class_keep(c: dict, years=None, only_unfinished: bool = True, skip_passed: bool = True,
               all_unfinished: bool = False) -> bool:
    """班级是否纳入本次学习。

    all_unfinished=True：不限年度，跳过已通过(isPass==1)或进度已满(>=100%)；
    否则按年度过滤 + 只处理未学完（isPass!=1 且 studySpeed<100）+ 跳过已通过。
    """
    if not isinstance(c, dict):
        return False
    if all_unfinished:
        if _as_int(c.get("isPass"), 0) == 1:
            return False
        if _as_float(c.get("studySpeed"), 0.0) >= 100:
            return False
        return True
    if years is not None and str(c.get("year") or "") not in years:
        return False
    if only_unfinished and not (_as_int(c.get("isPass"), 0) != 1 and _as_float(c.get("studySpeed"), 0.0) < 100):
        return False
    if skip_passed and _as_int(c.get("isPass"), 0) == 1:
        return False
    return True


def plan_entry(c: dict, detail: dict) -> dict:
    """把班级 + 详情整理成计划条目（含待学视频数/待学时长）。"""
    vids = all_videos(detail)
    pending = [v for v in vids if v["pending"]]
    pending_sec = sum(max(0, _as_int(v["learnRate"], 0) - _as_int(v["watchTimeLength"], 0)) for v in pending)
    return {
        "platform": c.get("platform") or "",
        "platform_name": c.get("platform_name") or PLATFORM_NAMES.get(c.get("platform") or "", ""),
        "myClassId": str(c.get("myClassId") or ""),
        "className": c.get("className") or detail.get("className") or "",
        "year": c.get("year") or detail.get("year") or "",
        "studySpeed": _as_float(c.get("studySpeed"), 0.0),
        "isPass": _as_int(c.get("isPass"), 0),
        "watchTimeLength": sum(_as_int(v["watchTimeLength"], 0) for v in vids),
        "totalTimeLength": sum(_as_int(v["learnRate"], 0) for v in vids),
        "total_videos": len(vids),
        "pending_videos": len(pending),
        "pending_seconds": pending_sec,
        "courses": [
            {"myClassCourseId": course.get("myClassCourseId") or "",
             "courseName": course.get("courseName") or "",
             "videos": list(course.get("videos") or [])}
            for course in (detail.get("courses") or [])
        ],
    }


def plan_summary(plan: dict) -> dict:
    classes = (plan or {}).get("classes") or []
    return {
        "classes": len(classes),
        "pending_videos": sum(_as_int(c.get("pending_videos"), 0) for c in classes),
        "pending_seconds": sum(_as_int(c.get("pending_seconds"), 0) for c in classes),
        "total_videos": sum(_as_int(c.get("total_videos"), 0) for c in classes),
    }


def norm_popups(raw_list) -> list:
    """把 query-video-random-popup-list 的 data 归一成 [{startSecond, returnSecond, isPass, questions:[...]}]。"""
    out = []
    for node in (raw_list or []):
        if not isinstance(node, dict):
            continue
        qs = []
        for q in (node.get("videoQuestionEntitySet") or []):
            if not isinstance(q, dict):
                continue
            opts = []
            for a in (q.get("videoAnswerEntitySet") or []):
                if not isinstance(a, dict):
                    continue
                opts.append({"memo": str(a.get("answerMemo") or ""),
                             "std": _as_int(a.get("startardAnswer"), 0)})
            qs.append({
                "questionId": str(q.get("videoQuestionId") or ""),
                "questionName": str(q.get("questionName") or ""),
                "questionType": q.get("questionType"),
                "options": opts,
                "answerTexts": [o["memo"] for o in opts if o["std"] == 1],
            })
        out.append({
            "startSecond": _as_int(node.get("startSecond"), 0),
            "returnSecond": _as_int(node.get("returnSecond"), 0),
            "isPass": _as_int(node.get("isPass"), 0),
            "questions": qs,
        })
    out.sort(key=lambda x: x["startSecond"])
    return out


# ============================================================
# 跨次运行状态（study_state.json，独立目录 数据/淄博继续教育/）
# ============================================================
def load_state() -> dict:
    """读取跨次运行状态；损坏/缺失时返回空结构。"""
    try:
        p = paths.state_file()
        if p.exists():
            d = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                d.setdefault("videos", {})
                d.setdefault("classes", {})
                return d
    except Exception:
        pass
    return {"videos": {}, "classes": {}}


def save_state(state: dict) -> None:
    """写状态文件（只保留最近 STATE_KEEP_DAYS 天的视频记录）。"""
    try:
        cutoff = time.time() - STATE_KEEP_DAYS * 86400
        vids = state.get("videos") or {}
        state["videos"] = {k: v for k, v in vids.items()
                           if not isinstance(v, dict) or _as_float(v.get("updated", 0), 0) >= cutoff}
        paths.data_dir().mkdir(parents=True, exist_ok=True)
        p = paths.state_file()
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(p)
    except Exception:
        pass


def state_mark_done(state: dict, video_id: str, name: str) -> None:
    """标记某视频本次已完成（成功路径）。"""
    try:
        state.setdefault("videos", {})[video_id] = {
            "name": (name or "")[:60], "done": True, "fails": 0, "updated": time.time()}
    except Exception:
        pass


def state_mark_fail(state: dict, video_id: str, name: str) -> int:
    """记录一次失败，返回累计失败次数。"""
    try:
        v = state.setdefault("videos", {}).setdefault(video_id, {})
        v["name"] = (name or "")[:60]
        v["fails"] = _as_int(v.get("fails"), 0) + 1
        v["updated"] = time.time()
        return v["fails"]
    except Exception:
        return 0


def state_should_skip(state: dict, video_id: str, max_fails: int = STATE_FAIL_SKIP) -> bool:
    """同一视频连续失败达到上限则跳过，避免反复卡死（阈值 5 次，见 STATE_FAIL_SKIP）。"""
    try:
        v = (state.get("videos") or {}).get(video_id) or {}
        return _as_int(v.get("fails"), 0) >= max_fails
    except Exception:
        return False


def reset_failed(state: dict) -> int:
    """清空失败计数（--retry-failed），返回被清零的视频数。"""
    n = 0
    for v in (state.get("videos") or {}).values():
        if isinstance(v, dict) and v.get("fails"):
            v["fails"] = 0
            n += 1
    return n


def available_years(classes) -> list:
    """平台「我的学习」里出现过的年度（去重排序），用于年度筛选为空时提示。"""
    out = set()
    for c in (classes or []):
        if isinstance(c, dict):
            y = str(c.get("year") or "").strip()
            if y:
                out.add(y)
    return sorted(out)


def fmt_hms(sec) -> str:
    try:
        s = int(float(sec or 0))
    except (TypeError, ValueError, OverflowError):
        s = 0
    s = max(0, s)
    h, r = divmod(s, 3600)
    m, ss = divmod(r, 60)
    return f"{h}:{m:02d}:{ss:02d}" if h else f"{m:02d}:{ss:02d}"


def parse_hms(txt) -> int:
    """把 'mm:ss' / 'h:mm:ss' 解析成秒；解析失败返回 -1。"""
    parts = [p for p in str(txt or "").strip().split(":") if p != ""]
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return -1
    if len(nums) == 2:
        return nums[0] * 60 + nums[1]
    if len(nums) == 3:
        return nums[0] * 3600 + nums[1] * 60 + nums[2]
    return -1

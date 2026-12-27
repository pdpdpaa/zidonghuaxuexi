# -*- coding: utf-8 -*-
"""灯塔党建进度文件：按课程网址区分（账号由数据目录区分），原子读写 + .bak.json 自动回退。

进度文件内容（engine.py 维护）：
{"page","video","completed":[{"page","video","index","title",...}], "status":"in_progress"/"completed",
 "actual_total": 课程数, "course_list":[...], "scan_complete": true, "video_position": 秒, ...}
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
from pathlib import Path

from . import paths
from . import DEFAULT_COURSE_URL


def backup_path(path) -> Path:
    p = Path(path)
    return p.with_name(p.stem + ".bak.json")


def read_json_file(path):
    """读 JSON：主文件损坏/缺失/不是对象时自动回退 .bak.json；都没有返回 None。"""
    for cand in (Path(path), backup_path(path)):
        try:
            if cand.exists():
                d = json.loads(cand.read_text(encoding="utf-8"))
                if isinstance(d, dict):
                    return d
        except Exception:
            continue
    return None


def write_json_atomic(path, data, backup: bool = True) -> None:
    """原子写 JSON（先写 .tmp 再替换）；backup=True 时把旧的好文件另存 .bak.json。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    if backup and p.exists():
        try:
            old = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(old, dict) and old != data:
                shutil.copy2(p, backup_path(p))
        except Exception:
            pass
    os.replace(tmp, p)


def progress_file_for_url(url: str = "") -> Path:
    """某课程网址对应的进度文件（当前账号目录下）。

    兼容旧版按账号命名的进度文件 dg_progress_<账号>_<hash>.json：同网址下已存在时
    沿用最近使用的那一个，老用户升级后仍能接着原来的进度继续学。"""
    url = str(url or "").strip() or DEFAULT_COURSE_URL
    h = hashlib.md5(url.encode("utf-8")).hexdigest()[:8]
    d = paths.data_dir()
    try:
        legacy = sorted(d.glob(f"dg_progress_*_{h}.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        if legacy:
            return legacy[0]
    except Exception:
        pass
    return d / f"dg_progress_manual_{h}.json"


def _as_int(v, default: int = 0) -> int:
    if isinstance(v, bool):
        return default
    try:
        return int(v)
    except (TypeError, ValueError, OverflowError):
        return default


def summary(d) -> dict:
    """把进度字典折算成界面用的统计/进度：总课程、已完成、剩余、百分比、是否完成。"""
    if not isinstance(d, dict):
        d = {}
    courses = d.get("course_list")
    courses = courses if isinstance(courses, list) else []
    total = len(courses) if courses else max(0, _as_int(d.get("actual_total"), 0))
    completed = d.get("completed")
    done = len(completed) if isinstance(completed, list) else 0
    if total and done > total:
        total = done
    complete = (d.get("status") == "completed") or (total > 0 and done >= total)
    pct = 100.0 if complete else ((done / total * 100.0) if total > 0 else 0.0)
    vp = 0.0
    try:
        vp = float(d.get("video_position") or 0)
        if not math.isfinite(vp) or vp < 0:
            vp = 0.0
    except Exception:
        vp = 0.0
    return {
        "total": int(total), "done": int(done), "remaining": max(0, int(total) - int(done)),
        "percent": round(pct, 2), "complete": bool(complete),
        "page": max(1, _as_int(d.get("page") or 1, 1)),
        "video": max(1, _as_int(d.get("video") or 1, 1)),
        "video_position": vp,
    }


def stats_of(d) -> dict:
    """统计卡数据：总课程数量 / 已完成课程 / 剩余课程 / 测试题（灯塔无测试题=0）。"""
    s = summary(d)
    return {"total": s["total"], "course": s["done"], "remaining": s["remaining"], "quiz": 0}


def hint(url: str = "") -> dict:
    """重新打开软件时的断点回显：{"percent","note","done"}；没有记录返回 None。"""
    try:
        p = progress_file_for_url(url)
        d = read_json_file(p)
        if d is None:
            return None
        s = summary(d)
        note = f"灯塔党建 · 已完成 {s['done']}/{s['total']} 个课程（第 {s['page']} 页第 {s['video']} 个）" \
            if s["total"] > 0 else ""
        if s["video_position"] > 0:
            note += f" · 上次看到 {int(s['video_position'] // 60)}分{int(s['video_position'] % 60)}秒"
        return {"percent": s["percent"], "note": note, "done": bool(s["complete"]),
                "total": s["total"], "done_count": s["done"], "remaining": s["remaining"]}
    except Exception:
        return None

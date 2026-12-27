# -*- coding: utf-8 -*-
"""课程与资源元数据（来自 basic.smartedu.cn 公开静态数据，固化在 seed_data.json / 运行时缓存）。

结构：
- 专题由若干模块组成：独立课程（kind="course"）或阶段（kind="phase"，多门子课程合并计学时）
- 每个模块带视频资源列表（resource_id、标题、时长秒、所属课程）

数据来源可以是：
- 内置种子 core/seed_data.json（当年专题，离线可用）；
- 运行时由 core/discover.py 按培训网址联网获取并缓存（换年/换网址时生效）。
"""
import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import List

from . import paths


@dataclass
class Course:
    id: str
    title: str
    ti: float               # 该课程可认定的最大学时（阶段内子课程上限）
    lib_id: str
    max_period: float = -1.0
    period: float = 0.0


@dataclass
class Resource:
    resource_id: str
    title: str
    seconds: int
    course_id: str          # 所属课程（学习页 URL 的 courseId）
    order: int = 0
    sub_title: str = ""


@dataclass
class Module:
    key: str
    title: str
    kind: str                # "course" 独立课程 / "phase" 阶段（多门子课程合并计学时）
    cap: float
    courses: List[Course] = field(default_factory=list)
    resources: List[Resource] = field(default_factory=list)


@dataclass
class Meta:
    train_id: str
    train_title: str
    train_url: str
    short_name: str
    library_id: str
    total_cap: float
    period_conversion_ratio: float
    modules: List[Module] = field(default_factory=list)

    def module(self, key: str):
        for m in self.modules:
            if m.key == key:
                return m
        return None

    def all_courses(self):
        out = []
        for m in self.modules:
            out.extend(m.courses)
        return out


def seed_path() -> Path:
    return paths.bundle_dir() / "core" / "smartedu" / "seed_data.json"


def meta_from_dict(raw: dict) -> Meta:
    """把 seed_data.json / 运行时缓存同结构的字典转换为 Meta。"""
    ratio = float(raw.get("period_conversion_ratio") or 2700)
    modules = []
    for m in raw.get("modules") or []:
        courses = []
        for c in m.get("courses") or []:
            if not isinstance(c, dict) or not str(c.get("id") or "").strip():
                continue
            courses.append(Course(
                id=str(c.get("id")),
                title=str(c.get("title") or ""),
                ti=float(c.get("ti") if c.get("ti") is not None else ti_from(c, ratio)),
                lib_id=str(c.get("lib_id") or raw.get("library_id") or ""),
                max_period=float(c.get("max_period") or -1),
                period=float(c.get("period") or 0),
            ))
        resources = []
        for r in m.get("resources") or []:
            # 缓存/种子数据里缺 resource_id 的坏条目直接跳过，避免整份元数据解析崩溃
            if not isinstance(r, dict) or not str(r.get("resource_id") or "").strip():
                continue
            resources.append(Resource(
                resource_id=str(r.get("resource_id")),
                title=str(r.get("title") or "未命名视频"),
                seconds=int(r.get("seconds") or 0),
                course_id=str(r.get("course_id") or (courses[0].id if courses else "")),
                order=int(r.get("order") or 0),
                sub_title=str(r.get("sub_title") or ""),
            ))
        modules.append(Module(
            key=str(m.get("key") or f"{m.get('kind') or 'course'}:{m.get('title') or ''}"),
            title=str(m.get("title") or ""),
            kind=str(m.get("kind") or "course"),
            cap=float(m.get("cap") or 0),
            courses=courses,
            resources=resources,
        ))
    modules.sort(key=lambda x: (0 if x.kind == "course" else 1))
    total_cap = raw.get("total_cap")
    if total_cap is None:
        total_cap = sum(m.cap for m in modules)
    return Meta(
        train_id=str(raw.get("train_id") or ""),
        train_title=str(raw.get("train_title") or ""),
        train_url=str(raw.get("train_url") or ""),
        short_name=str(raw.get("short_name") or "2026jjsqpx"),
        library_id=str(raw.get("library_id") or ""),
        total_cap=float(total_cap),
        period_conversion_ratio=ratio,
        modules=modules,
    )


def load_meta() -> Meta:
    p = seed_path()
    if not p.exists():
        # 兼容打包后目录结构差异
        alt = Path(__file__).resolve().parent / "seed_data.json"
        if alt.exists():
            p = alt
    return meta_from_dict(json.loads(p.read_text(encoding="utf-8")))


def ti_from(course_dict: dict, ratio: float) -> float:
    """复刻前端 Ti()：有 max_period 用 max_period，否则 floor(period / 2700 * 10) / 10。"""
    mp = course_dict.get("max_period")
    try:
        mpf = float(mp)
    except Exception:
        mpf = -1.0
    if mp is not None and mpf >= 0:
        return mpf
    period = float(course_dict.get("period") or 0)
    return math.floor(period / ratio * 10) / 10.0


def course_by_id(meta: Meta, course_id: str):
    for c in meta.all_courses():
        if c.id == course_id:
            return c
    return None

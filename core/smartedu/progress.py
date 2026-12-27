# -*- coding: utf-8 -*-
"""学习进度解析与学时认定计算。

平台返回的 courses_period 数据是 {course_id: 已学习学时}。
认定规则（与前端一致）：
- 独立课程：已认定 = min(已学习, 课程上限)
- 阶段（学科教学能力提升）：已认定 = min(Σ min(子课程已学习, 子课程上限), 阶段上限)
"""
import math
from dataclasses import dataclass, field
from typing import Dict, List

from .meta import Meta


@dataclass
class ModuleState:
    key: str
    title: str
    kind: str
    cap: float
    studied: float        # 已学习学时（界面展示口径）
    raw_credit: float     # 认定池（未按模块上限截断，用于校准）
    recognized: float     # 已认定学时

    @property
    def complete(self) -> bool:
        return self.recognized >= self.cap - 0.005

    @property
    def ratio(self) -> float:
        if self.cap <= 0:
            return 1.0
        return max(0.0, min(1.0, self.recognized / self.cap))


def _to_float(v):
    if isinstance(v, bool):
        return None
    try:
        value = float(v)
    except (ValueError, TypeError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def normalize_map(raw) -> Dict[str, float] | None:
    """把接口返回的 data 归一化为 {course_id: 学时}；无法识别返回 None。

    注意：全新账号尚未学习任何课程时，接口可能返回 {} / [] / null，
    这属于“已学习学时为 0”，应返回空字典而不是 None。
    """
    if isinstance(raw, dict):
        if len(raw) == 0:
            return {}
        # 错误响应不能当作课程映射；False 在 Python 中等于 0，须单独判断。
        ok_code = (0, "0", 200, "200", None)
        if "success" in raw and raw["success"] not in (True, "true", "1"):
            return None
        for field_name in ("code", "status"):
            code = raw.get(field_name)
            if code is False or (code is not True and code not in ok_code and code not in ("ok", "success")):
                return None
        # 常见包装：{"data": {...}} / {"code":0,"data":{...}}
        for key in ("data", "result", "list", "items", "records", "course_periods"):
            if key not in raw:
                continue
            val = raw[key]
            if isinstance(val, (dict, list)):
                if len(val) == 0:
                    # 空数据：仅当响应码正常时视为“已学习 0 学时”
                    return {}
                got = normalize_map(val)
                if got is not None:
                    return got
            elif val is None:
                return {}
        if any(key in raw for key in ("code", "status", "success")):
            return None
        # 直接映射 {course_id: 数字}
        out = {}
        numeric = 0
        for k, v in raw.items():
            f = _to_float(v)
            if f is not None:
                out[str(k)] = max(0.0, f)
                numeric += 1
        if numeric and numeric == len(raw):
            return out
        return None
    if isinstance(raw, list):
        if len(raw) == 0:
            return {}
        out = {}
        for item in raw:
            if not isinstance(item, dict):
                continue
            cid = None
            for k in ("course_id", "courseId", "content_id", "id"):
                if item.get(k):
                    cid = str(item[k])
                    break
            if not cid:
                continue
            val = None
            for k in ("period", "learn_period", "study_period", "read_period",
                      "learned_period", "period_hour", "study_hour", "hours", "progress"):
                if k in item:
                    val = _to_float(item[k])
                    if val is not None:
                        break
            if val is not None:
                out[cid] = max(0.0, val)
        return out if out else None
    return None


def evaluate(meta: Meta, course_map: Dict[str, float]) -> List[ModuleState]:
    course_map = course_map or {}
    states: List[ModuleState] = []
    for m in meta.modules:
        if m.kind == "phase":
            studied = 0.0
            pool = 0.0
            for c in m.courses:
                val = max(0.0, float(course_map.get(c.id, 0.0) or 0.0))
                studied += val
                pool += min(val, c.ti if c.ti > 0 else val)
            recognized = min(pool, m.cap) if m.cap > 0 else pool
            states.append(ModuleState(
                key=m.key, title=m.title, kind=m.kind, cap=m.cap,
                studied=studied, raw_credit=pool, recognized=recognized,
            ))
        else:
            cid = m.courses[0].id if m.courses else ""
            studied = max(0.0, float(course_map.get(cid, 0.0) or 0.0))
            recognized = min(studied, m.cap) if m.cap > 0 else studied
            states.append(ModuleState(
                key=m.key, title=m.title, kind=m.kind, cap=m.cap,
                studied=studied, raw_credit=studied, recognized=recognized,
            ))
    return states


@dataclass
class Snapshot:
    states: List[ModuleState] = field(default_factory=list)
    overall_recognized: float = 0.0
    overall_studied: float = 0.0
    overall_cap: float = 0.0

    @property
    def complete(self) -> bool:
        return all(s.complete for s in self.states) and len(self.states) > 0


def snapshot(meta: Meta, course_map: Dict[str, float]) -> Snapshot:
    states = evaluate(meta, course_map)
    rec = sum(s.recognized for s in states)
    stud = sum(s.studied for s in states)
    cap = sum(s.cap for s in states)
    return Snapshot(states=states, overall_recognized=rec, overall_studied=stud, overall_cap=cap)

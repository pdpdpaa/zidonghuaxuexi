# -*- coding: utf-8 -*-
"""本地学习记忆（断点续学）：按专题短名分文件保存「上次进度快照 + 实测校准节奏」。

- 每年专题（模块/课程/视频）会变：文件按 short_name 分开存放（数据/进度/{short}.json），
  读取时再校验模块 key 列表与当前专题一致，换年/换专题绝不混用；旧年份的记忆文件保留不删。
- 界面线程（保存进度快照）与引擎线程（保存校准节奏）都会写同一文件：
  统一经 _LOCK 做“读-改-写”，互不覆盖。
- 平台学时仍是权威：本地记忆只用于界面回显“上次学到哪”、让下次计划沿用上次的校准节奏；
  每次开始学习后都会重新从平台读取进度核对。

文件结构（数据/进度/{short}.json）：
  short_name, train_title, saved_at("MM-DD HH:MM"), updated_at(epoch 秒),
  sec_per_unit(每 1 学时约需观看秒数), module_keys([...]),
  overall_recognized / overall_studied / overall_cap,
  states[{key,title,kind,cap,studied,raw_credit,recognized}]
"""
import json
import math
import re
import threading
import time
from datetime import datetime

from . import paths

_LOCK = threading.RLock()
# 1 学时 = 3600 秒视频（平台 period/3600 验证；period_conversion_ratio=2700 不是视频→学时换算率）
SEC_PER_UNIT_DEFAULT = 3600.0
SEC_PER_UNIT_MIN = 900.0
SEC_PER_UNIT_MAX = 10800.0
BAD_SECTION_TTL = 6 * 3600     # 加载失败的视频 6 小时内不再重试（借鉴教师教育网 bad_sections）


def _atomic_write(p, text: str) -> None:
    """只用同一专题的有效旧记录轮换备份。"""
    from ..paths import atomic_write_text
    backup = False
    if p.is_file():
        try:
            old = json.loads(p.read_text(encoding="utf-8"))
            backup = isinstance(old, dict) and old.get("short_name") == json.loads(text)["short_name"]
        except (ValueError, RecursionError):
            pass
    atomic_write_text(p, text, backup=backup)


def state_path(short: str):
    safe = re.sub(r"[^A-Za-z0-9_\-]", "_", short or "unknown")
    return paths.data_dir() / "进度" / f"{safe}.json"


def load(short: str):
    """读某专题的本地记忆；没有/损坏/短名不符返回 None。
    主文件损坏（断电等写到一半）时自动回退 .bak / .tmp。"""
    if not short:
        return None
    try:
        p = state_path(short)
        for cand in (p, p.with_name(p.name + ".bak"), p.with_name(p.name + ".tmp")):
            try:
                if not cand.exists():
                    continue
                txt = cand.read_text(encoding="utf-8")
                if not txt.strip():
                    continue
                raw = json.loads(txt)
                if isinstance(raw, dict) and raw.get("short_name") == short:
                    return raw
            except Exception:
                continue
        return None
    except Exception:
        return None


def _update(short: str, train_title=None, mutator=None):
    with _LOCK:
        raw = load(short) or {}
        raw["short_name"] = short
        if train_title:
            raw["train_title"] = train_title
        if mutator is not None:
            try:
                mutator(raw)
            except Exception:
                pass
        raw["updated_at"] = time.time()
        try:
            _atomic_write(state_path(short), json.dumps(raw, ensure_ascii=False))
        except Exception:
            pass
        return raw


# ============================================================
# 进度快照
# ============================================================
def snapshot_payload(meta, snap, saved_at: str = None) -> dict:
    """把 Snapshot 转为可持久化字典（同时用于界面与引擎写入）。"""
    return {
        "short_name": meta.short_name,
        "train_title": meta.train_title,
        "saved_at": saved_at or datetime.now().strftime("%m-%d %H:%M"),
        "overall_recognized": snap.overall_recognized,
        "overall_studied": snap.overall_studied,
        "overall_cap": snap.overall_cap,
        "states": [
            {"key": s.key, "title": s.title, "kind": s.kind, "cap": s.cap,
             "studied": s.studied, "raw_credit": s.raw_credit, "recognized": s.recognized}
            for s in snap.states
        ],
    }


def save_snapshot(short: str, payload: dict, train_title: str = None) -> None:
    """保存一次进度快照（保留文件里已有的 sec_per_unit 等字段）。"""
    if not short or not isinstance(payload, dict):
        return
    title = train_title or payload.get("train_title")

    def mut(raw):
        raw.update(payload)
        raw["short_name"] = short
        raw["module_keys"] = [str(s.get("key") or "") for s in (payload.get("states") or [])]

    _update(short, title, mut)


def snapshot_from_state(raw: dict, meta):
    """把本地记忆还原为 (Snapshot, saved_at)；短名或模块结构(keys)不一致/缺数据返回 None。"""
    from . import progress as progress_mod
    if not isinstance(raw, dict) or meta is None or not meta.modules:
        return None
    if raw.get("short_name") != meta.short_name:
        return None
    ds = raw.get("states")
    if not isinstance(ds, list) or not ds:
        return None
    try:
        states = [progress_mod.ModuleState(
            key=str(d.get("key") or ""),
            title=str(d.get("title") or ""),
            kind=str(d.get("kind") or "course"),
            cap=float(d.get("cap") or 0),
            studied=float(d.get("studied") or 0),
            raw_credit=float(d.get("raw_credit") or 0),
            recognized=float(d.get("recognized") or 0),
        ) for d in ds if isinstance(d, dict)]
    except Exception:
        return None
    if [s.key for s in states] != [m.key for m in meta.modules]:
        return None
    try:
        snap = progress_mod.Snapshot(
            states=states,
            overall_recognized=float(raw.get("overall_recognized") or 0),
            overall_studied=float(raw.get("overall_studied") or 0),
            overall_cap=float(raw.get("overall_cap") or meta.total_cap),
        )
    except (ValueError, TypeError, OverflowError):
        return None
    values = [snap.overall_recognized, snap.overall_studied, snap.overall_cap]
    for s in states:
        values.extend((s.cap, s.studied, s.raw_credit, s.recognized))
    if not all(math.isfinite(v) and v >= 0 for v in values):
        return None
    return snap, str(raw.get("saved_at") or "")


# ============================================================
# 校准节奏（每 1 学时约需观看多少秒）
# ============================================================
def load_calibration(short: str, default: float = SEC_PER_UNIT_DEFAULT) -> float:
    raw = load(short) or {}
    try:
        v = float(raw.get("sec_per_unit"))
    except Exception:
        return default
    if not math.isfinite(v) or v <= 0:
        return default
    return max(SEC_PER_UNIT_MIN, min(SEC_PER_UNIT_MAX, v))


def save_calibration(short: str, sec_per_unit: float, train_title: str = None) -> None:
    if not short:
        return
    try:
        v = float(sec_per_unit)
    except Exception:
        return
    if not math.isfinite(v) or v <= 0:
        return
    v = round(max(SEC_PER_UNIT_MIN, min(SEC_PER_UNIT_MAX, v)), 1)
    _update(short, train_title, lambda raw: raw.__setitem__("sec_per_unit", v))


# ============================================================
# 坏视频（加载失败/报错）黑名单：6 小时内不再重试（借鉴教师教育网 bad_sections）
# ============================================================
def bad_video_active(short: str, rid: str, ttl: float = BAD_SECTION_TTL) -> bool:
    """该视频是否仍在坏视频黑名单内（过期自动失效）。"""
    if not short or not rid:
        return False
    raw = load(short) or {}
    bad = raw.get("bad_videos")
    if not isinstance(bad, dict):
        return False
    try:
        ts = float(bad.get(str(rid)) or 0)
    except Exception:
        return False
    return bool(ts and time.time() - ts < ttl)


def mark_bad_video(short: str, rid: str) -> None:
    """登记一个加载失败的视频（保留最近 7 天记录）。"""
    if not short or not rid:
        return
    now = time.time()

    def mut(raw):
        bad = raw.get("bad_videos")
        bad = dict(bad) if isinstance(bad, dict) else {}
        bad[str(rid)] = now
        # 清理过期记录
        clean = {}
        for k, v in bad.items():
            try:
                if now - float(v or 0) < 7 * 86400:
                    clean[k] = v
            except Exception:
                pass
        raw["bad_videos"] = clean

    _update(short, None, mut)


def clear_bad_video(short: str, rid: str) -> None:
    """平台确认该视频已完成后从黑名单移除。"""
    if not short or not rid:
        return

    def mut(raw):
        bad = raw.get("bad_videos")
        if isinstance(bad, dict) and str(rid) in bad:
            bad = dict(bad)
            bad.pop(str(rid), None)
            raw["bad_videos"] = bad

    _update(short, None, mut)

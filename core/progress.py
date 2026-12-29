# -*- coding: utf-8 -*-
"""学习进度持久化：按课程网址分文件保存，支持断点续跑与统计。"""
import hashlib
import json
import math
import re
import threading
import time
from datetime import datetime, date

from . import paths

KINDS = ("video", "quiz", "reading", "checkin", "course")


def norm_signature(text: str, limit: int = 160) -> str:
    s = re.sub(r"\s+", " ", (text or "")).strip().lower()
    return s[:limit]


class ProgressStore:
    def __init__(self, url: str, title: str = ""):
        self.url = url or ""
        self.key = hashlib.md5(self.url.encode("utf-8")).hexdigest()[:12]
        self.path = paths.progress_dir() / f"progress_{self.key}.json"
        self._lock = threading.Lock()
        self.data = {
            "url": self.url,
            "title": title,
            "status": "idle",
            "started_at": "",
            "updated_at": "",
            "done": {k: {} for k in KINDS},
            "notes": "",
            "partial": None,   # 当前/上次学到的位置：{kind,sig,label,pos,total,at}
        }
        self.recovered_from = ""   # 主文件损坏时从 .bak / .tmp 恢复（"bak"/"tmp"）
        self.save_error = ""
        self._last_partial_ts = 0.0
        self._last_progress_ts = 0.0
        self._load()
        # 上次运行没有正常收尾（被强杀/断电/崩溃）：文件里状态还停在 running
        try:
            self.interrupted = (self.data.get("status") == "running")
        except Exception:
            self.interrupted = False

    def _load(self):
        try:
            def _valid(txt):
                raw = json.loads(txt)
                return isinstance(raw, dict) and raw.get("url") == self.url

            def _intact(txt):
                raw = json.loads(txt)
                if not isinstance(raw, dict) or raw.get("url") != self.url:
                    return False
                buckets = raw.get("done", {})
                return isinstance(buckets, dict) and all(isinstance(buckets.get(k, {}), dict) for k in KINDS)

            txt, src = paths.read_text_recover(self.path, validate=_intact)
            if txt is None:
                # 没有完整备份时尽量保留主文件中仍有效的字段。
                txt, src = paths.read_text_recover(self.path, validate=_valid)
            if txt is None:
                return
            raw = json.loads(txt)
            if isinstance(raw, dict) and raw.get("url") == self.url:
                self.data.update(raw)
                # 旧文件/被手工改过的文件可能字段类型不对（如 done 是列表、partial 是字符串），
                # 统一纠正为预期结构，避免后续 has/mark/set_partial 抛异常中断学习。
                if not isinstance(self.data.get("done"), dict):
                    self.data["done"] = {}
                for k in KINDS:
                    if not isinstance(self.data["done"].get(k), dict):
                        self.data["done"][k] = {}
                partial = self.data.get("partial")
                # 忽略旧版教师教育网的秒级断点，保留已完成记录和其他模块断点。
                if not isinstance(partial, dict) or str(partial.get("sig", "")).startswith("ql:"):
                    self.data.pop("partial", None)
                if not isinstance(self.data.get("last_progress"), dict):
                    self.data.pop("last_progress", None)
                if src != "main":
                    self.recovered_from = src
                    # 用恢复出来的内容重写主文件，避免下次再回退
                    self._save_locked(backup=False)
        except Exception:
            pass

    def _now(self):
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def set_status(self, status: str, **extra):
        with self._lock:
            self.data["status"] = status
            # 启动并不等于已获得新断点。保留旧位置，直至新位置写入或明确完成。
            if status == "completed":
                self.data["partial"] = None
            if not self.data.get("started_at"):
                self.data["started_at"] = self._now()
            for k, v in extra.items():
                if v is not None:
                    self.data[k] = v
            self._save_locked()

    def set_partial(self, kind: str, sig: str, label: str, pos: float, total: float = 0.0,
                    min_interval: float = 15.0) -> bool:
        """记录"当前学到哪"（仅用于需要本地时间断点的模块），每秒都会调用但按 min_interval 节流落盘。
        突然关软件、断网或断电后，下次打开能回显上次的位置并自动按平台记录续学。"""
        now = time.time()
        with self._lock:
            cur = self.data.get("partial") or {}
            if cur.get("sig") == sig and now - self._last_partial_ts < min_interval:
                return False
            try:
                position, duration = float(pos or 0), float(total or 0)
                if not math.isfinite(position) or not math.isfinite(duration):
                    return False
                pos_v = round(max(0.0, position), 1)
                total_v = round(max(0.0, duration), 1)
            except Exception:
                return False
            self._last_partial_ts = now
            self.data["partial"] = {
                "kind": str(kind or ""), "sig": str(sig or ""), "label": str(label or "")[:120],
                "pos": pos_v, "total": total_v, "at": self._now(),
            }
            self._save_locked()
            return True

    def last_partial(self):
        """上一次保存的学习位置（没有则返回 None）。"""
        with self._lock:
            p = self.data.get("partial")
            return dict(p) if isinstance(p, dict) and p else None

    def clear_partial(self):
        """全部完成时清掉断点（下次开始不再提示"上次学到哪"）。"""
        with self._lock:
            if self.data.get("partial") is not None:
                self.data["partial"] = None
                self._save_locked()

    def set_last_progress(self, percent, detail: str = "", done: bool = False,
                          min_interval: float = 6.0, min_delta: float = 0.5) -> bool:
        """记录界面总体进度（上次学到百分之几），重新打开软件时进度条能恢复到上次的位置。"""
        now = time.time()
        try:
            value = float(percent)
            if not math.isfinite(value):
                return False
            p = round(max(0.0, min(100.0, value)), 2)
        except Exception:
            return False
        with self._lock:
            cur = self.data.get("last_progress") or {}
            if not isinstance(cur, dict):
                cur = {}
            if not done and not cur.get("done"):
                try:
                    old_p = float(cur.get("percent") or 0)
                except (TypeError, ValueError, OverflowError):
                    old_p = 0.0
                if (abs(p - old_p) < min_delta and now - float(self._last_progress_ts or 0) < min_interval
                        and str(detail or "") == str(cur.get("detail") or "")):
                    return False
            self._last_progress_ts = now
            self.data["last_progress"] = {
                "percent": p, "detail": str(detail or "")[:200], "done": bool(done), "at": self._now(),
            }
            self._save_locked()
            return True

    def last_progress(self):
        """上一次保存的总体进度（没有则返回 None）。"""
        with self._lock:
            p = self.data.get("last_progress")
            return dict(p) if isinstance(p, dict) and p else None

    def set_title(self, title: str):
        if not title:
            return
        with self._lock:
            self.data["title"] = title
            self._save_locked()

    def has(self, kind: str, sig: str) -> bool:
        with self._lock:
            return sig in self.data["done"].get(kind, {})

    def mark(self, kind: str, sig: str, label: str = "") -> bool:
        """标记完成；已存在则返回 False。"""
        with self._lock:
            bucket = self.data["done"].setdefault(kind, {})
            if sig in bucket:
                return False
            bucket[sig] = {"label": (label or "")[:120], "at": self._now()}
            self.data["updated_at"] = self._now()
            self._save_locked()
            return True

    def counts(self) -> dict:
        with self._lock:
            d = self.data["done"]
            return {k: len(d.get(k, {})) for k in KINDS}

    def checkin_today(self) -> bool:
        today = date.today().isoformat()
        with self._lock:
            for key, val in self.data["done"].get("checkin", {}).items():
                if key.startswith(today) or (isinstance(val, dict) and str(val.get("at", "")).startswith(today)):
                    return True
        return False

    def _save_locked(self, *, backup=True):
        try:
            self.data["updated_at"] = self._now()
            paths.atomic_write_text(self.path, json.dumps(self.data, ensure_ascii=False, indent=2), backup=backup)
            self.save_error = ""
        except Exception as exc:
            self.save_error = str(exc) or type(exc).__name__

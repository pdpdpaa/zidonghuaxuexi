# -*- coding: utf-8 -*-
"""运行日志：每次运行自动写入 数据/logs/学习日志_YYYYMMDD_HHMMSS.txt（只保留最近若干份）。"""
import threading
from datetime import datetime

from . import paths


class RunLog:
    LEVELS = {"info": "INFO", "success": "OK", "warn": "WARN", "error": "ERROR"}

    def __init__(self, directory=None, keep: int = 40):
        self._lock = threading.Lock()
        self._fh = None
        self.path = None
        try:
            d = directory or (paths.data_dir() / "logs")
            d.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            p = d / f"学习日志_{stamp}.txt"
            i = 1
            while p.exists():
                i += 1
                p = d / f"学习日志_{stamp}_{i}.txt"
            self._fh = open(p, "a", encoding="utf-8")
            self.path = p
            self._prune(d, keep)
        except Exception:
            self._fh = None
            self.path = None

    @staticmethod
    def _prune(d, keep: int):
        try:
            files = sorted(d.glob("学习日志_*.txt"), key=lambda x: x.stat().st_mtime, reverse=True)
            for f in files[keep:]:
                try:
                    f.unlink()
                except Exception:
                    pass
        except Exception:
            pass

    def write(self, level: str, msg: str):
        try:
            with self._lock:
                if not self._fh:
                    return
                ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                lvl = self.LEVELS.get(str(level).lower(), str(level).upper())
                txt = str(msg if msg is not None else "")
                for ln in (txt.splitlines() or [""]):
                    self._fh.write(f"[{ts}] [{lvl}] {ln}\n")
                self._fh.flush()
        except Exception:
            pass

    def close(self):
        try:
            with self._lock:
                if self._fh:
                    self._fh.close()
                    self._fh = None
        except Exception:
            pass

    def relpath(self) -> str:
        try:
            if self.path is None:
                return ""
            return str(self.path.relative_to(paths.data_dir()))
        except Exception:
            return str(self.path or "")

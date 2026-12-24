# -*- coding: utf-8 -*-
"""收集需要随程序分发的全部文件（打包用）。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SKIP_PARTS = {"__pycache__", ".git", ".venv", "数据", "tests", "release", "dist", "build"}


def _allowed_rel(rel: str, suffixes=None, allow_all=False) -> bool:
    parts = rel.split("/")
    if any(p in SKIP_PARTS for p in parts):
        return False
    if rel.endswith((".pyc", ".pyo", ".tmp", ".log", ".spec")):
        return False
    if allow_all:
        return True
    return any(rel.lower().endswith(s) for s in (suffixes or ()))


def _walk(base: Path, suffixes=None, allow_all=False) -> list:
    out = []
    if not base.is_dir():
        return out
    for p in sorted(base.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(ROOT).as_posix()
        if _allowed_rel(rel, suffixes, allow_all):
            out.append((p, rel))
    return out


def collect_all_program_files() -> list:
    """整个软件的全部程序文件：[(绝对路径, 相对路径)]，确定性排序。"""
    out = []
    for name in ("main.py", "bootstrap.py", "requirements.txt", "update/features.json"):
        p = ROOT / name
        if p.is_file():
            out.append((p, name))
    out += _walk(ROOT / "core", (".py", ".json"))
    for sub in ("tools", "ai", "资源"):
        out += _walk(ROOT / sub, None, allow_all=True)
    out = list({rel: (p, rel) for p, rel in out}.values())
    out.sort(key=lambda x: x[1])
    return out

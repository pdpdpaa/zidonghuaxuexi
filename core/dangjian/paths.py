# -*- coding: utf-8 -*-
"""灯塔党建模块的数据目录：与其它模块隔离，且按账号分目录（每个号有自己的登录态与进度）。

- 默认账号：数据/灯塔党建/（auth.json、dg_progress_*.json、课程清单等）
- 其它账号：数据/账号/<账号id>/灯塔党建/
"""
from __future__ import annotations

import hashlib
from pathlib import Path

from .. import paths as _core

APP_NAME = "灯塔党建"


def app_dir() -> Path:
    """程序根目录"""
    return _core.app_dir()


def data_dir() -> Path:
    """当前账号的灯塔党建数据目录（自动创建）。"""
    try:
        return _core.account_subdir(APP_NAME)
    except Exception:
        d = _core.data_dir() / APP_NAME
        d.mkdir(parents=True, exist_ok=True)
        return d


def accounts_file() -> Path:
    """旧版账号配置（当前手动登录模式已不使用，保留兼容）。"""
    return data_dir() / "dg_accounts.json"


def auth_file() -> Path:
    """浏览器登录态（storage_state）：每个账号各一份，互不影响。"""
    return data_dir() / "auth.json"


def progress_file_for(username: str, url: str = "") -> Path:
    """旧版命名（账号 + 课程网址）进度文件，保留兼容老数据。"""
    h = hashlib.md5((url or "").encode("utf-8")).hexdigest()[:8]
    return data_dir() / f"dg_progress_{username}_{h}.json"

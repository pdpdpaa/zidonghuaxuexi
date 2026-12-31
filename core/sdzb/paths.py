# -*- coding: utf-8 -*-
"""淄博继续教育模块的数据目录：与其它模块隔离，且按账号分目录（每个号有自己的登录态与进度）。

- 默认账号：数据/淄博继续教育/（study_state.json：视频完成/失败计数）
- 其它账号：数据/账号/<账号id>/淄博继续教育/
"""
from __future__ import annotations

from pathlib import Path

from .. import paths as _core

APP_NAME = "淄博继续教育"


def app_dir() -> Path:
    """程序根目录"""
    return _core.app_dir()


def data_dir() -> Path:
    """当前账号的淄博继续教育数据目录（自动创建）。"""
    # 非默认账号目录不可用时，不得借用默认账号的登录资料和进度。
    return _core.account_subdir(APP_NAME)


def state_file() -> Path:
    """跨次运行状态（视频完成/失败计数，14 天清理）。"""
    return data_dir() / "study_state.json"

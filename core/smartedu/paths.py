# -*- coding: utf-8 -*-
"""路径管理：配置、缓存、日志、浏览器资料统一放在程序目录下的「数据」文件夹（便携）。"""
import os
import sys
from pathlib import Path

APP_DIR_NAME = "继续教育自动学习工具"

# 源码运行时的项目根目录
_SOURCE_ROOT = Path(__file__).resolve().parents[2]  # 统一工程根目录（core/smartedu/paths.py 的上两级）
# 数据目录可写性探测结果缓存（按目录路径）：每个路径每个进程只探测一次
_DATA_DIR_CACHE: dict = {}


def app_dir() -> Path:
    """exe 或脚本所在目录"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return _SOURCE_ROOT


def bundle_dir() -> Path:
    """内置资源所在目录（PyInstaller onefile 解包目录或源码目录）"""
    base = getattr(sys, "_MEIPASS", None)
    if base:
        return Path(base)
    return _SOURCE_ROOT


def _account_tail() -> list:
    """多账号：默认账号 = 数据/暑期研修；其它账号 = 数据/账号/<账号id>/暑期研修（各自独立进度与登录态）。"""
    from .. import paths as _core_paths
    uid = _core_paths.current_account_id()
    if uid and uid != _core_paths.DEFAULT_ACCOUNT_ID:
        return ["数据", "账号", _core_paths._safe_account_id(uid), "暑期研修"]
    return ["数据", "暑期研修"]


def data_dir() -> Path:
    """暑期研修数据放在 数据/暑期研修/ 下，与其它模块隔离（配置/缓存/进度/日志/浏览器资料）。
    多账号时按账号分目录（数据/账号/<账号id>/暑期研修/）。
    可写性探测结果按路径缓存（每个路径每个进程只探测一次），避免高频写删探针文件。"""
    tail = _account_tail()
    primary = app_dir().joinpath(*tail)
    key = str(primary)
    cached = _DATA_DIR_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        primary.mkdir(parents=True, exist_ok=True)
        probe = primary / ".write_test"
        probe.write_text("ok", encoding="utf-8")
        try:
            probe.unlink()
        except Exception:
            pass
        result = primary
    except Exception:
        # 与主数据目录的回退规则一致，保留非默认账号的独立子目录。
        base = (Path(os.environ.get("LOCALAPPDATA") or Path.home()) / APP_DIR_NAME).joinpath(*tail[1:])
        base.mkdir(parents=True, exist_ok=True)
        result = base
    _DATA_DIR_CACHE[key] = result
    return result


def cache_dir() -> Path:
    d = data_dir() / "cache"
    d.mkdir(parents=True, exist_ok=True)
    return d


def logs_dir() -> Path:
    d = data_dir() / "日志"
    d.mkdir(parents=True, exist_ok=True)
    return d


def profile_dir() -> Path:
    """浏览器资料目录：与其它模块共用当前账号的同一个浏览器资料目录
    （默认账号 数据/browser_profile；其它账号 数据/账号/<账号id>/browser_profile）。
    这样四个模块打开的是同一个 Edge 资料（缓存/历史/登录态一致），不再各开各的。
    旧版本单独放在 数据[/账号/<id>]/暑期研修/浏览器资料 的资料不再使用。"""
    from .. import paths as _core_paths
    return _core_paths.profile_dir()

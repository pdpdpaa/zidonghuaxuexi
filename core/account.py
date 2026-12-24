# -*- coding: utf-8 -*-
"""多账号管理：切换账号 = 换一个号接着学，不删除任何登录信息与学习进度。

每个账号都有自己独立的：
- 浏览器资料目录（登录态载体）：默认账号在 数据/browser_profile、数据/暑期研修/浏览器资料；
  其它账号在 数据/账号/<账号id>/ 下；
- 学习进度：默认账号在 数据/progress、数据/暑期研修/进度、数据/灯塔党建；
  其它账号在 数据/账号/<账号id>/ 下；
- 灯塔党建登录态：数据/灯塔党建/auth.json（或 数据/账号/<账号id>/灯塔党建/auth.json）。

账号清单保存在 数据/accounts.json（{"current": 当前账号id, "accounts": [{"id","name"}]}）。
旧版本的「更换账号（清空登录态和进度）」会丢数据，已改为多账号切换：
切到别的号只是换用另一个号自己的目录，原账号的登录状态与进度原封不动保留，随时可切回。
"""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

from . import paths


def list_accounts() -> list:
    """全部账号 [{"id","name"}, ...]（第一个永远是默认账号）。"""
    return paths.accounts()


def current_account() -> dict:
    """当前账号 {"id","name"}。"""
    return paths.current_account()


def current_id() -> str:
    return paths.current_account_id()


def create_account(name: str, switch: bool = True) -> dict:
    """新建一个账号（空白的登录态与学习进度）；switch=True 时立即切过去。"""
    acc = paths.create_account(name)
    if switch:
        switch_to(acc["id"])
    return acc


def switch_to(uid: str) -> dict:
    """切换到指定账号。不删除任何数据：原账号的登录态与学习进度都保留着。

    切换前先关闭本程序为「当前账号」打开的自动化浏览器窗口（避免旧窗口带着上一个号
    的登录态被再次复用；不同账号资料目录不同，新账号会打开自己的浏览器资料）。
    返回 {"ok": bool, "account": {...}, "closed": int}。
    """
    uid = str(uid or "").strip()
    if uid not in {a["id"] for a in paths.accounts()}:
        return {"ok": False, "account": None, "closed": 0, "error": "账号不存在"}
    closed = 0
    try:
        if uid != paths.current_account_id():
            from . import browser as browser_mod
            closed = browser_mod.close_profile_browsers()
    except Exception:
        closed = 0
    ok = paths.set_current_account(uid)
    acc = current_account() if ok else None
    return {"ok": bool(ok), "account": acc, "closed": closed}


def rename_account(uid: str, name: str) -> bool:
    return paths.rename_account(uid, name)


def _remove_dir_later(old: Path) -> None:
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.Popen(["cmd", "/c", "rmdir", "/s", "/q", str(old)],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=flags)
    except Exception:
        pass


def remove_account(uid: str) -> dict:
    """删除一个非默认账号（该账号自己的目录、登录态与进度）；默认账号不可删除。

    目录先改名再后台删除（和旧版清理资料目录同样的稳妥做法）。返回 {"ok","errors"}。
    """
    uid = str(uid or "").strip()
    if uid == paths.DEFAULT_ACCOUNT_ID:
        return {"ok": False, "errors": ["默认账号不可删除"]}
    if uid not in {a["id"] for a in paths.accounts()}:
        return {"ok": False, "errors": ["账号不存在"]}
    errors = []
    was_current = (uid == paths.current_account_id())
    if was_current:
        try:
            from . import browser as browser_mod
            browser_mod.close_profile_browsers()
        except Exception:
            pass
    d = paths.data_dir() / "账号" / paths._safe_account_id(uid)
    if d.exists():
        old = d.with_name(f"{d.name}.old-{time.strftime('%Y%m%d_%H%M%S')}")
        try:
            if was_current:
                # 正在使用中：先换回默认账号再删目录
                paths.set_current_account(paths.DEFAULT_ACCOUNT_ID)
            os.rename(str(d), str(old))
            _remove_dir_later(old)
        except Exception as e:
            errors.append(f"{d}：{e}")
    if errors:
        # 没删成功：如果刚才把当前账号切到了默认账号，恢复回原账号，保持原样
        if was_current and uid in {a["id"] for a in paths.accounts()}:
            try:
                paths.set_current_account(uid)
            except Exception:
                pass
    else:
        paths.remove_account_entry(uid)
    return {"ok": not errors, "errors": errors}

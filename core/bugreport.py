# -*- coding: utf-8 -*-
"""问题记录（bug report）：只在真正出 bug（启动失败、程序/界面/线程异常、学习异常）时，
自动在程序数据目录的 bug 文件夹（默认 数据/bug/）写一份文本记录
（问题记录_继续教育自动学习工具_日期_时间.txt），把该文件发给作者即可定位修复。

- 不再写到电脑桌面；也不再每次运行/每次测试都生成：同一个错误 6 小时内只记一次，
  测试脚本运行时不会生成，常规的“更新失败/网络超时”等非程序缺陷只写日志不生成记录；
- 老师手动「反馈问题」仍可随时生成一份（force=True）。
只依赖标准库；记录失败绝不抛异常（不能因为写记录再影响软件）。
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import sys
import time
import traceback
from pathlib import Path

APP_NAME = "继续教育自动学习工具"
ADMIN_CONTACT = "作者"
REPORT_PREFIX = "问题记录_继续教育自动学习工具_"
BUG_DIR_NAME = "bug"
THROTTLE_SEC = 300          # 同一类问题 5 分钟内只写一次
DEDUPE_SEC = 6 * 3600       # 同一个错误（类型+详情+堆栈）6 小时内只记一次
_THROTTLE: dict = {}  # kind -> 上次写入时间


def app_root() -> Path:
    """程序根目录（core/ 的上一级；exe 场景为 exe 所在目录）。"""
    try:
        if getattr(sys, "frozen", False):
            return Path(sys.executable).resolve().parent
        return Path(__file__).resolve().parent.parent
    except Exception:
        return Path.cwd()


def data_dir() -> Path:
    """与 core.paths.data_dir 规则一致（不 import paths，避免启动早期依赖失败）。"""
    try:
        primary = app_root() / "数据"
        if primary.is_dir():
            return primary
        primary.mkdir(parents=True, exist_ok=True)
        return primary
    except Exception:
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / APP_NAME
        try:
            base.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        return base


def _report_dir() -> Path | None:
    """报告输出目录：程序数据目录下的 bug 文件夹（数据/bug/）；不再写桌面。
    环境变量 JXJY_BUGREPORT_DIR 可重定向（测试用）。"""
    env = os.environ.get("JXJY_BUGREPORT_DIR", "").strip()
    if env:
        d = Path(env)
        d.mkdir(parents=True, exist_ok=True)
        return d
    d = data_dir() / BUG_DIR_NAME
    try:
        d.mkdir(parents=True, exist_ok=True)
        return d
    except Exception:
        return None


def _is_test_run() -> bool:
    """是否在跑自动化测试（tests/test_*.py、pytest、unittest 入口）：测试里不生成问题记录。"""
    try:
        if os.environ.get("JXJY_BUGREPORT_DIR", "").strip():
            return False   # 测试显式指定了记录目录（测试问题记录功能本身）
        argv0 = str(sys.argv[0] or "")
        name = Path(argv0).name.lower()
        if name.startswith("test_") or name.endswith("_test.py") or "pytest" in name or "unittest" in name:
            return True
        if any("pytest" in str(a).lower() for a in sys.argv[:3]):
            return True
        if argv0:
            try:
                parent = Path(argv0).resolve().parent.name.lower()
                if parent in ("tests", "test"):
                    return True
            except Exception:
                pass
    except Exception:
        pass
    return False


def _signature(kind: str, detail: str, exc_text: str) -> str:
    raw = f"{kind}|{str(detail or '').strip()[:600]}|{str(exc_text or '').strip()[-1200:]}"
    return hashlib.md5(raw.encode("utf-8", "replace")).hexdigest()


def _seen_file() -> Path | None:
    d = _report_dir()
    if d is None:
        return None
    return d / ".seen.json"


def _is_duplicate(sig: str, now: float) -> bool:
    """同一个错误（签名相同）DEDUPE_SEC 内已记过 → 不重复生成。"""
    try:
        p = _seen_file()
        if p is None or not p.is_file():
            return False
        raw = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return False
        ts = float(raw.get(sig) or 0)
        return ts > 0 and (now - ts) < DEDUPE_SEC
    except Exception:
        return False


def _remember(sig: str, now: float) -> None:
    """记下已生成的问题签名（只保留 DEDUPE_SEC 内的，文件很小）。"""
    try:
        p = _seen_file()
        if p is None:
            return
        raw = {}
        if p.is_file():
            try:
                old = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(old, dict):
                    raw = {k: v for k, v in old.items() if isinstance(v, (int, float)) and now - float(v) < DEDUPE_SEC}
            except Exception:
                raw = {}
        raw[sig] = now
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(raw), encoding="utf-8")
        os.replace(tmp, p)
    except Exception:
        pass


def _read_json(p: Path) -> dict:
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _app_info() -> dict:
    root = app_root()
    info = {"framework": "?", "version": "?", "components": "?"}
    try:
        init = (root / "core" / "__init__.py").read_text(encoding="utf-8")
        for ln in init.splitlines():
            if ln.startswith("__version__"):
                info["framework"] = ln.split("=", 1)[1].strip().strip("\"'")
                break
    except Exception:
        pass
    try:
        ver = _read_json(root / "update" / "version.json").get("version")
        if ver:
            info["version"] = str(ver)
    except Exception:
        pass
    try:
        comps = _read_json(root / "update" / "components.json").get("components")
        if isinstance(comps, dict) and comps:
            info["components"] = "  ".join(f"{k}={v}" for k, v in comps.items())
    except Exception:
        pass
    return info


def _log_tail(lines: int = 45) -> str:
    """最近一份学习日志 + 启动失败日志 + 暑期研修日志的末尾。"""
    chunks = []
    try:
        d = data_dir()
        logs = sorted((d / "logs").glob("学习日志_*.txt"), key=lambda x: x.stat().st_mtime, reverse=True)
        if logs:
            all_lines = logs[0].read_text(encoding="utf-8", errors="replace").splitlines()
            chunks.append(f"[{logs[0].name}（最后 {min(lines, len(all_lines))} 行）]\n" + "\n".join(all_lines[-lines:]))
    except Exception:
        pass
    try:
        crash = data_dir() / "更新" / "启动失败.log"
        if crash.is_file():
            ls = crash.read_text(encoding="utf-8", errors="replace").splitlines()
            chunks.append("[启动失败.log（最后 25 行）]\n" + "\n".join(ls[-25:]))
    except Exception:
        pass
    try:
        sm = data_dir() / "暑期研修" / "日志"
        if sm.is_dir():
            files = sorted(sm.glob("*.log"), key=lambda x: x.stat().st_mtime, reverse=True)
            if files:
                ls = files[0].read_text(encoding="utf-8", errors="replace").splitlines()
                chunks.append(f"[{files[0].name}（最后 20 行）]\n" + "\n".join(ls[-20:]))
    except Exception:
        pass
    return "\n\n".join(chunks) if chunks else "（无日志）"


def build_report(kind: str, detail: str = "", exc_text: str = "", extra: dict | None = None) -> str:
    info = _app_info()
    try:
        system = f"{platform.system()} {platform.release()}（{platform.version()}）"
        py = platform.python_version()
    except Exception:
        system, py = "?", "?"
    lines = [
        f"{APP_NAME} · 问题记录",
        "=" * 56,
        f"时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"问题类型：{kind}",
        f"框架版本：v{info['framework']}    适配版本：v{info['version']}",
        f"组件版本：{info['components']}",
        f"系统：{system}    Python：{py}",
        f"程序位置：{app_root()}",
    ]
    if extra:
        for k, v in extra.items():
            lines.append(f"{k}：{v}")
    lines += ["-" * 56, "【问题详情】", (str(detail or "").strip() or "（无）")]
    if exc_text:
        lines += ["", "【错误堆栈】", str(exc_text).strip()]
    lines += [
        "", "-" * 56, "【最近日志】", _log_tail(), "", "-" * 56,
        f"请把本文件发给{ADMIN_CONTACT}，管理员据此定位并修复。", "",
    ]
    return "\n".join(lines)


def write_report(kind: str, detail: str = "", exc_text: str = "", extra: dict | None = None,
                 force: bool = False) -> str:
    """在 数据/bug/ 写一份问题记录（仅真正 bug 时生成），返回文件路径；失败返回 ""。

    - 测试脚本运行时（未指定 JXJY_BUGREPORT_DIR）不生成；
    - 同一类型问题 5 分钟内只写一次；同一个错误（类型+详情+堆栈）6 小时内只记一次；
    - force=True（老师手动反馈）不受上面限制。
    """
    if not force and _is_test_run():
        return ""
    now = time.time()
    sig = ""
    try:
        if not force:
            if now - float(_THROTTLE.get(kind, 0)) < THROTTLE_SEC:
                return ""
            sig = _signature(kind, detail, exc_text)
            if _is_duplicate(sig, now):
                return ""
        _THROTTLE[kind] = now
    except Exception:
        pass
    try:
        text = build_report(kind, detail=detail, exc_text=exc_text, extra=extra)
        d = _report_dir()
        if d is None:
            return ""
        stamp = time.strftime("%Y%m%d_%H%M%S")
        p = d / f"{REPORT_PREFIX}{stamp}.txt"
        i = 1
        while p.exists():
            i += 1
            p = d / f"{REPORT_PREFIX}{stamp}_{i}.txt"
        p.write_text(text, encoding="utf-8")
        if sig:
            _remember(sig, now)
        return str(p)
    except Exception:
        return ""


def format_exc(exc_type, exc, tb) -> str:
    try:
        return "".join(traceback.format_exception(exc_type, exc, tb))
    except Exception:
        return ""

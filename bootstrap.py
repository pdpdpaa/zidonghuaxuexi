# -*- coding: utf-8 -*-
"""自动学习启动引导（bootstrap）：更新后首次启动健康检查 + 失败自动回滚。

职责（借鉴 Velopack/Squirrel 的启动健康检查与 Sparkle 的安全更新）：
1. 启动前处理未完成事务（断电/崩溃留下的半成品）→ 自动用备份恢复；
2. 更新后首次启动：登记「启动尝试」，随后运行 main.py；
   - main.py 正常启动后由主界面调用 updater.confirm_boot() 清除登记；
   - main.py 导入/启动抛异常 → 立即回滚到更新前备份并重试一次；仍失败才弹错误框；
   - 进程在确认前被杀/崩溃 → 下次启动发现「未确认的更新」自动回滚。
3. 本文件只依赖标准库，且自带一份极简应急回滚实现：即使更新把 core/updater.py 改坏，
   也能恢复旧文件（启动器 exe 直接运行本文件；老师无需知道它的存在）。
"""
from __future__ import annotations

import ctypes
import json
import os
import runpy
import shutil
import sys
import time
import traceback
from pathlib import Path

APP_NAME = "继续教育自动学习工具"


def _err_box(text: str) -> None:
    try:
        ctypes.windll.user32.MessageBoxW(0, text, APP_NAME, 0x10)
    except Exception:
        pass


def _data_dir(root: Path) -> Path:
    """与 core.paths.data_dir 保持一致：优先 程序目录/数据，不可写时回退 LOCALAPPDATA。"""
    primary = root / "数据"
    try:
        primary.mkdir(parents=True, exist_ok=True)
        probe = primary / ".write_test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return primary
    except Exception:
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / APP_NAME
        base.mkdir(parents=True, exist_ok=True)
        return base


def _read_json(path: Path):
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else None
    except Exception:
        return None


def _clean_member(name: str) -> bool:
    n = str(name or "").replace("\\", "/")
    if not n or n.startswith("/") or ":" in n:
        return False
    return ".." not in n.split("/") and "." not in n.split("/")


def _restore_one_backup(bdir: Path, root: Path, data: Path) -> bool:
    meta = _read_json(bdir / "backup.json")
    if not meta:
        return False
    root_abs = str(root.resolve()).lower()
    files = meta.get("files") if isinstance(meta.get("files"), dict) else {}
    for name, existed in files.items():
        if not _clean_member(name):
            continue
        target = (root / name).resolve()
        if not str(target).lower().startswith(root_abs + os.sep):
            continue
        try:
            if existed:
                src = bdir / "files" / name
                if src.is_file():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, target)
            elif target.exists():
                target.unlink()
        except Exception:
            pass
    rules_state = meta.get("rules")
    rules_file = data / "rules.json"
    try:
        if rules_state == "backup" and (bdir / "rules.json").is_file():
            shutil.copy2(bdir / "rules.json", rules_file)
        elif rules_state == "absent" and rules_file.exists():
            rules_file.unlink()
    except Exception:
        pass
    return True


def _clear_pycache(base: Path) -> None:
    try:
        for r, ds, _fs in os.walk(base):
            for d in list(ds):
                if d == "__pycache__":
                    shutil.rmtree(os.path.join(r, d), ignore_errors=True)
                    ds.remove(d)
    except Exception:
        pass


def _emergency_rollback(root: Path, data: Path) -> bool:
    """不依赖 core.updater 的应急回滚（更新把 core 改坏时也能恢复）。"""
    upd = data / "更新"
    health = _read_json(upd / "健康检查.json")
    journal = _read_json(upd / "事务.json")
    names = []
    for src in (health, journal):  # 先按应用顺序收集：health 的备份在前，journal 在后
        if not src:
            continue
        for b in (src.get("backups") or []):
            if isinstance(b, str) and b and b not in names:
                names.append(b)
        if src.get("backup") and isinstance(src.get("backup"), str) and src["backup"] not in names:
            names.append(src["backup"])
    if not names:
        return False
    restored = []
    for name in reversed(names):
        bdir = upd / "备份" / name
        if _restore_one_backup(bdir, root, data):
            restored.append(name)
    if not restored:
        return False
    for f in ("健康检查.json", "事务.json"):
        try:
            (upd / f).unlink(missing_ok=True)
        except Exception:
            pass
    # 记录提示 + 清理对应的 applied 记录
    try:
        sp = upd / "state.json"
        st = _read_json(sp) or {}
        applied = st.get("applied") if isinstance(st.get("applied"), list) else []
        st["applied"] = [r for r in applied if not (isinstance(r, dict) and r.get("backup") in restored)]
        hist = st.get("history") if isinstance(st.get("history"), list) else []
        hist.append({"action": "emergency_rollback", "time": time.strftime("%Y-%m-%d %H:%M:%S")})
        st["history"] = hist[-120:]
        notices = st.get("notices") if isinstance(st.get("notices"), list) else []
        notices.append({"type": "rolled_back", "time": time.strftime("%Y-%m-%d %H:%M:%S")})
        st["notices"] = notices[-10:]
        sp.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass
    _clear_pycache(root / "core")
    _clear_pycache(root)
    return True


def _write_crash_log(data: Path, text: str) -> None:
    try:
        p = data / "更新" / "启动失败.log"
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} =====\n{text[-8000:]}\n")
    except Exception:
        pass


def _write_bug_report(data: Path, root: Path, kind: str, detail: str, tb: str) -> str:
    """启动失败（真正的 bug）时在 数据/bug/ 写一份「问题记录」（不再写桌面；写失败不影响流程）。"""
    try:
        import platform
        fw = ""
        try:
            for ln in (root / "core" / "__init__.py").read_text(encoding="utf-8").splitlines():
                if ln.startswith("__version__"):
                    fw = ln.split("=", 1)[1].strip().strip("\"'")
                    break
        except Exception:
            pass
        ver = ""
        try:
            ver = json.loads((root / "update" / "version.json").read_text(encoding="utf-8")).get("version", "")
        except Exception:
            pass
        try:
            sys_txt = f"{platform.system()} {platform.release()}（{platform.version()}）  Python {platform.python_version()}"
        except Exception:
            sys_txt = "?"
        text = (
            "继续教育自动学习工具 · 问题记录\n" + "=" * 56 + "\n"
            f"时间：{time.strftime('%Y-%m-%d %H:%M:%S')}\n问题类型：{kind}\n"
            f"框架版本：v{fw or '?'}    适配版本：v{ver or '?'}\n"
            f"系统：{sys_txt}\n程序位置：{root}\n"
            + "-" * 56 + "\n【问题详情】\n" + str(detail or "").strip() + "\n\n"
            + "【错误堆栈】\n" + str(tb or "").strip() + "\n" + "-" * 56 + "\n"
            + "请把本文件发给作者排查修复。\n"
        )
        name = f"问题记录_继续教育自动学习工具_{time.strftime('%Y%m%d_%H%M%S')}.txt"
        env = os.environ.get("JXJY_BUGREPORT_DIR", "").strip()
        if env:
            target_dir = Path(env)
            target_dir.mkdir(parents=True, exist_ok=True)
        else:
            target_dir = data / "bug"
            target_dir.mkdir(parents=True, exist_ok=True)
        p = target_dir / name
        i = 1
        while p.exists():
            i += 1
            p = target_dir / name.replace(".txt", f"_{i}.txt")
        p.write_text(text, encoding="utf-8")
        return str(p)
    except Exception:
        return ""


def _try_rollback(root: Path, data: Path) -> bool:
    try:
        from core import updater as _up
        if _up.rollback_failed_boot(root=root, data=data):
            return True
    except Exception:
        pass
    return _emergency_rollback(root, data)


def main() -> int:
    root = Path(__file__).resolve().parent
    main_py = root / "main.py"
    if not main_py.is_file():
        _err_box("未找到 main.py，请重新解压完整的离线框架包。")
        return 1
    data = _data_dir(root)
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))

    # 1) 启动前：恢复未完成事务 / 统计启动尝试 / 必要时回滚
    try:
        from core import updater
        updater.prepare_boot(root=root, data=data)
    except Exception:
        if (data / "更新" / "健康检查.json").exists() or (data / "更新" / "事务.json").exists():
            _emergency_rollback(root, data)

    # 2) 启动主程序；若因更新导致崩溃则回滚后重试一次
    for attempt in range(2):
        try:
            runpy.run_path(str(main_py), run_name="__main__")
            return 0
        except SystemExit as e:
            code = e.code
            if code is None:
                return 0
            if isinstance(code, int):
                return code
            return 1
        except BaseException as e:
            tb = traceback.format_exc()
            _write_crash_log(data, tb)
            rolled = _try_rollback(root, data) if attempt == 0 else False
            if rolled:
                for k in list(sys.modules):
                    if k == "core" or k.startswith("core.") or k == "main":
                        sys.modules.pop(k, None)
                continue
            # 只在最终确实启动失败（真正的 bug，且回滚也救不回来）时生成一份问题记录，不重复生成
            report = _write_bug_report(data, root, "启动失败", f"{type(e).__name__}: {e}", tb)
            _err_box(
                "软件启动失败，已记录日志。\n\n"
                f"错误：{type(e).__name__}: {e}\n\n"
                "可尝试：重新解压完整程序包；或联系作者。\n"
                + (f"问题记录已保存到：\n{report}\n请把这个文件发给管理员，管理员会据此修复。\n\n" if report else "")
                + f"日志：{data / '更新' / '启动失败.log'}"
            )
            return 1
    return 1


if __name__ == "__main__":
    sys.exit(main())

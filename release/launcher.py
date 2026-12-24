# -*- coding: utf-8 -*-
"""自动学习启动器（由 release/build_framework.py 用 PyInstaller 打包成 exe）。

职责：定位同目录下的 runtime/pythonw.exe 并用它启动 main.py。
不在此进程中加载业务代码，保证适配更新只需替换 main.py / core/ 等源码文件。
"""
import ctypes
import os
import subprocess
import sys
from pathlib import Path

MUTEX_NAME = "JXJY_Offline_LearningTool_SingleInstance"


def _msg(text: str, title: str, flags: int = 0x30) -> None:
    try:
        ctypes.windll.user32.MessageBoxW(0, text, title, flags)
    except Exception:
        pass


def _acquire_mutex():
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
        if handle and kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            return None
        return handle
    except Exception:
        return "noop"


def main() -> int:
    root = Path(sys.executable).resolve().parent
    pyw = root / "runtime" / "pythonw.exe"
    # 优先经 bootstrap.py（启动健康检查 + 失败自动回滚）；缺省回退 main.py
    entry = root / "bootstrap.py"
    if not entry.is_file():
        entry = root / "main.py"
    if not pyw.is_file() or not entry.is_file():
        _msg(
            "未找到 runtime/pythonw.exe 或 bootstrap.py / main.py。\n\n请重新解压完整的离线框架包（不要只复制 exe），"
            "并确认杀毒软件没有误删文件。",
            "继续教育自动学习工具",
            0x10,
        )
        return 1
    mutex = _acquire_mutex()
    if mutex is None:
        _msg("继续教育自动学习工具已经在运行中，请切换到已打开的窗口。", "继续教育自动学习工具")
        return 0
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    try:
        proc = subprocess.Popen(
            [str(pyw), str(entry)],
            cwd=str(root),
            close_fds=True,
            creationflags=flags,
        )
        # 启动器常驻等待子进程：既维持单实例互斥锁，也让重启（execv 同一 PID）无缝衔接
        proc.wait()
    except Exception as e:
        _msg(f"启动失败：{e}", "继续教育自动学习工具", 0x10)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

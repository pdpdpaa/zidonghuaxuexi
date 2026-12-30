# -*- coding: utf-8 -*-
"""浏览器管理：自动查找系统 Edge / Chrome，以独立资料目录 + 远程调试端口启动。"""
import json
import os
import subprocess
import time
import urllib.request
from pathlib import Path

from . import paths

# (显示名, 可执行文件候选路径模板)
_CANDIDATES = [
    ("Google Chrome", [
        r"%ProgramFiles%\Google\Chrome\Application\chrome.exe",
        r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe",
        r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe",
    ]),
    ("Microsoft Edge", [
        r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe",
        r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe",
        r"%LOCALAPPDATA%\Microsoft\Edge\Application\msedge.exe",
    ]),
    ("360 极速浏览器", [
        r"%LOCALAPPDATA%\360Chrome\Chrome\Application\360chrome.exe",
        r"%ProgramFiles(x86)%\360Chrome\Chrome\Application\360chrome.exe",
    ]),
    ("QQ 浏览器", [
        r"%ProgramFiles(x86)%\Tencent\QQBrowser\QQBrowser.exe",
        r"%ProgramFiles%\Tencent\QQBrowser\QQBrowser.exe",
    ]),
]


def _expand(p: str) -> str:
    return os.path.expandvars(p)


def _registry_paths() -> list:
    """从注册表 App Paths 读取浏览器路径（只读，失败忽略）。"""
    out = []
    try:
        import winreg
        for exe in ("chrome.exe", "msedge.exe", "360chrome.exe", "QQBrowser.exe"):
            for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                try:
                    key = winreg.OpenKey(
                        root, rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe}")
                    val, _ = winreg.QueryValueEx(key, None)
                    winreg.CloseKey(key)
                    if val:
                        out.append(val.strip('"'))
                except Exception:
                    pass
    except Exception:
        pass
    return out


def find_browsers() -> list:
    """返回本机可用的 Chromium 系浏览器 [(名称, 路径), ...]，按优先级排序。"""
    found = []
    seen = set()
    for name, paths_ in _CANDIDATES:
        for tpl in paths_:
            p = _expand(tpl)
            if os.path.isfile(p):
                low = p.lower()
                if low not in seen:
                    seen.add(low)
                    found.append((name, p))
    for p in _registry_paths():
        if os.path.isfile(p):
            low = p.lower()
            if low in seen:
                continue
            base = os.path.basename(low)
            if "chrome" in base and "360" not in base:
                name = "Google Chrome"
            elif "msedge" in base:
                name = "Microsoft Edge"
            elif "360" in base:
                name = "360 极速浏览器"
            else:
                name = "QQ 浏览器"
            seen.add(low)
            found.append((name, p))
    # 去重（同一路径）
    return found


def pick_browser(prefer: str = "自动选择"):
    browsers = find_browsers()
    if not browsers:
        return None
    if prefer and prefer != "自动选择":
        for name, p in browsers:
            if prefer.lower() in name.lower():
                return name, p
    return browsers[0]


def _opener():
    # 绕过系统代理，直连本机调试端口
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def cdp_alive(port: int, timeout: float = 1.5) -> bool:
    try:
        with _opener().open(f"http://127.0.0.1:{port}/json/version", timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", "ignore"))
            return bool(data.get("webSocketDebuggerUrl"))
    except Exception:
        return False


def _launch_log_path() -> Path:
    return paths.data_dir() / "browser_launch.log"


def _read_devtools_port(profile: Path):
    """读取浏览器写入的 DevToolsActivePort 文件首行（调试端口）。"""
    try:
        p = profile / "DevToolsActivePort"
        if p.exists():
            lines = p.read_text(encoding="utf-8", errors="ignore").splitlines()
            if lines and lines[0].strip().isdigit():
                return int(lines[0].strip())
    except Exception:
        pass
    return None


def ensure_browser(prefer: str = "自动选择",
                   headless: bool = False, log=None, timeout: float = 30.0) -> dict:
    """确保有一个属于本程序的、可调试的浏览器在运行。

    只复用本程序资料目录（browser_profile）对应的实例：
    浏览器会把实际调试端口写入 profile/DevToolsActivePort。
    返回 {"name", "exe", "port", "launched"}；失败抛出 RuntimeError。
    """
    def _log(msg):
        if log:
            log("info", msg)

    profile = paths.profile_dir()
    marker = profile / "DevToolsActivePort"

    # 1) 复用本程序资料目录下已在运行的实例
    old_port = _read_devtools_port(profile)
    if old_port and cdp_alive(old_port):
        _log(f"复用本程序已运行的浏览器（端口 {old_port}）")
        return {"name": "已有浏览器", "exe": "", "port": old_port, "launched": False}

    picked = pick_browser(prefer)
    if not picked:
        raise RuntimeError(
            "未找到系统 Chrome 或 Edge 浏览器。请先安装 Microsoft Edge 或 Google Chrome。")
    name, exe = picked

    last_err = ""
    for attempt in range(2):
        last_err = ""
        if attempt == 1:
            # 上一次启动未成功：可能是同一资料目录被残留的自动化浏览器占用（四个模块现在共用该资料目录），
            # 先清理占用该资料目录的残留进程再重试一次。
            try:
                close_profile_browsers(profile)
            except Exception:
                pass
        # 清理上次残留的端口文件，避免误读旧端口
        try:
            if marker.exists():
                marker.unlink()
        except Exception:
            pass

        log_path = _launch_log_path()
        try:
            log_f = open(log_path, "w", encoding="utf-8", errors="ignore")
        except Exception:
            log_f = subprocess.DEVNULL

        args = [
            exe,
            "--remote-debugging-port=0",   # 由浏览器自动选择空闲端口
            f"--user-data-dir={profile}",
            "--no-first-run",
            "--no-default-browser-check",
            "--autoplay-policy=no-user-gesture-required",
            "--disable-popup-blocking",
            "--disable-blink-features=AutomationControlled",
            "--remote-allow-origins=*",
            "--start-maximized",
            "--hide-crash-restore-bubble",
            "--no-service-autorun",
            "--disable-session-crashed-bubble",
            "about:blank",
        ]
        if headless:
            args.insert(1, "--headless=new")
            args.insert(2, "--disable-gpu")

        _log(f"正在启动 {name}…")
        try:
            proc = subprocess.Popen(args, stdout=log_f, stderr=log_f, close_fds=True)
        except Exception as e:
            last_err = f"启动浏览器失败: {e}"
            continue
        finally:
            try:
                if log_f not in (subprocess.DEVNULL, None):
                    log_f.close()
            except Exception:
                pass

        deadline = time.time() + timeout
        port = None
        while time.time() < deadline:
            port = _read_devtools_port(profile)
            if port and cdp_alive(port, 1.0):
                _log(f"{name} 启动成功（调试端口 {port}）")
                return {"name": name, "exe": exe, "port": port, "launched": True,
                        "proc": proc}
            if proc.poll() is not None:
                # Edge/Chrome 启动器可能先退出（返回 0），浏览器子进程随后才写出调试端口。
                # 因此父进程退出后仍继续等待端口文件，只有确实等不到才算启动失败。
                detail = ""
                try:
                    txt = _launch_log_path().read_text(encoding="utf-8", errors="ignore").strip()
                    detail = txt[-300:] if txt else f"退出码 {proc.returncode}"
                except Exception:
                    detail = f"退出码 {proc.returncode}"
                if proc.returncode not in (0, None):
                    last_err = f"{name} 启动后立即退出：{detail}"
                    break
                if not last_err:
                    last_err = f"{name} 启动器已退出但未读到调试端口：{detail}"
            time.sleep(0.35)

        if proc.poll() is None and not last_err:
            last_err = f"{name} 启动超时（未读取到调试端口）"
        elif not last_err:
            last_err = f"{name} 启动失败"
        _log(f"启动未成功：{last_err}")
        # 若进程还活着但拿不到端口，先结束它再重试
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                pass
        time.sleep(0.6)

    raise RuntimeError(
        f"{last_err}\n\n建议：\n"
        f"1. 关闭任务栏中已打开的「自动化浏览器」窗口（本程序专用窗口）后重试；\n"
        f"2. 确认 Edge / Chrome 可以正常手动启动；\n"
        f"3. 若使用 360/QQ 等浏览器，请在设置中改选 Edge 或 Chrome。")


def close_browser_process(info: dict) -> None:
    """尽力关闭由本程序启动的浏览器（按进程树）。"""
    proc = (info or {}).get("proc")
    if proc is None:
        return
    try:
        if proc.poll() is None:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
    except Exception:
        pass


def _kill_processes_matching(needle: str) -> int:
    """结束命令行包含 needle 的进程（用于彻底关闭本程序的自动化浏览器）。
    只匹配命令行里带本程序资料目录的进程，不会影响用户自己打开的浏览器。"""
    if not needle or os.name != "nt":
        return 0
    ps = (
        "$ErrorActionPreference='SilentlyContinue';"
        f"$needle = '{needle.replace(chr(39), chr(39) * 2)}';"
        "$procs = Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -and "
        "$_.CommandLine -like ('*' + $needle + '*') };"
        "$n = 0; foreach ($p in $procs) { try { Stop-Process -Id $p.ProcessId -Force "
        "-ErrorAction SilentlyContinue; $n++ } catch {} }; Write-Output $n"
    )
    try:
        import base64
        enc = base64.b64encode(ps.encode("utf-16-le")).decode("ascii")
        exe = "powershell"
        out = subprocess.run(
            [exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-EncodedCommand", enc],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=20, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        lines = (out.stdout or b"").decode("utf-8", "ignore").strip().splitlines()
        try:
            return int(lines[-1].strip()) if lines else 0
        except Exception:
            return 0
    except Exception:
        return 0


def close_profile_browsers(profile: Path | None = None) -> int:
    """关闭所有正在使用本程序浏览器资料目录的自动化浏览器进程，返回结束的进程数。
    切换账号前调用：避免旧浏览器实例还带着上一个账号的登录态被再次复用。"""
    profiles = []
    if profile is not None:
        profiles.append(Path(profile))
    try:
        profiles.append(paths.profile_dir())
    except Exception:
        pass
    try:
        from .smartedu import paths as sm_paths
        profiles.append(sm_paths.profile_dir())
        # 旧版暑期研修单独使用的资料目录：升级后不再使用，但可能残留进程，一并清理
        profiles.append(sm_paths.data_dir() / "浏览器资料")
    except Exception:
        pass
    killed = 0
    seen = set()
    for prof in profiles:
        try:
            key = str(prof.resolve())
        except Exception:
            key = str(prof)
        for needle in (key, key.replace("/", "\\")):
            low = needle.lower()
            if low in seen:
                continue
            seen.add(low)
            killed += _kill_processes_matching(needle)
    if killed:
        time.sleep(1.2)
    return killed

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
灯塔党建（dywlxy.dtdjzx.gov.cn）学习引擎（整合进「继续教育自动学习工具」为独立模块）。
由原「灯塔党建自动学习工具」的 engine_dangjian.py 迁入 core/dangjian/，数据目录独立：
默认账号在 数据/灯塔党建/，其它账号在 数据/账号/<账号id>/灯塔党建/。
调用本机浏览器（Chrome / Edge），自动看视频、断点续学。

功能：
  - 登录完全手动：打开学习网址，由用户在浏览器中输入账号、密码和验证码
  - 自动点击播放、检测视频结束
  - 跳过「已学习」的视频
  - 断点续学：记录第几页第几个视频、第几分钟
  - 登录态失效时暂停并等待用户在浏览器中重新手动登录
  - 全面纠错机制：会话过期/页面异常/网络中断时自动恢复
  - 崩溃/关闭后重启自动继续

运行：由主程序 core/ui.py 调用
"""

import asyncio
import json
import os
import re
import shutil
import time
import random
from datetime import date
from pathlib import Path
from playwright.async_api import async_playwright

# ========== 路径 / 查找本地浏览器 ==========
from . import paths as _paths

_SCRIPT_DIR = _paths.app_dir()

def list_external_browsers():
    """只查找本机已安装的外部浏览器：Google Chrome 优先，其次 Microsoft Edge。
    不使用内置/自带的 Chromium（Playwright 下载的浏览器）。
    兼容不同电脑的安装位置（Program Files / Program Files (x86) / LOCALAPPDATA / 注册表 / PATH），
    也支持用环境变量 DTDJ_BROWSER 指定浏览器可执行文件（放最前）。
    返回 [(名称, 可执行文件路径), ...]，已去重。"""
    import os as _os
    import shutil as _shutil
    cands = []
    try:
        seen = set()

        def _add(name, p):
            try:
                if not p:
                    return
                p = str(p).strip().strip('"')
                ap = _os.path.abspath(p)
                key = _os.path.normcase(ap)
                if _os.path.isfile(ap) and key not in seen:
                    seen.add(key)
                    cands.append((name, ap))
            except Exception:
                pass

        # 0) 环境变量显式指定（调试 / 特殊电脑）
        env_b = (_os.environ.get("DTDJ_BROWSER") or "").strip().strip('"')
        if env_b:
            _add("Google Chrome" if "chrome" in env_b.lower() else "Microsoft Edge", env_b)

        if _os.name == "nt":
            local = _os.environ.get("LOCALAPPDATA", "")
            pf = _os.environ.get("PROGRAMFILES", r"C:\Program Files")
            pf86 = _os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
            pw64 = _os.environ.get("PROGRAMW6432", r"C:\Program Files")
            chrome_paths = [
                _os.path.join(pf, "Google", "Chrome", "Application", "chrome.exe"),
                _os.path.join(pf86, "Google", "Chrome", "Application", "chrome.exe"),
                _os.path.join(pw64, "Google", "Chrome", "Application", "chrome.exe"),
                _os.path.join(local, "Google", "Chrome", "Application", "chrome.exe"),
            ]
            edge_paths = [
                _os.path.join(pf86, "Microsoft", "Edge", "Application", "msedge.exe"),
                _os.path.join(pf, "Microsoft", "Edge", "Application", "msedge.exe"),
                _os.path.join(pw64, "Microsoft", "Edge", "Application", "msedge.exe"),
                _os.path.join(local, "Microsoft", "Edge", "Application", "msedge.exe"),
            ]
        else:
            chrome_paths = [
                "/usr/bin/google-chrome", "/usr/bin/google-chrome-stable",
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            ]
            edge_paths = [
                "/usr/bin/microsoft-edge", "/usr/bin/microsoft-edge-stable",
                "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            ]

        for name, paths in (("Google Chrome", chrome_paths), ("Microsoft Edge", edge_paths)):
            for p in paths:
                _add(name, p)

        # 注册表 App Paths（HKLM/HKCU，含 32 位视图）——Chrome / Edge 装在其他位置时兜底
        if _os.name == "nt":
            try:
                import winreg
                reg_keys = (
                    ("Google Chrome", r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe"),
                    ("Microsoft Edge", r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\msedge.exe"),
                )
                roots = (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER)
                for name, sub in reg_keys:
                    for root in roots:
                        for view_flag in (0, getattr(winreg, "KEY_WOW64_64KEY", 0), getattr(winreg, "KEY_WOW64_32KEY", 0)):
                            try:
                                with winreg.OpenKey(root, sub, 0, winreg.KEY_READ | view_flag) as k:
                                    val, _ = winreg.QueryValueEx(k, None)
                                _add(name, val)
                            except Exception:
                                pass
            except Exception:
                pass

        # PATH 兜底（少见但兼容：Chrome/Edge 命令在 PATH 里）
        try:
            for cmd, name in (("chrome", "Google Chrome"), ("chrome.exe", "Google Chrome"),
                              ("google-chrome", "Google Chrome"), ("msedge", "Microsoft Edge"),
                              ("msedge.exe", "Microsoft Edge"), ("microsoft-edge", "Microsoft Edge")):
                w = _shutil.which(cmd)
                if w:
                    _add(name, w)
        except Exception:
            pass
    except Exception:
        pass
    # 稳定排序：Google Chrome 在前，Microsoft Edge 在后（各自保持发现顺序）
    order = {"Google Chrome": 0, "Microsoft Edge": 1}
    cands.sort(key=lambda x: order.get(x[0], 9))
    return cands


def find_external_browser():
    """返回第一个可用的外部浏览器路径（Chrome 优先，其次 Edge）；没有返回 None"""
    lst = list_external_browsers()
    return lst[0][1] if lst else None


def _find_chrome():
    """兼容旧调用：只返回外部 Chrome/Edge 路径，不再使用内置 Chromium"""
    return find_external_browser()

# ========== 配置 ==========
COURSE_URL = "https://dywlxy.dtdjzx.gov.cn/online-class/class-detail?id=3827054082162431247"

def set_course_url(url):
    """设置自定义学习网址（app.py 调用）"""
    global COURSE_URL
    if url:
        COURSE_URL = url

# 统一存储目录（数据/ 与程序文件分离，更新不会触碰）
TOTAL_PAGES = 20
VIDEOS_PER_PAGE = 8
MAX_WATCH_SECONDS = 180 * 60
STATUS_CHECK_INTERVAL = 30
PROGRESS_FILE = _paths.data_dir() / "dg_progress.json"


def _backup_path(path):
    """进度备份文件：xxx.json → xxx.bak.json（与主文件同目录；更换账号会被一起清理）"""
    p = Path(path)
    return p.with_name(p.stem + ".bak.json")


def _write_json_atomic(path, data, backup=False):
    """原子写 JSON（先写临时文件再替换）：断电/崩溃时不会留下写了一半的损坏进度文件。
    backup=True 时，在替换前把「当前完好」的旧文件另存一份 .bak.json，主文件万一损坏可自动恢复。"""
    p = Path(path)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    if backup and p.exists():
        try:
            old = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(old, dict):
                shutil.copy2(p, _backup_path(p))
        except Exception:
            pass  # 旧文件已损坏：不覆盖已有的好备份
    os.replace(tmp, p)


def _read_json_file(path):
    """读取进度类 JSON：主文件损坏/缺失/不是对象时自动回退到 .bak.json；都没有返回 None"""
    for cand in (Path(path), _backup_path(path)):
        try:
            if cand.exists():
                d = json.loads(cand.read_text(encoding="utf-8"))
                if isinstance(d, dict):
                    return d
        except Exception:
            continue
    return None


# ========== 进度管理 ==========

def load_progress():
    today = date.today().isoformat()
    data = _read_json_file(PROGRESS_FILE)
    if data is not None:
        p = data.get('page', 1)
        v = data.get('video', 1)
        completed = data.get('completed')
        done = len(completed) if isinstance(completed, list) else 0
        try:
            at = int(data.get('actual_total', TOTAL_PAGES * VIDEOS_PER_PAGE))
        except (TypeError, ValueError, OverflowError):
            at = 0
        if at <= 0:
            at = TOTAL_PAGES * VIDEOS_PER_PAGE
        st = data.get('status', 'in_progress')
        print(f"{'='*50}")
        print(f"  学习进度恢复")
        print(f"{'='*50}")
        print(f"  当前: 第 {p} 页  第 {v} 个视频")
        try:
            vp = float(data.get("video_position", 0) or 0)
        except (TypeError, ValueError):
            vp = 0.0
        if 0 < vp < float("inf"):
            print(f"  视频进度: {int(vp//60)}分{int(vp%60)}秒（将继续播放）")
        print(f"  已完成: {done} / {at} 个")
        if st == "completed":
            print(f"  状态: 全部完成！")
        else:
            print(f"  完成度: {min(done/at*100,100):.1f}%")
        print(f"{'='*50}")
        if "last_login_date" not in data:
            data["last_login_date"] = today
        return data
    if PROGRESS_FILE.exists() or _backup_path(PROGRESS_FILE).exists():
        print("[进度] 文件损坏且无可用备份，重新开始")
    else:
        print(f"\n{'='*50}\n  开始新学习\n{'='*50}")
    return {"page":1,"video":1,"completed":[],"status":"in_progress","last_login_date":today}

def save_progress(page, video, completed, status="in_progress", last_login=None, actual_total=None, video_position=None, keep_position=False):
    """保存进度（保留文件中原有的 actual_total 等字段）
    keep_position=True 时保留已有的 video_position（用于停止后的断点保存）
    """
    # 读取现有文件做基础，保留未传入的字段（主文件损坏时自动用 .bak.json 恢复）
    data = {"page":1,"video":1,"completed":[],"status":"in_progress",
            "last_login_date":date.today().isoformat()}
    existing = _read_json_file(PROGRESS_FILE)
    if existing:
        data.update(existing)
    # 覆盖新值
    data["page"] = page
    data["video"] = video
    data["completed"] = completed
    data["status"] = status
    data["last_login_date"] = last_login or date.today().isoformat()
    if actual_total is not None:
        data["actual_total"] = actual_total
    if video_position is not None and video_position > 0:
        data["video_position"] = round(video_position)
    elif not keep_position:
        # 未指定新位置且不需要保留时，清掉旧位置（避免已完成视频残留断点）
        data.pop("video_position", None)
    _write_json_atomic(PROGRESS_FILE, data, backup=True)


def save_video_position(page_num, video_num, pos):
    try:
        d = _read_json_file(PROGRESS_FILE)
        if d is not None:
            d["page"] = page_num; d["video"] = video_num; d["video_position"] = round(pos)
            _write_json_atomic(PROGRESS_FILE, d, backup=True)
    except Exception:
        pass

def clear_video_position(progress=None):
    """清除视频位置进度（同时更新 progress 字典防止读到旧值）"""
    try:
        d = _read_json_file(PROGRESS_FILE)
        if d is not None:
            d.pop("video_position", None)
            _write_json_atomic(PROGRESS_FILE, d, backup=True)
        if progress is not None:
            progress.pop("video_position", None)
    except Exception:
        pass

def save_course_list(courses, complete=True):
    """保存课程列表到进度文件；complete 表示本次是否完整扫完所有页"""
    try:
        d = _read_json_file(PROGRESS_FILE) or {}
        d["course_list"] = courses
        d["scan_complete"] = bool(complete)
        _write_json_atomic(PROGRESS_FILE, d, backup=True)
    except Exception:
        pass

def load_course_list():
    """从进度文件读取课程列表"""
    d = _read_json_file(PROGRESS_FILE)
    if d is not None:
        try:
            cl = d.get("course_list", [])
            return cl if isinstance(cl, list) else []
        except Exception:
            pass
    return []

def load_scan_complete():
    """课程清单是否完整扫描（旧进度文件没有该字段时按完整处理）"""
    d = _read_json_file(PROGRESS_FILE)
    if d is not None:
        return bool(d.get("scan_complete", True))
    return False


def load_video_position(page_num, video_num):
    """读取已保存的播放位置（秒）：仅当进度里记录的页/序号正是当前要看的这个视频时有效，否则返回 0"""
    d = _read_json_file(PROGRESS_FILE)
    if not d:
        return 0
    try:
        if int(d.get("page", 1)) == int(page_num) and int(d.get("video", 1)) == int(video_num):
            return max(0.0, float(d.get("video_position") or 0))
    except Exception:
        pass
    return 0


def sync_progress_from_site(progress, courses=None, complete=None):
    """按网站卡片上的实际学习状态对齐本地进度（手动学了一半也能接着算）：
    - 网站标“已学习”的视频视为已完成，自动补记到 completed（手动学完的不会再重看）
    - 起始位置直接定位到第一个真正未完成的视频：有“学习中”（看了一半）的优先从它续上，
      否则从第一个未学习/未完成的开始（不再从第 1 页逐个“已学习跳过”）
    - 清单里所有视频网站都显示已学习时，把进度置为 completed
    返回 True 表示已按网站状态对齐；清单为空或不完整时不改动并返回 False。
    """
    if courses is None:
        courses = load_course_list()
    if complete is None:
        complete = load_scan_complete()
    if not courses or not complete:
        return False

    completed = progress.get("completed")
    if not isinstance(completed, list):
        completed = []
        progress["completed"] = completed
    # 只有完整且位置唯一的扫描才能替代本地记录；保留调用者的列表引用。
    try:
        keys = {(int(c["page"]), int(c["index"])) for c in courses}
    except (KeyError, TypeError, ValueError):
        return False
    if len(keys) != len(courses) or any(min(k) < 1 for k in keys):
        return False
    completed.clear()
    done = set()

    def _key(c):
        return int(c.get("page", 1)), int(c.get("index", 1))

    studied = learning = unstudied = 0
    first_learning = None
    first_todo = None
    try:
        ordered = sorted(courses, key=_key)
    except Exception:
        ordered = list(courses)
    for c in ordered:
        try:
            key = _key(c)
        except Exception:
            continue
        st = str(c.get("status") or "")
        if is_studied_status(st):
            studied += 1
            if key not in done:
                completed.append({"page": key[0], "video": key[1]})
                done.add(key)
            continue
        if key in done:
            continue  # 本地已记录完成（网站状态可能还没刷新），不重复学
        if any(k in st for k in ("学习中", "正在学", "进行中")):
            learning += 1
            if first_learning is None:
                first_learning = key
        else:
            unstudied += 1
        if first_todo is None:
            first_todo = key

    log(f"网站学习进度：已学习 {studied} / 学习中 {learning} / 未学习 {unstudied}（共 {len(courses)} 个）")
    if first_todo is None:
        progress["status"] = "completed"
        if studied < len(courses):
            log(f"本地进度记录已覆盖全部 {len(courses)} 个视频，视为全部完成")
        return True

    start = first_todo  # 从最早的未完成位置开始（不跳过前面的未学习视频；顺序与学习循环一致）
    old = (progress.get("page", 1), progress.get("video", 1))
    progress["status"] = "in_progress"
    progress["page"], progress["video"] = start
    if old != start:
        progress.pop("video_position", None)
    extra = f"，网站已学完的 {studied} 个已计入总进度（无需重看）" if studied > 0 else ""
    if start == first_learning:
        log(f"从总进度继续：第{start[0]}页第{start[1]}个（网站显示“学习中”，有本地断点会接着播）{extra}")
    else:
        log(f"从总进度继续：第{start[0]}页第{start[1]}个{extra}")
    return True

# ========== 工具 ==========

def parse_duration_text(txt):
    """解析卡片上的时长文本，支持 H:MM:SS / MM:SS / N分钟，返回秒数（解析失败返回 0）"""
    try:
        t = str(txt or "").strip()
        m = re.search(r'(\d+)\s*[:：]\s*(\d{1,2})\s*[:：]\s*(\d{2})', t)
        if m:
            return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
        m = re.search(r'(\d+)\s*[:：]\s*(\d{1,2})', t)
        if m:
            return int(m.group(1)) * 60 + int(m.group(2))
        m = re.search(r'(\d+)\s*分钟', t)
        if m:
            return int(m.group(1)) * 60
    except Exception:
        pass
    return 0

# 状态文字里出现这些词一律视为“未完成/进行中”，避免地区文案差异误判跳过
_NOT_STUDIED_MARKS = ("未学习", "未学完", "未完成", "未观看", "未开始",
                      "待学习", "待完成", "学习中", "正在学", "进行中")
_STUDIED_MARKS = ("已学习", "已学完", "已完成", "已观看", "已学", "学完")

def is_studied_status(txt):
    """根据卡片状态文字判断是否已学完（兼容不同地区的状态文案）"""
    t = str(txt or "").strip()
    if not t:
        return False
    if any(k in t for k in _NOT_STUDIED_MARKS):
        return False
    return any(k in t for k in _STUDIED_MARKS)

# 日志回调：主程序（core/dangjian/runner.py）设置后，引擎内部日志也会显示到界面运行日志里
_LOG_HOOK = None


def set_log_hook(fn):
    """设置日志回调 fn(text)。传 None 取消。"""
    global _LOG_HOOK
    _LOG_HOOK = fn


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}")
    hook = _LOG_HOOK
    if hook is not None:
        try:
            hook(str(msg))
        except Exception:
            pass

async def random_sleep(lo=1, hi=3):
    await asyncio.sleep(random.uniform(lo, hi))

# ========== 工具扩展 ==========

async def retry_with_backoff(fn, max_retries=3, base_delay=1.0):
    """指数退避重试装饰器"""
    for attempt in range(max_retries):
        try:
            return await fn()
        except Exception as e:
            if attempt == max_retries - 1:
                raise
            delay = base_delay * (2 ** attempt)
            log(f"重试 {attempt+1}/{max_retries}，等待 {delay:.0f}s: {e}")
            await asyncio.sleep(delay)
    return None  # unreachable

async def get_video_current_time(page) -> float:
    """
    三重级联获取视频播放器内部 currentTime（秒）
    优先级: JS direct > aria-valuetext > UI文字反推
    返回 -1 表示全部失败
    """
    # 方案 A: JS 直接读取 currentTime（最精确）
    try:
        t = await page.evaluate("""() => {
            const v = document.querySelector('video');
            if (!v || v.readyState === 0) return -1;
            return v.currentTime;
        }""")
        if t is not None and t >= 0:
            return float(t)
    except Exception:
        pass

    # 方案 B: 从 Video.js 进度条 aria-valuetext 解析
    try:
        slider = page.locator('[role="slider"][aria-valuetext]').first
        if await slider.count() > 0:
            vt = await slider.get_attribute("aria-valuetext")
            if vt and "/" in vt:
                cur_str = vt.split("/")[0].strip()
                parts = cur_str.split(":")
                if len(parts) == 3:
                    return float(parts[0])*3600 + float(parts[1])*60 + float(parts[2])
                elif len(parts) == 2:
                    return float(parts[0])*60 + float(parts[1])
    except Exception:
        pass

    # 方案 C: 从 UI 文字反推（总时长 - 剩余时间）
    try:
        remain_el = page.locator("span.vjs-remaining-time-display, #myVideo .vjs-remaining-time-display").first
        if await remain_el.count() > 0:
            rt = (await remain_el.first.text_content() or "").strip().lstrip("- ")
            dur_el = page.locator("span.vjs-duration-display").first
            if await dur_el.count() > 0:
                dt = (await dur_el.first.text_content() or "").strip()
                if rt and dt:
                    rp = [int(x) for x in rt.split(":")]
                    rs = rp[0]*3600 + rp[1]*60 + rp[2] if len(rp)==3 else rp[0]*60 + rp[1]
                    dp = [int(x) for x in dt.split(":")]
                    ds = dp[0]*3600 + dp[1]*60 + dp[2] if len(dp)==3 else dp[0]*60 + dp[1]
                    if ds > 0 and rs >= 0:
                        return float(ds - rs)
    except Exception:
        pass

    return -1.0

async def detect_browser_found():
    """检测是否找到可用的外部浏览器（Chrome / Edge，用于预检）"""
    return bool(list_external_browsers())

# ========== HUD ==========

_HUD_PAGE = None
async def hud_init(page):
    global _HUD_PAGE
    _HUD_PAGE = page
    try:
        await page.evaluate("""()=>{
            if(document.getElementById('dg-hud-root'))return;
            const r=document.createElement('div');r.id='dg-hud-root';
            r.innerHTML='<div id="dg-hud" style="position:fixed;bottom:20px;right:20px;z-index:99999;background:rgba(0,0,0,0.85);color:#fff;padding:12px 18px;border-radius:10px;font-family:Microsoft YaHei,sans-serif;font-size:13px;min-width:220px;max-width:320px;box-shadow:0 4px 20px rgba(0,0,0,0.5);backdrop-filter:blur(8px);border:1px solid rgba(255,255,255,0.15);line-height:1.6;pointer-events:none;user-select:none;"><div style="font-weight:bold;color:#4fc3f7;margin-bottom:4px;font-size:14px;">灯塔学习助手</div><div id="dg-hud-progress" style="color:#fff;"></div><div id="dg-hud-action" style="color:#aed581;font-size:12px;margin-top:2px;"></div><div id="dg-hud-error" style="color:#ef9a9a;font-size:12px;margin-top:2px;max-height:60px;overflow:hidden;"></div></div>';
            document.body.appendChild(r);}""")
    except Exception:
        pass

async def hud_update(progress_msg="", action="", error=""):
    global _HUD_PAGE
    if not _HUD_PAGE: return
    try:
        await _HUD_PAGE.evaluate(f"()=>{{const e1=document.getElementById('dg-hud-progress');const e2=document.getElementById('dg-hud-action');const e3=document.getElementById('dg-hud-error');if(e1)e1.innerText={json.dumps(progress_msg)};if(e2)e2.innerText={json.dumps(action)};if(e3)e3.innerText={json.dumps(error)};}}")
    except Exception:
        pass

async def hud_remove():
    global _HUD_PAGE
    if not _HUD_PAGE: return
    try:
        await _HUD_PAGE.evaluate("()=>{const e=document.getElementById('dg-hud-root');if(e)e.remove();}")
    except Exception:
        pass

# ========== 登录 ==========

def is_login_url(url):
    u = url.lower()
    return any(x in u for x in ["login","sso","oauth"])

_ocr = None
def get_ocr():
    global _ocr
    if _ocr is None:
        try:
            import ddddocr
            _ocr = ddddocr.DdddOcr(show_ad=False)
            log("ddddocr 加载成功")
        except Exception:
            log("ddddocr 加载失败，将手动处理验证码")
            _ocr = False
    return _ocr if _ocr else None

async def _has_login_form(page):
    """当前页面是否存在可见的登录表单（不依赖具体域名/URL）"""
    try:
        for sel in ("#username", "#password", "#loginForm"):
            el = page.locator(sel).first
            if await el.count() > 0 and await el.is_visible(timeout=800):
                return True
    except Exception:
        pass
    return False


_LOGIN_SUBMIT_SELECTORS = ("a.js-submit.tianze-loginbtn", "a.js-submit", ".tianze-loginbtn",
                          "button[type='submit']", "input[type='submit']",
                          "button:has-text('登录')", "a:has-text('登录')")


async def _click_login_submit(page):
    """点击登录按钮（优先灯塔站点的按钮，其次常见登录按钮）"""
    for sel in _LOGIN_SUBMIT_SELECTORS:
        try:
            el = page.locator(sel).first
            if await el.count() > 0 and await el.is_visible(timeout=800):
                await el.click(timeout=5000)
                return True
        except Exception:
            pass
    return False


async def auto_fill_captcha(page):
    ocr = get_ocr()
    if not ocr: return False
    try:
        ci = page.locator("#yanzhengma")
        if not await ci.is_visible(timeout=3000): return False
        img = await ci.screenshot()
        code = ocr.classification(img)
        if not code: return False
        log(f"验证码: {code}")
        await page.fill("#validateCode", code)
        await asyncio.sleep(1)
        if not await _click_login_submit(page):
            return False
        await asyncio.sleep(3)
        if not is_login_url(page.url.lower()):
            hf = await page.evaluate("()=>!!document.querySelector('#loginForm, input#username')")
            if not hf: return True
        await ci.click()
        await asyncio.sleep(1)
        return False
    except Exception:
        return False

async def _mark_logged_in(context):
    """登录成功后记录登录日期并保存浏览器登录态（下次免登录）"""
    try:
        d = _read_json_file(PROGRESS_FILE)
        if d is not None:
            d["last_login_date"] = date.today().isoformat()
            _write_json_atomic(PROGRESS_FILE, d, backup=True)
    except Exception:
        pass
    try:
        await context.storage_state(path=str(_paths.auth_file()))
    except Exception:
        pass


async def _visible_login_form(page):
    """当前页面是否存在可见的登录表单（用户还能输入账号密码/验证码的状态）"""
    try:
        return bool(await page.evaluate("""() => {
            const vis = (el) => {
                if (!el) return false;
                const r = el.getBoundingClientRect();
                const s = getComputedStyle(el);
                return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
            };
            return vis(document.querySelector('#username')) || vis(document.querySelector('#password'))
                || vis(document.querySelector('#loginForm')) || vis(document.querySelector('#yanzhengma'));
        }"""))
    except Exception:
        return False


async def _manual_wait_login(page, max_wait=1800, stop_signal=None):
    """等待用户在浏览器中手动完成登录（不自动填写账号密码，不自动识别验证码）。
    返回 True 表示已离开登录页（登录成功），False 表示等待超时或被用户停止。"""
    log("=" * 40)
    log("请在浏览器中手动输入账号、密码和验证码完成登录")
    log("登录成功后程序会自动继续学习")
    log("=" * 40)
    waited = 0
    no_form_streak = 0
    while waited < max_wait:
        if stop_signal is not None and stop_signal.is_set():
            log("已停止等待手动登录")
            return False
        await asyncio.sleep(2)
        waited += 2
        try:
            u = page.url.lower()
            if await _visible_login_form(page):
                no_form_streak = 0
            elif not is_login_url(u):
                return True
            else:
                # 地址仍含 sso 等字样但页面已无登录表单（如登录后落到 SSO 门户页）：
                # 连续 2 次确认无表单后再判定登录成功，避免页面尚未加载完就误判
                no_form_streak += 1
                if no_form_streak >= 2 and ("login" not in u) and not u.rstrip("/").endswith("/sso"):
                    return True
        except Exception:
            pass
        if waited % 60 == 0:
            log(f"等待手动登录...（{waited // 60}分钟）")
    log("登录超时（30 分钟内未检测到登录成功）")
    return False


async def ensure_logged_in(page, context, username="", password="", stop_signal=None):
    """检查登录状态；未登录时打开站点登录页，等待用户手动登录。
    说明：登录完全手动，username/password 参数仅为兼容旧调用保留，不会被使用或保存。"""
    log("检查登录状态...")
    try:
        await page.goto(COURSE_URL, wait_until="domcontentloaded", timeout=30000)
    except Exception:
        pass
    await asyncio.sleep(3)
    url = page.url.lower()
    log(f"当前页面: {url[:80]}")
    if not is_login_url(url):
        hf = await page.evaluate("()=>!!document.querySelector('#loginForm,.tianze-login,input#username')")
        if not hf:
            log("已登录")
            return True
    await asyncio.sleep(2)
    # 已经处在带登录表单的页面时不跳转默认 SSO（兼容其他地区的登录地址）
    if not await _has_login_form(page) and "sso.dtdjzx.gov.cn" not in page.url:
        try:
            await page.goto("https://sso.dtdjzx.gov.cn/sso/login", wait_until="domcontentloaded", timeout=20000)
        except Exception:
            pass
        await asyncio.sleep(2)
    if not await _manual_wait_login(page, stop_signal=stop_signal):
        return False
    log("登录成功！")
    await _mark_logged_in(context)
    return True

# ========== 会话保活 ==========

def needs_relogin():
    d = _read_json_file(PROGRESS_FILE)
    if not d:
        return False
    try:
        return d.get("last_login_date", "") != date.today().isoformat()
    except Exception:
        return False

async def auto_relogin(page, context, username="", password="", stop_signal=None):
    """每日重新登录：打开课程页让站点跳到登录页，等用户在浏览器里手动登录"""
    log("检测到登录状态失效，正在打开登录页...")
    try:
        await page.goto(COURSE_URL, wait_until="domcontentloaded", timeout=20000)
    except Exception:
        pass
    await asyncio.sleep(2)
    if not await _has_login_form(page) and "sso.dtdjzx.gov.cn" not in page.url:
        # 没有出现登录表单：登录态可能仍有效，直接继续
        try:
            if not is_login_url(page.url.lower()):
                hf = await page.evaluate("()=>!!document.querySelector('#loginForm,.tianze-login,input#username')")
                if not hf:
                    await _mark_logged_in(context)
                    return True
        except Exception:
            pass
        try:
            await page.goto("https://sso.dtdjzx.gov.cn/sso/login", wait_until="domcontentloaded", timeout=20000)
        except Exception:
            pass
        await asyncio.sleep(2)
    if not await _manual_wait_login(page, stop_signal=stop_signal):
        return False
    await _mark_logged_in(context)
    return True

# ========== 课程卡片 ==========

async def _read_card_status(card):
    """读取课程卡片的状态文字：已学完班级用 span.state-r-is，培训班/未学习用 span.state-r"""
    try:
        st = card.locator("span.state-r-is, span.state-r, .state-r-is, .state-r")
        if await st.count() == 0:
            st = card.locator('[class*="state"]')
        if await st.count() > 0:
            return (await st.first.text_content(timeout=500) or "").strip()
    except Exception:
        pass
    return ""


async def wait_for_cards(page, timeout=20000, retry=5):
    for i in range(retry):
        try:
            if is_login_url(page.url.lower()): return False
        except Exception:
            pass
        try:
            await page.wait_for_load_state("networkidle", timeout=5000)
        except Exception:
            pass
        try:
            await page.wait_for_selector(".online_item", state="visible", timeout=timeout)
            log(f"课程页加载（{await page.locator('.online_item').count()}个）")
            return True
        except Exception:
            log(f"加载超时（第{i+1}次）")
            try:
                await page.reload(wait_until="domcontentloaded")
            except Exception:
                pass
            await asyncio.sleep(2)
    return False

# ========== 统计视频总数 ==========

async def count_total_videos(page):
    """统计视频总数（与课程清单扫描共用同一套动态翻页/探测逻辑）"""
    _, total = await fetch_course_list(page)
    log(f"总计: {total}个")
    return total

# ========== 翻页 ==========

async def _cards_signature(page):
    """当前页课程卡片内容签名（标题+状态），用于判断翻页后列表是否真的刷新"""
    try:
        return await page.evaluate("""() => {
            const cards = [...document.querySelectorAll('.online_item')];
            return cards.map(c => (c.innerText || '').replace(/\\s+/g, ' ').trim()).join('||');
        }""")
    except Exception:
        return ""

# 分页组件选择器：灯塔当前站点是 li.number；同时兼容常见的分页组件，避免换地区/换模板后翻页失效
_PAGER_ITEM_SEL = "li.number, .fs-pager li, .pagination li, .pagination a, .el-pager li, .layui-laypage a"
_PAGER_ACTIVE_SEL = ("li.number.active, .fs-pager li.active, .pagination li.active, "
                     ".pagination li.current, .el-pager li.active, .layui-laypage-curr")

async def _has_pager(page):
    """页面上是否存在可分页的数字页码"""
    try:
        return await page.locator(_PAGER_ITEM_SEL).count() > 0
    except Exception:
        return False

async def _get_active_page(page):
    """读取分页栏当前激活页码"""
    try:
        t = await page.locator(_PAGER_ACTIVE_SEL).first.text_content(timeout=500)
        return (t or "").strip()
    except Exception:
        return ""

async def _get_page_numbers(page):
    """读取分页栏所有数字页码（灯塔在 .fs-pager 中动态渲染，其他模板走备选选择器）"""
    try:
        return await page.evaluate("""() => {
            const sels = ['li.number', '.fs-pager li', '.pagination li', '.pagination a',
                          '.el-pager li', '.layui-laypage a'];
            const out = [];
            for (const s of sels) {
                for (const e of document.querySelectorAll(s)) {
                    const t = (e.innerText || '').trim();
                    if (/^\\d+$/.test(t) && !out.includes(t)) out.push(t);
                }
            }
            return out;
        }""")
    except Exception:
        return []

async def _js_click_number(page, num_text):
    """用 JS 点击分页栏指定页码（避免元素遮挡/滚动导致点击失败）"""
    try:
        return await page.evaluate("""(txt) => {
            const sels = ['li.number', '.fs-pager li', '.pagination li', '.pagination a',
                          '.el-pager li', '.layui-laypage a'];
            let el = null;
            for (const s of sels) {
                const found = [...document.querySelectorAll(s)].find(e => (e.innerText || '').trim() === txt);
                if (found) { el = found; break; }
            }
            if (!el) return false;
            el.scrollIntoView({block: 'center'});
            (el.querySelector('a') || el).click();
            return true;
        }""", str(num_text))
    except Exception:
        return False


async def _click_next_page(page):
    """点「下一页」按钮翻一页（分页折叠窗口外的页也能逐页到达，不依赖数字页码是否显示）。
    返回 True 表示已发出翻页（下一页按钮可点且点击成功）；到末页/无下一页返回 False。"""
    try:
        return bool(await page.evaluate("""() => {
            const sels = ['.btn-next', '.fs-pagination .btn-next', 'button.btn-next',
                          '.pagination .next', '.pagination-next', '.el-pagination .btn-next',
                          '.layui-laypage-next', 'li.next', 'a.next'];
            for (const s of sels) {
                const el = document.querySelector(s);
                if (!el) continue;
                const cls = String(el.className || '');
                if (el.disabled || /disabled/.test(cls) || el.getAttribute('aria-disabled') === 'true') continue;
                const r = el.getBoundingClientRect();
                if (!(r.width > 0 && r.height > 0)) continue;
                el.scrollIntoView({block: 'center'});
                el.click();
                return true;
            }
            return false;
        }"""))
    except Exception:
        return False


async def _click_prev_page(page):
    """点「上一页」按钮翻一页；到第 1 页/无上一页返回 False。"""
    try:
        return bool(await page.evaluate("""() => {
            const sels = ['.btn-prev', '.fs-pagination .btn-prev', 'button.btn-prev',
                          '.pagination .prev', '.pagination-prev', '.el-pagination .btn-prev',
                          '.layui-laypage-prev', 'li.prev', 'a.prev'];
            for (const s of sels) {
                const el = document.querySelector(s);
                if (!el) continue;
                const cls = String(el.className || '');
                if (el.disabled || /disabled/.test(cls) || el.getAttribute('aria-disabled') === 'true') continue;
                const r = el.getBoundingClientRect();
                if (!(r.width > 0 && r.height > 0)) continue;
                el.scrollIntoView({block: 'center'});
                el.click();
                return true;
            }
            return false;
        }"""))
    except Exception:
        return False


async def _has_next_page(page):
    """分页栏是否还有下一页（下一页按钮存在且未禁用）"""
    try:
        return bool(await page.evaluate("""() => {
            const sels = ['.btn-next', '.fs-pagination .btn-next', 'button.btn-next',
                          '.pagination .next', '.pagination-next', '.el-pagination .btn-next',
                          '.layui-laypage-next', 'li.next', 'a.next'];
            for (const s of sels) {
                const el = document.querySelector(s);
                if (!el) continue;
                const cls = String(el.className || '');
                if (el.disabled || /disabled/.test(cls) || el.getAttribute('aria-disabled') === 'true') return false;
                const r = el.getBoundingClientRect();
                if (r.width > 0 && r.height > 0) return true;
            }
            return false;
        }"""))
    except Exception:
        return False


async def _get_total_pages(page):
    """尝试读取分页组件的总页数（总页数在折叠窗口外时，数字页码里看不到它）。
    只读分页组件自己的文字（共 N 页 / 第 x / N 页），避免误匹配正文里的“共 N 页”。
    读不到返回 0。"""
    try:
        v = await page.evaluate("""() => {
            const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();
            const scopes = ['.fs-pagination', '.pagination', '.el-pagination', '.layui-laypage',
                            '[class*=pagination]', '[class*=pager]'];
            for (const s of scopes) {
                const el = document.querySelector(s);
                if (!el) continue;
                const t = clean(el.innerText || '');
                let mm = t.match(/共\\s*(\\d+)\\s*页/);
                if (mm) return parseInt(mm[1], 10);
                mm = t.match(/\\/\\s*(\\d+)\\s*页?/);
                if (mm) return parseInt(mm[1], 10);
            }
            return 0;
        }""")
        return int(v or 0)
    except Exception:
        return 0

async def _wait_page_loaded(page, tp, old_sig, timeout=10.0):
    """等待翻页真正生效：active 页码 = tp 且课程卡片内容发生变化
    （实测站点点页码后 active 立即切换，但列表内容是异步刷新的，只看 active 会读到上一页的旧卡片）"""
    start = time.time()
    while time.time() - start < timeout:
        await asyncio.sleep(0.25)
        act = await _get_active_page(page)
        if act != str(tp):
            continue
        sig = await _cards_signature(page)
        if sig and sig != old_sig:
            return True
    return False

async def goto_page(page, tp):
    """翻到第tp页。分页栏是折叠滑动窗口（如 1 2 3 4 5 6 … 60，中间页被折叠隐藏），
    不能只靠点击数字页码：目标页在折叠窗口外时，用「下一页」按钮逐页推进（不受折叠影响，
    也不受单次循环次数限制），确保折叠页（中间页）一定能到达。"""
    tp = int(tp)
    log(f"翻到第{tp}页...")

    # 单页班级：可能没有分页栏，只要课程卡片已显示，第1页即就绪
    if tp == 1:
        try:
            if await page.locator(".online_item").first.is_visible(timeout=2000) and not await _has_pager(page):
                return True
        except Exception:
            pass

    # 不在课程列表页（例如停在视频详情页）时先回列表页
    try:
        if not await _has_pager(page) and await page.locator(".online_item").count() == 0:
            await page.goto(COURSE_URL, wait_until="domcontentloaded", timeout=20000)
            await page.wait_for_selector(".online_item", state="attached", timeout=10000)
            await asyncio.sleep(1.0)
    except Exception:
        pass

    # 每一步最多翻一页（点数字或点下一页），步数按目标页动态计算（课程多、页数多时自然变大），
    # 不写死固定上限；仅保留一个按目标页推导的宽松保护，避免分页异常时死循环。
    max_steps = max(tp * 3, 30) + 20
    try:
        for _ in range(max_steps):
            act = await _get_active_page(page)
            if act == str(tp):
                return True
            nums = await _get_page_numbers(page)
            if not nums:
                # 没有分页栏但已有课程卡片：单页班级，tp>1 说明没有更多页
                try:
                    if await page.locator(".online_item").count() > 0:
                        return False
                except Exception:
                    pass
                # 分页栏还没渲染出来：回列表页重试
                try:
                    await page.goto(COURSE_URL, wait_until="domcontentloaded", timeout=20000)
                    await page.wait_for_selector(".online_item", state="attached", timeout=8000)
                    await asyncio.sleep(1.0)
                except Exception:
                    return False
                continue

            # 1) 目标页就在当前窗口里：直接点数字（最快）
            if str(tp) in nums:
                old_sig = await _cards_signature(page)
                if not await _js_click_number(page, str(tp)):
                    return False
                if not await _wait_page_loaded(page, tp, old_sig, timeout=10):
                    log(f"  点击第{tp}页后列表未刷新")
                    continue
                await random_sleep(0.2, 0.5)
                continue

            # 2) 目标页在折叠窗口外：
            #    先尝试窗口内「朝目标方向」的页码（能一次跳多页），没有可用的就点下一页按钮。
            cur = int(act) if act.isdigit() else 1
            old_sig = await _cards_signature(page)
            moved = False
            if tp > cur:
                cand = [int(x) for x in nums if cur < int(x) < tp]
                if cand:
                    nxt = str(max(cand))
                    if await _js_click_number(page, nxt) and await _wait_page_loaded(page, int(nxt), old_sig, timeout=10):
                        moved = True
                if not moved:
                    # 关键兜底：点「下一页」逐页推进（折叠页靠它到达）
                    if await _click_next_page(page):
                        await asyncio.sleep(0.8)
                        act2 = await _get_active_page(page)
                        if act2 and act2 != act:
                            moved = True
                        else:
                            # 有的分页组件点下一页后 active 更新稍慢，等卡片内容刷新
                            moved = await _wait_page_loaded(page, int(act2) if act2.isdigit() else cur + 1, old_sig, timeout=8)
                    if not moved:
                        log(f"  第{cur}页无法继续向后翻页（已到最后一页或分页不可用），第{tp}页不存在")
                        return False
            else:
                cand = [int(x) for x in nums if tp < int(x) < cur]
                if cand:
                    nxt = str(min(cand))
                    if await _js_click_number(page, nxt) and await _wait_page_loaded(page, int(nxt), old_sig, timeout=10):
                        moved = True
                if not moved:
                    if await _click_prev_page(page):
                        await asyncio.sleep(0.8)
                        act2 = await _get_active_page(page)
                        if act2 and act2 != act:
                            moved = True
                        else:
                            moved = await _wait_page_loaded(page, int(act2) if act2.isdigit() else max(1, cur - 1), old_sig, timeout=8)
                    if not moved:
                        log(f"  第{cur}页无法向前翻页（已到第1页或分页不可用），第{tp}页不存在")
                        return False
            await random_sleep(0.2, 0.5)
    except Exception as e:
        log(f"翻页异常: {e}")

    return await _get_active_page(page) == str(tp)

# ========== 看视频 ==========

async def click_play_button(vp):
    """点击播放：优先 Video.js 播放器的大播放按钮/播放控制键"""
    selectors = [
        'button.vjs-big-play-button',
        'button.vjs-play-control',
        'button:has-text("播放")', 'button:has-text("开始")', 'button:has-text("继续")', 'button:has-text("学习")',
        '.vjs-big-play-button', '#myVideo', 'video',
        '.play-btn,.play-button,.play,.video-play', '[class*="play"]', '[class*="Play"]',
    ]
    for s in selectors:
        try:
            b = vp.locator(s).first
            if await b.is_visible(timeout=2000):
                await b.click(timeout=3000)
                log("已点击播放")
                await asyncio.sleep(2)
                try:
                    st = await vp.evaluate("() => { const v = document.querySelector('video'); return v ? {paused: v.paused, ct: v.currentTime} : null; }")
                    if st and (st.get("paused") is False or st.get("ct", 0) > 1):
                        return True
                except Exception:
                    return True
        except Exception:
            pass
    # 兜底：直接调用 video.play()
    try:
        ok = await vp.evaluate("""() => {
            const v = document.querySelector('video');
            if (!v) return false;
            if (v.paused) v.play().catch(()=>{});
            return !v.paused;
        }""")
        if ok:
            log("已通过 video.play() 开始播放")
            await asyncio.sleep(2)
            return True
    except Exception:
        pass
    return False

async def detect_video_ended(vp, min_timeout=120):
    """等待视频真正播放结束；超时/异常返回 False，交给外层继续检测，避免误判完成"""
    try:
        r = await asyncio.wait_for(vp.evaluate(f"""()=>{{
            const v=document.querySelector('video');
            if(!v)return{{found:false,ended:false}};
            if(v.ended||(v.duration>0&&v.currentTime>=v.duration-1))return{{found:true,ended:true,reason:'done'}};
            if(v.paused)v.play().catch(()=>{{}});
            const t=Math.max((v.duration||0)*1000+300000,{min_timeout*1000});
            return new Promise(r=>{{v.addEventListener('ended',()=>r({{found:true,ended:true,reason:'ended'}}));setTimeout(()=>{{
                const p=v.duration>0?(v.currentTime/v.duration*100).toFixed(1):'?';
                const e=v.ended||(v.duration>0&&v.currentTime>=v.duration-1);
                r({{found:true,ended:e,reason:e?'timeout_ok':'timeout',progress:p}});}},t);}});
        }}"""), timeout=MAX_WATCH_SECONDS+60)
        return bool(r.get("found") and r.get("ended"))
    except asyncio.TimeoutError:
        return False
    except Exception:
        return False

async def _stop_checker(stop_signal, stop_event):
    """检查停止信号，每 2 秒"""
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=2)
        except asyncio.TimeoutError:
            pass
        if stop_event.is_set():
            break
        if stop_signal and stop_signal.is_set():
            log("收到停止信号")
            stop_event.set()
            return

async def _seek_video_to(page, pos):
    """把播放器跳到指定位置（等元数据就绪后设置 currentTime）；返回实际跳到的秒数，失败返回 0"""
    if not pos or pos <= 5:
        return 0
    for _ in range(16):
        try:
            r = await page.evaluate("""(pos) => {
                const v = document.querySelector('video');
                if (!v) return {ok: false, retry: true};
                const d = v.duration;
                if (!(d > 0) || !isFinite(d)) return {ok: false, retry: true};
                if (v.readyState < 1) return {ok: false, retry: true};
                let p = Math.min(pos, Math.max(0, d - 3));
                if (p < 5) return {ok: false, retry: false};
                try { v.currentTime = p; } catch (e) { return {ok: false, retry: false}; }
                return {ok: true, pos: p};
            }""", float(pos)) or {}
        except Exception:
            r = {}
        if r.get("ok"):
            await asyncio.sleep(1.0)
            return float(r.get("pos") or 0)
        if not r.get("retry", True):
            return 0
        await asyncio.sleep(0.5)
    return 0


async def _position_saver(start_time, stop_event, page_num, video_num, video_page=None, stall_state=None):
    """每 5 秒读取 currentTime；每 10 秒存盘（突然关闭/断电最多只丢约 10 秒播放位置）。
    同时检测播放停滞（断网/播放器卡死）：先尝试恢复播放，持续停滞则保存断点并结束本次观看（不标完成）。"""
    last_save = 0
    last_log = 0
    last_ct = None
    last_move_at = time.time()
    stall_tries = 0
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=5)
        except asyncio.TimeoutError:
            pass
        if stop_event.is_set():
            break

        current_time = await get_video_current_time(video_page) if video_page else -1
        if current_time < 0:
            current_time = time.time() - start_time  # 兜底：本地计时

        if current_time - last_save >= 10 and current_time > 3:
            save_video_position(page_num, video_num, current_time)
            last_save = current_time
        if current_time - last_log >= 60 and current_time > 10:
            last_log = current_time
            log(f"进度: {int(current_time//60)}分{int(current_time%60)}秒")

        if not video_page:
            continue
        try:
            vi = await video_page.evaluate("""() => {
                const v = document.querySelector('video');
                if (!v) return {found: false};
                return {found: true, ct: v.currentTime, dur: v.duration, paused: v.paused, ended: v.ended};
            }""") or {}
        except Exception:
            vi = {}

        if vi.get("found"):
            # 检测播放完成（currentTime ≈ duration）
            if vi.get("dur", 0) > 0 and current_time >= vi["dur"] - 2:
                log("视频播放完成")
                stop_event.set()
                return
            try:
                ct = float(vi.get("ct") or 0)
                dur = float(vi.get("dur") or 0)
            except Exception:
                ct, dur = 0.0, 0.0
            if dur > 0 and not vi.get("ended"):
                if last_ct is None or ct > last_ct + 0.3:
                    last_ct = ct
                    last_move_at = time.time()
                    stall_tries = 0
                else:
                    idle = time.time() - last_move_at
                    if idle > 90:
                        if stall_tries < 2:
                            stall_tries += 1
                            try:
                                await video_page.evaluate("() => { const v = document.querySelector('video'); if (v && v.paused) v.play().catch(()=>{}); }")
                            except Exception:
                                pass
                            log(f"⚠️ 播放已停滞 {int(idle)} 秒（可能网络卡顿），尝试恢复播放...")
                            last_move_at = time.time()
                        else:
                            log("⚠️ 播放长时间停滞（可能网络中断/播放器卡死），保存断点，稍后重试")
                            if ct > 3:
                                save_video_position(page_num, video_num, ct)
                            if stall_state is not None:
                                stall_state["stalled"] = True
                            stop_event.set()
                            return

async def _url_monitor(vp, stop_event, original_page=None):
    """每 3 秒检测页面是否离开视频页（不限定站点域名，兼容不同地区/子域的灯塔站点）"""
    def _path(u):
        try:
            return str(u or "").lower().split("#", 1)[0].split("?", 1)[0]
        except Exception:
            return ""

    def _looks_like_list_or_login(u):
        c = str(u or "").lower()
        return any(k in c for k in ("class-detail", "class-list", "login", "sso"))

    try:
        start_path = _path(vp.url)
    except Exception:
        start_path = ""
    orig_path = ""
    if original_page and original_page != vp:
        try:
            orig_path = _path(original_page.url)
        except Exception:
            orig_path = ""

    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=3)
        except asyncio.TimeoutError:
            pass
        if stop_event.is_set():
            break
        try:
            cur = vp.url
            if _looks_like_list_or_login(cur) or (start_path and _path(cur) != start_path):
                log("页面已离开视频页")
                stop_event.set()
                return
            # 如果视频在新标签页，也检查原页面
            if original_page and original_page != vp:
                oc = original_page.url
                if _looks_like_list_or_login(oc) or (orig_path and _path(oc) != orig_path):
                    log("原页面已跳转")
                    stop_event.set()
                    return
        except Exception:
            stop_event.set()
            return

async def watch_video(video_page, page_num=0, video_num=0, stop_signal=None, max_timeout=0, original_page=None, start_position=0):
    """
    观看视频，支持：
    - stop_signal: asyncio.Event，set 后停止等待并保存进度
    - max_timeout: 最大等待秒数（从卡片读取的时长+1分钟），0为3小时
    - original_page: 原始页面（视频在新标签页时监控此页）
    - start_position: 断点续播位置（秒）：上次看到一半（手动停止/断网/突然关闭）从该位置继续
    """
    log("进入视频页面...")
    try:
        await video_page.wait_for_load_state("domcontentloaded", timeout=20000)
    except Exception:
        pass
    await asyncio.sleep(3)

    # 等待视频元素出现（页面/播放器加载慢时多等一会；始终没有视频则放弃本次，避免误判完成）
    video_ready = False
    for _ in range(20):
        try:
            if await video_page.evaluate("() => { const v = document.querySelector('video'); return !!(v && v.getBoundingClientRect().width > 0); }"):
                video_ready = True
                break
        except Exception:
            pass
        await asyncio.sleep(1)
    if not video_ready:
        log("⚠️ 未找到视频元素，放弃本次观看（不标记完成）")
        return False

    # 断点续播：先尝试直接跳到上次位置（播放器元数据可能还没就绪，点播放后再试一次）
    resume_pos = 0.0
    if start_position and start_position > 5:
        resume_pos = await _seek_video_to(video_page, start_position)

    # 点播放
    await click_play_button(video_page)

    if start_position and start_position > 5 and resume_pos <= 0:
        resume_pos = await _seek_video_to(video_page, start_position)
    # 网站自己记录的播放进度（例如手动看到一半、卡片显示“学习中”）：播放器自动跳到中间时接着算，
    # 避免把它从头再算一遍或覆盖掉网站已有的学习进度
    if resume_pos <= 0:
        try:
            await asyncio.sleep(1.5)
            ct0 = await get_video_current_time(video_page)
            if ct0 is not None and 5 < ct0 < 24 * 3600:
                resume_pos = float(ct0)
                log(f"播放器从 {int(resume_pos//60)}分{int(resume_pos%60)}秒 处继续（网站记录的进度）")
        except Exception:
            pass
    if resume_pos > 0:
        log(f"从断点 {int(resume_pos//60)}分{int(resume_pos%60)}秒 继续播放")

    video_start_time = time.time() - resume_pos
    await asyncio.sleep(3)

    # 立即保存初始进度（续播时保留续播位置，避免被重置成 3 秒）
    if page_num > 0 and video_num > 0:
        save_video_position(page_num, video_num, max(3.0, resume_pos))

    stop_saver = asyncio.Event()
    tasks = []
    stall_state = {"stalled": False}

    # 进度保存器（每 10 秒存盘 + 断网/卡顿停滞检测）
    if page_num > 0 and video_num > 0:
        tasks.append(asyncio.create_task(_position_saver(video_start_time, stop_saver, page_num, video_num, video_page, stall_state)))
    # URL 监控
    tasks.append(asyncio.create_task(_url_monitor(video_page, stop_saver, original_page)))
    # 停止信号监控
    if stop_signal:
        tasks.append(asyncio.create_task(_stop_checker(stop_signal, stop_saver)))
    # 视频结束检测
    detect_task = asyncio.create_task(detect_video_ended(video_page))

    all_tasks = tasks + [detect_task]
    completed_ok = False  # 视频是否已确认播放完成；完成时 finally 不再回写断点位置

    try:
        done, pending = await asyncio.wait(all_tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in pending:
            t.cancel()

        if detect_task in done:
            try:
                result = detect_task.result()
            except Exception:
                result = False
            if result is True:
                completed_ok = True
                log("视频已播完，等待 5 秒让网站同步学习记录...")
                await asyncio.sleep(5)
                clear_video_position()
                return True
        else:
            detect_task.cancel()

    finally:
        # 保存退出前进度（只在未完成时保存；已完成视频不能把 video_position 又写回去）
        if not completed_ok and page_num > 0 and video_num > 0:
            el = await get_video_current_time(video_page)
            if el <= 0:
                el = time.time() - video_start_time  # 兜底
            if el > 5:
                save_video_position(page_num, video_num, el)
                log(f"退出进度: {int(el//60)}分{int(el%60)}秒")
        stop_saver.set()
        for t in all_tasks:
            t.cancel()
            try:
                await t
            except (Exception, asyncio.CancelledError):
                pass

    # 计算降级轮询超时
    if max_timeout > 0:
        watch_timeout = max_timeout
    else:
        watch_timeout = MAX_WATCH_SECONDS

    # 被用户停止：不判完成（退出位置已由 finally 保存，下次从断点续播）
    if stop_signal is not None and stop_signal.is_set():
        log("收到停止信号")
        return False

    # 播放长时间停滞（断网/播放器卡死）：已保存断点，本次不判完成，稍后重试
    if stall_state.get("stalled"):
        return False

    # 记录最后已知的播放进度比例：用于“播完后自动跳回列表”的场景，
    # 只有确实播到末尾才算完成，中途被踢回列表不误标完成
    last_ratio = 0.0

    # 检查视频是否已播完（_position_saver 可能已检测到完成，但 detect_task 还在等 JS 超时）
    try:
        v_info = await video_page.evaluate("""() => {
            const v = document.querySelector('video');
            if (!v) return {found: false};
            return {
                found: true, ended: v.ended,
                ct: v.currentTime, dur: v.duration, paused: v.paused
            };
        }""")
        if v_info and v_info.get("found"):
            try:
                if v_info.get("dur", 0) > 0:
                    last_ratio = max(last_ratio, v_info["ct"] / v_info["dur"])
            except Exception:
                pass
            # 条件A: video.ended == true
            if v_info["ended"] or (v_info["dur"] > 0 and v_info["ct"] >= v_info["dur"] - 2):
                clear_video_position()
                log("视频播放完成（检测确认）")
                return True
            # 条件B: 视频重置到开头（播完后 currentTime 回到 0，但有保存的进度）
            # 从断点续播的这次不适用：刚跳到 80%+ 位置时若播放器重新加载回 0，不代表已看完
            if resume_pos <= 5 and v_info["paused"] and v_info["dur"] > 60 and v_info["ct"] < 2:
                try:
                    last_pos = 0
                    d = _read_json_file(PROGRESS_FILE)
                    if d is not None:
                        last_pos = d.get("video_position", 0)
                    if last_pos > v_info["dur"] * 0.8:  # 之前进度 > 80%
                        clear_video_position()
                        log("视频播放完成（已重置到开头）")
                        return True
                except Exception:
                    pass
    except Exception:
        pass

    # 快速循环 5 秒（每 1 秒检测一次），不等 10 秒的轮询周期
    for _ in range(5):
        if stop_signal is not None and stop_signal.is_set():
            log("收到停止信号")
            return False
        # 检测视频元素是否还在（播放完 5 秒后进度条消失）
        try:
            v_info = await video_page.evaluate("""() => {
                const v = document.querySelector('video');
                if (!v) return {found: false, no_video: true};
                return {
                    found: true, ended: v.ended,
                    ct: v.currentTime, dur: v.duration, paused: v.paused
                };
            }""")
            if not v_info.get("found"):
                # 视频元素消失不等同于播放完成；只有“此前已播到接近末尾且页面已回列表”才视为完成
                try:
                    cur_u = video_page.url.lower()
                except Exception:
                    cur_u = ""
                if ("class-detail" in cur_u or "class-list" in cur_u) and last_ratio >= 0.9:
                    clear_video_position()
                    log("视频播放完成（播完后自动返回列表）")
                    return True
                log("⚠️ 视频元素已消失，未确认完成")
                return False
            try:
                if v_info.get("dur", 0) > 0:
                    last_ratio = max(last_ratio, v_info["ct"] / v_info["dur"])
            except Exception:
                pass
            if v_info["ended"] or (v_info["dur"] > 0 and v_info["ct"] >= v_info["dur"] - 2):
                clear_video_position()
                log("视频播放完成（快速检测）")
                return True
            if resume_pos <= 5 and v_info["paused"] and v_info["dur"] > 60 and v_info["ct"] < 2:
                try:
                    d = _read_json_file(PROGRESS_FILE)
                    if d is not None and d.get("video_position", 0) > v_info["dur"] * 0.8:
                        clear_video_position()
                        log("视频播放完成（重置检测）")
                        return True
                except Exception:
                    pass
        except Exception:
            pass
        await asyncio.sleep(1)

    # 降级检测：读取进度条 + 视频状态 + URL
    log("检测视频进度...")
    s = time.time()
    no_video_streak = 0
    last_remain_logged = -1
    while time.time() - s < watch_timeout:
        # 先检查停止信号：停止不等于看完，必须返回 False（否则会被误记为已学完）
        if stop_signal and stop_signal.is_set():
            log("收到停止信号")
            return False

        await asyncio.sleep(10)
        try:
            # 0. 检测视频是否已重置到开头（播完后某些播放器会回到初始状态）
            v_found = False
            try:
                v_info = await video_page.evaluate("""() => {
                    const v = document.querySelector('video');
                    if (!v) return {found: false};
                    return {
                        found: true,
                        ended: v.ended,
                        ct: v.currentTime,
                        dur: v.duration,
                        paused: v.paused
                    };
                }""")
                if v_info and v_info.get("found"):
                    v_found = True
                    try:
                        if v_info.get("dur", 0) > 0:
                            last_ratio = max(last_ratio, v_info["ct"] / v_info["dur"])
                    except Exception:
                        pass
                    # 条件A: video.ended == true
                    if v_info["ended"]:
                        log("视频播放完成（video.ended）")
                        clear_video_position()
                        return True
                    # 条件B: 停了且在末尾附近（currentTime≈duration 但 paused）
                    if v_info["paused"] and v_info["dur"] > 0 and v_info["ct"] >= v_info["dur"] - 5:
                        log("视频播放完成（停在末尾）")
                        clear_video_position()
                        return True
            except Exception:
                pass
            if v_found:
                no_video_streak = 0
            else:
                no_video_streak += 1
                if no_video_streak >= 3:
                    log("⚠️ 视频元素持续不存在，放弃本次观看（不标记完成）")
                    return False

            # 1. 检测URL是否已跳回课程列表页（注意：视频详情页 URL 是 course-detail，不能用它判断）
            #    只有此前确实播放到末尾（>=90%）才视为完成，播放中途被踢回列表不误标完成
            if "class-detail" in video_page.url.lower():
                if last_ratio >= 0.9:
                    clear_video_position()
                    log("已回课程列表（此前已播到末尾）")
                    return True
                log("⚠️ 播放中途页面回到课程列表，未确认完成")
                return False

            # 4. 读取进度条剩余时间（Video.js 播放器，到5秒内就返回）
            try:
                remain_el = video_page.locator("span.vjs-remaining-time-display, #myVideo .vjs-remaining-time-display")
                if await remain_el.count() == 0:
                    remain_el = video_page.locator('xpath=//*[@id="myVideo"]//span[contains(@class,"remaining")]')
                if await remain_el.count() > 0:
                    rt = (await remain_el.first.text_content() or "").strip().lstrip("- ")
                    parts = rt.split(":")
                    remain_secs = 0
                    if len(parts) == 3:
                        remain_secs = int(parts[0])*3600 + int(parts[1])*60 + int(parts[2])
                    elif len(parts) == 2:
                        remain_secs = int(parts[0])*60 + int(parts[1])
                    else:
                        remain_secs = int(parts[0]) if parts[0] else 0
                    if remain_secs == 0:
                        log("剩余时间 0:00，视频播放完成")
                        await asyncio.sleep(10)
                        clear_video_position()
                        return True
            except Exception:
                pass

        except Exception:
            pass

        # 每10秒保存一次进度（优先用视频 currentTime）
        if page_num > 0 and video_num > 0:
            ct = await get_video_current_time(video_page)
            if ct > 10:
                save_video_position(page_num, video_num, ct)
            else:
                el = time.time() - video_start_time
                if el > 10:
                    save_video_position(page_num, video_num, el)

        remain = int((watch_timeout - (time.time() - s)) // 60)
        if remain > 0 and remain % 5 == 0 and remain != last_remain_logged:
            last_remain_logged = remain
            log(f"等待中... 最多再等 {remain} 分钟")
    log("⚠️ 等待超时，未确认完成")
    return False

# ========== 纠错恢复 ==========

async def check_session_valid(page):
    try:
        if is_login_url(page.url.lower()): return False
        if "登录" in (await page.inner_text("body"))[:500]:
            hf = await page.evaluate("()=>!!document.querySelector('#loginForm,.tianze-login,input#username')")
            if hf: return False
        return True
    except Exception:
        return False

async def recover_session(page, context, progress, stop_signal=None):
    log("会话恢复...")
    if not await check_session_valid(page):
        log("重新登录...")
        if not await auto_relogin(page, context, stop_signal=stop_signal) and not await ensure_logged_in(page, context, stop_signal=stop_signal):
            return False
    await asyncio.sleep(2)
    try:
        await page.goto(COURSE_URL, wait_until="domcontentloaded", timeout=20000)
    except Exception:
        pass
    await asyncio.sleep(2)
    if not await wait_for_cards(page):
        try:
            await page.reload(wait_until="domcontentloaded")
        except Exception:
            pass
        await asyncio.sleep(3)
        if not await wait_for_cards(page):
            return False
    tp = progress.get("page", 1)
    if tp > 1:
        await goto_page(page, tp)
        await random_sleep(1, 2)
    return True

# ========== 学习循环 ==========

async def _wait_video_open(page, before_pages, start_url, timeout=4.0):
    """点击卡片后检测打开方式：新标签页 or 当前页跳转（本站实测为当前页跳转到 course-detail）"""
    for _ in range(int(timeout * 10)):
        await asyncio.sleep(0.1)
        try:
            for p in page.context.pages:
                if p not in before_pages:
                    return p, True
        except Exception:
            pass
        try:
            if page.url != start_url:
                return page, False
        except Exception:
            pass
    return None, False

_BLOCK_HINTS = ("不可学习", "未报名", "请先报名", "尚未报名", "没有权限", "无权限", "暂无权限", "未开放报名", "无法学习")


async def _class_not_studyable(page):
    """启动前先看班级是否可学（只读页面文本/按钮）：
    未开放报名 / 报名已结束 / 课程已下线 等，直接返回原因字符串；可学返回空串。
    这样未报名班级不用逐张卡片点击试错，也不会误把“未学习”当成可学课程。"""
    try:
        return await page.evaluate("""() => {
            const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();
            const vis = (e) => {
                if (!e) return false;
                const r = e.getBoundingClientRect();
                const s = getComputedStyle(e);
                return r.width > 0 && r.height > 0 && s.display !== 'none' && s.visibility !== 'hidden';
            };
            // 1) 顶部/按钮上的报名状态文字（比正文可靠，正文可能含“已报名人数”）
            const btns = [...document.querySelectorAll('.btn, button, a, [role="button"]')]
                .filter(vis).map(e => clean(e.innerText)).filter(Boolean);
            const bjoin = btns.join(' | ');
            if (/未开放报名|未开始报名|报名未开始|未开启报名/.test(bjoin)) return '未开放报名';
            if (/报名已结束|报名结束|报名截止/.test(bjoin)) return '报名已结束';
            // 2) 页面正文里的明确不可学提示
            const body = clean(document.body ? document.body.innerText : '');
            if (/未开放报名|未开始报名|报名未开始|未开启报名/.test(body)) return '未开放报名';
            if (/课程已下线/.test(body)) return '课程已下线';
            // 3) 已报名标记（顶部有“已报名”按钮）才视为已报名
            if (/已报名/.test(bjoin)) return '';
            return '';
        }""") or ""
    except Exception:
        return ""


async def _detect_block_hint(page):
    """点击卡片后若弹出“未报名班级不可学习”等提示，返回提示文字（没有返回空串）"""
    try:
        return await page.evaluate("""(hints) => {
            const sels = ['.fs-message', '.el-message', '.toast', '[class*="message"]',
                          '[class*="toast"]', '[class*="notify"]'];
            for (const s of sels) {
                for (const e of document.querySelectorAll(s)) {
                    const r = e.getBoundingClientRect();
                    const st = getComputedStyle(e);
                    if (!(r.width > 0 && r.height > 0) || st.display === 'none' || st.visibility === 'hidden') continue;
                    const t = ((e.innerText || e.textContent) || '').replace(/\\s+/g, ' ').trim();
                    if (!t || t.length > 60) continue;
                    if (hints.some(h => t.includes(h))) return t;
                }
            }
            return '';
        }""", list(_BLOCK_HINTS)) or ""
    except Exception:
        return ""


async def _try_click_open(page, card, before_pages, start_url):
    """依次尝试点封面图、点卡片本身，直到页面跳转或弹出新标签页"""
    targets = []
    try:
        img = card.locator("img").first
        if await img.count() > 0:
            targets.append(img)
    except Exception:
        pass
    targets.append(card)
    for sel in ("a[href]", ".title, h3, .name"):
        try:
            el = card.locator(sel).first
            if await el.count() > 0:
                targets.append(el)
        except Exception:
            pass
    for tgt in targets:
        try:
            await tgt.scroll_into_view_if_needed(timeout=2000)
        except Exception:
            pass
        try:
            await tgt.click(timeout=5000)
        except Exception:
            continue
        vp, is_new = await _wait_video_open(page, before_pages, start_url)
        if vp is not None:
            return vp, is_new
        # 弹出“未报名班级不可学习”等提示：再点其它位置也没用，直接返回
        if await _detect_block_hint(page):
            return None, False
    return None, False

async def _click_and_watch(page, card, p, v, progress=None, stop_signal=None, video_timeout=0, start_position=0):
    log("点击卡片...")
    vp = None
    new_tab = False
    ok = False
    try:
        before_pages = list(page.context.pages)
        start_url = page.url
        vp, new_tab = await _try_click_open(page, card, before_pages, start_url)
        if vp is None:
            hint = await _detect_block_hint(page)
            if hint:
                log(f"⚠️ 当前账号无法学习该班级：{hint}（请先在网站上报名该班级后再运行）")
                return "blocked"
            log("⚠️ 点击卡片后页面未跳转（可能班级未开放报名/无权限/页面异常）")
            return False

        log("等待视频播放完成...")
        try:
            ok = await watch_video(vp, page_num=p, video_num=v, stop_signal=stop_signal,
                                   max_timeout=video_timeout + 60 if video_timeout else 0,
                                   original_page=page if new_tab else None,
                                   start_position=start_position)
        except Exception as e:
            log(f"视频异常: {e}")
            ok = False
        return bool(ok)
    finally:
        if new_tab and vp is not None and vp != page:
            try:
                await vp.close()
            except Exception:
                pass

async def safe_study_operation(page, context, progress, op_func, max_retries=3, stop_signal=None):
    for a in range(1, max_retries + 1):
        try:
            return await op_func()
        except Exception as e:
            log(f"异常（第{a}次）: {e}")
            if a < max_retries:
                if await recover_session(page, context, progress, stop_signal=stop_signal):
                    await asyncio.sleep(2)
                else:
                    return False
    return False

async def _read_cards_on_current_page(page, page_num):
    """读取当前页面所有课程卡片的标题、状态、时长"""
    cards = page.locator(".online_item")
    count = await cards.count()
    page_courses = []
    for i in range(count):
        card = cards.nth(i)
        title = ""
        try:
            title = (await card.locator(".title, h3, .name, p").first.text_content(timeout=1000) or "").strip()
        except Exception:
            pass
        status = await _read_card_status(card)
        duration = 0
        try:
            for txt in await card.locator("span, em, .time, .duration, .length").all_inner_texts():
                d = parse_duration_text(txt)
                if d > 0:
                    duration = d
                    break
        except Exception:
            pass
        page_courses.append({
            "page": page_num,
            "index": i + 1,
            "title": title,
            "status": status,
            "duration": duration,
        })
    return page_courses, count


SCAN_HARD_LIMIT = 500  # 兼容旧引用（旧版固定上限）；新扫描逻辑用 SCAN_SAFETY 兜底
SCAN_SAFETY = 2000     # 仅防分页异常死循环的兜底上限（课程多页数多时正常扫描远达不到）


async def _ensure_all_filter(page):
    """班级页带“全部/未学习/学习中/已学完”筛选时，若当前不在“全部”先切回“全部”再扫描"""
    try:
        cur = await page.evaluate("""() => {
            const scope = document.querySelector('.online_tab') || document;
            const el = scope.querySelector('.fs-radio.is-checked .fs-radio__label, .el-radio.is-checked .el-radio__label, label.is-checked');
            return el ? (el.innerText || '').trim() : '';
        }""")
        if cur and cur != "全部":
            clicked = await page.evaluate("""() => {
                const scope = document.querySelector('.online_tab') || document;
                const labels = [...scope.querySelectorAll('label.fs-radio, label.el-radio, label')];
                const el = labels.find(l => (l.innerText || '').trim() === '全部');
                if (!el) return false;
                el.click();
                return true;
            }""")
            if clicked:
                log(f"切换筛选：{cur} → 全部")
                await asyncio.sleep(1.0)
    except Exception:
        pass


async def _read_page_courses(page, page_num):
    """翻到 page_num 后读取该页卡片；无卡片/读取失败返回 None"""
    try:
        await page.wait_for_selector(".online_item", state="attached", timeout=3000)
    except Exception:
        return None
    try:
        pc, _ = await _read_cards_on_current_page(page, page_num)
    except Exception:
        return None
    return pc or None


async def fetch_course_list(page):
    """
    逐页扫描：页数、每页卡片数全部动态读取，不写死数量。
    - 页数先取分页栏最大页码；若是滑动窗口（不显示总页数），继续向后探测直到没有下一页；
    - 只有完整扫完才覆盖课程清单；中途翻页失败时保留上次完整清单，并标记 scan_complete=False，
      避免把“漏扫”误判成“全部完成”。
    返回: (courses_list, total_count)
    """
    log("获取课程列表...")
    await _ensure_all_filter(page)

    # 等卡片加载（不等图片，只要 DOM 出现）
    for retry in range(3):
        try:
            await page.wait_for_selector(".online_item", state="attached", timeout=2000)
            break
        except Exception:
            if retry < 2:
                continue
            log("⚠️ 卡片加载失败，保留上次课程清单")
            old = load_course_list()
            return old, len(old)

    # 读第1页
    courses, c1 = await _read_cards_on_current_page(page, 1)
    log(f"第1页: {c1}个")
    if c1 == 0:
        old = load_course_list()
        return old, len(old)

    # 分页栏显示的最大页码（折叠窗口下可能只是窗口末端；中间折叠页要靠「下一页」逐页推进）
    total_pages = 1
    try:
        await page.wait_for_selector(_PAGER_ITEM_SEL, state="attached", timeout=1500)
        nums = await _get_page_numbers(page)
        if nums:
            total_pages = max(int(x) for x in nums)
        # 若分页组件直接给出总页数（如“共 12 页”），以它为准
        tp_total = await _get_total_pages(page)
        if tp_total > total_pages:
            total_pages = tp_total
    except Exception:
        pass
    log(f"分页栏显示到第 {total_pages} 页")

    # 逐页向后扫描：goto_page 负责到达每一页（折叠页通过「下一页」推进），
    # 一直扫到「没有下一页」为止（分页栏最大数字未必等于真实末页，以按钮是否可点为准）。
    # 不设固定页数上限：课程多、页数多时循环自然变长，只在分页异常时由 SCAN_SAFETY 兜底。
    complete = False
    p = 2
    while p <= SCAN_SAFETY:
        # 末页判断：目标页超过已知页数且下一页按钮已禁用 → 说明已到真实末页
        if p > total_pages and not await _has_next_page(page):
            complete = True
            break
        if not await goto_page(page, p):
            if await _has_next_page(page):
                log(f"  ⚠️ 第{p}页翻页失败，扫描不完整")
            else:
                complete = True
            break
        pc = await _read_page_courses(page, p)
        if not pc:
            # 翻到页但没卡片：若下一页按钮还可用，视为异常不完整；否则已到末页
            if await _has_next_page(page):
                log(f"  ⚠️ 第{p}页无卡片，扫描不完整")
            else:
                complete = True
            break
        courses.extend(pc)
        log(f"  第{p}页: {len(pc)}个（累计{len(courses)}）")
        p += 1
        # 每扫 20 页刷新一次已知总页数（分页组件可能给出“共 N 页”）
        if p % 20 == 0:
            tp_total = await _get_total_pages(page)
            if tp_total > total_pages:
                total_pages = tp_total

    # 回到第1页
    try:
        await goto_page(page, 1)
    except Exception:
        pass

    if not complete:
        old = load_course_list()
        if old and len(old) >= len(courses):
            log(f"⚠️ 课程扫描不完整，保留上次清单（{len(old)} 个），下次启动重新扫描")
            return old, len(old)
        log(f"⚠️ 课程扫描不完整，暂记 {len(courses)} 个，下次启动重新扫描")
        save_course_list(courses, complete=False)
        return courses, len(courses)

    total = len(courses)
    last_page_seen = max((c.get("page", 1) for c in courses), default=1)
    log(f"共 {total} 个视频（{last_page_seen} 页）")
    save_course_list(courses, complete=True)
    return courses, total

async def ensure_page_ready(page, context, progress, max_retries=3, stop_signal=None):
    """
    万能页面恢复：先检查当前页面是否有效 → 无效则重登录 → 导航到课程页。
    只在页面出问题时才操作，不额外导航。
    返回 True 表示页面就绪，False 表示无法恢复。
    """
    # 先检查当前页面是否有效（不导航）：课程列表页有可见 .online_item 卡片
    # 单页班级可能没有分页栏，因此不强制要求页码；视频详情页(course-detail)没有 .online_item，不会被误判
    try:
        if not is_login_url(page.url.lower()):
            if await page.locator(".online_item").first.is_visible(timeout=3000):
                return True
    except Exception:
        pass

    for attempt in range(1, max_retries + 1):
        if stop_signal is not None and stop_signal.is_set():
            return False
        try:
            if is_login_url(page.url.lower()):
                log(f"检测到登录页，尝试重新登录（第{attempt}次）...")
                if await ensure_logged_in(page, context, stop_signal=stop_signal):
                    log("重登录成功")
                else:
                    continue

            try:
                await page.goto(COURSE_URL, wait_until="domcontentloaded", timeout=20000)
            except Exception:
                pass
            await asyncio.sleep(2)

            if await wait_for_cards(page):
                return True

            # 跳转课程页时被重定向到登录页（会话中途过期）：等待用户手动登录后重试
            try:
                redirected_login = is_login_url(page.url.lower()) or await _has_login_form(page)
            except Exception:
                redirected_login = False
            if redirected_login:
                log("检测到登录页，等待手动重新登录...")
                if await ensure_logged_in(page, context, stop_signal=stop_signal):
                    log("重登录成功")
                    continue

            log("课程页未加载，刷新...")
            try:
                await page.reload(wait_until="domcontentloaded")
            except Exception:
                pass
            await asyncio.sleep(2)
            if await wait_for_cards(page):
                return True

        except Exception as e:
            log(f"页面恢复异常（第{attempt}次）: {e}")
            await asyncio.sleep(2)
    return False

async def study_loop(page, context, progress, stop_signal=None):
    if not isinstance(progress.get("completed"), list):
        progress["completed"] = []
    completed = progress["completed"]
    pn = progress.get("page", 1)
    vn = progress.get("video", 1)
    # 课程数量以最近一次完整扫描的清单为准（数量不固定，每次启动都会重新扫描）
    saved_courses = load_course_list()
    scan_complete = load_scan_complete()
    if saved_courses and scan_complete:
        tv = len(saved_courses)
    else:
        tv = progress.get("actual_total") or len(saved_courses) or TOTAL_PAGES * VIDEOS_PER_PAGE
    if saved_courses and scan_complete:
        progress["actual_total"] = tv

    # 读取网站上的实际学习状态（已学习/学习中/未学习），对齐本地总进度：
    # 手动学过的自动补记到已完成，并从第一个未完成处开始（优先续上“学习中”的视频）
    aligned = sync_progress_from_site(progress)
    if aligned:
        if progress.get("status") == "completed":
            last_pg = max((c.get("page", 1) for c in saved_courses), default=pn)
            last_cnt = max((c.get("index", 0) for c in saved_courses if c.get("page") == last_pg), default=vn)
            save_progress(last_pg, last_cnt, completed, status="completed",
                          last_login=progress.get("last_login_date"),
                          actual_total=progress.get("actual_total"))
            progress["page"] = last_pg
            progress["video"] = last_cnt
            log("全部课程已完成，无需再学")
            return
        pn, vn = progress.get("page", 1), progress.get("video", 1)
        # 对齐结果立刻落盘：补记手动学完的视频、写入总进度位置，界面上也能马上看到进度
        try:
            d_cur = _read_json_file(PROGRESS_FILE) or {}
            if (d_cur.get("page"), d_cur.get("video")) != (pn, vn):
                clear_video_position(progress)  # 旧断点属于别的视频，清掉
            save_progress(pn, vn, completed, status="in_progress",
                          last_login=progress.get("last_login_date"),
                          actual_total=progress.get("actual_total"), keep_position=True)
        except Exception:
            pass
    log(f"开始：第{pn}页第{vn}个（{len(completed)}/{tv}）")

    # 页数：优先用课程清单里记录的实际页数；其次读分页栏最大页码；最后才估算
    if saved_courses:
        max_pages = max((c.get("page", 1) for c in saved_courses), default=1)
    else:
        nums = await _get_page_numbers(page)
        if nums:
            max_pages = max(int(x) for x in nums)
        else:
            max_pages = max((tv + VIDEOS_PER_PAGE - 1) // VIDEOS_PER_PAGE, 1)
    if pn > max_pages:
        pn = 1
        vn = 1
    last_page = pn
    finished_all = True

    # 无活动看门狗：每30秒检查，3分钟尝试恢复，5分钟强制重登录
    last_activity = time.time()
    last_hard_reset = time.time()
    need_repage = {"v": False}  # 恢复时若被带回了第1页，需要重新翻回当前页 p

    async def _check_timeout():
        nonlocal last_activity, last_hard_reset
        elapsed = time.time() - last_activity
        if elapsed > 180:
            log("⏰ 检测到长时间无活动，尝试恢复...")
            if await ensure_page_ready(page, context, progress, stop_signal=stop_signal):
                last_activity = time.time()
                need_repage["v"] = True
                return True
            # 3分钟恢复失败 → 继续等，5分钟时强制重登录
            if time.time() - last_hard_reset > 300:
                log("⏰ 5分钟无恢复，强制重登录...")
                last_hard_reset = time.time()
                if await ensure_logged_in(page, context, stop_signal=stop_signal):
                    log("重登录成功，继续学习")
                    last_activity = time.time()
                    need_repage["v"] = True
                    return True
                log("⚠️ 强制重登录失败")
                return False
            return True
        return True

    for p in range(pn, max_pages + 1):
        if stop_signal and stop_signal.is_set(): return
        log(f"\n{'='*35} 第{p}页 {'='*35}")
        await hud_update(progress_msg=f"第{p}页第{vn}个({len(completed)}/{tv})", action=f"切换到第{p}页")

        if not await goto_page(page, p):
            log(f"  第{p}页不存在或翻页失败，保留进度稍后重试")
            finished_all = False
            break

        await random_sleep(2, 4)
        last_activity = time.time()

        cards = page.locator(".online_item")
        total = await cards.count()
        if total == 0:
            log(f"  ⚠️ 第{p}页没有课程卡片，保留进度稍后重试")
            finished_all = False
            break
        last_page = p
        log(f"  第{p}页共 {total} 个视频")
        sv = vn if p == pn else 1
        if p == pn and vn > 1:
            # 当前页前面可能还有上次失败跳过/未标记完成的视频：从最早未完成的位置开始，避免永远补不上
            done_pairs = {(c.get("page"), c.get("video")) for c in completed}
            first_missing = next((i for i in range(1, total + 1) if (p, i) not in done_pairs), None)
            if first_missing is not None and first_missing < sv:
                log(f"  第{p}页第{first_missing}个尚未完成，从该位置继续")
                sv = first_missing

        for v in range(sv, total + 1):
            if stop_signal and stop_signal.is_set(): return
            if {"page": p, "video": v} in completed: continue

            log(f" 第{v}个视频")
            await hud_update(progress_msg=f"第{p}页第{v}个({len(completed)}/{tv})", action="进入视频...")

            # 定期检查页面状态（每 10 个视频一次），出问题就恢复
            if v % 10 == 1:
                if not await ensure_page_ready(page, context, progress, stop_signal=stop_signal):
                    log("页面恢复失败，退出学习")
                    return

            # 看门狗恢复可能把页面带回了第1页：重新翻回当前页，避免读到错误的卡片
            if need_repage["v"]:
                need_repage["v"] = False
                if p > 1:
                    try:
                        if not await goto_page(page, p):
                            log(f"  ⚠️ 恢复到第{p}页失败，保留进度稍后重试")
                            finished_all = False
                            break
                        await random_sleep(1, 2)
                    except Exception:
                        log(f"  ⚠️ 恢复到第{p}页异常，保留进度稍后重试")
                        finished_all = False
                        break

            cards = page.locator(".online_item")
            total_now = await cards.count()
            if v > total_now:
                log(f"  ⚠️ 第{p}页卡片数量变少（应有第{v}个，当前共 {total_now} 个），保留进度稍后重试")
                finished_all = False
                break
            card = cards.nth(v - 1)

            try:
                txt = await _read_card_status(card)
                if txt:
                    log(f"状态: {txt}")
                if is_studied_status(txt):
                    log("已学习跳过")
                    completed.append({"page": p, "video": v})
                    save_progress(p, v+1, completed, last_login=progress.get("last_login_date"), actual_total=progress.get("actual_total"))
                    await asyncio.sleep(0.3)
                    continue
            except Exception:
                pass

            # 从卡片上读取视频时长（设置智能超时；支持 H:MM:SS / MM:SS / N分钟）
            video_timeout = 0
            try:
                duration_texts = await card.locator("span, em, .time, .duration, .length").all_inner_texts()
                for dt in duration_texts:
                    d = parse_duration_text(dt)
                    if d > 0:
                        video_timeout = d
                        break
                if video_timeout > 0:
                    log(f"视频时长: {video_timeout//60}分{video_timeout%60}秒")
            except Exception:
                pass

            # 3 分钟无活动检测：如果页面卡死，自动恢复
            if not await _check_timeout():
                return

            # 断点续播位置：上次看到一半（手动停止/断网/突然关闭）→ 从上次位置继续，不从头看
            resume_pos = load_video_position(p, v)
            if resume_pos > 5:
                log(f" 读取到上次断点：{int(resume_pos//60)}分{int(resume_pos%60)}秒，继续播放")

            watched = await safe_study_operation(page, context, progress,
                lambda: _click_and_watch(page, card, p, v, progress, stop_signal, video_timeout, resume_pos),
                stop_signal=stop_signal)

            # 未报名/无权限：整个班级都学不了，保存进度后中止，避免逐个卡片空转重试
            if watched == "blocked":
                save_progress(p, v, completed, status="in_progress",
                              last_login=progress.get("last_login_date"),
                              actual_total=progress.get("actual_total"), keep_position=True)
                progress["page"] = p
                progress["video"] = v
                return

            # 只有正常完成（未停止且确认看完）才标记为已学完并落盘
            if stop_signal and stop_signal.is_set():
                # 被停止时，不标记完成，只保存当前页/视频位置供下次续学
                # video_position 已由 watch_video 的 finally 块写入文件，此处保留不覆盖
                save_progress(p, v, completed,
                            last_login=progress.get("last_login_date"),
                            actual_total=progress.get("actual_total"),
                            keep_position=True)
                progress["page"] = p
                progress["video"] = v
                log("已停止，进度与断点已保存，下次运行继续")
                return
            if watched:
                # 播完仅触发核对，不以本地时间、播放比例或旧列表判完成。
                expected = next((c.get('title') for c in saved_courses if (c.get('page'), c.get('index')) == (p, v)), None)
                confirmed = False
                for delay in (2, 5, 10):
                    await asyncio.sleep(delay)
                    if stop_signal and stop_signal.is_set():
                        break
                    try:
                        await page.goto(COURSE_URL, wait_until='domcontentloaded', timeout=20000)
                        if not await wait_for_cards(page) or not await goto_page(page, p):
                            continue
                        rows, count = await _read_cards_on_current_page(page, p)
                        if not expected or v > count or rows[v-1]['title'] != expected:
                            break
                        if is_studied_status(rows[v-1]['status']):
                            confirmed = True
                            break
                    except Exception as exc:
                        log(f'核对网站进度失败：{exc}')
                if not confirmed or (stop_signal and stop_signal.is_set()):
                    log('网站尚未确认对应课程已学习，保留当前课程，停止切换。')
                    save_progress(p, v, completed, status='in_progress', last_login=progress.get('last_login_date'), actual_total=progress.get('actual_total'), keep_position=True)
                    return
                completed.append({"page": p, "video": v})
                save_progress(p, v+1, completed, last_login=progress.get("last_login_date"),
                            actual_total=progress.get("actual_total"))
                progress["page"] = p
                progress["video"] = v + 1
            else:
                log(f"⚠️ 第{p}页第{v}个未确认完成，保留断点，下次重试")
                save_progress(p, v, completed,
                            last_login=progress.get("last_login_date"),
                            actual_total=progress.get("actual_total"),
                            keep_position=True)
                progress["page"] = p
                progress["video"] = v
                if not await ensure_page_ready(page, context, progress, stop_signal=stop_signal):
                    return
                last_activity = time.time()
                if p > 1:
                    try:
                        ok_page = await goto_page(page, p)
                    except Exception:
                        ok_page = False
                    if not ok_page:
                        # 回不到第 p 页就不能继续读当前页卡片，否则会把第 1 页的卡片当成第 p 页，记错视频
                        log(f"  ⚠️ 回不到第{p}页，保留进度稍后重试")
                        finished_all = False
                        break
                continue

            log("回课程列表...")
            last_activity = time.time()
            if not await ensure_page_ready(page, context, progress, stop_signal=stop_signal):
                log("⚠️ 无法回到课程页，退出学习")
                return
            if p > 1:
                try:
                    ok_page = await goto_page(page, p)
                except Exception:
                    ok_page = False
                if not ok_page:
                    log(f"  ⚠️ 回不到第{p}页，保留进度稍后重试")
                    finished_all = False
                    break
                await random_sleep(1, 2)

        vn = 1

    # 课程清单必须完整扫过才允许标记全部完成（避免漏扫的页被当成“已完成”）
    if finished_all and not scan_complete:
        log("⚠️ 课程清单未完整扫描，暂不标记全部完成，下次启动会重新扫描")
        finished_all = False

    # 有课程清单时，核对是否真的每个视频都已记录完成，避免误判全部完成
    if finished_all and saved_courses:
        done_set = {(c.get("page"), c.get("video")) for c in completed}
        missing = [c for c in saved_courses if (c.get("page"), c.get("index")) not in done_set]
        if missing:
            log(f"⚠️ 仍有 {len(missing)} 个视频未记录完成（如第{missing[0].get('page')}页第{missing[0].get('index')}个），稍后重试")
            finished_all = False

    if not finished_all:
        log("\n⚠️ 学习提前结束（翻页/页面异常），进度已保留，下次运行继续")
        save_progress(last_page, progress.get("video", vn), completed,
                      status="in_progress",
                      last_login=progress.get("last_login_date"),
                      actual_total=progress.get("actual_total"),
                      keep_position=True)
        return

    log("\n全部完成！")
    last_page_count = max((c.get("index", 0) for c in saved_courses if c.get("page") == last_page), default=VIDEOS_PER_PAGE)
    data = _read_json_file(PROGRESS_FILE) or {}
    data.update({
        "page": last_page,  # 最后实际到达的页数
        "video": last_page_count,
        "completed": completed, "status": "completed",
        "last_login_date": progress.get("last_login_date", date.today().isoformat()),
        "actual_total": progress.get("actual_total"),
    })
    data.pop("video_position", None)
    _write_json_atomic(PROGRESS_FILE, data, backup=True)

# ========== 主入口 ==========

async def _launch_browser_safe(pw):
    """只调用本机外部浏览器（Google Chrome 优先，其次 Microsoft Edge），不使用内置 Chromium"""
    # 构建候选列表：本机 Chrome/Edge 路径 + Playwright channel 兜底
    candidates = []
    for name, path in list_external_browsers():
        candidates.append((name, path, None, 100 if "Chrome" in name else 95))
    candidates.append(("Google Chrome (channel)", None, "chrome", 90))
    candidates.append(("Microsoft Edge (channel)", None, "msedge", 85))

    base_args = [
        "--disable-blink-features=AutomationControlled",
        "--start-maximized",
        "--no-first-run",
    ]
    arg_sets = [
        [],
        ["--no-sandbox", "--disable-gpu"],
        ["--no-sandbox", "--disable-gpu", "--disable-d3d11",
         "--disable-software-rasterizer", "--disable-accelerated-2d-canvas"],
    ]

    for name, exe_path, channel, score in sorted(candidates, key=lambda x: -x[3]):
        for i, extra in enumerate(arg_sets):
            try:
                kwargs = {"headless": False, "args": base_args + extra}
                if exe_path:
                    kwargs["executable_path"] = exe_path
                if channel:
                    kwargs["channel"] = channel
                browser = await pw.chromium.launch(**kwargs)
                log(f"✅ 浏览器启动成功: {name} (参数集 {i+1})")
                return browser
            except Exception as e:
                log(f"  {name} 参数集 {i+1} 失败: {str(e)[:50]}...")
                continue
    return None

async def main():
    print("\n灯塔党建 - 自动学习脚本")
    progress = load_progress()
    if progress.get("status") == "completed":
        print("全部完成！删除 dg_progress.json 重学")
        return

    async with async_playwright() as pw:
        browser = await _launch_browser_safe(pw)
        if browser is None:
            print("❌ 无法启动浏览器，请安装 Microsoft Edge 后重试")
            input("按回车退出...")
            return

        context = await browser.new_context(viewport={"width":1366,"height":768},locale="zh-CN",timezone_id="Asia/Shanghai")
        page = context.pages[0] if context.pages else await context.new_page()

        if not await ensure_logged_in(page, context):
            input("按回车退出..."); await browser.close(); return

        await page.goto(COURSE_URL, wait_until="domcontentloaded")
        if not await wait_for_cards(page):
            input("按回车退出..."); await browser.close(); return

        if not progress.get("actual_total"):
            courses, estimated = await fetch_course_list(page)
            if estimated > 0:
                progress["actual_total"] = estimated
            else:
                log("⚠️ 列表获取失败，使用默认值")
            save_progress(progress.get("page",1),progress.get("video",1),progress.get("completed",[]),
                         progress.get("status"),progress.get("last_login_date"),estimated if estimated > 0 else None)
            await page.goto(COURSE_URL, wait_until="domcontentloaded"); await wait_for_cards(page)

        await hud_init(page)
        p = progress.get("page",1); v = progress.get("video",1); d = len(progress.get("completed",[]))
        at = progress.get("actual_total",TOTAL_PAGES*VIDEOS_PER_PAGE)
        await hud_update(progress_msg=f"第{p}页第{v}个({d}/{at})", action="准备学习...")

        print("\n开始学习...")
        await study_loop(page, context, progress)

        await hud_remove()
        input("按回车关闭...")
        await browser.close()
    print("退出")

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n用户中断")
    except Exception as e:
        print(f"\n崩溃: {e}")
        import traceback; traceback.print_exc()
        input("按回车退出...")

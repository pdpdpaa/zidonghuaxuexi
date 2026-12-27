# -*- coding: utf-8 -*-
"""灯塔党建学习模块：在后台线程运行学习引擎（Playwright async），并回调界面。

由原「灯塔党建自动学习工具」core/ui.py 的 StudyEngine 封装迁入并改写：
- 日志/状态/统计/进度/结束结果全部通过回调交给主界面（不再自己建窗口）；
- 每个账号一个数据目录（core/dangjian/paths.py），登录态 auth.json 与进度文件各自独立；
- 进度文件里的「已完成 / 总课程」实时折算成统计卡与进度条。
"""
from __future__ import annotations

import asyncio
import json
import threading
from datetime import date
from pathlib import Path

from .. import paths as _core_paths
from . import DEFAULT_COURSE_URL
from . import engine as _ds
from . import paths
from . import progress as dj_progress


class DangjianEngine:
    """灯塔党建学习引擎封装：run() 阻塞运行（放到后台线程里跑），request_stop() 停止。"""

    def __init__(self, url: str = "", on_log=None, on_status=None, on_stats=None,
                 on_progress=None, on_finished=None):
        self.url = str(url or "").strip() or DEFAULT_COURSE_URL
        self._on_log = on_log or (lambda lvl, msg: None)
        self._on_status = on_status or (lambda text: None)
        self._on_stats = on_stats or (lambda counts: None)
        self._on_progress = on_progress or (lambda info: None)
        self._on_finished = on_finished or (lambda res: None)
        self._stop_event = threading.Event()
        self.is_running = False
        self.completed_this_run = False
        self._progress_file = None
        self._last_sig = None
        self._result = "error"
        # 兼容主界面「暂停」按钮判断：灯塔模块不支持暂停（可停止，断点会保存）
        self._paused = False

    # ---------------- 日志/状态/进度回调 ----------------
    def _log(self, level, msg):
        try:
            self._on_log(level, str(msg))
        except Exception:
            pass

    def _engine_log(self, text):
        """引擎内部 log() 转发到界面：按文案粗分级别。"""
        t = str(text or "")
        lvl = "info"
        if t.startswith("❌") or "登录超时" in t or "无法启动" in t:
            lvl = "error"
        elif "⚠" in t or "失败" in t or "超时" in t or "异常" in t or "停滞" in t:
            lvl = "warn"
        elif t.startswith("✅") or t.startswith("🎉"):
            lvl = "success"
        self._log(lvl, t)

    def _status(self, text):
        try:
            self._on_status(str(text))
        except Exception:
            pass

    def _emit_snapshot(self, force: bool = False):
        """读取进度文件 → 统计卡 + 进度条（进度有变化才回调）。"""
        pf = self._progress_file
        if not pf:
            return
        d = dj_progress.read_json_file(pf) or {}
        s = dj_progress.summary(d)
        sig = (s["total"], s["done"], s["percent"], s["complete"], s["page"], s["video"])
        if not force and sig == self._last_sig:
            return
        self._last_sig = sig
        try:
            self._on_stats(dj_progress.stats_of(d))
        except Exception:
            pass
        if s["total"] > 0:
            detail = f"灯塔党建 · 第 {s['page']} 页第 {s['video']} 个 · 已完成 {s['done']}/{s['total']} 个课程"
        else:
            detail = "灯塔党建 · 正在读取课程清单…"
        try:
            self._on_progress({"percent": s["percent"], "detail": detail, "done": s["complete"]})
        except Exception:
            pass

    async def _progress_watch(self, stop_evt: asyncio.Event):
        """学习中每 1.5 秒刷新一次进度（引擎自己会把进度写入文件）。"""
        while not stop_evt.is_set():
            try:
                self._emit_snapshot()
            except Exception:
                pass
            try:
                await asyncio.wait_for(stop_evt.wait(), timeout=1.5)
            except asyncio.TimeoutError:
                continue
            except Exception:
                await asyncio.sleep(1.5)

    # ---------------- 控制 ----------------
    def request_stop(self):
        self._stop_event.set()

    stop = request_stop

    def _finish(self, res: str):
        self._result = res
        try:
            self._emit_snapshot(force=True)
        except Exception:
            pass
        try:
            self._on_finished(res)
        except Exception:
            pass

    # ---------------- 主入口 ----------------
    def run(self):
        """在后台线程中阻塞执行（内部自建事件循环）。"""
        self.is_running = True
        self.completed_this_run = False
        self._result = "error"
        self._last_sig = None
        _ds.set_log_hook(self._engine_log)
        try:
            _ds.set_course_url(self.url)
        except Exception:
            pass
        loop = None
        try:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            loop.run_until_complete(self._main_async())
        except Exception as e:
            self._log("error", f"灯塔党建引擎异常：{type(e).__name__}: {e}")
            self._finish("error")
        finally:
            try:
                if loop is not None and not loop.is_closed():
                    loop.close()
            except Exception:
                pass
            self.is_running = False
            _ds.set_log_hook(None)
            self._log("info", "灯塔党建学习引擎已停止")

    async def _main_async(self):
        from playwright.async_api import async_playwright

        self._async_stop = asyncio.Event()

        async def _stop_bridge():
            while not self._async_stop.is_set():
                if self._stop_event.is_set():
                    self._async_stop.set()
                    break
                await asyncio.sleep(0.5)

        bridge = asyncio.create_task(_stop_bridge())
        pwatch = asyncio.create_task(self._progress_watch(self._async_stop))
        result = "error"
        try:
            self._progress_file = dj_progress.progress_file_for_url(self.url)
            _ds.PROGRESS_FILE = self._progress_file

            progress = self._load_progress()
            was_completed = progress.get("status") == "completed"
            self._emit_snapshot(force=True)
            if was_completed:
                self._log("info", f"该课程上次已完成（{self._progress_file.name}），先核对是否有新增课程...")

            self._status("正在启动浏览器…")
            async with async_playwright() as pw:
                self._log("info", "正在启动本机浏览器（Chrome / Edge）…")
                context = await self._launch_browser_resilient(pw)
                if context is None:
                    if self._stop_event.is_set():
                        result = "stopped"
                        return
                    self._log("error", "无法启动本机 Chrome / Edge 浏览器；请先安装 Microsoft Edge 或 Google Chrome 后重试")
                    self._status("环境缺少浏览器")
                    result = "error"
                    return

                try:
                    page = context.pages[0] if context.pages else await context.new_page()
                    # 旧版本用临时资料目录 + auth.json 保存登录态；现在共用本账号持久浏览器资料，
                    # 若本账号资料目录是全新的，把旧 auth.json 里的 cookies 补回去，升级后不用重新登录
                    await self._restore_legacy_login_state(context)

                    # 登录（完全手动：打开学习网址，等用户在浏览器里登录）
                    if not await self._login(page, context):
                        result = "stopped" if self._stop_event.is_set() else "error"
                        return

                    # 确认进入课程
                    try:
                        await page.goto(self.url, wait_until="domcontentloaded", timeout=30000)
                    except Exception as e:
                        if self._stop_event.is_set():
                            result = "stopped"
                            return
                        self._log("warn", f"打开课程页较慢或超时（继续尝试）：{str(e)[:60]}")
                    if not await self._wait_cards(page):
                        result = "stopped" if self._stop_event.is_set() else "error"
                        return

                    # 每次都重新扫描课程清单：课程数量、每页数量不固定，班级可能新增或调整课程
                    prev_courses = progress.get("course_list") or []
                    prev_scan_complete = progress.get("scan_complete", True)
                    self._log("info", "正在读取最新课程清单（以网站总进度为准，自动跳过已学习/补记手动学完的课程）…")
                    self._status("读取课程清单…")
                    total = await self._count_videos(page)
                    scanned = _ds.load_course_list() or []
                    scan_complete = _ds.load_scan_complete()
                    if total <= 0:
                        if was_completed:
                            self._log("warn", "课程清单读取失败，保留上次的完成状态")
                            result = "completed"
                            return
                        self._log("warn", "列表获取失败，使用上次记录")
                    elif not was_completed:
                        progress["actual_total"] = total

                    if was_completed:
                        if not scanned or total <= 0:
                            self._log("warn", "课程清单为空，保留原完成状态")
                            result = "completed"
                            return
                        if not scan_complete:
                            # 扫描不完整时不能据此判断“已完成”或“有新增”，保持原完成状态不动
                            self._log("warn", "本次课程清单未完整读取，保留上次的完成状态，下次启动再核对新增课程")
                            progress["course_list"] = prev_courses
                            progress["scan_complete"] = prev_scan_complete
                            self._save_progress(progress)
                            result = "completed"
                            return
                        progress["actual_total"] = total
                        done_now = {(c.get("page"), c.get("video")) for c in progress.get("completed", [])}
                        missing = [c for c in scanned if (c.get("page"), c.get("index")) not in done_now]
                        if not missing:
                            progress["course_list"] = scanned
                            progress["scan_complete"] = scan_complete
                            self._save_progress(progress)
                            self._emit_snapshot(force=True)
                            self._log("success", f"该课程已完成，课程清单无新增（共 {len(scanned)} 个）")
                            result = "completed"
                            return
                        self._log("info", f"发现 {len(missing)} 个新增/未完成课程，继续学习")
                        progress["status"] = "in_progress"
                        progress["page"] = missing[0].get("page", 1)
                        progress["video"] = 1
                        progress.pop("video_position", None)

                    # 同步为最新扫描结果，避免 _save_progress 用内存里的旧清单覆盖新清单
                    progress["course_list"] = scanned
                    progress["scan_complete"] = scan_complete
                    self._save_progress(progress)
                    self._emit_snapshot(force=True)

                    self._log("info", "开始自动学习…（只学未完成课程，已学过的自动跳过；进度会随时保存）")
                    self._status("学习灯塔党建课程…")
                    try:
                        await self._study_loop(page, context, progress, self._async_stop)
                    except Exception as e:
                        if not self._stop_event.is_set():
                            self._log("error", f"学习异常：{e}")

                    # 仅全部完成时清除视频位置标记；未完成/停止都保留断点
                    pfile = Path(getattr(self, "_progress_file", None) or _ds.PROGRESS_FILE)
                    if not self._stop_event.is_set():
                        try:
                            d = dj_progress.read_json_file(pfile)
                            if d and d.get("status") == "completed":
                                d.pop("video_position", None)
                                dj_progress.write_json_atomic(pfile, d, backup=True)
                        except Exception:
                            pass

                    try:
                        d = dj_progress.read_json_file(pfile)
                        if not self._stop_event.is_set() and d and d.get("status") == "completed":
                            self.completed_this_run = True
                            self._log("success", "灯塔党建课程全部完成")
                            result = "completed"
                        elif self._stop_event.is_set():
                            result = "stopped"
                        else:
                            result = "partial"
                    except Exception:
                        result = "partial"
                finally:
                    try:
                        await context.close()
                    except Exception:
                        pass
        finally:
            self._async_stop.set()
            for t in (bridge, pwatch):
                try:
                    t.cancel()
                except Exception:
                    pass
            for t in (bridge, pwatch):
                try:
                    await t
                except (Exception, asyncio.CancelledError):
                    pass
            self._finish(result)

    # ---------------- 浏览器 ----------------
    async def _restore_legacy_login_state(self, context):
        """旧版灯塔模块用临时资料目录 + auth.json 保存登录态；改为共用本账号持久资料后，
        仅当本账号资料目录是全新的（本次启动前还没有 Default 资料）时，把旧 auth.json 里的
        cookies 补进浏览器，避免升级后还要重新登录一次。失败不影响正常流程。"""
        try:
            if not getattr(self, "_profile_was_fresh", False):
                return
            auth_path = paths.auth_file()
            if not auth_path.is_file():
                return
            data = json.loads(auth_path.read_text(encoding="utf-8", errors="ignore") or "{}")
            cookies = data.get("cookies") if isinstance(data, dict) else None
            if isinstance(cookies, list) and cookies:
                try:
                    await context.add_cookies(cookies)
                    self._log("info", "已沿用上次保存的登录状态")
                except Exception:
                    pass
        except Exception:
            pass

    async def _launch_browser_resilient(self, pw):
        """启动本机外部浏览器（Google Chrome 优先，其次 Microsoft Edge），使用本账号的持久浏览器资料目录
        （与公需课/教师教育网/暑期研修共用同一个资料目录，缓存、历史与登录态一致）。"""
        profile = str(_core_paths.profile_dir())
        try:
            self._profile_was_fresh = not (Path(profile) / "Default").exists()
        except Exception:
            self._profile_was_fresh = False
        external = _ds.list_external_browsers()
        candidates = []
        for name, path in external:
            candidates.append((name, path, None, 100 if "Chrome" in name else 95))
        if external:
            self._log("info", "检测到本机浏览器：" + "、".join(n for n, _ in external))
        candidates.append(("Google Chrome (channel)", None, "chrome", 90))
        candidates.append(("Microsoft Edge (channel)", None, "msedge", 85))
        arg_sets = [
            [],
            ["--no-sandbox", "--disable-gpu"],
            ["--no-sandbox", "--disable-gpu", "--disable-d3d11",
             "--disable-software-rasterizer", "--disable-accelerated-2d-canvas"],
        ]
        base_args = ["--disable-blink-features=AutomationControlled", "--start-maximized",
                     "--no-first-run", "--no-default-browser-check",
                     "--hide-crash-restore-bubble", "--disable-session-crashed-bubble"]
        cleaned = False
        for name, exe_path, channel, score in sorted(candidates, key=lambda x: -x[3]):
            for i, extra in enumerate(arg_sets):
                if self._stop_event.is_set():
                    return None
                try:
                    kwargs = {
                        "headless": False,
                        "args": base_args + extra,
                        "user_data_dir": profile,
                        "viewport": {"width": 1366, "height": 768},
                        "locale": "zh-CN",
                        "timezone_id": "Asia/Shanghai",
                        "ignore_default_args": ["--enable-automation"],
                    }
                    if exe_path:
                        kwargs["executable_path"] = exe_path
                    if channel:
                        kwargs["channel"] = channel
                    context = await pw.chromium.launch_persistent_context(**kwargs)
                    self._log("success", f"浏览器启动成功：{name}")
                    return context
                except Exception as e:
                    msg = str(e).splitlines()[0] if str(e) else repr(e)
                    self._log("info", f"  {name} 启动尝试 {i + 1} 未成功：{msg[:50]}…")
                    low = msg.lower()
                    # 共用资料目录被残留进程占用时，清理后继续尝试
                    if not cleaned and any(k in low for k in ("profile", "singleton", "in use", "already", "process", "closed", "lock")):
                        cleaned = True
                        try:
                            from ..browser import close_profile_browsers
                            close_profile_browsers(_core_paths.profile_dir())
                        except Exception:
                            pass
                    continue
        return None

    async def _is_on_login_page(self, page):
        """以页面可见登录表单为准判断是否还在登录页（URL 仅作兜底，避免查询参数误判）。"""
        try:
            has_form = await page.evaluate("""() => {
                const vis = (el) => {
                    if (!el) return false;
                    const r = el.getBoundingClientRect();
                    const s = getComputedStyle(el);
                    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
                };
                return vis(document.querySelector('#username')) || vis(document.querySelector('#password'))
                    || vis(document.querySelector('#loginForm')) || vis(document.querySelector('#yanzhengma'));
            }""")
            if has_form:
                return True
        except Exception:
            pass
        try:
            u = page.url.lower()
            if "class-detail" in u:
                return False
            return ("login" in u or "/sso/login" in u or u.rstrip("/").endswith("/sso"))
        except Exception:
            return True

    async def _login(self, page, context):
        """登录流程：打开学习网址，等待用户在浏览器中手动登录（不自动填写账号密码/验证码）。"""
        self._log("info", "正在打开灯塔党建学习网址…")
        try:
            await page.goto(self.url, wait_until="domcontentloaded", timeout=30000)
        except Exception:
            pass
        await asyncio.sleep(2)
        if not await self._is_on_login_page(page):
            self._log("success", "已检测到登录状态")
            return True
        self._status("等待手动登录…")
        self._log("warn", "=" * 40)
        self._log("warn", "请在浏览器中手动输入账号、密码和验证码完成登录")
        self._log("warn", "登录成功后程序会自动开始学习（此账号的登录状态会单独保存，下次免登录）")
        self._log("warn", "=" * 40)
        for i in range(900):  # 最多等待 30 分钟
            if self._stop_event.is_set():
                return False
            await asyncio.sleep(2)
            try:
                if not await self._is_on_login_page(page):
                    self._log("success", "登录成功！")
                    self._status("登录成功，准备学习…")
                    await self._save_login_state(context)
                    return True
            except Exception:
                pass
            if i % 30 == 29:
                self._log("info", f"等待手动登录…（{(i + 1) * 2 // 60} 分钟）")
        self._log("error", "登录超时（30 分钟内未检测到登录成功）")
        return False

    async def _save_login_state(self, context):
        """登录成功后保存浏览器登录态（每个账号独立保存，下次免登录）并记录登录日期。"""
        try:
            p = paths.auth_file()
            p.parent.mkdir(parents=True, exist_ok=True)
            await context.storage_state(path=str(p))
        except Exception:
            pass
        try:
            pfile = Path(getattr(self, "_progress_file", None) or _ds.PROGRESS_FILE)
            data = dj_progress.read_json_file(pfile)
            if data is not None:
                data["last_login_date"] = date.today().isoformat()
                dj_progress.write_json_atomic(pfile, data, backup=True)
        except Exception:
            pass

    async def _wait_cards(self, page, timeout=20000):
        for i in range(5):
            if self._stop_event.is_set():
                return False
            try:
                await page.wait_for_selector(".online_item", state="visible", timeout=timeout)
                cnt = await page.evaluate("document.querySelectorAll('.online_item').length")
                self._log("info", f"课程列表加载成功（第1页 {cnt} 个）")
                return True
            except Exception:
                self._log("warn", f"课程列表加载超时，正在刷新（第 {i + 1} 次）…")
                try:
                    await page.reload(wait_until="domcontentloaded")
                except Exception:
                    pass
                await asyncio.sleep(2)
        return False

    async def _count_videos(self, page):
        self._log("info", "正在统计课程总数…")
        courses, estimated = await _ds.fetch_course_list(page)
        self._log("info", f"课程清单统计完成，共 {estimated} 个")
        return estimated

    async def _study_loop(self, page, context, progress, stop_signal=None):
        await _ds.study_loop(page, context, progress, stop_signal=stop_signal)

    def _save_progress(self, progress):
        pf = Path(getattr(self, "_progress_file", None) or _ds.PROGRESS_FILE)
        data = dict(progress)
        existing = dj_progress.read_json_file(pf)
        if isinstance(existing, dict):
            for k, v in existing.items():
                data.setdefault(k, v)
        dj_progress.write_json_atomic(pf, data, backup=True)

    def _load_progress(self):
        pf = Path(getattr(self, "_progress_file", None) or _ds.PROGRESS_FILE)
        d = dj_progress.read_json_file(pf)
        if isinstance(d, dict):
            return d
        return {"page": 1, "video": 1, "completed": [], "status": "in_progress"}

# -*- coding: utf-8 -*-
"""淄博继续教育（yxlearning 平台）站点适配：SdzbSite + detect_sdzb。

由原独立脚本 auto_study.py 的最简播放原则迁入统一引擎：
- 两个子站（公需课 sdzb-gxk / 专业课 sdzb-zyk）接口同构，同一账号，按顺序先公需课后专业课；
- 看视频期间**不发任何平台接口请求**，只读播放器本地时间 window.baiJiaYunPlayer.currentTime；
- 不 seek、不改学习记录、不反复点播放控件（平台 checkVideoProgressIsMax 会因 seek 停发心跳）；
- 轮询间隔 30 秒（高频 evaluate 会干扰 FFPlayer wasm 播放器）；
- 卡住（约 2 分钟时间不动）→ 刷新学习页重进 + 重选视频，最多 5 次；仍不动跳过该视频；
- 同一视频连续失败 3 次记录在 study_state.json 并跳过；滑块/登录失效 → 暂停等人工。
"""
from __future__ import annotations

import asyncio
import re
import time

from . import PLATFORM_ORDER, PLATFORMS, DEFAULT_COURSE_URL
from . import logic
from . import paths

API_ACCOUNT = "/train/login/get-account-info.gson"
API_STUDY_LIST = ("/train/cms/study/find-my-study-info.gson?searchYear=&studyStatus=&"
                  "mylearnTaskId=&attribute=&orderBy=2&mathRandom=0.5&pageNo={page}&subject=&"
                  "classType=0&pageSize={size}")
API_MY_CLASS = "/train/class/my-class.gson?myClassId={mid}"
API_POPUP_LIST = "/train/cms/study/query-video-random-popup-list.gson?videoId={vid}"

REQ_GAP = 0.6          # 请求最小间隔（秒）
REQ_RETRY = 2          # 失败重试次数
POLL_SEC = 30.0        # 播放时间轮询间隔（不要低于 30 秒）
END_WAIT_SEC = 20.0    # 片尾等待，让页面把最后进度报上去
STALL_TICKS = 4        # 连续约 2 分钟时间不动算卡住
MAX_REFRESH = 8        # 单视频最多刷新重进次数（卡住先点 play 恢复，失败再刷新）
MAX_PLAY_RETRY = 3     # 卡住/停在 0 秒时先点一次 bp.play() 恢复的次数上限（不刷新）
LOGIN_WAIT_SEC = 30 * 60   # 等待手动登录最长时间


def detect_sdzb(page, rules=None) -> bool:
    """页面 URL 或 iframe URL 命中 yxlearning 域名（sdzb-*）即视为淄博继续教育平台。"""
    kws = ["yxlearning.com"]
    try:
        cfg = ((rules or {}).get("sdzb") or {})
        for k in (cfg.get("url_keywords") or []):
            k = str(k).strip().lower()
            if k and k not in kws:
                kws.append(k)
    except Exception:
        pass
    urls = []
    try:
        urls.append(page.url or "")
    except Exception:
        pass
    try:
        for f in page.frames:
            urls.append(getattr(f, "url", "") or "")
    except Exception:
        pass
    for u in urls:
        ul = (u or "").lower()
        if ul.startswith(("chrome-extension://", "edge-extension://", "devtools://")):
            continue
        if any(k in ul for k in kws):
            return True
    return False


# ============================================================
# 页面注入 JS（只读为主；与原 auto_study.py 相同）
# ============================================================
FETCH_JS = r"""(args) => {
  try {
    return fetch(args.url, {credentials: 'include'}).then(async (r) => {
      let text = '';
      try { text = await r.text(); } catch (e) {}
      let json = null;
      try { json = JSON.parse(text); } catch (e) {}
      return {ok: r.ok, status: r.status, json: json, text: json ? '' : String(text || '').slice(0, 200)};
    }).catch((e) => ({ok: false, status: 0, error: String(e)}));
  } catch (e) {
    return Promise.resolve({ok: false, status: 0, error: String(e)});
  }
}"""

STATE_JS = r"""() => {
  const vis = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    const s = getComputedStyle(el);
    return !(s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity || '1') === 0);
  };
  const txt = (el) => ((el && el.innerText) || '').replace(/\s+/g, ' ').trim();
  const wrap = document.querySelector('.bplayer-wrap');
  const qwrap = document.querySelector('.bplayer-question-wrap');
  const body = document.body ? (document.body.innerText || '') : '';
  const played = txt(document.querySelector('.played-time'));
  const total = txt(document.querySelector('.total-time'));
  const items = [...document.querySelectorAll('.course-detail')].map(e => txt(e));
  const tipEl = document.querySelector('.bplayer-action-tip');
  const tip = tipEl ? txt(tipEl) : '';
  let apiPaused = null, apiCur = -1, apiDur = -1;
  try {
    const bp = window.baiJiaYunPlayer;
    if (bp) {
      if (typeof bp.paused === 'boolean') apiPaused = bp.paused;
      if (typeof bp.currentTime === 'number') apiCur = bp.currentTime;
      if (typeof bp.duration === 'number') apiDur = bp.duration;
    }
  } catch (e) {}
  return {
    url: location.href,
    apiPaused: apiPaused,
    apiCur: apiCur,
    apiDur: apiDur,
    tip: tip,
    hasPlayer: !!wrap,
    played: played,
    total: total,
    popupVisible: !!(qwrap && vis(qwrap)),
    verify: /滑块|拖动滑块|请完成验证|人机验证|安全验证|请进行验证/.test(body),
    loginLost: /登录认证过期|请重新登录|立即登录/.test(body),
    items: items.length
  };
}"""

CLICK_ITEM_JS = r"""(args) => {
  const want = String(args.name || '').replace(/\s+/g, ' ').trim();
  if (!want) return false;
  const items = [...document.querySelectorAll('.course-detail')];
  const norm = (s) => String(s || '').replace(/\s+/g, ' ').trim();
  let hit = items.find(e => norm(e.innerText).includes(want));
  if (!hit) {
    const key = want.replace(/[《》〈〉“”"'（）()\s]/g, '');
    hit = items.find(e => norm(e.innerText).replace(/[《》〈〉“”"'（）()\s]/g, '').includes(key));
  }
  if (!hit) return false;
  try { hit.click(); return true; } catch (e) { return false; }
}"""

FORCE_PLAY_JS = r"""() => {
  // 强制调用 bplayer 的 play()（即使 paused 已是 false 也调）。
  // 实测：卡住时 paused=false 但 currentTime 不动，调一次 play() 就能恢复推进。
  // 不做 seek、不改进度。
  try {
    const bp = window.baiJiaYunPlayer;
    if (bp && typeof bp.play === 'function') {
      try { bp.play(); } catch (e) {}
      return 'api-play(cur=' + bp.currentTime + ',paused=' + bp.paused + ')';
    }
  } catch (e) {}
  return 'no-api';
}"""


class SdzbSite:
    """淄博继续教育适配器：由 LearningEngine 在登录前识别并调用 run(eng)。"""

    def __init__(self, url: str = "", rules: dict = None):
        self.url = str(url or "").strip() or DEFAULT_COURSE_URL
        self.rules = rules or {}
        self._sites = {}          # key -> {"page": page, "last_req": 0.0}（两个站共用同一个 page）
        self._shared_page = None  # 共用标签页：全程只用一个标签，两站通过 goto_home 切换
        self._state = {"videos": {}, "classes": {}}
        self._plan = None
        self._done_ids = set()
        self._total_videos = 0
        self._done_videos = 0
        self._found_classes = 0        # 「我的学习」读到的全部班级数
        self._matched_classes = 0      # 按年度过滤后匹配的班级数
        self._available_years = []     # 平台现有年度（年度筛选为空时提示）
        self._login_page = None
        self._reported = None
        self._log_hook = None

    # ---------------- 日志 / 状态 ----------------
    def _log(self, eng, level: str, msg: str):
        try:
            eng.log(level, msg)
        except Exception:
            pass

    def _stop(self, eng) -> bool:
        try:
            return bool(eng.stop_event.is_set())
        except Exception:
            return True

    async def _sleep(self, eng, sec: float) -> bool:
        """可被停止/暂停打断的 sleep；返回 False 表示已请求停止。"""
        end = time.monotonic() + max(0.0, sec)
        while True:
            if self._stop(eng):
                return False
            if getattr(eng, "pause_event", None) is not None and eng.pause_event.is_set():
                await eng._wait_if_paused()
            left = end - time.monotonic()
            if left <= 0:
                return True
            await asyncio.sleep(min(0.3, max(0.02, left)))

    def _site_base(self, key: str) -> str:
        return (PLATFORMS.get(key) or {}).get("base") or ""

    def _site_name(self, key: str) -> str:
        return (PLATFORMS.get(key) or {}).get("name") or key

    # ---------------- 浏览器页面 ----------------
    def _bind_shared(self, page):
        """把共用标签页绑定到所有已登记站点，保证两站复用同一个 page。"""
        self._shared_page = page
        for entry in self._sites.values():
            if isinstance(entry, dict):
                entry["page"] = page
        return page

    async def _page_for(self, eng, key: str):
        """取共用标签页：两个站复用同一个 page（先公需课后专业课，直接在同一标签里加载），
        不再给第二个站 ctx.new_page() 开新标签；切换站点统一用 goto_home 导航。"""
        entry = self._sites.setdefault(key, {"page": None, "last_req": 0.0})
        page = getattr(self, "_shared_page", None) or entry.get("page")
        try:
            if page is not None and not page.is_closed():
                entry["page"] = page
                return self._bind_shared(page)
        except Exception:
            pass
        ctx = getattr(eng, "_context", None)
        if ctx is not None:
            # 优先复用浏览器里已打开的标签（优先当前站点域），没有才新建一个
            try:
                pages = [p for p in ctx.pages if not p.is_closed()]
            except Exception:
                pages = []
            dom = self._site_base(key).split("//")[-1].lower()
            try:
                pages.sort(key=lambda p: 0 if dom in (p.url or "").lower() else 1)
            except Exception:
                pass
            if pages:
                entry["page"] = pages[0]
                return self._bind_shared(pages[0])
            try:
                pg = await ctx.new_page()
                entry["page"] = pg
                return self._bind_shared(pg)
            except Exception:
                pass
        # 兜底：用引擎当前页
        page = await eng._current_page()
        entry["page"] = page
        return self._bind_shared(page)

    async def _ensure_page(self, eng, key: str, reuse: bool = True):
        """确保共用页面可用；失效时补新页（仍只保留一个共用标签）。"""
        entry = self._sites.setdefault(key, {"page": None, "last_req": 0.0})
        page = getattr(self, "_shared_page", None) or entry.get("page")
        try:
            if page is not None and not page.is_closed():
                entry["page"] = page
                return page
        except Exception:
            pass
        if reuse:
            page = await self._page_for(eng, key)
            if page is not None and not page.is_closed():
                return page
        ctx = getattr(eng, "_context", None)
        if ctx is not None:
            try:
                entry["page"] = await ctx.new_page()
                return self._bind_shared(entry["page"])
            except Exception:
                pass
        return None

    async def _gap(self, key: str):
        entry = self._sites.setdefault(key, {"page": None, "last_req": 0.0})
        gap = REQ_GAP - (time.monotonic() - float(entry.get("last_req") or 0.0))
        if gap > 0:
            await asyncio.sleep(gap)
        entry["last_req"] = time.monotonic()

    async def _goto(self, page, url: str, timeout: int = 45000):
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=timeout)
        except Exception:
            pass

    async def goto_home(self, eng, key: str) -> bool:
        """打开「我的学习」页并等 SPA 初始化（确保登录 cookie 与页面状态就绪）。"""
        page = await self._ensure_page(eng, key)
        if page is None:
            return False
        await self._goto(page, self._site_base(key) + "/my/index?name=myLearning")
        if not await self._sleep(eng, 3.0):
            return False
        return True

    # ---------------- 接口 ----------------
    async def api(self, eng, key: str, path: str, retry: int = REQ_RETRY):
        """同源 GET（带登录 cookie），失败重试；返回 json 或 None。"""
        last_err = ""
        for attempt in range(retry + 1):
            await self._gap(key)
            page = await self._ensure_page(eng, key)
            if page is None:
                return None
            try:
                cur = page.url or ""
                dom = self._site_base(key).split("//")[-1].lower()
                if dom not in cur.lower():
                    await self._goto(page, self._site_base(key) + "/my/index?name=myLearning")
                    if not await self._sleep(eng, 2.5):
                        return None
                res = await page.evaluate(FETCH_JS, {"url": path})
            except Exception as e:
                res = {"ok": False, "status": 0, "error": f"{type(e).__name__}: {e}"}
                if "closed" in str(e).lower() or "Target" in str(e):
                    entry = self._sites.setdefault(key, {"page": None, "last_req": 0.0})
                    entry["page"] = None
            j = res.get("json") if isinstance(res, dict) else None
            if isinstance(j, dict):
                try:
                    code = int(j.get("respCode") or 0)
                except Exception:
                    code = 0
                if code in (402, 403) and attempt < retry:
                    last_err = f"respCode={code}"
                    await self._sleep(eng, 1.5)
                    continue
                return j
            last_err = str((res or {}).get("error") or (res or {}).get("text") or (res or {}).get("status"))
            if attempt < retry:
                await self._sleep(eng, 1.0)
        self._log(eng, "warn", f"  {self._site_name(key)} 接口请求失败（{path[:56]}）：{str(last_err)[:70]}")
        return None

    async def study_list(self, eng, key: str):
        """「我的学习」班级列表；未登录/会话失效（402 空体）返回 None。"""
        out = []
        for page_no in range(1, logic.STUDY_MAX_PAGES + 1):
            j = await self.api(eng, key, API_STUDY_LIST.format(page=page_no, size=logic.STUDY_PAGE_SIZE))
            if not isinstance(j, dict):
                return out or None
            try:
                if int(j.get("respCode") or 0) != 200:
                    return out or None
            except Exception:
                return out or None
            attr = j.get("attribute") or {}
            lst = attr.get("list") if isinstance(attr, dict) else None
            if not isinstance(lst, list):
                break
            out.extend([x for x in lst if isinstance(x, dict)])
            if len(lst) < logic.STUDY_PAGE_SIZE:
                break
        return out

    async def my_class(self, eng, key: str, my_class_id: str):
        j = await self.api(eng, key, API_MY_CLASS.format(mid=my_class_id))
        if not isinstance(j, dict):
            return None
        try:
            if int(j.get("respCode") or 0) != 200:
                return None
        except Exception:
            return None
        attr = j.get("attribute") or {}
        return (attr.get("data") if isinstance(attr, dict) else None) or None

    async def popup_list(self, eng, key: str, video_id: str):
        j = await self.api(eng, key, API_POPUP_LIST.format(vid=video_id))
        if not isinstance(j, dict):
            return None
        try:
            if int(j.get("respCode") or 0) != 200:
                return None
        except Exception:
            return None
        attr = j.get("attribute") or {}
        return (attr.get("data") if isinstance(attr, dict) else None) or []

    async def is_logged_in(self, eng, key: str) -> bool:
        """真正登录判定：study_list 返回 200 且 list 非空（402 空体=未登录）。"""
        lst = await self.study_list(eng, key)
        return bool(lst)

    # ---------------- 登录（手动） ----------------
    async def _wait_login(self, eng, key: str) -> bool:
        """先导航到本站「我的学习」页，再判定登录（共用标签时避免把上一站的页面/会话误判成本站已登录）；
        未登录则等待用户在浏览器里手动登录（含滑块验证），不代填账号密码。"""
        page = await self._ensure_page(eng, key)
        if page is None:
            return False
        await self.goto_home(eng, key)
        if await self.is_logged_in(eng, key):
            self._log(eng, "success", f"{self._site_name(key)}：已登录")
            return True
        self._log(eng, "warn", "=" * 46)
        self._log(eng, "warn", f"请在浏览器窗口里手动登录【{self._site_name(key)}】"
                               f"（{self._site_base(key)}；账号/密码/滑块验证由您本人完成）")
        self._log(eng, "warn", "登录成功后程序会自动继续（此账号的登录状态会保存在浏览器资料里，下次免登录）")
        self._log(eng, "warn", "=" * 46)
        try:
            eng._set_status(f"等待手动登录（{self._site_name(key)}）…")
        except Exception:
            pass
        t0 = time.monotonic()
        last_remind = t0
        while not self._stop(eng):
            await asyncio.sleep(2.0)
            try:
                if await self.is_logged_in(eng, key):
                    self._log(eng, "success", f"{self._site_name(key)}：登录成功")
                    try:
                        eng._set_status("运行中")
                    except Exception:
                        pass
                    return True
            except Exception:
                pass
            if time.monotonic() - last_remind >= 30:
                last_remind = time.monotonic()
                self._log(eng, "info", f"仍在等待【{self._site_name(key)}】登录…（已等 {int((time.monotonic() - t0) // 60)} 分钟）")
            if time.monotonic() - t0 >= LOGIN_WAIT_SEC:
                self._log(eng, "error", f"【{self._site_name(key)}】登录超时（30 分钟内未检测到登录成功）")
                return False
        return False

    # ---------------- 扫描 ----------------
    async def scan(self, eng, keys=None):
        """读取两个站的班级列表，按年度/未完成过滤，拉班级详情，生成学习计划。"""
        years = None
        try:
            years = logic.parse_years(getattr(eng.settings, "get", lambda *_: None)("sdzb_year") or "auto")
        except Exception:
            years = None
        all_unfinished = False
        plan = {
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "years": sorted(years) if years else "all",
            "classes": [],
            "summary": {},
        }
        classes = []
        for key in (keys or PLATFORM_ORDER):
            self._log(eng, "info", f"读取「{self._site_name(key)}」我的学习列表…")
            await self.goto_home(eng, key)
            lst = await self.study_list(eng, key)
            if lst is None:
                self._log(eng, "warn", f"  {self._site_name(key)} 列表读取失败（未登录或会话失效）")
                continue
            n0 = len(classes)
            for item in lst:
                c = logic.norm_class(item, key)
                if c["myClassId"]:
                    classes.append(c)
            self._log(eng, "info", f"  {self._site_name(key)} 共 {len(classes) - n0} 个班级")
        matched = [c for c in classes if years is None or str(c.get("year") or "") in years]
        picked = [c for c in matched
                  if logic.class_keep(c, years=years, all_unfinished=all_unfinished)]
        self._found_classes = len(classes)
        self._matched_classes = len(matched)
        self._available_years = logic.available_years(classes)
        self._log(eng, "info", f"过滤后待处理班级：{len(picked)} 个（年度：{'全部' if not years else ','.join(sorted(years))}）")
        if classes and not matched and years is not None:
            self._log(eng, "warn", f"所选年度 {'/'.join(sorted(years))} 没有班级"
                                   f"（平台现有年度：{'/'.join(self._available_years) or '无'}）；"
                                   f"可改选「所有年度」或指定年份")
        for c in picked:
            key = c["platform"]
            self._log(eng, "info", f"拉取班级详情：{c['platform_name']} | {c['year']} | {c['className'][:34]}")
            data = await self.my_class(eng, key, c["myClassId"])
            if not data:
                self._log(eng, "warn", "  班级详情读取失败，跳过")
                continue
            detail = logic.norm_class_detail(data)
            entry = logic.plan_entry(c, detail)
            plan["classes"].append(entry)
            self._log(eng, "info", f"  视频 {entry['total_videos']} 个，待学 {entry['pending_videos']} 个，"
                                   f"待学时长 {logic.fmt_hms(entry['pending_seconds'])}")
        plan["summary"] = logic.plan_summary(plan)
        self._plan = plan
        self._total_videos = plan["summary"]["total_videos"]
        self._done_videos = sum(1 for c in plan["classes"]
                                for course in c["courses"] for v in course["videos"] if v["done"])
        self._report(eng, force=True)
        return plan

    def _report(self, eng, detail: str = "", force: bool = False):
        """上报统计卡（总视频/已完成/剩余/测试题）与进度条。"""
        total = int(self._total_videos or 0)
        done = int(min(total, self._done_videos)) if total else 0
        remaining = max(0, total - done)
        try:
            eng.report_stats(total=total, course=done, quiz=0)
        except Exception:
            pass
        if total <= 0:
            pct = 0.0
            complete = False
        else:
            complete = done >= total
            pct = 100.0 if complete else round(done / total * 100.0, 2)
        if detail:
            note = detail
        elif total:
            note = f"淄博继续教育 · 已完成 {done}/{total} 个视频"
        else:
            note = "淄博继续教育 · 正在读取班级列表…"
        sig = (pct, note, complete)
        if not force and sig == self._reported:
            return
        self._reported = sig
        try:
            eng.report_progress(pct, note, done=complete)
        except Exception:
            pass

    # ---------------- 播放 ----------------
    async def goto_learning(self, eng, key: str, my_class_id: str, tries: int = 3) -> bool:
        """进入班级学习页：先到 /my/index 让 SPA 初始化，再跳 /learning/index?myClassId=...。"""
        page = await self._ensure_page(eng, key)
        if page is None:
            return False
        for _ in range(tries):
            if self._stop(eng):
                return False
            await self.goto_home(eng, key)
            url = f"{self._site_base(key)}/learning/index?myClassId={my_class_id}"
            try:
                await page.evaluate("(u) => { location.href = u; }", url)
                for _ in range(14):
                    if self._stop(eng):
                        return False
                    await asyncio.sleep(1.0)
                    st = await page.evaluate(STATE_JS)
                    if st.get("hasPlayer") and st.get("items", 0) > 0:
                        return True
                    if "/learning/" not in (st.get("url") or "") and not st.get("hasPlayer"):
                        break
            except Exception as e:
                if "closed" in str(e).lower() or "Target" in str(e):
                    page = await self._ensure_page(eng, key, reuse=False)
                    if page is None:
                        return False
                    continue
                break
        return False

    async def _wait_manual(self, eng, reason: str) -> bool:
        """暂停并等待人工在浏览器里处理（滑块/验证/重新登录），通过日志提示；点停止则结束。"""
        self._log(eng, "warn", f"⚠ 需要人工处理：{reason}")
        self._log(eng, "warn", "  请在浏览器窗口中完成（滑块验证 / 重新登录）后，程序会自动继续；也可点「停止」结束")
        try:
            eng._set_status("等待人工处理")
        except Exception:
            pass
        t0 = time.monotonic()
        while not self._stop(eng):
            await asyncio.sleep(2.0)
            if time.monotonic() - t0 >= LOGIN_WAIT_SEC:
                self._log(eng, "error", "等待人工处理超时（30 分钟）")
                return False
        return False

    def _cur_of(self, st: dict) -> int:
        api_cur = st.get("apiCur")
        if isinstance(api_cur, (int, float)) and api_cur >= 0:
            return int(api_cur)
        return logic.parse_hms(st.get("played"))

    async def play_video(self, eng, key: str, video: dict, my_class_id: str, deadline=None) -> str:
        """最简看课：切到视频 → 播 → 只读本地时间等自然播完 → 下一个。

        不请求平台接口、不 seek、不改播放进度、不反复点播放控件；
        卡住先点一次 bp.play() 恢复（最多 MAX_PLAY_RETRY 次，不刷新），仍不动再刷新重进（最多 MAX_REFRESH 次）。
        返回 "done" / "stopped" / "manual"。
        """
        name = video.get("videoName") or ""
        target_sec = int(video.get("learnRate") or 0)
        self._log(eng, "info", f"▶ 播放：{name[:44]}（{logic.fmt_hms(video.get('watchTimeLength') or 0)}/{logic.fmt_hms(target_sec)}）")
        page = await self._ensure_page(eng, key)
        if page is None:
            return "stopped"

        async def _enter_and_pick():
            nonlocal page
            if page is None or page.is_closed():
                page = await self._ensure_page(eng, key, reuse=False)
                if page is None:
                    return False
            if not await self.goto_learning(eng, key, my_class_id):
                return False
            await page.evaluate(CLICK_ITEM_JS, {"name": name})
            await asyncio.sleep(3.0)
            return True

        # 0) 首次进入：确保页面在学习页且选中该视频
        try:
            await page.evaluate("() => document.readyState")
        except Exception:
            self._log(eng, "warn", "  标签页已失效，补页并重新进入学习页…")
            page = await self._ensure_page(eng, key, reuse=False)
            if page is None or not await self.goto_learning(eng, key, my_class_id):
                self._log(eng, "warn", "  补页后仍无法进入学习页，跳过该视频")
                return "stopped"
        clicked = await page.evaluate(CLICK_ITEM_JS, {"name": name})
        if not clicked:
            self._log(eng, "warn", "  侧栏没找到该视频行")
        await asyncio.sleep(3.0)

        # 未学完的视频：从平台记录的位置续播（不 seek、不从头重播），播放器加载后会自动定位；这里只确认位置
        if int(video.get("watchTimeLength") or 0) > 0:
            st0 = {}
            for _w in range(10):
                try:
                    st0 = await page.evaluate(STATE_JS)
                except Exception:
                    st0 = {}
                if st0.get("hasPlayer") and isinstance(st0.get("apiCur"), (int, float)):
                    break
                await asyncio.sleep(1.5)
            self._log(eng, "info", f"  续播（平台记录 {logic.fmt_hms(video['watchTimeLength'])}，"
                                   f"当前位置 {logic.fmt_hms(st0.get('apiCur'))}）")

        # 1) 若当前是暂停态，点一次播放（只点一次，不反复）
        try:
            st = await page.evaluate(STATE_JS)
            if st.get("apiPaused") is True:
                r = await page.evaluate(FORCE_PLAY_JS)
                self._log(eng, "info", f"  点一次播放：{r}")
                await asyncio.sleep(2.0)
        except Exception:
            pass

        # 2) 只读时间循环
        last_log = 0.0
        last_cur = -1
        last_dur = None
        stalled = 0
        refresh_count = 0
        play_retry = 0
        while True:
            if not await self._sleep(eng, POLL_SEC):
                return "stopped"
            if deadline is not None and time.monotonic() >= deadline:
                self._log(eng, "warn", "  达到本次时长上限，停止当前视频（进度已由平台记录）")
                return "stopped"
            try:
                st = await page.evaluate(STATE_JS)
            except Exception as e:
                self._log(eng, "warn", f"  读取页面失败（{type(e).__name__}），补页重进…")
                page = await self._ensure_page(eng, key, reuse=False)
                if page is not None and await self.goto_learning(eng, key, my_class_id):
                    await page.evaluate(CLICK_ITEM_JS, {"name": name})
                    await asyncio.sleep(3.0)
                    last_cur = -1
                    last_dur = None
                    stalled = 0
                    play_retry = 0
                    continue
                return "stopped"

            cur_t = self._cur_of(st)
            total_t = logic.parse_hms(st.get("total"))
            dur = total_t if total_t > 0 else target_sec

            # 平台在播完一个视频后会自动播下一个（时长会变）：检测到时长变化说明上一个已播完
            if last_dur is None:
                last_dur = dur
            elif dur > 0 and abs(dur - last_dur) > 5:
                self._log(eng, "success", f"✔ 已播完：{name[:40]}（平台已自动切到下一个视频，"
                                          f"时长 {logic.fmt_hms(last_dur)} → {logic.fmt_hms(dur)}）")
                await self._sleep(eng, 3.0)
                return "done"

            if st.get("verify"):
                self._log(eng, "warn", "检测到滑块/验证弹窗")
                if not await self._wait_manual(eng, "页面出现滑块/验证，请人工完成"):
                    return "stopped"
                return "manual"
            if st.get("loginLost"):
                self._log(eng, "warn", "检测到登录失效提示")
                if not await self._wait_manual(eng, "登录认证过期，请在浏览器重新登录"):
                    return "stopped"
                if not await self.is_logged_in(eng, key):
                    self._log(eng, "warn", "仍未登录，停止")
                    return "stopped"
                continue

            now = time.monotonic()
            if now - last_log >= 60:
                last_log = now
                self._log(eng, "info", f"  播放中 {logic.fmt_hms(max(0, cur_t))} / {logic.fmt_hms(dur)}")
                if dur > 0 and cur_t >= 0:
                    sub = max(0.0, min(1.0, cur_t / dur))
                    self._report(eng, f"淄博继续教育 · 播放中 {name[:22]}（{int(sub * 100)}%）")
            if dur > 0 and cur_t >= dur - 2:
                self._log(eng, "success", f"✔ 已播完：{name[:40]}（{logic.fmt_hms(cur_t)}/{logic.fmt_hms(dur)}）")
                await self._sleep(eng, END_WAIT_SEC)
                return "done"

            if cur_t != last_cur:
                stalled = 0
                last_cur = cur_t
                play_retry = 0
            else:
                stalled += 1
                # 特例：停在 0 秒且播放器没在播（刷新后没自动播）→ 直接点一次 play()，不刷新
                if cur_t <= 0 and st.get("apiPaused") is not False and play_retry < MAX_PLAY_RETRY:
                    play_retry += 1
                    try:
                        r = await page.evaluate(FORCE_PLAY_JS)
                    except Exception:
                        r = "eval-error"
                    self._log(eng, "info", f"  停在 0s 且未在播，点一次播放（{play_retry}/{MAX_PLAY_RETRY}）：{r}")
                    stalled = 0
                    continue
                if stalled >= STALL_TICKS:      # 约 2 分钟没动 → 卡住
                    # 先试「点一次 play()」：实测卡住时 paused 可能是 false 但时间不走，
                    # 调一次 bp.play() 就能恢复推进（比刷新快，也不打断播放）。
                    if play_retry < MAX_PLAY_RETRY:
                        play_retry += 1
                        try:
                            r = await page.evaluate(FORCE_PLAY_JS)
                        except Exception:
                            r = "eval-error"
                        self._log(eng, "warn", f"  时间 {cur_t}s 未推进（paused={st.get('apiPaused')} "
                                               f"tip={str(st.get('tip', ''))[:8]!r}），"
                                               f"点一次播放（{play_retry}/{MAX_PLAY_RETRY}）：{r}")
                        stalled = 0
                        continue
                    self._log(eng, "warn", f"  卡住现场：url={str(st.get('url', ''))[:70]} "
                                           f"hasPlayer={st.get('hasPlayer')} paused={st.get('apiPaused')} "
                                           f"cur={st.get('apiCur')} dur={st.get('apiDur')} "
                                           f"tip={str(st.get('tip', ''))[:20]!r}")
                    refresh_count += 1
                    if refresh_count > MAX_REFRESH:
                        self._log(eng, "warn", f"  连续 {MAX_REFRESH} 次刷新仍未推进，跳过该视频")
                        return "stopped"
                    self._log(eng, "warn", f"  时间 {cur_t}s 约 2 分钟未推进，刷新页面重进（第 {refresh_count} 次）")
                    ok = await _enter_and_pick()
                    if ok:
                        # 刷新后播放器需要时间加载：等 hasPlayer 且 apiCur 有效（最多 20s）
                        st2 = {}
                        for _w in range(10):
                            await asyncio.sleep(2.0)
                            try:
                                st2 = await page.evaluate(STATE_JS)
                            except Exception:
                                st2 = {}
                                break
                            if (st2.get("hasPlayer") and isinstance(st2.get("apiCur"), (int, float))
                                    and st2.get("apiCur") >= 0):
                                break
                        cur2 = st2.get("apiCur")
                        # 刷新后若暂停，或停在 0（播放器刚加载完没自动播），点一次 play()
                        if st2.get("apiPaused") is True or (isinstance(cur2, (int, float)) and cur2 <= 0):
                            try:
                                r = await page.evaluate(FORCE_PLAY_JS)
                                self._log(eng, "info", f"    刷新后恢复播放：{r}")
                            except Exception:
                                pass
                        self._log(eng, "info", f"    刷新续播就绪（cur={st2.get('apiCur')}）")
                    else:
                        self._log(eng, "warn", "    刷新重进失败")
                    stalled = 0
                    last_cur = -1
                    play_retry = 0

    async def run_playback(self, eng, plan: dict, deadline=None) -> dict:
        """按计划逐班逐视频播放；返回统计。"""
        stats = {"done": 0, "stopped": 0, "manual": 0, "skipped": 0}
        self._state = logic.load_state()
        stop_all = False
        for c in plan.get("classes") or []:
            if stop_all or self._stop(eng):
                break
            key = c["platform"]
            self._log(eng, "info", "=" * 62)
            self._log(eng, "info", f"进入班级：{c['platform_name']} | {c['year']} | {c['className']}")
            if not await self.goto_learning(eng, key, c["myClassId"]):
                self._log(eng, "warn", "  学习页打开失败（可能被重定向），跳过该班级")
                continue
            for course in c.get("courses") or []:
                for v in course.get("videos") or []:
                    if not v.get("pending"):
                        continue
                    if self._stop(eng):
                        stop_all = True
                        break
                    if deadline is not None and time.monotonic() >= deadline:
                        self._log(eng, "warn", "达到本次时长上限，停止")
                        stop_all = True
                        break
                    vid = str(v.get("videoId") or "")
                    if vid and logic.state_should_skip(self._state, vid):
                        fails = (self._state.get("videos", {}).get(vid) or {}).get("fails")
                        self._log(eng, "warn", f"  跳过（该视频已失败 {fails} 次）：{(v.get('videoName') or '')[:36]}")
                        stats["skipped"] += 1
                        continue
                    res = await self.play_video(eng, key, v, c["myClassId"], deadline=deadline)
                    stats[res] = stats.get(res, 0) + 1
                    if res == "done":
                        self._done_videos += 1
                        if vid:
                            logic.state_mark_done(self._state, vid, v.get("videoName") or "")
                            logic.save_state(self._state)
                        self._report(eng, force=True)
                    elif res in ("stopped", "manual"):
                        if vid:
                            logic.state_mark_fail(self._state, vid, v.get("videoName") or "")
                            logic.save_state(self._state)
                    if res == "stopped":
                        # 单个视频卡死/跳过不终止整个任务：继续下一个视频
                        self._log(eng, "warn", f"  跳过该视频（stopped）：{(v.get('videoName') or '')[:36]}")
                        continue
                    if res == "manual":
                        # 人工处理完成后重新进学习页再继续
                        if not await self.goto_learning(eng, key, c["myClassId"]):
                            stop_all = True
                            break
                if stop_all:
                    break
            # 班级复查（重新拉详情核对完成数）
            data = await self.my_class(eng, key, c["myClassId"])
            if data:
                detail = logic.norm_class_detail(data)
                vids = logic.all_videos(detail)
                done_n = sum(1 for x in vids if x["done"])
                self._log(eng, "info", f"班级复查：已完成 {done_n}/{len(vids)} 个视频，进度 {detail['studySpeed']:.2f}%")
            if stop_all:
                break
        return stats

    # ---------------- 主入口 ----------------
    async def run(self, eng):
        """逐站流程：公需课 登录→扫描→播放→复查，然后专业课 登录→扫描→播放→复查。
        两站共用同一个标签（goto_home 切换），统计累计合并（scan 会重置 _total_videos/_done_videos）。"""
        page = await eng._current_page()
        if page is None:
            return "error"
        try:
            self._log(eng, "info", "已识别为淄博继续教育平台（yxlearning），启用专用学习流程")
            self._log(eng, "info", "规则：先公需课（sdzb-gxk）后专业课（sdzb-zyk），两站共用同一个标签页；"
                                   "1.0× 原速静音；播放期间只读播放器时间，不 seek、不请求接口；滑块/登录失效暂停等人工")
            max_hours = 0.0
            try:
                max_hours = float(getattr(eng.settings, "get", lambda *_: 0)("sdzb_max_hours") or 0)
            except Exception:
                max_hours = 0.0
            deadline = time.monotonic() + max_hours * 3600 if max_hours > 0 else None

            all_plan = {"classes": []}
            any_logged = False
            any_matched = False
            for key in PLATFORM_ORDER:
                if self._stop(eng):
                    self._mark_paused(eng)
                    return "stopped"
                if deadline is not None and time.monotonic() >= deadline:
                    self._log(eng, "warn", "达到本次时长上限，停止")
                    break
                # 1) 本站登录（先 goto_home 再判定，未登录等人工）
                ok = await self._wait_login(eng, key)
                if not ok:
                    if self._stop(eng):
                        self._mark_paused(eng)
                        return "stopped"
                    if any_logged:
                        self._log(eng, "warn", f"【{self._site_name(key)}】未登录，本次只学已登录的平台")
                    else:
                        self._log(eng, "warn", f"【{self._site_name(key)}】未登录，跳过该站")
                    continue
                any_logged = True
                # 2) 扫描本站（scan 会重置 _total_videos/_done_videos：先记旧值，扫完累计合并）
                try:
                    eng._set_status(f"扫描{self._site_name(key)}班级与视频…")
                except Exception:
                    pass
                prev_total = int(self._total_videos or 0)
                prev_done = int(self._done_videos or 0)
                plan_k = await self.scan(eng, keys=[key])
                self._total_videos = prev_total + int(self._total_videos or 0)
                self._done_videos = prev_done + int(self._done_videos or 0)
                self._report(eng, force=True)
                if self._matched_classes:
                    any_matched = True
                all_plan["classes"].extend(plan_k.get("classes") or [])
                s = plan_k.get("summary") or {}
                self._log(eng, "info", f"【{self._site_name(key)}】待学总时长：{logic.fmt_hms(s.get('pending_seconds') or 0)}"
                                       f"（{s.get('pending_videos') or 0} 个视频 / {s.get('classes') or 0} 个班级）")
                if not plan_k.get("classes"):
                    # 区分「平台没有班级 / 所选年度没有班级 / 班级都已通过」：前两种不能误报「全部已完成」
                    if not self._found_classes:
                        self._log(eng, "warn", f"【{self._site_name(key)}】没有读到任何班级（请确认该站已登录，或稍后重试）")
                        continue
                    if not self._matched_classes:
                        self._log(eng, "warn", f"所选年度没有班级（平台现有年度：{'/'.join(self._available_years) or '无'}）；"
                                               f"请在界面把「学习年度」改为「所有年度（全学）」或指定年份后重试")
                        continue
                    self._log(eng, "info", f"【{self._site_name(key)}】没有待处理班级（已通过或已学完）")
                    continue
                if not s.get("pending_videos"):
                    self._log(eng, "success", f"【{self._site_name(key)}】没有待学视频，继续下一个平台")
                    continue
                # 3) 播放本站
                try:
                    eng._set_status(f"学习中（{self._site_name(key)}）")
                except Exception:
                    pass
                stats = await self.run_playback(eng, plan_k, deadline=deadline)
                self._log(eng, "info", f"【{self._site_name(key)}】本次播放统计：{stats}")
                # 4) 复查本站
                await self._recheck(eng, plan_k)
                if self._stop(eng):
                    self._mark_paused(eng)
                    return "stopped"
                if deadline is not None and time.monotonic() >= deadline:
                    self._log(eng, "warn", "达到本次时长上限，停止")
                    break

            if not any_logged:
                return "error"
            if self._stop(eng):
                self._mark_paused(eng)
                return "stopped"
            # 5) 合并判定结果（两站累计）
            total = int(self._total_videos or 0)
            done = int(self._done_videos or 0)
            if total and done >= total:
                await eng._finish_completed()
                return "completed"
            # 本次已完成但平台尚未记满的视频：复核一次平台记录（counted = 本次 done + 平台已 done）
            # 仍以平台状态为准，不把「页面显示播完」当作完成
            counted = 0
            try:
                for c in all_plan.get("classes") or []:
                    data = await self.my_class(eng, c["platform"], c["myClassId"])
                    if data:
                        vids = logic.all_videos(logic.norm_class_detail(data))
                        counted += sum(1 for x in vids if x["done"])
            except Exception:
                counted = 0
            if total and counted >= total:
                self._log(eng, "success", f"平台记录已确认全部完成（{counted}/{total} 个视频）")
                await eng._finish_completed()
                return "completed"
            if total <= 0:
                if any_matched:
                    # 所选年度有班级但全部已通过/已学完：才算全部完成
                    self._log(eng, "success", "没有待学视频，全部已完成")
                    await eng._finish_completed()
                    return "completed"
                # 没扫到任何班级（原因上面已提示）：不误报「全部已完成」
                self._mark_paused(eng)
                return "stopped"
            self._log(eng, "warn", f"还有 {max(0, total - counted)} 个视频未学完，进度已保存，下次接着学")
            self._mark_paused(eng)
            return "stopped"
        except Exception as e:
            self._log(eng, "error", f"淄博继续教育运行异常：{type(e).__name__}: {e}")
            try:
                eng.store.set_status("error")
            except Exception:
                pass
            return "error"

    def _mark_paused(self, eng):
        try:
            eng.store.set_status("paused")
        except Exception:
            pass

    async def _recheck(self, eng, plan: dict):
        """结束后重新拉接口核对进度变化。"""
        try:
            self._log(eng, "info", "学习结束，复查平台进度…")
            for c in plan.get("classes") or []:
                key = c["platform"]
                lst = await self.study_list(eng, key)
                new_speed = None
                if lst:
                    for it in lst:
                        if str(it.get("myClassId") or "") == c["myClassId"]:
                            new_speed = logic.norm_class(it, key)["studySpeed"]
                            break
                data = await self.my_class(eng, key, c["myClassId"])
                done_n = total_n = 0
                if data:
                    vids = logic.all_videos(logic.norm_class_detail(data))
                    done_n = sum(1 for x in vids if x["done"])
                    total_n = len(vids)
                self._log(eng, "info", f"  {c['platform_name']} | {c['className'][:30]}")
                self._log(eng, "info", f"    进度：{c['studySpeed']:.2f}% → "
                                       f"{new_speed if new_speed is not None else '?'}% | "
                                       f"已完成视频：{c['total_videos'] - c['pending_videos']} → {done_n}/{total_n}")
        except Exception:
            pass


def make_site(url: str = "", rules: dict = None) -> SdzbSite:
    return SdzbSite(url, rules)

# -*- coding: utf-8 -*-
"""通用专题解析：从培训主页网址自动发现专题、模块、课程与视频资源（换年/换网址无需改代码）。

流程：
1. 从网址解析专题短名 short_name（如 https://basic.smartedu.cn/training/2026jjsqpx → 2026jjsqpx）；
2. 拉取平台公开静态数据（CDN s-file-1 / s-file-2.ykt.cbern.com.cn，无需登录）：
   - /teach/api_static/trains/{short_name}.json                     专题信息 + 阶段列表
   - /teach/api_static/trains/{short_name}/train_courses.json       课程列表（含各课程学时上限）
   - /teach/s_course/v2/business_courses/{course_id}/course_relative_infos/zh-CN.json
        → library_id、course_detail.activity_set_id
   - /teach/s_course/v2/activity_sets/{activity_set_id}/fulls.json 课程活动树（视频清单）
3. 组装成与 core/seed_data.json 相同结构的字典，缓存到 数据/cache/meta_{short_name}.json（12 小时有效）；
   联网失败时优先用旧缓存兜底；当年内置种子（short_name 相同且无缓存）可直接离线使用。
"""
import json
import os
import re
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from . import paths
from .meta import Meta, load_meta, meta_from_dict, ti_from

SFILE_HOSTS = ("https://s-file-1.ykt.cbern.com.cn", "https://s-file-2.ykt.cbern.com.cn")
CACHE_TTL = 6 * 3600

# 适配新一年：若平台改了专题短名的命名规律，只需在这里补充模式（{year} 会被替换为年份）
# 其余逻辑全部从短名对应的静态数据自动推导，无需改代码。
SHORT_NAME_PATTERNS = ("{year}jjsqpx",)
TRAIN_URL_TMPL = "https://basic.smartedu.cn/training/{short}"

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


class DiscoverError(RuntimeError):
    """专题解析/联网获取失败。"""


# ============================================================
# 网址解析
# ============================================================
def parse_train_url(url: str):
    """返回 (规范化专题网址, short_name)。无法识别时抛 DiscoverError。"""
    u = (url or "").strip()
    if not u:
        raise DiscoverError("未填写专题网址")
    if not re.match(r"^https?://", u, re.I):
        u = "https://" + u
    m = re.search(r"/training/([A-Za-z0-9_\-]+)", u)
    if not m:
        raise DiscoverError("专题网址格式不正确：应形如 https://basic.smartedu.cn/training/xxxx（网址路径中找不到专题短名）")
    short = m.group(1)
    return u[: m.end()], short


def pending_meta(train_url: str) -> Meta:
    """占位 Meta（未解析出专题信息前用于界面显示）。"""
    try:
        url, short = parse_train_url(train_url)
    except DiscoverError:
        url, short = (train_url or "").strip(), ""
    return Meta(train_id="", train_title="", train_url=url, short_name=short, library_id="",
                total_cap=0.0, period_conversion_ratio=2700.0, modules=[])


# ============================================================
# 网络请求
# ============================================================
def _http_get(path_suffix: str, timeout: float = 20.0, retries: int = 2) -> bytes:
    """{host}{path_suffix}：依次尝试 s-file-1 / s-file-2，各重试 retries 次。"""
    last = None
    for host in SFILE_HOSTS:
        u = host + path_suffix
        for _ in range(max(1, retries)):
            try:
                req = urllib.request.Request(u, headers={"User-Agent": _UA})
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    return r.read()
            except Exception as e:  # noqa: BLE001
                last = e
                if retries > 1:
                    time.sleep(0.3)
    raise DiscoverError(f"请求平台数据失败：{last}")


def _get_json(path_suffix: str):
    raw = _http_get(path_suffix)
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception as e:  # noqa: BLE001
        raise DiscoverError(f"平台返回数据无法解析：{e}") from e


# ============================================================
# 元数据组装（纯函数，便于测试）
# ============================================================
def _num(v, default: float) -> float:
    if v is None or isinstance(v, bool):
        return default
    try:
        return float(v)
    except Exception:  # noqa: BLE001
        return default


def _video_duration(ve: dict) -> float:
    """study_time 缺失时从 video_extend.files 里取最大时长兜底。"""
    best = 0.0
    for f in (ve or {}).get("files") or []:
        if isinstance(f, dict):
            best = max(best, _num(f.get("duration"), 0.0))
    return best


def _active_courses(train_info: dict, courses) -> list:
    """过滤停用课程（status=0）与 train_id 不匹配的课程；未知状态默认保留。"""
    train_id = str(((train_info or {}).get("train") or {}).get("id") or "")
    out = []
    for c in courses or []:
        if not isinstance(c, dict) or not c.get("course_id"):
            continue
        st = c.get("status")
        if st in (0, "0", False, "false", "False"):
            continue
        if train_id and c.get("train_id") and str(c.get("train_id")) != train_id:
            continue
        out.append(c)
    return out


def build_meta_dict(train_url: str, short_name: str, train_info: dict, courses: list, rels: dict) -> dict:
    """把平台静态数据组装成与 seed_data.json 相同结构的字典。

    rels: {course_id: (library_id, fulls_dict_or_None)}
    """
    train = (train_info or {}).get("train") or {}
    ratio = _num(train.get("period_conversion_ratio"), 2700.0) or 2700.0
    if ratio <= 0:
        ratio = 2700.0
    train_id = str(train.get("id") or "")
    train_title = str(train.get("title") or "")

    phases = [p for p in ((train_info or {}).get("train_phase_list") or [])
              if isinstance(p, dict) and p.get("id")]
    phases.sort(key=lambda p: _num(p.get("sort_number"), 0.0))

    courses = _active_courses(train_info, courses)

    lib_default = ""
    for c in courses:
        lib = (rels.get(str(c["course_id"])) or ("", None))[0]
        if lib:
            lib_default = lib
            break

    def course_entry(c: dict) -> dict:
        cid = str(c["course_id"])
        lib = (rels.get(cid) or ("", None))[0]
        mp = c.get("max_period")
        entry = {
            "id": cid,
            "title": str(c.get("title") or ""),
            "ti": float(ti_from(c, ratio)),
            "max_period": mp,
            "lib_id": lib or lib_default,
        }
        if c.get("period") is not None:
            entry["period"] = _num(c.get("period"), 0.0)
        return entry

    def collect_resources(cid: str, sub_title):
        full = (rels.get(cid) or ("", None))[1] or {}
        out = []

        def walk(nodes):
            if not isinstance(nodes, list):
                return
            for n in nodes:
                if not isinstance(n, dict):
                    continue
                if n.get("node_type") == "activity":
                    rel = n.get("relations") if isinstance(n.get("relations"), dict) else {}
                    act = rel.get("activity") or {}
                    for ar in act.get("activity_resources") or []:
                        if not isinstance(ar, dict):
                            continue
                        if str(ar.get("resource_type") or "") != "video":
                            continue
                        rid = str(ar.get("resource_id") or "")
                        if not rid:
                            continue
                        ve = ar.get("video_extend") or {}
                        secs = _num(ar.get("study_time"), 0.0) or _video_duration(ve)
                        title = str(ve.get("title") or act.get("name") or n.get("node_name") or "未命名视频")
                        item = {
                            "resource_id": rid,
                            "title": title,
                            "seconds": int(round(secs)),
                            "course_id": cid,
                            "order": len(out) + 1,
                        }
                        if sub_title:
                            item["sub_title"] = sub_title
                        out.append(item)
                walk(n.get("child_nodes"))

        walk(full.get("nodes"))
        return out

    modules = []
    phase_ids = {str(p["id"]) for p in phases}
    # 独立课程模块（无 phase_id 的课程）
    for c in courses:
        pid = c.get("phase_id")
        if pid and str(pid) in phase_ids:
            continue
        ce = course_entry(c)
        modules.append({
            "key": f"course:{ce['id']}",
            "title": ce["title"],
            "kind": "course",
            "cap": ce["ti"],
            "sort": c.get("sort_number"),
            "courses": [ce],
            "resources": collect_resources(ce["id"], None),
        })
    # 阶段模块（多门子课程合并计学时）
    for p in phases:
        pid = str(p["id"])
        subs = [c for c in courses if c.get("phase_id") and str(c.get("phase_id")) == pid]
        ce_list = [course_entry(c) for c in subs]
        cap = _num(p.get("period_hour_limit"), -1.0)
        if cap < 0:
            cap = _num(p.get("total_period_hour"), 0.0)
        if cap <= 0:
            cap = _num(p.get("period_limit"), 0.0) / ratio
        resources = []
        for ce in ce_list:
            resources.extend(collect_resources(ce["id"], ce["title"]))
        modules.append({
            "key": f"phase:{pid}",
            "title": str(p.get("title") or ""),
            "kind": "phase",
            "cap": float(cap or 0.0),
            "sort": p.get("sort_number"),
            "courses": ce_list,
            "resources": resources,
        })

    max_period = _num(train.get("max_period"), -1.0)
    total_cap = max_period if max_period >= 0 else sum(m["cap"] for m in modules)
    return {
        "train_id": train_id,
        "train_title": train_title,
        "train_url": train_url,
        "short_name": short_name,
        "library_id": lib_default,
        "total_cap": float(total_cap),
        "period_conversion_ratio": ratio,
        "generated_from": f"discover:{short_name}",
        "fetched_at": time.time(),
        "modules": modules,
    }


# ============================================================
# 缓存
# ============================================================
def _cache_path(short: str):
    safe = re.sub(r"[^A-Za-z0-9_\-]", "_", short or "unknown")
    return paths.cache_dir() / f"meta_{safe}.json"


def _read_cache(short: str, max_age=None):
    try:
        p = _cache_path(short)
    except Exception:  # noqa: BLE001
        return None
    if not p.exists():
        return None
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(raw, dict) or not raw.get("modules"):
        return None
    if raw.get("short_name") != short:
        return None
    if max_age is not None and time.time() - _num(raw.get("fetched_at"), 0.0) > max_age:
        return None
    try:
        # 结构校验：缺字段/解析不出 Meta 的缓存视为损坏（按未命中处理，联网重取/用种子兜底），
        # 不能带着缺视频的坏清单继续用（否则会漏学视频）。
        for m in raw.get("modules") or []:
            if not isinstance(m, dict):
                return None
            for c in m.get("courses") or []:
                if not isinstance(c, dict) or not str(c.get("id") or "").strip():
                    return None
            for r in m.get("resources") or []:
                if not isinstance(r, dict) or not str(r.get("resource_id") or "").strip():
                    return None
        meta_from_dict(raw)
    except Exception:  # noqa: BLE001
        return None
    return raw


def _seed_meta(short: str):
    try:
        seed = load_meta()
    except Exception:  # noqa: BLE001
        return None
    if seed.short_name == short:
        return seed
    return None


def load_cached_meta(train_url: str):
    """不联网：缓存或当年内置种子可用时返回 Meta，否则返回 None。"""
    try:
        _url, short = parse_train_url(train_url)
        raw = _read_cache(short)
        if raw is not None:
            return meta_from_dict(raw)
        return _seed_meta(short)
    except Exception:  # noqa: BLE001
        return None


# ============================================================
# 最新专题探测（按年度命名规律，无需任何写死的专题 ID）
# ============================================================
def candidate_short_names(today=None) -> list:
    """按年度生成候选专题短名：当年优先，其次前一年、后一年、前两年、后两年。"""
    y = (today or time.localtime()).tm_year if today is None else today.year
    out = []
    for yy in (y, y - 1, y + 1, y - 2, y + 2):
        for pat in SHORT_NAME_PATTERNS:
            short = pat.format(year=yy)
            if short not in out:
                out.append(short)
    return out


def probe_training(short: str, timeout: float = 4.0):
    """探测某个短名对应的专题是否存在：存在返回 train_info 字典，否则返回 None。"""
    try:
        raw = _http_get(f"/teach/api_static/trains/{short}.json", timeout=timeout, retries=1)
        info = json.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(info, dict) or not isinstance(info.get("train"), dict):
        return None
    if not info["train"].get("id"):
        return None
    return info


def find_latest_training(log=None, today=None):
    """自动探测当前可用的暑期研修专题。

    返回 (专题网址, short_name, train_info) 或 None；按候选顺序取第一个存在的。
    """
    log = log or (lambda lv, m: None)
    for short in candidate_short_names(today):
        log("info", f"正在探测专题：{short} …")
        info = probe_training(short)
        if not info:
            continue
        title = str((info.get("train") or {}).get("title") or "")
        log("info", f"探测到可用专题：{title or short}（短名 {short}）")
        return TRAIN_URL_TMPL.format(short=short), short, info
    log("warn", f"未探测到可用专题（已尝试：{'、'.join(candidate_short_names(today))}）")
    return None


# ============================================================
# 联网解析
# ============================================================
def _fetch_raw(url: str, short: str, log=None, info=None) -> dict:
    log = log or (lambda lv, m: None)
    if info is None:
        info = _get_json(f"/teach/api_static/trains/{short}.json")
    if not isinstance(info, dict) or not info.get("train"):
        raise DiscoverError("平台未返回该专题的信息，请确认专题网址是否正确")
    courses_raw = _get_json(f"/teach/api_static/trains/{short}/train_courses.json")
    if not isinstance(courses_raw, list):
        raise DiscoverError("平台未返回该专题的课程列表")

    active = _active_courses(info, courses_raw)
    if not active:
        raise DiscoverError("平台返回的课程列表为空（专题可能尚未开放或数据异常），请稍后重试")
    log("info", f"专题「{info['train'].get('title') or short}」共 {len(active)} 门课程，正在获取课程与视频清单…")

    seed = _seed_meta(short)
    fallback_lib = seed.library_id if seed is not None else ""

    def fetch_one(c):
        cid = str(c["course_id"])
        lib = fallback_lib or ""
        aid = ""
        # 单门课程/单个活动集失败不拖垮整个专题：记录警告，该课程视频清单为空，其余照常
        try:
            rel = _get_json(f"/teach/s_course/v2/business_courses/{cid}/course_relative_infos/zh-CN.json")
            rel = rel if isinstance(rel, dict) else {}
            lib = str(rel.get("library_id") or lib)
            aid = str(((rel.get("course_detail") or {}).get("activity_set_id")) or "")
        except Exception as e:  # noqa: BLE001
            log("warn", f"课程「{str(c.get('title') or cid)[:20]}」的课程信息获取失败（{e}），跳过其视频清单")
        full = None
        if aid:
            try:
                full = _get_json(f"/teach/s_course/v2/activity_sets/{aid}/fulls.json")
                if not isinstance(full, dict):
                    full = None
            except Exception as e:  # noqa: BLE001
                log("warn", f"课程「{str(c.get('title') or cid)[:20]}」的视频清单获取失败（{e}）")
        return cid, lib, full

    rels = {}
    if active:
        with ThreadPoolExecutor(max_workers=6) as ex:
            for cid, lib, full in ex.map(fetch_one, active):
                rels[cid] = (lib, full)
    raw = build_meta_dict(url, short, info, active, rels)
    if not any(m.get("resources") for m in raw.get("modules") or []):
        raise DiscoverError("未能获取到任何视频资源（平台数据结构可能调整或网络异常），请稍后重试")
    return raw


def _save_cache(short: str, raw: dict) -> None:
    """原子写缓存（先写同目录临时文件再替换），避免断电/被杀进程时留下半截 JSON。"""
    tmp = None
    try:
        target = _cache_path(short)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.{os.getpid()}.{time.time_ns()}.tmp")
        tmp.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, target)
        tmp = None
    except Exception:  # noqa: BLE001
        pass
    finally:
        if tmp is not None:
            try:
                tmp.unlink()
            except OSError:
                pass


def resolve_meta(train_url: str, force: bool = False, log=None, auto_switch: bool = True) -> Meta:
    """解析专题网址得到 Meta。

    顺序：新鲜缓存 → 当年内置种子（仅当无缓存）→ 联网获取 → 过期缓存兜底
    → 自动探测并切换到最新年度专题（auto_switch=True 时，用于旧网址失效的跨年场景）。
    """
    log = log or (lambda lv, m: None)
    url, short = parse_train_url(train_url)
    if not force:
        raw = _read_cache(short, max_age=CACHE_TTL)
        if raw is not None:
            return meta_from_dict(raw)
        if not _cache_path(short).exists():
            seed = _seed_meta(short)
            if seed is not None:
                return seed
    stale = _read_cache(short)
    try:
        raw = _fetch_raw(url, short, log=log)
    except Exception as e:  # noqa: BLE001
        if stale is not None:
            log("warn", f"更新专题数据失败（{e}），继续使用本地缓存数据")
            m = meta_from_dict(stale)
            if not m.train_url or m.train_url != url:
                # 缓存里记录的是旧网址；保留原缓存内容，仅修正运行网址
                m.train_url = url
            return m
        if auto_switch:
            # 旧网址失效（例如平台已下线往年专题）：按年度规律探测最新专题并自动切换
            try:
                alt = find_latest_training(log=log)
            except Exception:  # noqa: BLE001
                alt = None
            if alt is not None:
                alt_url, alt_short, alt_info = alt
                if alt_short != short or alt_url != url:
                    try:
                        log("warn", f"当前专题地址不可用（{e}），已自动切换到最新探测到的专题：{alt_url}")
                        raw = _fetch_raw(alt_url, alt_short, log=log, info=alt_info)
                        _save_cache(alt_short, raw)
                        return meta_from_dict(raw)
                    except Exception as e2:  # noqa: BLE001
                        log("warn", f"自动切换专题失败：{e2}")
        if isinstance(e, DiscoverError):
            raise
        raise DiscoverError(str(e)) from e
    _save_cache(short, raw)
    return meta_from_dict(raw)

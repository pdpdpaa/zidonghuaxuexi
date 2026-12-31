# -*- coding: utf-8 -*-
"""软件配置读写（数据/config.json）。

统一工具含五个独立模块（界面「使用模块」下拉选择）：
- ylxue     公需课 / 专业课（昌邑 wfgyxx、坊子 fzqwdx 等 ylxue 插件平台）
- qlteacher 教师教育网（yxjc.qlteacher.com）
- smartedu  暑期研修（国家中小学智慧教育平台 basic.smartedu.cn/training/...）
- dangjian  灯塔党建（灯塔-党建在线 dtdjzx.gov.cn 在线班级）
- sdzb      淄博继续教育（yxlearning 平台：公需课 sdzb-gxk / 专业课 sdzb-zyk）
界面已精简：不保存账号密码，不提供倍速 / 题库 / AI 等无效选项。
"""
import json
import math
import re
from pathlib import Path

from . import paths

DEFAULT_COURSE_URL = "http://www.wfgyxx.cn/"   # 默认：昌邑继续教育平台（公需课/专业课模块）
DEFAULT_QLTEACHER_URL = "https://yxjc.qlteacher.com/project/cz2026/lesson/learn"
DEFAULT_SMARTEDU_URL = "https://basic.smartedu.cn/training/2026jjsqpx"
DEFAULT_DANGJIAN_URL = "https://dywlxy.dtdjzx.gov.cn/online-class/class-detail?id=3827054082162431247"
DEFAULT_SDZB_URL = "https://sdzb-gxk.yxlearning.com/"

# (模块键, 界面显示名)；顺序即下拉顺序
MODULES = [
    ("ylxue", "公需课 / 专业课（昌邑、坊子等）"),
    ("qlteacher", "教师教育网（qlteacher）"),
    ("smartedu", "暑期研修（国家中小学智慧教育平台）"),
    ("dangjian", "灯塔党建（灯塔-党建在线）"),
    ("sdzb", "淄博继续教育（公需课 / 专业课）"),
]
MODULE_DEFAULT_URL = {
    "ylxue": DEFAULT_COURSE_URL,
    "qlteacher": DEFAULT_QLTEACHER_URL,
    "smartedu": DEFAULT_SMARTEDU_URL,
    "dangjian": DEFAULT_DANGJIAN_URL,
    "sdzb": DEFAULT_SDZB_URL,
}


def module_keys():
    return [k for k, _ in MODULES]


def module_choices():
    return [label for _, label in MODULES]


def module_label(key):
    for k, label in MODULES:
        if k == key:
            return label
    return MODULES[0][1]


def module_key_from_label(label):
    for k, lab in MODULES:
        if lab == label:
            return k
    return MODULES[0][0]


def module_default_url(key):
    return MODULE_DEFAULT_URL.get(key, DEFAULT_COURSE_URL)


DEFAULT_SETTINGS = {
    "module": "ylxue",               # 使用模块：ylxue / qlteacher / smartedu / dangjian / sdzb
    "url_ylxue": DEFAULT_COURSE_URL,
    "url_qlteacher": DEFAULT_QLTEACHER_URL,
    "url_smartedu": DEFAULT_SMARTEDU_URL,
    "url_dangjian": DEFAULT_DANGJIAN_URL,
    "url_sdzb": DEFAULT_SDZB_URL,
    "sdzb_year": "auto",             # 淄博继续教育年度：auto=系统年份（默认）/ 2026 / 2026,2025 / all=所有年度
    "url_history": {},                  # 各模块用过的网址（下拉历史）：{模块: [网址, ...]}，最新在前
    "custom_sites": {},                 # 自己添加的常用网站（下拉里自己加）：{模块: [{"name": 名称, "url": 网址}]}
    "site_overrides": {},               # 修改内置常用平台（昌邑/坊子等）后的覆盖：{模块: [{"original": 原网址, "name": 新名, "url": 新网址}]}
    "site_hidden": {},                  # 隐藏/删除的内置常用平台（原始网址）：{模块: [网址, ...]}；可一键恢复默认
    "course_url": DEFAULT_COURSE_URL,   # 当前模块正在使用的网址（内部同步）
    "browser": "自动选择",          # 内部固定自动选择系统 Edge / Chrome
    "login_mode": "手动登录（推荐·最通用）",  # 固定手动登录
    "playback_rate": 1.0,           # 固定 1× 原速（ylxue 平台锁倍速）
    "mute": True,                   # 静音播放
    "auto_quiz": False,             # 通用平台不自动做章节测验
    "fast_finish": False,           # ylxue 学习模式：False=正常原速（默认），True=极速模式
    "buffer": 0.10,                 # 暑期研修：目标学时安全余量（学时）
    "save_log": True,               # 运行日志写入 数据/logs/学习日志_*.txt
    "reading_dwell": 3.0,           # 通用平台阅读每屏停留秒数（内部默认）
    "watch_ratio": 0.95,            # 通用平台视频看到多少比例算完成（内部默认）
    "ql_monitor": False,            # 教师教育网：全部学完后自动监测新课程（已停用，课程由用户手动选好）
    "ql_monitor_interval": 600,     # 教师教育网：监测间隔（秒），0=关闭
    "ql_exam_mode": "auto",         # 教师教育网测试题/视频弹题：auto 自动作答（接口答案+题库+组合尝试，失败转人工）/ manual 人工完成
    "ql_auto_eval": True,           # 教师教育网：整课完成后自动 5 星 + 评语评价
    "ql_eval_text": "",             # 教师教育网：自动评价评语（10~100 字，留空用默认评语）
    "ql_stage": "auto",             # 教师教育网学段：auto 按网址识别 / yey 幼儿园 / xx 小学 / cz 初中 / gz 高中
    "ql_year": "",                  # 教师教育网项目年份（如 2026；学段非 auto 且网址无项目编号时用于拼项目编号）
    "open_browser_headless": False, # 仅测试用
}

LOGIN_MODES = ["手动登录（推荐·最通用）"]
STUDY_MODES = ["极速模式（直接拉到视频结尾）", "正常模式（按时间原速看完）"]


def config_path():
    return paths.data_dir() / "config.json"


def _valid_url(u, default):
    s = str(u or "").strip()
    return s if s.lower().startswith(("http://", "https://")) else default


MAX_URL_HISTORY = 12   # 每个模块最多记住多少条用过的网址


def _same_url(a, b) -> bool:
    return str(a or "").strip().rstrip("/").lower() == str(b or "").strip().rstrip("/").lower()


def normalize_url_history(raw, limit: int = MAX_URL_HISTORY) -> dict:
    """把「用过的网址」归一化成 {模块: [网址, ...]}：只留 http(s)、去重、限条数。"""
    out = {}
    if not isinstance(raw, dict):
        return out
    for mod, lst in raw.items():
        key = str(mod or "").strip()
        if not key:
            continue
        if isinstance(lst, str):
            lst = [lst]
        if not isinstance(lst, list):
            continue
        arr = []
        for u in lst:
            v = str(u or "").strip()
            if not v.lower().startswith(("http://", "https://")):
                continue
            if any(_same_url(v, x) for x in arr):
                continue
            arr.append(v)
            if len(arr) >= limit:
                break
        if arr:
            out[key] = arr
    return out


MAX_CUSTOM_SITES = 30   # 每个模块最多自己添加多少个常用网站


def normalize_custom_sites(raw) -> dict:
    """把「自己添加的常用网站」归一化成 {模块: [{"name": 名称, "url": 网址}, ...]}：
    只留 http(s)、同模块同网址去重、限条数。"""
    out = {}
    if not isinstance(raw, dict):
        return out
    for mod, lst in raw.items():
        key = str(mod or "").strip()
        if not key or not isinstance(lst, list):
            continue
        arr = []
        for it in lst:
            if not isinstance(it, dict):
                continue
            url = str(it.get("url") or "").strip()
            name = str(it.get("name") or "").strip()[:24]
            if not url.lower().startswith(("http://", "https://")):
                continue
            if any(_same_url(url, x["url"]) for x in arr):
                continue
            arr.append({"name": name or url, "url": url})
            if len(arr) >= MAX_CUSTOM_SITES:
                break
        if arr:
            out[key] = arr
    return out


def normalize_site_overrides(raw) -> dict:
    """把「内置常用平台的修改」归一化成 {模块: [{"original","name","url"}, ...]}（只留 http(s)、同原始网址去重）。"""
    out = {}
    if not isinstance(raw, dict):
        return out
    for mod, lst in raw.items():
        key = str(mod or "").strip()
        if not key or not isinstance(lst, list):
            continue
        arr = []
        for it in lst:
            if not isinstance(it, dict):
                continue
            orig = str(it.get("original") or "").strip()
            url = str(it.get("url") or "").strip() or orig
            name = str(it.get("name") or "").strip()[:24]
            if not orig.lower().startswith(("http://", "https://")):
                continue
            if not url.lower().startswith(("http://", "https://")):
                continue
            if any(_same_url(orig, x["original"]) for x in arr):
                continue
            arr.append({"original": orig, "name": name, "url": url})
        if arr:
            out[key] = arr
    return out


def add_url_history(history, mod: str, url: str, limit: int = MAX_URL_HISTORY) -> dict:
    """把一个用过的网址记到对应模块历史最前面（去重、限条数），返回新的历史 dict。"""
    hist = normalize_url_history(history, limit)
    v = str(url or "").strip()
    key = str(mod or "").strip()
    if v.lower().startswith(("http://", "https://")) and key:
        rest = [x for x in hist.get(key, []) if not _same_url(x, v)]
        hist[key] = ([v] + rest)[:limit]
    return hist


def _normalize_scalars(data):
    for key, default in DEFAULT_SETTINGS.items():
        value = data.get(key)
        if isinstance(default, bool):
            data[key] = {"true": True, "1": True, "false": False, "0": False}.get(
                str(value).strip().lower(), default)
        elif isinstance(default, (int, float)):
            try:
                number = float(value)
                if isinstance(value, bool) or not math.isfinite(number) or number < 0:
                    raise ValueError
                if key == "watch_ratio" and not 0 < number <= 1:
                    raise ValueError
                if key == "buffer":
                    number = min(1.0, number)
                data[key] = type(default)(number)
            except (TypeError, ValueError, OverflowError):
                data[key] = default


def _module_key(value):
    return value if isinstance(value, str) and value in MODULE_DEFAULT_URL else MODULES[0][0]


def load_settings() -> dict:
    data = dict(DEFAULT_SETTINGS)
    p = config_path()
    try:
        def _valid(txt):
            return isinstance(json.loads(txt), dict)

        txt, _src = paths.read_text_recover(p, validate=_valid)  # 主文件损坏时回退 .bak / .tmp
        raw = json.loads(txt) if txt else None
        if isinstance(raw, dict):
            for k, v in raw.items():
                if k in data:
                    data[k] = v
            # 只看文件实际提供的字段，不能让默认网址遮住旧版 course_url。
            module = _module_key(raw.get("module"))
            key = "url_" + module
            data[key] = _valid_url(raw.get(key), _valid_url(raw.get("course_url"), MODULE_DEFAULT_URL[module]))
    except Exception:
        pass
    # 固定项以代码为准（老配置文件里的倍速/自动登录等一律不再生效）
    data["login_mode"] = LOGIN_MODES[0]
    data["browser"] = "自动选择"
    data["playback_rate"] = 1.0
    data["auto_quiz"] = False
    # 模块与各模块网址
    data["module"] = _module_key(data.get("module"))
    for key, default in MODULE_DEFAULT_URL.items():
        data["url_" + key] = _valid_url(data.get("url_" + key), default)
    data["course_url"] = data["url_" + data["module"]]
    # 用过的网址（下拉历史）：归一化；老配置没有历史时，把当前各模块网址补进去当第一条
    hist = normalize_url_history(data.get("url_history"))
    for key in MODULE_DEFAULT_URL:
        cur = str(data.get("url_" + key) or "").strip()
        if cur and not any(_same_url(cur, x) for x in hist.get(key, [])):
            hist = add_url_history(hist, key, cur)
    data["url_history"] = hist
    # 自己添加的常用网站：归一化
    data["custom_sites"] = normalize_custom_sites(data.get("custom_sites"))
    # 内置常用平台的修改/隐藏（用户可在界面里改名、改网址、删除，更新不覆盖）
    data["site_overrides"] = normalize_site_overrides(data.get("site_overrides"))
    data["site_hidden"] = normalize_url_history(data.get("site_hidden"), 30)
    _normalize_scalars(data)
    em = str(data.get("ql_exam_mode") or "auto").strip().lower()
    data["ql_exam_mode"] = em if em in ("auto", "manual") else "auto"
    data["ql_auto_eval"] = str(data.get("ql_auto_eval")).strip().lower() in ("true", "1", "yes", "on", "开", "开启")
    text = data.get("ql_eval_text")
    data["ql_eval_text"] = text.strip()[:100] if isinstance(text, str) else ""
    stage = str(data.get("ql_stage") or "").strip().lower()
    data["ql_stage"] = stage if stage in ("yey", "xx", "cz", "gz") else "auto"
    year = str(data.get("ql_year") or "").strip()
    data["ql_year"] = year if len(year) == 4 and year.isascii() and year.isdigit() and not year.startswith("0") else ""
    # 淄博继续教育年度：只接受 auto / last / all / full / 2026 / 2026,2025 这类值，其它回退 auto
    sz_year = str(data.get("sdzb_year") or "").strip().lower()
    if not re.fullmatch(r"(auto|current|last|all|full|\*|20\d{2}(,20\d{2}){0,9})", sz_year):
        sz_year = "auto"
    data["sdzb_year"] = sz_year
    return data


def save_settings(settings: dict) -> None:
    p = config_path()
    data = dict(DEFAULT_SETTINGS)
    for k in data:
        if k in settings:
            data[k] = settings[k]
    _normalize_scalars(data)
    mod = _module_key(data.get("module"))
    data["module"] = mod
    for key, default in MODULE_DEFAULT_URL.items():
        data["url_" + key] = _valid_url(data.get("url_" + key), default)
    data["course_url"] = data["url_" + mod]
    data["url_history"] = normalize_url_history(data.get("url_history"))
    data["custom_sites"] = normalize_custom_sites(data.get("custom_sites"))
    data["site_overrides"] = normalize_site_overrides(data.get("site_overrides"))
    data["site_hidden"] = normalize_url_history(data.get("site_hidden"), 30)
    # 账号密码等隐私字段不落盘
    data.pop("username", None)
    data.pop("password", None)
    paths.atomic_write_text(p, json.dumps(data, ensure_ascii=False, indent=2))


def bank_path(settings: dict):
    """返回题库文件路径；未配置时使用 数据/题库.json"""
    p = (settings.get("bank_file") or "").strip()
    if p:
        return Path(p)
    return paths.data_dir() / "题库.json"


def shared_bank_path():
    """公共题库（随更新包下发，放在程序目录 资源/题库_公共.json）：补充/修正答案，用户无需手动改本地题库。"""
    return paths.app_dir() / "资源" / "题库_公共.json"


def ensure_bank_file(settings: dict):
    """确保题库文件存在，不存在则创建带示例的模板。"""
    p = bank_path(settings)
    if not p.exists():
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            sample = {
                "_说明": "题库格式：questions 为题目列表；answer 可填选项字母（如 \"A\" 或 [\"A\",\"C\"]），也可直接填选项文字。",
                "questions": [
                    {"question": "示例：中国特色社会主义最本质的特征是什么？", "answer": "A"},
                    {"question": "示例（多选）：下列属于继续教育学习形式的有哪些？", "answer": ["A", "B", "C"]},
                ],
            }
            paths.atomic_write_text(p, json.dumps(sample, ensure_ascii=False, indent=2), backup=False)
        except Exception:
            pass
    return p

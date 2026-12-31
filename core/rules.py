# -*- coding: utf-8 -*-
"""站点规则：不同继续教育平台页面结构不一样，把文本/选择器集中在这里，用户可编辑 数据/rules.json 覆盖。"""
import copy
import json
from . import paths

DEFAULT_RULES = {
    "login": {
        "username_selectors": [
            "input[name*='user' i]", "input[name*='account' i]", "input[name*='login' i]",
            "input[name*='phone' i]", "input[name*='mobile' i]", "input[id*='user' i]",
            "input[id*='account' i]", "input[placeholder*='账号']", "input[placeholder*='用户名']",
            "input[placeholder*='手机号']", "input[placeholder*='手机']", "input[type='text']",
            "input[type='tel']", "input[type='email']",
        ],
        "password_selectors": ["input[type='password']"],
        "submit_texts": ["登录", "登 录", "立即登录", "马上登录"],
        "submit_selectors": ["button[type='submit']", ".login-btn", ".btn-login", "[class*='login'] button"],
    },
    "video": {
        "selectors": ["video"],
        "play_texts": ["播放", "继续播放", "开始播放", "点击播放"],
        "finished_texts": ["已学完", "已完成", "已学习", "已观看", "100%"],
    },
    "quiz": {
        # 留空 = 自动识别题目块；若某平台识别不准，可在此填入题目容器 CSS 选择器
        "container_selectors": [],
        "submit_texts": ["提交答案", "提交试卷", "交卷", "提交", "完成答题", "确认提交"],
        "confirm_texts": ["确定", "确认", "提交", "是", "好的"],
    },
    "reading": {
        "article_selectors": [
            "article", ".article", ".article-content", ".article_content", ".rich_media_content",
            ".content-detail", ".detail-content", ".news-content", ".text-content",
            ".TRS_Editor", "#article", "[class*='article']", "[id*='article']",
        ],
        "task_texts": ["阅读", "浏览", "文章", "学习", "课程"],
        "done_texts": ["已完成", "已阅读", "已学完", "已完成阅读"],
    },
    "checkin": {
        "click_texts": ["立即签到", "每日签到", "点击签到", "我要签到", "签到", "打卡", "立即打卡"],
        "done_texts": ["已签到", "今日已签到", "已打卡", "已经签到"],
    },
    "next": {
        "unfinished_texts": ["未学完", "未完成", "未学习", "未开始", "待学习", "去学习", "开始学习",
                             "继续学习", "立即学习", "进入学习", "未学"],
        "finished_texts": ["已学完", "已完成", "已学习", "已观看"],
        "next_texts": ["下一节", "下一章", "下一讲", "下一个", "下一课", "下一页", "下页"],
        "pagination_texts": ["下一页", "下页", ">"],
        # 通用平台登录后若停在首页/工作台，空闲时尝试点击这些入口进入学习中心
        "center_texts": ["学习中心", "我的课程", "我的学习", "继续学习", "开始学习", "进入学习"],
    },
    "popup": {
        "dialog_selectors": [
            ".el-dialog", ".el-message-box", ".ant-modal", ".layui-layer", ".modal",
            ".dialog", "[role='dialog']", ".van-popup", ".swal2-popup", ".weui-dialog",
        ],
        "dismiss_texts": ["我知道了", "知道了", "稍后再说", "不再提示", "跳过", "关闭"],
    },
    "complete_texts": [
        "恭喜您，已完成", "恭喜您已完成", "恭喜完成", "全部课程已完成", "课程已全部完成",
        "已完成全部学习", "学习已完成", "全部学完", "已完成本课程学习", "恭喜您完成全部课程",
    ],
    # 亿学云（ylxue）插件版继续教育平台（潍坊及各区县/同类地区）的专用适配参数
    "ylxue": {
        "url_keywords": ["wfgyxx", "ylxue"],          # 主站网址包含这些关键字即视为该平台
        "center_tabs": ["专业课", "公需课"],           # 页面识别不到 tab 时的兜底
        # 界面「常用平台」下拉选项（数据/rules.json 里可按同样格式继续追加）
        "sites": [
            {"name": "昌邑", "url": "http://www.wfgyxx.cn/"},
            {"name": "坊子", "url": "https://www.fzqwdx.net/"},
        ],
        "view_texts": ["查看课程", "进入学习", "去学习", "查看培训班", "开始学习", "继续学习", "开始观看", "继续观看", "立即学习"],
        "select_texts": ["开始选课", "继续选课", "去选课", "立即选课", "开始报名", "去报名", "立即报名", "继续报名"],
    },
    # 淄博继续教育（yxlearning 平台：公需课 sdzb-gxk / 专业课 sdzb-zyk）
    # 两站接口同构（/train/...gson），规则段留空时用 core/sdzb/site.py 内置默认值；如需扩展可在此追加。
    "sdzb": {
        "url_keywords": ["yxlearning.com"],      # 页面 URL 含这些关键字即识别为本平台
        # 界面「常用网站」下拉内置选项：公需课（先学）、专业课（后学）
        "sites": [
            {"name": "公需课", "url": "https://sdzb-gxk.yxlearning.com/"},
            {"name": "专业课", "url": "https://sdzb-zyk.yxlearning.com/"},
        ],
    },
    # 教师教育网（山东省教师教育网 / 智慧学习平台 yxjc.qlteacher.com + player.qlteacher.com）
    # 新版页面/接口若有变动，优先改这里（重启生效），不用改代码。
    "qlteacher": {
        "url_keywords": ["qlteacher.com"],       # 页面 URL 含这些关键字即识别为本平台
        # 界面「常用网站」下拉内置选项：初中（cz2026）、小学（xx2026），换年份可在界面改或恢复默认
        "sites": [
            {"name": "初中", "url": "https://yxjc.qlteacher.com/project/cz2026/lesson/learn"},
            {"name": "小学", "url": "https://yxjc.qlteacher.com/project/xx2026/lesson/learn"},
        ],
        "api_lessons": "/api/lesson/lessons/my?projectId={project_id}",
        "api_learning_url": "/api/lesson/learning/url?projectId={project_id}&lessonId={lesson_id}",
        "api_learning": "/api/learning",         # 播放器接口前缀
        "monitor": False,                         # 全部学完后自动监测新课程（已停用：课程由用户手动选好）
        "monitor_interval": 600,                  # 监测间隔（秒）
        "exam_mode": "auto",                      # auto 自动作答（接口答案/题库）/ manual 人工完成
        "auto_eval": True,                        # 整课完成后自动 5 星 + 评语评价
        "eval_text": "",                          # 自动评价评语（10~100 字）
        "finished_statuses": [1, 2],              # 课程学习状态：1 已完成 / 2 超时完成
    },
}


def _merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def rules_path():
    return paths.data_dir() / "rules.json"


def load_rules() -> dict:
    p = rules_path()
    if not p.exists():
        try:
            p.write_text(json.dumps(DEFAULT_RULES, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
        return copy.deepcopy(DEFAULT_RULES)
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        return _merge(DEFAULT_RULES, raw)
    except Exception:
        return copy.deepcopy(DEFAULT_RULES)


DEFAULT_BUILTIN_SITES = {
    "ylxue": [("昌邑", "http://www.wfgyxx.cn/"), ("坊子", "https://www.fzqwdx.net/")],
    "qlteacher": [("初中", "https://yxjc.qlteacher.com/project/cz2026/lesson/learn"),
                  ("小学", "https://yxjc.qlteacher.com/project/xx2026/lesson/learn")],
    "sdzb": [("公需课", "https://sdzb-gxk.yxlearning.com/"), ("专业课", "https://sdzb-zyk.yxlearning.com/")],
}


def builtin_sites(mod: str = "ylxue") -> list:
    """内置常用网站列表：[(显示名, 网址), ...]。
    来源：数据/rules.json 的 <模块>.sites（未填写时用内置默认值）。
    rules.json 里的 sites 是列表会整体覆盖默认值，新增地区/项目请把已有条目一并保留。"""
    mod = str(mod or "ylxue").strip()
    rules = load_rules()
    out = []
    seen = set()
    raw = ((rules.get(mod) or {}).get("sites") or [])
    if isinstance(raw, dict):
        raw = [{"name": k, "url": v} for k, v in raw.items()]
    if isinstance(raw, list):
        for it in raw:
            if isinstance(it, dict):
                name = str(it.get("name") or "").strip()
                url = str(it.get("url") or "").strip()
            else:
                name, url = "", str(it or "").strip()
            if not url.lower().startswith(("http://", "https://")):
                continue
            key = url.rstrip("/").lower()
            if key in seen:
                continue
            seen.add(key)
            out.append((name or url, url))
    if not out:
        out = list(DEFAULT_BUILTIN_SITES.get(mod, []))
    return out


def ylxue_sites() -> list:
    """公需课/专业课常用平台列表：[(显示名, 网址), ...]（默认：昌邑、坊子）。"""
    return builtin_sites("ylxue")

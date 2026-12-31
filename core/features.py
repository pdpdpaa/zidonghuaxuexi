# -*- coding: utf-8 -*-
"""功能（学习模块）管理：内置模块清单 + 老师本地启用/停用开关。

- 功能清单 `update/features.json` 由核心组件更新下发（可增减模块、改标题说明）；
- 老师开关保存在 `数据/features.json`（`{"disabled": ["qlteacher"]}`），更新不会覆盖；
- 至少保留一个启用模块；未知模块 id 自动忽略。
"""
from __future__ import annotations

import json
from pathlib import Path

from . import config, paths

FEATURES_SCHEMA = 1
DEFAULT_DESCRIPTIONS = {
    "ylxue": "ylxue 插件平台（昌邑 wfgyxx.cn、坊子 fzqwdx.net 等），支持极速/正常学习模式",
    "qlteacher": "山东省教师教育网 yxjc.qlteacher.com，接口驱动学习 / 考试处理",
    "smartedu": "basic.smartedu.cn 暑期教师研修专题，按学时缺口学习",
    "dangjian": "灯塔-党建在线（dtdjzx.gov.cn）在线班级，手动登录后按课程顺序自动学习",
    "sdzb": "淄博继续教育（yxlearning 平台）：公需课 sdzb-gxk、专业课 sdzb-zyk，两站接口同构，按年度自动学习未完成视频",
}


def _features_file(root=None) -> Path:
    base = Path(root) if root is not None else paths.app_dir()
    return base / "update" / "features.json"


def _overrides_path(data=None) -> Path:
    base = Path(data) if data is not None else paths.data_dir()
    return base / "features.json"


def _default_catalog() -> list:
    return [
        {"id": k, "title": label, "description": DEFAULT_DESCRIPTIONS.get(k, ""), "default": True}
        for k, label in config.MODULES
    ]


def catalog(root=None) -> list:
    """读取功能清单（update/features.json）；缺失/损坏时回退内置五个模块。"""
    out = []
    try:
        raw = json.loads(_features_file(root).read_text(encoding="utf-8"))
        items = raw.get("features") if isinstance(raw, dict) else None
        if isinstance(items, list):
            seen = set()
            for it in items:
                if not isinstance(it, dict):
                    continue
                fid = str(it.get("id") or "").strip()
                if not fid or fid in seen:
                    continue
                title = str(it.get("title") or "").strip()
                if not title:
                    title = config.module_label(fid) if fid in config.MODULE_DEFAULT_URL else fid
                seen.add(fid)
                out.append({
                    "id": fid,
                    "title": title,
                    "description": str(it.get("description") or "").strip(),
                    "default": bool(it.get("default", True)),
                })
    except Exception:
        out = []
    return out or _default_catalog()


def load_disabled(data=None) -> set:
    try:
        raw = json.loads(_overrides_path(data).read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("disabled"), list):
            return {str(x) for x in raw["disabled"] if str(x)}
    except Exception:
        pass
    return set()


def _save_disabled(disabled: set, data=None) -> None:
    p = _overrides_path(data)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps({"schema": 1, "disabled": sorted(disabled)}, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)


def is_enabled(fid: str, root=None, data=None) -> bool:
    for it in catalog(root):
        if it["id"] == fid:
            return fid not in load_disabled(data)
    return False


def enabled_entries(root=None, data=None) -> list:
    disabled = load_disabled(data)
    items = [it for it in catalog(root) if it["id"] not in disabled]
    if not items:
        items = catalog(root)[:1]
    return items


def enabled_ids(root=None, data=None) -> list:
    return [it["id"] for it in enabled_entries(root, data)]


def enabled_choices(root=None, data=None) -> list:
    return [it["title"] for it in enabled_entries(root, data)]


def id_from_label(label: str, root=None, data=None) -> str:
    for it in enabled_entries(root, data):
        if it["title"] == label:
            return it["id"]
    # 允许传入 id
    for it in catalog(root):
        if it["id"] == label:
            return it["id"]
    return ""


def title_of(fid: str, root=None, data=None) -> str:
    for it in catalog(root):
        if it["id"] == fid:
            return it["title"]
    return config.module_label(fid) if fid in config.MODULE_DEFAULT_URL else fid


def set_enabled(fid: str, enabled: bool, root=None, data=None) -> bool:
    """启用/停用某功能；若会停用最后一个模块则拒绝（返回 False）。"""
    ids = [it["id"] for it in catalog(root)]
    if fid not in ids:
        return False
    disabled = load_disabled(data)
    if enabled:
        disabled.discard(fid)
    else:
        remaining = [i for i in ids if i != fid and i not in disabled]
        if not remaining:
            return False
        disabled.add(fid)
    _save_disabled(disabled, data)
    return True


def all_with_state(root=None, data=None) -> list:
    disabled = load_disabled(data)
    return [dict(it, enabled=it["id"] not in disabled) for it in catalog(root)]

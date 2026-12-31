# -*- coding: utf-8 -*-
"""淄博继续教育模块（yxlearning 平台，独立组件：core/sdzb/，可单独更新）。

- 平台：公需课 https://sdzb-gxk.yxlearning.com（先学）、专业课 https://sdzb-zyk.yxlearning.com（后学）
- 两站接口同构（/train/...gson），同一账号；登录态按域名各自保存（需要分别手动登录一次）。
- site.py   浏览器适配（SdzbSite + detect_sdzb）
- logic.py  纯逻辑（年度解析、班级/视频归一化、筛选、完成判定、跨次状态）
- paths.py  数据目录（数据/淄博继续教育/，按账号隔离）
"""
DEFAULT_COURSE_URL = "https://sdzb-gxk.yxlearning.com/"
PLATFORMS = {
    "gxk": {"name": "公需课", "base": "https://sdzb-gxk.yxlearning.com", "project": "z173"},
    "zyk": {"name": "专业课", "base": "https://sdzb-zyk.yxlearning.com", "project": "z172"},
}
PLATFORM_ORDER = ["gxk", "zyk"]

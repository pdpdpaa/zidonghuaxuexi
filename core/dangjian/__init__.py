# -*- coding: utf-8 -*-
"""灯塔党建学习模块（独立组件：core/dangjian/，可单独更新）。

- engine.py   学习引擎（原「灯塔党建自动学习工具」core/engine_dangjian.py 迁入）
- runner.py   后台运行封装（在界面线程外跑 async 引擎，回调 on_log/on_status/on_stats/on_progress/on_finished）
- progress.py 进度文件定位与摘要（按课程网址区分；每个账号的数据目录独立）
- paths.py    数据目录（默认账号：数据/灯塔党建/；其它账号：数据/账号/<账号id>/灯塔党建/）
"""
DEFAULT_COURSE_URL = "https://dywlxy.dtdjzx.gov.cn/online-class/class-detail?id=3827054082162431247"

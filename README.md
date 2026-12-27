# 继续教育自动学习工具（仅用于学习交流）

Windows 桌面工具，辅助完成继续教育平台的看课学习（公需课 / 专业课、教师教育网、暑期研修、灯塔党建四个模块）。账号由使用者在弹出的浏览器里手动登录，软件不保存、不代填账号密码。

## 功能

- 公需课 / 专业课：常用网站可添加、改名、改网址、删除，支持极速 / 正常学习模式。
- 教师教育网：视频弹题自动作答，可自动处理考试。
- 暑期研修：按学时缺口学习。
- 灯塔党建：按课程顺序学习在线班级。
- 多账号：各账号独立保存浏览器登录态与学习进度。
- 数据本地保存：配置、进度、日志、登录态保存在程序目录 `数据/` 下，不保存账号密码、不上传服务器。

## 运行

需要 Windows 10/11、Python 3.11+（带 tkinter）与 Edge / Chrome：

```bat
pip install -r requirements.txt
python bootstrap.py
```

也可以直接 `python main.py`。

## 技术路线（简要）

- 界面：customtkinter；浏览器自动化：Playwright 驱动系统 Edge / Chrome，人工登录。
- 启动：`bootstrap.py` 负责启动前自检与异常恢复，再运行 `main.py`。
- 结构：`core/` 按平台拆分适配（`ylxue` / `qlteacher` / `smartedu` / `dangjian`），`update/` 记录功能清单与适配版本。
- 打包：`python release\build_framework.py` 生成免安装绿色目录（自带 Python 运行时，双击 exe 即用）。

## 说明

本软件仅供学习交流使用，请遵守所在平台规则，使用产生的一切后果由使用者自行承担。

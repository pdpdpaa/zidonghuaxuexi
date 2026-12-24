# -*- coding: utf-8 -*-
"""软件配置读写（数据/config.json）。不保存账号密码。

注意：平台视频插件会检测倍速（>1.2x 会自动暂停并重置为 1x），
所以播放速度固定为 1.0x，这里不再提供倍速设置。
"""
import json
from . import paths

DEFAULT_TRAIN_URL = "https://basic.smartedu.cn/training/2026jjsqpx"

DEFAULT_SETTINGS = {
    "browser": "自动选择",       # 自动选择 / Microsoft Edge / Google Chrome
    "buffer": 0.10,              # 目标学时安全余量（学时）
    "mute": True,                # 静音播放
    "train_url": DEFAULT_TRAIN_URL,  # 研修专题网址（换年/换期时粘贴新网址即可）
}

BROWSER_CHOICES = ["自动选择", "Microsoft Edge", "Google Chrome"]


def config_path():
    return paths.data_dir() / "config.json"


def load_settings() -> dict:
    data = dict(DEFAULT_SETTINGS)
    p = config_path()
    if p.exists():
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if k in data:
                        data[k] = v
        except Exception:
            pass
    if data.get("browser") not in BROWSER_CHOICES:
        data["browser"] = "自动选择"
    try:
        data["buffer"] = min(1.0, max(0.0, float(data.get("buffer") if data.get("buffer") is not None else 0.10)))
    except Exception:
        data["buffer"] = 0.10
    data["mute"] = bool(data.get("mute", True))
    url = data.get("train_url")
    if not isinstance(url, str) or not url.strip().lower().startswith(("http://", "https://")):
        data["train_url"] = DEFAULT_TRAIN_URL
    else:
        data["train_url"] = url.strip()
    return data


def save_settings(settings: dict) -> None:
    data = dict(DEFAULT_SETTINGS)
    for k in data:
        if k in settings:
            data[k] = settings[k]
    try:
        config_path().write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass

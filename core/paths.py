# -*- coding: utf-8 -*-
"""路径管理：配置、进度、浏览器资料都放在程序目录下的「数据」文件夹（便携）。

多账号：账号清单存在 数据/accounts.json（{"current": "账号id", "accounts": [{"id","name"}]}）。
- 默认账号（id="default"）沿用原来的目录（browser_profile / progress / 暑期研修 / 灯塔党建），
  老用户升级后原来的登录态和学习进度不受影响；
- 其它账号的登录态与进度分别放在 数据/账号/<账号id>/ 下，彼此隔离、互不影响，切换账号不会删除任何数据。
"""
import json
import os
import shutil
import sys
import threading
import time
from pathlib import Path

APP_DIR_NAME = "继续教育自动学习工具"
DEFAULT_ACCOUNT_ID = "default"
DEFAULT_ACCOUNT_NAME = "默认账号"
ACCOUNTS_FILE_NAME = "accounts.json"
_ACCOUNT_LOCK = threading.RLock()
_ACCOUNT_CACHE = {"path": "", "mtime": None, "data": None}
# 多开测试：本进程固定使用的账号（由环境变量 JXJY_ACCOUNT 或运行时 set_current_account 决定）；
# 不设置时沿用 accounts.json 的 current。进程内只读不写 accounts.json，避免两个窗口互相改全局当前账号。
_ACCOUNT_OVERRIDE: str = (os.environ.get("JXJY_ACCOUNT") or "").strip() or ""

# 源码运行时的项目根目录（core/ 的上一级）
_SOURCE_ROOT = Path(__file__).resolve().parent.parent
# 数据目录可写性探测结果缓存：每个路径每个进程只探测一次（只写删一次探针文件）。
# 以前每次调用 data_dir() 都写删 .write_test，账号创建/切换时短时间高频调用，
# 会产生大量文件删除，被外部安全软件/策略拦截时甚至会直接终止进程（表现为切号闪退）。
_DATA_DIR_CACHE: dict = {}


def app_dir() -> Path:
    """exe 或脚本所在目录"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return _SOURCE_ROOT


def data_dir() -> Path:
    """可写数据目录：优先程序目录/数据，不可写时回退到 LOCALAPPDATA（探测一次后缓存）。"""
    primary = app_dir() / "数据"
    key = str(primary)
    cached = _DATA_DIR_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        primary.mkdir(parents=True, exist_ok=True)
        probe = primary / ".write_test"
        probe.write_text("ok", encoding="utf-8")
        try:
            probe.unlink()
        except Exception:
            pass
        result = primary
    except Exception:
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / APP_DIR_NAME
        base.mkdir(parents=True, exist_ok=True)
        result = base
    _DATA_DIR_CACHE[key] = result
    return result


def _account_base(uid: str | None = None) -> Path:
    """某账号的专属数据根目录：默认账号 = 数据/；其它账号 = 数据/账号/<账号id>/。"""
    aid = uid or current_account_id()
    if not aid or aid == DEFAULT_ACCOUNT_ID:
        return data_dir()
    return data_dir() / "账号" / _safe_account_id(aid)


def account_subdir(name: str, uid: str | None = None) -> Path:
    """当前账号的模块专属数据目录（自动创建）：默认账号在原位置，其它账号互相隔离。"""
    d = _account_base(uid) / str(name)
    d.mkdir(parents=True, exist_ok=True)
    return d


def progress_dir() -> Path:
    d = account_subdir("progress")
    return d


def profile_dir() -> Path:
    d = account_subdir("browser_profile")
    return d


def atomic_write_text(path, text: str, encoding: str = "utf-8", backup: bool = True) -> None:
    """原子写文本：用同目录独立临时文件刷盘，再替换目标；替换前保留完好 .bak。

    突然断电 / 被强制结束进程 / 直接关软件时，最坏情况只是保留旧内容，
    不会留下写了一半的坏文件（JSON 解析失败 = 进度/配置"没了"）。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    # 旧 .tmp 可能是仅存的可恢复副本，不要原地截断它。刷盘失败不得替换主文件。
    import tempfile
    stage = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding=encoding, newline="\n", dir=p.parent,
                                         prefix=p.name + ".", suffix=".part", delete=False) as f:
            stage = Path(f.name)
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if backup and p.is_file() and p.stat().st_size > 0:
            bak = p.with_name(p.name + ".bak")
            tmp_bak = p.with_name(p.name + ".bak.tmp")
            good = True
            if p.suffix.lower() == ".json":
                try:
                    old = json.loads(p.read_text(encoding=encoding))
                    good = isinstance(old, dict)
                    if p.name == ACCOUNTS_FILE_NAME:
                        good = _valid_accounts(old)
                except (ValueError, RecursionError):
                    good = False
            if good:
                shutil.copyfile(p, tmp_bak)
                os.replace(tmp_bak, bak)
        os.replace(stage, p)
    finally:
        if stage is not None:
            try:
                stage.unlink(missing_ok=True)
            except OSError:
                pass
    try:
        if os.name != "nt":
            dfd = os.open(str(p.parent), os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
    except Exception:
        pass


def read_text_recover(path, encoding: str = "utf-8", validate=None):
    """读取文本：主文件不存在/为空/校验失败时，依次回退 .bak（上次完好的备份）与 .tmp。

    返回 (text | None, source)，source 为 "main" / "bak" / "tmp" / ""。"""
    p = Path(path)
    for src, cand in (("main", p), ("bak", p.with_name(p.name + ".bak")), ("tmp", p.with_name(p.name + ".tmp"))):
        try:
            if not cand.exists():
                continue
            txt = cand.read_text(encoding=encoding)
            if not txt or not txt.strip():
                continue
            if validate is not None and not validate(txt):
                continue
            return txt, src
        except Exception:
            continue
    return None, ""


# ============================================================
# 多账号：账号清单（数据/accounts.json）与账号切换
# 每个账号有自己的登录状态（浏览器资料 / 灯塔登录态）与学习进度，切换账号不会删除任何数据。
# ============================================================
def accounts_file() -> Path:
    return data_dir() / ACCOUNTS_FILE_NAME


def _safe_account_id(aid) -> str:
    """账号 id 只保留字母数字下划线短横（防止路径穿越）。"""
    s = "".join(ch for ch in str(aid or "") if ch.isalnum() or ch in ("_", "-"))
    return s[:40] or DEFAULT_ACCOUNT_ID


def _normalize_accounts(raw) -> dict:
    """把 accounts.json 内容归一化：必须包含默认账号，current 必须存在。"""
    items = []
    seen = set()
    if isinstance(raw, dict) and isinstance(raw.get("accounts"), list):
        for it in raw["accounts"]:
            if not isinstance(it, dict):
                continue
            aid = _safe_account_id(it.get("id"))
            if not aid or aid in seen:
                continue
            name = str(it.get("name") or "").strip()[:24] or ("默认账号" if aid == DEFAULT_ACCOUNT_ID else aid)
            seen.add(aid)
            items.append({"id": aid, "name": name})
    if DEFAULT_ACCOUNT_ID not in seen:
        items.insert(0, {"id": DEFAULT_ACCOUNT_ID, "name": DEFAULT_ACCOUNT_NAME})
    cur = str((raw or {}).get("current") or "") if isinstance(raw, dict) else ""
    if cur not in {a["id"] for a in items}:
        cur = DEFAULT_ACCOUNT_ID
    return {"schema": 1, "current": cur, "accounts": items}


def _valid_accounts(raw) -> bool:
    items = raw.get("accounts") if isinstance(raw, dict) else None
    if not isinstance(items, list) or not items:
        return False
    ids = set()
    for item in items:
        uid = item.get("id") if isinstance(item, dict) else None
        if not isinstance(uid, str) or not uid or _safe_account_id(uid) != uid or uid.casefold() in ids:
            return False
        ids.add(uid.casefold())
    current = raw.get("current", DEFAULT_ACCOUNT_ID)
    return current == DEFAULT_ACCOUNT_ID or any(current == item["id"] for item in items)


def load_accounts(force: bool = False) -> dict:
    """读取账号清单（带缓存；文件被改过会自动重读；文件损坏时回退 .bak）。"""
    p = accounts_file()
    try:
        mtime = p.stat().st_mtime_ns if p.exists() else None
    except Exception:
        mtime = None
    with _ACCOUNT_LOCK:
        c = _ACCOUNT_CACHE
        if not force and c.get("data") is not None and c.get("path") == str(p) and c.get("mtime") == mtime:
            return c["data"]
        raw = None
        try:
            def _valid(txt):
                return _valid_accounts(json.loads(txt))
            txt, _src = read_text_recover(p, validate=_valid)
            if txt:
                raw = json.loads(txt)
        except Exception:
            raw = None
        if raw is None and any(os.path.lexists(str(p) + ext) for ext in ("", ".bak", ".tmp")):
            raise OSError("账号清单和备份均无法读取，请检查文件权限或恢复 accounts.json，未切换到默认账号。")
        data = _normalize_accounts(raw)
        c.update({"path": str(p), "mtime": mtime, "data": data})
        return data


def save_accounts(data: dict) -> None:
    norm = _normalize_accounts(data)
    with _ACCOUNT_LOCK:
        atomic_write_text(accounts_file(), json.dumps(norm, ensure_ascii=False, indent=2))
        try:
            p = accounts_file()
            _ACCOUNT_CACHE.update({"path": str(p), "mtime": p.stat().st_mtime_ns if p.exists() else None, "data": norm})
        except Exception:
            _ACCOUNT_CACHE.update({"path": "", "mtime": None, "data": None})


def accounts() -> list:
    """全部账号（含默认账号），返回副本。"""
    return [dict(a) for a in load_accounts()["accounts"]]


def current_account_id() -> str:
    if _ACCOUNT_OVERRIDE:
        return _ACCOUNT_OVERRIDE
    return str(load_accounts().get("current") or DEFAULT_ACCOUNT_ID)


def set_account_override(uid: str) -> None:
    """仅本进程固定使用某账号（多开测试用）：不改 accounts.json，避免互相影响。"""
    global _ACCOUNT_OVERRIDE
    uid = str(uid or "").strip()
    if not uid:
        _ACCOUNT_OVERRIDE = ""
        return
    data = load_accounts(force=True)
    aid = _safe_account_id(uid)
    if aid not in {a["id"] for a in data["accounts"]}:
        raise ValueError(f"账号不存在：{uid}")
    _ACCOUNT_OVERRIDE = aid


def current_account() -> dict:
    cur = current_account_id()
    for a in accounts():
        if a["id"] == cur:
            return a
    return {"id": DEFAULT_ACCOUNT_ID, "name": DEFAULT_ACCOUNT_NAME}


def set_current_account(uid: str) -> bool:
    """切换当前账号（只改 current，不删除任何数据）；账号不存在返回 False。"""
    global _ACCOUNT_OVERRIDE
    uid = _safe_account_id(uid)
    data = load_accounts(force=True)
    if uid not in {a["id"] for a in data["accounts"]}:
        return False
    if _ACCOUNT_OVERRIDE:
        # 本进程被固定了账号：只在本进程内切换，不写 accounts.json。
        _ACCOUNT_OVERRIDE = uid
        return True
    if data["current"] != uid:
        data = {"schema": 1, "current": uid, "accounts": list(data["accounts"])}
        save_accounts(data)
    return True


def _unique_account_name(base: str, taken, limit: int = 24) -> str:
    """挑一个不重名的账号名：重名自动加「 2」「 3」…；名字本来就很长时截短主干保留后缀，避免死循环。"""
    base = str(base or "").strip()[:limit] or "新账号"
    if base not in taken:
        return base
    i = 2
    while True:
        suf = f" {i}"
        cand = base[: max(1, limit - len(suf))] + suf
        if cand not in taken:
            return cand
        i += 1


def create_account(name: str, uid: str | None = None) -> dict:
    """新建账号（不切换，由调用方决定）；重名自动加序号。返回新账号 {"id","name"}。"""
    data = load_accounts(force=True)
    finals = _unique_account_name(name, {a["name"] for a in data["accounts"]})
    if uid is None:
        uid = "u" + time.strftime("%Y%m%d%H%M%S") + os.urandom(2).hex()
    aid = _safe_account_id(uid)
    existing = {a["id"].casefold() for a in data["accounts"]}
    base = aid[:32]
    while aid.casefold() in existing or (data_dir() / "账号" / aid).exists():
        aid = base + os.urandom(4).hex()
    acc = {"id": aid, "name": finals}
    # 保存成功后再发布新缓存，防止磁盘写入失败留下虚假账号。
    save_accounts(dict(data, accounts=[*data["accounts"], acc]))
    return dict(acc)


def rename_account(uid: str, name: str) -> bool:
    """重命名账号；新名字与其它账号重名时自动加序号（下拉里分不清、切换/删除可能认错账号）。"""
    uid = _safe_account_id(uid)
    data = load_accounts(force=True)
    new = str(name or "").strip()[:24]
    if not new:
        return False
    data = dict(data, accounts=[dict(a) for a in data["accounts"]])
    target = next((a for a in data["accounts"] if a["id"] == uid), None)
    if target is None:
        return False
    target["name"] = _unique_account_name(new, {a["name"] for a in data["accounts"] if a["id"] != uid})
    save_accounts(data)
    return True


def account_data_dir(uid: str) -> Path:
    """某账号的专属数据根目录（数据/账号/<id>）；默认账号返回主数据目录。"""
    return _account_base(uid)


def remove_account_entry(uid: str) -> bool:
    """只从账号清单里移除（不删目录）；默认账号不允许移除。"""
    uid = _safe_account_id(uid)
    if uid == DEFAULT_ACCOUNT_ID:
        return False
    data = load_accounts(force=True)
    accs = [a for a in data["accounts"] if a["id"] != uid]
    if len(accs) == len(data["accounts"]):
        return False
    cur = data["current"] if data["current"] != uid else DEFAULT_ACCOUNT_ID
    save_accounts({"schema": 1, "current": cur, "accounts": accs})
    return True

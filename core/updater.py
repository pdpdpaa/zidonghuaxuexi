# -*- coding: utf-8 -*-
"""自动学习更新引擎（schema 2：分模块更新 + 签名校验 + 启动自愈 + 回滚）。

借鉴 Velopack / Squirrel.Windows / Tauri Updater / Sparkle 的成熟做法：
1. 分组件更新：core（主程序/核心）、ylxue（公需课/专业课适配）、qlteacher（教师教育网适配）、
   smartedu（暑期研修适配）、dangjian（灯塔党建适配）、sdzb（淄博继续教育适配）各自独立版本，一次可只发一个模块、老师端只下该模块的小包；
2. 清单与更新包均用 RSA-2048（PKCS#1 v1.5 + SHA-256）签名：清单签名覆盖全部组件与哈希；
   更新包 patch.json 自带签名 + content_hash（全部文件内容哈希），防篡改/防损坏；
3. 事务日志 + 备份：写入前记录事务日志并备份旧文件；中途断电/崩溃，下次启动自动恢复；
4. 启动健康检查 + 自动回滚（bootstrap.py）：更新后首次启动若导入/启动失败，自动恢复旧版并提示；
5. 依赖保护：模块更新声明 requires_core，未满足时自动连带更新核心或暂缓；min_framework 防旧框架装新包。

只依赖标准库。安全约束：更新包只允许写对应组件的白名单文件，拒绝 ../、绝对路径、
符号链接、数据目录与版本清单；规则补丁 rules_patch.json 深度合并进 数据/rules.json（保留本地设置）。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import posixpath
import re
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from . import APP_UPDATE_NOTICE, paths

SCHEMA = 2
USER_AGENT = "JXJY-Updater/2.0"
# 不内置更新源，也不内置任何更新凭据 / 签名公钥。
DEFAULT_SOURCES = []
EMBEDDED_PUBKEY = None

COMPONENTS = ("core", "ylxue", "qlteacher", "smartedu", "dangjian", "sdzb")
COMPONENT_TITLES = {
    "core": "核心与界面",
    "ylxue": "公需课 / 专业课",
    "qlteacher": "教师教育网",
    "smartedu": "暑期研修",
    "dangjian": "灯塔党建",
    "sdzb": "淄博继续教育",
}
DEFAULT_COMPONENT_VERSION = "2026.12.24"
ALLOWED_TOP_DIRS = ("core/", "tools/", "ai/", "资源/")
META_NAMES = ("patch.json", "rules_patch.json")
MANAGED_NAMES = ("update/version.json", "update/components.json")
MAX_MANIFEST_BYTES = 1024 * 1024
MAX_PATCH_META_BYTES = 128 * 1024
MAX_RULES_PATCH_BYTES = 1024 * 1024
MAX_PACKAGE_BYTES = 30 * 1024 * 1024
MAX_EXTRACT_BYTES = 80 * 1024 * 1024
MAX_MEMBERS = 3000
MAX_STATE_ITEMS = 60
# 旧文件自动清理策略（启动确认成功后 best-effort 执行；见 cleanup_old_files）
KEEP_BACKUPS = 3          # 保留最近多少批更新备份（另：未确认/事务中/最近一批用于回滚的备份无条件保留）
KEEP_DOWNLOADS = 5        # 下载目录保留最近多少个 *.zip 更新包
LOG_KEEP_DAYS = 30        # data/logs/学习日志_*.txt 保留最近多少天
LOG_NAME_PREFIX = "学习日志_"
_DIGEST_INFO_SHA256 = bytes.fromhex("3031300d060960864801650304020105000420")


class UpdateError(Exception):
    """更新过程中的可预期错误（直接展示给用户）。"""


@dataclass
class ComponentUpdate:
    component: str = ""
    version: str = ""
    installed: str = "0.0.0"
    title: str = ""
    notes: list = field(default_factory=list)
    published: str = ""
    url: str = ""
    sha256: str = ""
    size: int = 0
    requires_core: str = "0.0.0"
    min_framework: str = "0.0.0"

    @property
    def display_title(self) -> str:
        return self.title or COMPONENT_TITLES.get(self.component, self.component)


@dataclass
class UpdateInfo:
    current: str = "0.0.0"
    framework: str = ""
    installed: dict = field(default_factory=dict)
    updates: list = field(default_factory=list)
    blocked: list = field(default_factory=list)
    source: str = ""
    error: str = ""
    framework_required: bool = False
    latest_version: str = ""
    min_framework: str = "0.0.0"

    @property
    def available(self) -> bool:
        return bool(self.updates) and not self.framework_required

    @property
    def version(self) -> str:
        return self.latest_version or self.current

    @property
    def title(self) -> str:
        return "适配更新"

    @property
    def notes(self) -> list:
        out = []
        for cu in self.updates:
            for n in cu.notes or []:
                out.append(f"【{cu.display_title}】{n}")
        for cu in self.blocked:
            out.append(f"【暂不可装·{cu.display_title}】需核心组件 ≥ v{cu.requires_core}")
        return out

    @property
    def update_summary(self) -> str:
        return "、".join(f"{cu.display_title} v{cu.version}" for cu in self.updates)


# ------------------------------------------------------------------
# 路径 / 版本 / 组件状态
# ------------------------------------------------------------------
def _root(root=None) -> Path:
    return Path(root) if root is not None else paths.app_dir()


def is_development_tree(root=None) -> bool:
    """只检查程序根目录；兼容 Git 工作树的 .git 文件，不误判仓库内的独立安装包。"""
    return (_root(root) / ".git").exists()


def _require_install_tree(root=None):
    if is_development_tree(root):
        raise UpdateError("开发目录已保护，请在独立安装目录中更新或回滚。")


def _data(data=None) -> Path:
    return Path(data) if data is not None else paths.data_dir()


def _update_dir(data=None) -> Path:
    d = _data(data) / "更新"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _read_json(path: Path, default=None):
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, (dict, list)) else default
    except Exception:
        return default


def _write_json_atomic(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def version_file(root=None) -> Path:
    return _root(root) / "update" / "version.json"


def components_file(root=None) -> Path:
    return _root(root) / "update" / "components.json"


def _vtuple(v) -> tuple:
    nums = [int(x) for x in re.findall(r"\d+", str(v or ""))[:4]]
    return tuple(nums + [0] * (4 - len(nums)))


def compare_versions(a, b) -> int:
    ta, tb = _vtuple(a), _vtuple(b)
    return (ta > tb) - (ta < tb)


def validate_version(value, *, dependency=False) -> str:
    """发布版本必须是实际日历日期；旧式依赖下限（如 1.2.0）仍可读取。"""
    from datetime import date
    v = str(value or "").strip()
    if dependency and re.fullmatch(r"[0-9]{1,3}\.[0-9]+\.[0-9]+", v):
        return v
    if not re.fullmatch(r"[0-9]{4}\.[0-9]{2}\.[0-9]{2}(?:\.[1-9][0-9]{0,8})?", v):
        raise UpdateError(f"版本号格式应为 YYYY.MM.DD 或 YYYY.MM.DD.N（正整数修订号）：{v}")
    try:
        date(*map(int, v.split(".")[:3]))
    except ValueError as exc:
        raise UpdateError(f"版本号日期不存在：{v}") from exc
    return v


def validate_entry_versions(entry):
    if not isinstance(entry, dict):
        raise UpdateError("版本条目格式错误")
    validate_version(entry.get("version"))
    for field in ("min_framework", "requires_core"):
        validate_version(entry.get(field) or "0.0.0", dependency=True)


def today_version(now=None) -> str:
    """按日期生成版本号（YYYY.MM.DD）：不传 now 取当前本地日期。"""
    t = time.localtime() if now is None else now
    return time.strftime("%Y.%m.%d", t)


def next_version(component: str, root=None, manifest_path=None, today: str = "") -> str:
    """自动生成组件的下一个日期版本号（默认今天 YYYY.MM.DD）。

    规则：基准 = today；若基准不高于「已安装版本」或已有 manifest 中该组件版本，
    则自动追加 .1、.2…（保证版本单调递增，同一天可多次发布）。
    """
    if component not in COMPONENTS:
        raise UpdateError(f"未知组件：{component}")
    base = str(today or today_version()).strip()
    base = validate_version(base)
    floor = validate_version(installed_components(root).get(component, "0.0.0"), dependency=True)
    if manifest_path:
        raw = _read_json(Path(manifest_path), {})
        if isinstance(raw, dict) and isinstance(raw.get("components"), dict):
            ent = raw["components"].get(component)
            if isinstance(ent, dict):
                v = validate_version(ent.get("version"))
                if compare_versions(v, floor) > 0:
                    floor = v
    # 基准日期早于已装/清单版本（例如手工传了更早的日期或本机日期偏慢）时，
    # 改用较高版本的日期为基准，保证新版本一定高于已装版本（只升不降）。
    if compare_versions(base, floor) > 0:
        return base
    day = ".".join(floor.split(".")[:3])
    return validate_version(f"{day}.{_vtuple(floor)[3] + 1}")


def current_version(root=None) -> str:
    raw = _read_json(version_file(root), {})
    v = str((raw or {}).get("version") or "").strip() if isinstance(raw, dict) else ""
    if v:
        return v
    comps = installed_components(root)
    return max(comps.values(), key=_vtuple) if comps else "0.0.0"


def installed_components(root=None) -> dict:
    """各组件已安装版本；无记录时以 update/version.json 的值初始化全部组件。"""
    base = {k: DEFAULT_COMPONENT_VERSION for k in COMPONENTS}
    raw = _read_json(components_file(root), {})
    if isinstance(raw, dict) and isinstance(raw.get("components"), dict):
        for k in COMPONENTS:
            v = raw["components"].get(k)
            if v:
                base[k] = str(v)
    else:
        raw_v = _read_json(version_file(root), {})
        v = str((raw_v or {}).get("version") or "").strip() if isinstance(raw_v, dict) else ""
        if v and v != "0.0.0":
            base = {k: v for k in COMPONENTS}
    return base


def framework_version() -> str:
    from . import __version__

    return str(__version__)


def _effective_framework_version(root=None) -> str:
    """当前「生效」的框架版本：取内存里的框架版本与本机已装 core 组件版本的较大值。

    批量更新时 core 包先安装：装完后磁盘上的 core 版本已是新版（update/components.json 由更新器写入），
    但本进程内存里的 __version__ 还是启动时的旧值。后续模块包的 min_framework 校验若只看内存值，
    会把「老框架 + 同批新 core + 新模块」误判为「需要新版离线框架」而整批回滚（跨多个大版本升级时必现）。
    取两者较大值让同一批里 core 先把框架带上去、模块再跟着装；也不会把更旧的磁盘值当成新版。
    """
    fw = framework_version()
    try:
        core_ver = str(installed_components(root).get("core") or "0.0.0")
    except Exception:
        core_ver = "0.0.0"
    try:
        if compare_versions(core_ver, fw) > 0:
            return core_ver
    except Exception:
        pass
    return fw


# ------------------------------------------------------------------
# 签名校验（RSA PKCS#1 v1.5 + SHA-256，纯标准库验证）
# ------------------------------------------------------------------
def canonical_json(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _load_pubkey():
    """本版本不含更新签名公钥：任何更新包都无法通过校验。"""
    return None


def verify_signature(message: bytes, signature_b64: str, pubkey=None) -> bool:
    """验证 base64 编码的 RSA-SHA256 PKCS#1 v1.5 签名。"""
    try:
        key = pubkey or _load_pubkey()
        if not key:
            return False
        n, e = key
        k = (n.bit_length() + 7) // 8
        sig = base64.b64decode(str(signature_b64 or "").encode("ascii"), validate=True)
        if len(sig) != k:
            return False
        s = int.from_bytes(sig, "big")
        if s >= n:
            return False
        em = pow(s, e, n).to_bytes(k, "big")
        digest = hashlib.sha256(message).digest()
        di = _DIGEST_INFO_SHA256 + digest
        if k < len(di) + 11:
            return False
        expected = b"\x00\x01" + b"\xff" * (k - len(di) - 3) + b"\x00" + di
        return hmac.compare_digest(em, expected)
    except Exception:
        return False


def verify_signed_obj(obj: dict, pubkey=None) -> bool:
    """校验带 signature 字段的 JSON 对象（签名对象为去掉 signature 后的规范化 JSON）。"""
    if not isinstance(obj, dict):
        return False
    sig = obj.get("signature")
    if not sig:
        return False
    body = {k: v for k, v in obj.items() if k != "signature"}
    return verify_signature(canonical_json(body), str(sig), pubkey)


# ------------------------------------------------------------------
# 配置
# ------------------------------------------------------------------
def config_path(data=None) -> Path:
    return _update_dir(data) / "config.json"


def load_config(data=None) -> dict:
    """公开版只保留更新源（默认为空），仅支持手动升级。"""
    cfg = {"sources": list(DEFAULT_SOURCES)}
    raw = _read_json(config_path(data), {})
    if isinstance(raw, dict):
        srcs = raw.get("sources")
        if isinstance(srcs, list) and [s for s in srcs if isinstance(s, str) and s.strip()]:
            cfg["sources"] = [s.strip() for s in srcs if isinstance(s, str) and s.strip()]
    return cfg


def save_config(cfg: dict, data=None) -> None:
    out = {"sources": list(cfg.get("sources") or DEFAULT_SOURCES)}
    _write_json_atomic(config_path(data), out)


# ------------------------------------------------------------------
# 清单检查
# ------------------------------------------------------------------
def _is_github_api(url: str) -> bool:
    try:
        return urllib.parse.urlparse(url).netloc.lower() == "api.github.com"
    except Exception:
        return False


def _http_error_text(code: int, has_token: bool) -> str:
    if code == 401:
        return "更新访问被拒绝（未配置更新凭据）"
    if code == 403:
        return "更新访问被拒绝或请求过于频繁，请稍后再试"
    if code == 404:
        return "更新文件不存在或无法访问"
    return f"GitHub 接口返回 HTTP {code}"


def _github_token() -> str:
    """本版本不内置任何更新凭据。"""
    return ""


def _request_headers(url: str) -> dict:
    headers = {"User-Agent": USER_AGENT, "Cache-Control": "no-cache", "Pragma": "no-cache"}
    if _is_github_api(url):
        token = _github_token()
        if token:
            headers["Authorization"] = "Bearer " + token
        headers["Accept"] = "application/vnd.github.raw+json"
    return headers


def _http_get(url: str, timeout: float):
    req = urllib.request.Request(url, headers=_request_headers(url))
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        e.close()
        if e.code in (401, 403, 404) and _is_github_api(url):
            raise UpdateError(_http_error_text(e.code, "Authorization" in req.headers)) from e
        raise


def _resolve_download_url(source_url: str, rel_url: str) -> str:
    """把清单里的相对更新包地址解析为绝对地址；兼容 GitHub contents API 清单地址。"""
    rel = str(rel_url or "").strip()
    if re.match(r"^https?://", rel, re.I):
        return rel
    m = re.match(r"^(https://api\.github\.com/repos/[^/]+/[^/]+/contents/)(.+?)(?:\?([^#]*))?$", source_url)
    if m:
        base, path, query = m.group(1), m.group(2), m.group(3) or ""
        directory = path.rsplit("/", 1)[0] if "/" in path else ""
        joined = posixpath.normpath((directory + "/" if directory else "") + rel.lstrip("/"))
        out = base + urllib.parse.quote(joined, safe="/")
        ref = urllib.parse.parse_qs(query).get("ref", [""])[0]
        if ref:
            out += "?ref=" + urllib.parse.quote(ref, safe="")
        return out
    return urllib.parse.urljoin(source_url, rel)


def _fetch_json(url: str, timeout: float) -> dict:
    with _http_get(url, timeout) as resp:
        raw = resp.read(MAX_MANIFEST_BYTES + 1)
    if len(raw) > MAX_MANIFEST_BYTES:
        raise UpdateError("更新清单过大")
    try:
        return json.loads(raw.decode("utf-8-sig"))
    except Exception as e:
        raise UpdateError(f"更新清单不是合法 JSON：{e}") from e


def _fetch_json_retry(url: str, timeout: float, attempts: int = 2) -> dict:
    """读取更新清单：网络瞬断/5xx 重试一次；签名/格式等问题不重试（由上层换源）。"""
    last = None
    for i in range(attempts):
        try:
            return _fetch_json(url, timeout)
        except Exception as e:
            last = e
            if i + 1 < attempts and not isinstance(e, UpdateError):
                time.sleep(0.5)
                continue
            raise
    raise last if isinstance(last, Exception) else UpdateError("无法获取更新清单")


def _parse_entry(comp: str, raw: dict, source_url: str) -> dict:
    if not isinstance(raw, dict):
        raise UpdateError(f"组件 {comp} 的清单格式错误")
    version = str(raw.get("version") or "").strip()
    if not version:
        raise UpdateError(f"组件 {comp} 缺少版本号")
    validate_entry_versions(raw)
    url = str(raw.get("url") or "").strip()
    if not url:
        raise UpdateError(f"组件 {comp} 缺少更新包地址")
    sha = str(raw.get("sha256") or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", sha):
        raise UpdateError(f"组件 {comp} 缺少合法的 sha256")
    notes = raw.get("notes") or []
    if isinstance(notes, str):
        notes = [ln.strip() for ln in notes.splitlines() if ln.strip()]
    if not isinstance(notes, list):
        notes = []
    try:
        size = max(0, int(raw.get("size") or 0))
    except Exception:
        size = 0
    return {
        "component": comp,
        "version": version,
        "title": str(raw.get("title") or "").strip(),
        "notes": [str(n) for n in notes],
        "published": str(raw.get("published") or "").strip(),
        "url": _resolve_download_url(source_url, url),
        "sha256": sha,
        "size": size,
        "requires_core": str(raw.get("requires_core") or "0.0.0").strip(),
        "min_framework": str(raw.get("min_framework") or "0.0.0").strip(),
    }


def check_update(sources=None, timeout: float = 6.0, root=None, data=None) -> UpdateInfo:
    """依次尝试更新源，校验清单签名并解析各组件更新（网络/校验失败写入 info.error，不抛异常）。"""
    root_p, data_p = _root(root), _data(data)
    installed = installed_components(root_p)
    fw_now = _effective_framework_version(root_p)
    info = UpdateInfo(current=current_version(root_p), framework=fw_now, installed=installed)
    if sources is None:
        sources = load_config(data_p).get("sources") or DEFAULT_SOURCES
    if not sources:
        info.error = APP_UPDATE_NOTICE
        return info
    errors = []
    for src in sources:
        try:
            raw = _fetch_json_retry(src, timeout)
            if not isinstance(raw, dict):
                raise UpdateError("更新清单格式错误")
            try:
                schema = int(raw.get("schema") or 0)
            except Exception:
                schema = 0
            if schema > SCHEMA:
                raise UpdateError("更新清单版本过新，请下载新版离线框架")
            if schema < SCHEMA:
                raise UpdateError("更新清单格式过旧（需 schema 2）")
            if not raw.get("signature"):
                raise UpdateError("更新清单缺少签名，已拒绝")
            if not verify_signed_obj(raw):
                raise UpdateError("更新清单签名校验失败（可能被篡改或公钥不匹配）")
            comps = raw.get("components")
            if not isinstance(comps, dict) or not comps:
                raise UpdateError("更新清单没有组件信息")
            parsed = {}
            for comp in COMPONENTS:
                if comp in comps:
                    parsed[comp] = _parse_entry(comp, comps[comp], src)
            if not parsed:
                raise UpdateError("更新清单没有可识别的组件")
            min_fw = validate_version(raw.get("min_framework") or "0.0.0", dependency=True)
            latest_version = max((e["version"] for e in parsed.values()), key=_vtuple)
            info = UpdateInfo(
                current=current_version(root_p), framework=fw_now, installed=installed,
                source=src, latest_version=latest_version, min_framework=min_fw,
            )
            # 选出比已安装新的组件
            newer = []
            for comp in COMPONENTS:
                entry = parsed.get(comp)
                if entry and compare_versions(entry["version"], installed.get(comp, "0.0.0")) > 0:
                    newer.append(entry)
            # core 更新包 = 整个软件（含主程序/界面/核心/全部模块适配），自带新框架版本，
            # 因此有 core 更新时不因当前框架版本拦截；只有没有 core 更新时才要求先换离线框架。
            has_core_update = any(e["component"] == "core" for e in newer)
            if not has_core_update:
                if compare_versions(info.framework, min_fw) < 0:
                    info.framework_required = True
                    info.error = f"需要更新离线框架（当前 v{info.framework}，要求 ≥ v{min_fw}）"
                    return info
                for entry in newer:
                    if compare_versions(entry["min_framework"], info.framework) > 0:
                        info.framework_required = True
                        comp_name = COMPONENT_TITLES.get(entry["component"], entry["component"])
                        info.error = f"组件「{comp_name}」需要框架 ≥ v{entry['min_framework']}（当前 v{info.framework}）"
                        return info
            by_comp = {e["component"]: e for e in newer}
            # 依赖：模块更新需要核心版本（本次同时有核心更新时，以更新后的核心为准）
            effective_core = by_comp.get("core", {}).get("version") or installed.get("core", "0.0.0")
            updates, blocked = [], []
            for entry in newer:
                comp = entry["component"]
                cu = ComponentUpdate(
                    component=comp, version=entry["version"], installed=installed.get(comp, "0.0.0"),
                    title=entry["title"], notes=entry["notes"], published=entry["published"],
                    url=entry["url"], sha256=entry["sha256"], size=entry["size"],
                    requires_core=entry["requires_core"], min_framework=entry["min_framework"],
                )
                if comp != "core" and compare_versions(effective_core, entry["requires_core"]) < 0:
                    blocked.append(cu)
                else:
                    updates.append(cu)
            # 核心优先应用，确保模块依赖先满足
            updates.sort(key=lambda cu: (0 if cu.component == "core" else 1, COMPONENTS.index(cu.component)))
            info.updates = updates
            info.blocked = blocked
            return info
        except Exception as e:
            errors.append(f"{src} → {e}")
            continue
    info.error = "；".join(errors) if errors else "没有可用的更新源"
    return info


# ------------------------------------------------------------------
# 下载
# ------------------------------------------------------------------
def _safe_name(text: str) -> str:
    return re.sub(r"[^0-9A-Za-z._-]+", "_", str(text))[:64] or "patch"


def download_update(cu: ComponentUpdate, progress_cb=None, timeout: float = 30.0, data=None) -> Path:
    """下载组件更新包到 数据/更新/下载/，校验大小与 SHA256 后返回路径。

    已下载且校验通过的同一版本包直接复用（不重复联网下载）；
    网络瞬断/5xx/下载不完整/哈希不符会自动重试（最多 4 次），仍失败才报错；不会留下半成品。
    """
    url = str(cu.url or "")
    expected = str(cu.sha256 or "").lower()
    if not url:
        raise UpdateError("更新清单缺少更新包地址")
    if not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise UpdateError("更新清单缺少合法的 sha256")
    dest_dir = _update_dir(data) / "下载"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{_safe_name(cu.component)}-{_safe_name(cu.version)}.zip"
    # 缓存与网络下载执行相同大小限制；错误或损坏的缓存不影响重新下载。
    if cu.size and cu.size > MAX_PACKAGE_BYTES:
        raise UpdateError("更新包超过大小上限")
    try:
        size = dest.stat().st_size
        if (dest.is_file() and not dest.is_symlink() and 0 < size <= MAX_PACKAGE_BYTES
                and (not cu.size or size == cu.size)):
            with dest.open("rb") as f:
                cached = f.read(size + 1)
            if len(cached) == size and hashlib.sha256(cached).hexdigest() == expected:
                if progress_cb:
                    try:
                        progress_cb(1.0)
                    except Exception:
                        pass
                return dest
    except OSError:
        pass
    tmp = dest.with_suffix(".zip.part")
    attempts = 4
    last_err = None
    for attempt in range(attempts):
        got = 0
        digest = hashlib.sha256()
        try:
            try:
                if tmp.exists():
                    tmp.unlink()
            except Exception:
                pass
            with _http_get(url, timeout) as resp, open(tmp, "wb") as f:
                total = int(resp.headers.get("Content-Length") or 0) or int(cu.size or 0)
                while True:
                    chunk = resp.read(262144)
                    if not chunk:
                        break
                    got += len(chunk)
                    if got > MAX_PACKAGE_BYTES:
                        raise UpdateError("更新包超过大小上限")
                    digest.update(chunk)
                    f.write(chunk)
                    if progress_cb and total > 0:
                        try:
                            progress_cb(min(1.0, got / total))
                        except Exception:
                            pass
            if got == 0:
                raise UpdateError("下载到的更新包为空")
            if cu.size and got != cu.size:
                raise UpdateError(f"更新包大小与清单不一致（{got} ≠ {cu.size}）")
            if digest.hexdigest() != expected:
                raise UpdateError("更新包校验失败（SHA256 不一致），已丢弃")
            os.replace(tmp, dest)
            return dest
        except UpdateError as e:
            last_err = e
            msg = str(e)
            retryable = ("为空" in msg or "大小与清单不一致" in msg or "校验失败" in msg)
            if attempt + 1 < attempts and retryable:
                time.sleep(0.4)
                continue
            raise
        except Exception as e:
            last_err = e
            if attempt + 1 < attempts:
                time.sleep(0.4 * (attempt + 1))
                continue
            raise UpdateError(f"下载更新包失败：{e}") from e
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except Exception:
                pass
    if isinstance(last_err, UpdateError):
        raise last_err
    raise UpdateError(f"下载更新包失败：{last_err}")


# ------------------------------------------------------------------
# 白名单 / 备份
# ------------------------------------------------------------------
def _clean_member_name(raw_name: str) -> str:
    name = raw_name.replace("\\", "/")
    if "\x00" in name or name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        raise UpdateError(f"更新包包含非法路径：{raw_name}")
    parts = name.split("/")
    if ".." in parts or "." in parts or any(p == "" for p in parts[:-1]):
        raise UpdateError(f"更新包包含非法路径：{raw_name}")
    return name


def _is_safe_relative(name: str) -> bool:
    try:
        _clean_member_name(name)
        return True
    except UpdateError:
        return False


def _component_allows(component: str, name: str) -> bool:
    if name in MANAGED_NAMES:
        return False
    if component == "core":
        # core 更新包 = 整个软件：主程序/界面/核心/全部模块适配/工具/资源/功能清单
        if name in ("main.py", "bootstrap.py", "requirements.txt", "update/features.json"):
            return True
        if name.startswith(("core/", "tools/", "ai/", "资源/")):
            return True
        return False
    if name in ("main.py", "bootstrap.py", "requirements.txt", "update/features.json"):
        return False
    if name.startswith("core/smartedu/"):
        return component == "smartedu"
    if name.startswith("core/dangjian/"):
        return component == "dangjian"
    if name.startswith("core/sdzb/"):
        return component == "sdzb"
    if name == "core/site_ylxue.py":
        return component == "ylxue"
    if name == "core/site_qlteacher.py":
        return component == "qlteacher"
    return False


def _merge_dict(base: dict, override: dict) -> dict:
    out = dict(base or {})
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge_dict(out[k], v)
        else:
            out[k] = v
    return out


def _clear_pycache(root: Path) -> None:
    for base, dirs, _files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in {"数据", "runtime", ".venv", ".git", ".workbuddy", "release"}]
        for d in list(dirs):
            if d == "__pycache__":
                shutil.rmtree(os.path.join(base, d), ignore_errors=True)
                dirs.remove(d)


# ------------------------------------------------------------------
# 状态 / 通知 / 事务 / 健康检查
# ------------------------------------------------------------------
def _state_path(data=None) -> Path:
    return _update_dir(data) / "state.json"


def load_state(data=None) -> dict:
    raw = _read_json(_state_path(data), {})
    base = {"applied": [], "history": [], "notices": []}
    if isinstance(raw, dict):
        for k in ("applied", "history", "notices"):
            if isinstance(raw.get(k), list):
                base[k] = raw[k]
    return base


def _save_state(state: dict, data=None) -> None:
    state["applied"] = list(state.get("applied") or [])[-MAX_STATE_ITEMS:]
    state["history"] = list(state.get("history") or [])[-MAX_STATE_ITEMS * 2:]
    state["notices"] = list(state.get("notices") or [])[-10:]
    _write_json_atomic(_state_path(data), state)


def _add_notice(data, notice: dict) -> None:
    st = load_state(data)
    st["notices"].append(notice)
    _save_state(st, data)


def pop_boot_notices(data=None) -> list:
    st = load_state(data)
    notices = list(st.get("notices") or [])
    if notices:
        st["notices"] = []
        _save_state(st, data)
    return notices


def _journal_path(data=None) -> Path:
    return _update_dir(data) / "事务.json"


def _journal_data(data=None) -> dict:
    raw = _read_json(_journal_path(data), {})
    return raw if isinstance(raw, dict) else {}


def _journal_add(data, batch: str, backup_name: str) -> None:
    j = _journal_data(data)
    if _journal_path(data).exists() and j.get("batch") != batch:
        raise UpdateError("存在未完成的更新事务，不能覆盖")
    backups = j.get("backups") if isinstance(j.get("backups"), list) else []
    backups.append(backup_name)
    _write_json_atomic(_journal_path(data), {"batch": batch, "backups": backups, "time": time.strftime("%Y-%m-%d %H:%M:%S")})


def _journal_remove(data, backup_name: str) -> None:
    j = _journal_data(data)
    backups = [b for b in (j.get("backups") or []) if b != backup_name]
    if not backups:
        _clear_journal(data)
    else:
        j["backups"] = backups
        _write_json_atomic(_journal_path(data), j)


def _clear_journal(data=None) -> None:
    try:
        _journal_path(data).unlink(missing_ok=True)
    except OSError as exc:
        raise UpdateError("更新事务文件被占用，无法完成操作，请解除占用并重启恢复") from exc


def _health_path(data=None) -> Path:
    return _update_dir(data) / "健康检查.json"


def load_health(data=None) -> dict | None:
    raw = _read_json(_health_path(data), None)
    return raw if isinstance(raw, dict) else None


def _require_idle_update(data):
    if _journal_path(data).exists():
        raise UpdateError("上一次更新事务未完成，请重启软件恢复后再试")
    if _health_path(data).exists():
        raise UpdateError("上一次更新尚未完成启动确认，请重启软件后再试")


def _clear_health(data=None) -> None:
    try:
        _health_path(data).unlink(missing_ok=True)
    except OSError as exc:
        raise UpdateError("健康检查文件仍被占用，请解除占用后重试") from exc


def _backup_dir(data, name: str) -> Path:
    return _update_dir(data) / "备份" / str(name)


def _file_digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _restore_file(src, target, digests, key, check_only):
    if digests is not None and (not isinstance(digests, dict) or digests.get(key) != _file_digest(src)):
        raise UpdateError(f"备份内容损坏：{key}")
    if check_only:
        return
    import tempfile
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".restore-") as tmp:
        staged = Path(tmp) / "copy"
        shutil.copy2(src, staged)
        if _file_digest(staged) != (digests[key] if digests is not None else _file_digest(src)):
            raise UpdateError(f"恢复副本校验失败：{key}")
        os.replace(staged, target)


def _restore_backup(bdir: Path, root: Path, data: Path, *, check_only=False) -> None:
    meta = _read_json(bdir / "backup.json", None)
    if not isinstance(meta, dict) or not isinstance(meta.get("files"), dict):
        raise UpdateError(f"备份信息损坏：{bdir}")
    if not meta["files"] and not meta.get("rules"):
        raise UpdateError(f"备份清单为空：{bdir}")
    digests = meta.get("digests")
    root_resolved = root.resolve()
    for name, existed in meta["files"].items():
        if not isinstance(name, str) or not _is_safe_relative(name) or not isinstance(existed, bool):
            raise UpdateError(f"备份文件清单损坏：{bdir}")
        target = (root_resolved / name).resolve()
        if not _safe_child(root_resolved, target) or target.is_relative_to(data.resolve()) or target.is_relative_to(root_resolved / "数据"):
            raise UpdateError(f"备份路径越界：{name}")
        if target.is_dir():
            raise UpdateError(f"回滚目标是目录：{target}")
        if existed:
            src = bdir / "files" / name
            if not src.is_file() or not _safe_child(bdir, src.resolve()):
                raise UpdateError(f"备份文件缺失或越界：{src}")
            _restore_file(src, target, digests, "files/" + name, check_only)
        elif not check_only and target.exists():
            target.unlink()
    rules_state = meta.get("rules")
    rules_file = data / "rules.json"
    if rules_state not in (None, "backup", "absent") or (rules_state and rules_file.is_dir()):
        raise UpdateError(f"规则备份状态损坏：{bdir}")
    rules_backup = bdir / "rules.json"
    if rules_state == "backup":
        if not rules_backup.is_file() or not _safe_child(bdir, rules_backup):
            raise UpdateError(f"规则备份文件缺失：{rules_backup}")
        _restore_file(rules_backup, rules_file, digests, "rules.json", check_only)
    if check_only:
        return
    if rules_state == "absent":
        rules_file.unlink(missing_ok=True)
    _clear_pycache(root / "core")
    _clear_pycache(root)


def _rollback_backups(backups, root: Path, data: Path, action: str, *,
                      health: dict | None = None, journal: dict | None = None) -> list:
    """按应用逆序完整恢复备份；全部成功后才提交 state 变更。

    传入 health/journal 时在历史中记录对应的恢复凭据：若文件已恢复但记录文件
    被占用无法删除，下次启动可据此跳过重复回滚，只重试清理。
    """
    if not isinstance(backups, list) or not all(isinstance(b, str) and b.strip() for b in backups):
        raise UpdateError("回滚备份清单损坏")
    names = backups
    if not names:
        raise UpdateError("回滚备份清单为空")
    if len(set(names)) != len(names):
        raise UpdateError("回滚备份清单重复")
    restored_names = set()
    for name in reversed(names):
        if not _is_safe_relative(name) or "/" in name or "\\" in name:
            raise UpdateError(f"回滚备份名称无效：{name}")
        bdir = _backup_dir(data, name)
        if not bdir.is_dir() or not (bdir / "backup.json").is_file():
            raise UpdateError(f"回滚备份缺失：{bdir}")
        _restore_backup(bdir, root, data, check_only=True)
    if action == "rollback":
        # 手动恢复也要能从断电或文件占用中重试，且不能覆盖安装时留下的事务。
        if _journal_path(data).exists():
            raise UpdateError("存在未完成的事务，请重启恢复后再试")
        _write_json_atomic(_journal_path(data), {"batch": f"restore_{time.time_ns()}", "backups": names})
    for name in reversed(names):
        _restore_backup(_backup_dir(data, name), root, data)
        restored_names.add(name)
    state = load_state(data)
    remaining, removed = [], []
    for rec in state.get("applied") or []:
        if isinstance(rec, dict) and rec.get("backup") in restored_names:
            removed.append(rec)
        else:
            remaining.append(rec)
    state["applied"] = remaining
    entry = {
        "action": action,
        "components": [{"component": r.get("component"), "from": r.get("version"), "to": r.get("previous")} for r in removed],
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    if isinstance(health, dict):
        entry["health"] = health
    if isinstance(journal, dict):
        entry["journal"] = journal
    state["history"].append(entry)
    _save_state(state, data)
    _clear_pycache(root / "core")
    _clear_pycache(root)
    return removed


# ------------------------------------------------------------------
# 应用更新包
# ------------------------------------------------------------------
def _apply_one(package_path, expected_version=None, expected_component=None, root=None, data=None,
               batch_id: str = "", write_health: bool = True) -> dict:
    _require_install_tree(root)
    pkg = Path(package_path)
    root_p, data_p = _root(root), _data(data)
    if not pkg.is_file():
        raise UpdateError(f"找不到更新包：{pkg}")
    if not zipfile.is_zipfile(pkg):
        raise UpdateError("所选文件不是合法的更新包（zip）")
    cur_comps = installed_components(root_p)
    try:
        zf = zipfile.ZipFile(pkg)
    except Exception as e:
        raise UpdateError(f"无法打开更新包：{e}") from e
    with zf:
        names = zf.namelist()
        if len(names) > MAX_MEMBERS:
            raise UpdateError("更新包文件数量过多")
        if "patch.json" not in names:
            raise UpdateError("更新包缺少 patch.json")
        pi = zf.getinfo("patch.json")
        if pi.file_size > MAX_PATCH_META_BYTES:
            raise UpdateError("patch.json 过大")
        try:
            meta = json.loads(zf.read(pi).decode("utf-8-sig"))
        except Exception as e:
            raise UpdateError(f"patch.json 解析失败：{e}") from e
        if not isinstance(meta, dict):
            raise UpdateError("patch.json 格式错误")
        try:
            schema = int(meta.get("schema") or 0)
        except Exception:
            schema = 0
        if schema > SCHEMA:
            raise UpdateError("更新包格式过新，请下载新版框架")
        if schema < SCHEMA:
            raise UpdateError("更新包格式过旧")
        comp = str(meta.get("component") or "").strip()
        if comp not in COMPONENTS:
            raise UpdateError(f"更新包组件未知：{comp or '（空）'}")
        version = str(meta.get("version") or "").strip()
        if not version:
            raise UpdateError("patch.json 缺少版本号")
        validate_entry_versions(meta)
        if expected_component and comp != expected_component:
            raise UpdateError(f"更新包组件（{comp}）与清单（{expected_component}）不一致")
        if expected_version and version != str(expected_version).strip():
            raise UpdateError(f"更新包版本（{version}）与清单（{expected_version}）不一致")
        prev_ver = cur_comps.get(comp, "0.0.0")
        if compare_versions(version, prev_ver) <= 0:
            raise UpdateError(f"该更新包（{COMPONENT_TITLES.get(comp, comp)} v{version}）不高于已装版本 v{prev_ver}，无需安装")
        min_fw = str(meta.get("min_framework") or "0.0.0")
        # core 包自带整个软件的新源码（含最新框架代码），可把旧框架直接升级到新版本，不受当前框架版本限制。
        # 模块包按「生效框架版本」判断：同批里 core 已先安装并写入新版本号（内存里的框架号还是旧的），
        # 用 _effective_framework_version 才不会把跨版本批量升级误判成需要新版离线框架。
        if comp != "core" and compare_versions(_effective_framework_version(root_p), min_fw) < 0:
            raise UpdateError(f"此更新需要框架版本 ≥ v{min_fw}（当前 v{_effective_framework_version(root_p)}），请下载新版离线框架")
        requires_core = str(meta.get("requires_core") or "0.0.0")
        if comp != "core" and compare_versions(cur_comps.get("core", "0.0.0"), requires_core) < 0:
            raise UpdateError(
                f"该更新需要核心组件 ≥ v{requires_core}（当前 v{cur_comps.get('core', '0.0.0')}），"
                "请先更新核心组件或整体更新")

        members = []
        total = 0
        for zi in zf.infolist():
            if zi.is_dir():
                continue
            name = _clean_member_name(zi.filename)
            if (zi.external_attr >> 16) & 0o170000 == 0o120000:
                raise UpdateError(f"更新包包含符号链接：{zi.filename}")
            if name in META_NAMES:
                continue
            if name in MANAGED_NAMES:
                raise UpdateError(f"更新包不得包含版本清单文件：{name}")
            if not _component_allows(comp, name):
                raise UpdateError(f"更新包包含不属于「{COMPONENT_TITLES.get(comp, comp)}」或不允许的文件：{name}")
            total += zi.file_size
            if total > MAX_EXTRACT_BYTES:
                raise UpdateError("更新包解压后体积过大")
            members.append((zi, name))

        rules_patch = None
        rules_raw = None
        if "rules_patch.json" in names:
            ri = zf.getinfo("rules_patch.json")
            if ri.file_size > MAX_RULES_PATCH_BYTES:
                raise UpdateError("rules_patch.json 过大")
            rules_raw = zf.read(ri)
            try:
                rules_patch = json.loads(rules_raw.decode("utf-8-sig"))
            except Exception as e:
                raise UpdateError(f"rules_patch.json 解析失败：{e}") from e
            if not isinstance(rules_patch, dict):
                raise UpdateError("rules_patch.json 必须是 JSON 对象")

        staging = _update_dir(data_p) / "暂存" / f"{_safe_name(comp)}-{_safe_name(version)}_{int(time.time() * 1000)}"
        staging.mkdir(parents=True, exist_ok=True)
        try:
            # 解压到暂存目录并计算 content_hash（含 rules_patch.json，规则补丁同样受签名保护）
            member_hashes = {}
            for zi, name in sorted(members, key=lambda x: x[1]):
                dest = (staging / name).resolve()
                if not str(dest).lower().startswith(str(staging.resolve()).lower() + os.sep):
                    raise UpdateError(f"更新包路径越界：{name}")
                dest.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(zi) as src, open(dest, "wb") as out:
                    shutil.copyfileobj(src, out, 1024 * 256)
                h = hashlib.sha256()
                with open(dest, "rb") as rf:
                    while True:
                        b = rf.read(1024 * 256)
                        if not b:
                            break
                        h.update(b)
                member_hashes[name] = h.hexdigest()
            if rules_raw is not None:
                member_hashes["rules_patch.json"] = hashlib.sha256(rules_raw).hexdigest()
            files_hash = hashlib.sha256()
            for nm in sorted(member_hashes):
                files_hash.update(nm.encode("utf-8"))
                files_hash.update(b"\0")
                files_hash.update(member_hashes[nm].encode("ascii"))
                files_hash.update(b"\n")
            content_hash = str(meta.get("content_hash") or "").strip().lower()
            signature = str(meta.get("signature") or "").strip()
            if not content_hash or not signature:
                raise UpdateError("更新包缺少签名/校验信息，已拒绝安装")
            if not hmac.compare_digest(content_hash, files_hash.hexdigest()):
                raise UpdateError("更新包内容校验失败（content_hash 不一致），已拒绝安装")
            if not verify_signed_obj(meta):
                raise UpdateError("更新包签名校验失败（不是管理员发布的合法更新包），已拒绝安装")

            # 由软件统一写入版本清单（不信任包内版本文件）
            new_comps = dict(cur_comps)
            new_comps[comp] = version
            max_ver = max(new_comps.values(), key=_vtuple)
            gen_files = {
                "update/components.json": json.dumps({"schema": 2, "components": new_comps}, ensure_ascii=False, indent=2),
                "update/version.json": json.dumps({"schema": 2, "version": max_ver}, ensure_ascii=False, indent=2),
            }
            for rel, content in gen_files.items():
                gp = staging / rel
                gp.parent.mkdir(parents=True, exist_ok=True)
                gp.write_text(content, encoding="utf-8")
            all_names = sorted({n for _, n in members} | set(gen_files))

            ts = time.strftime("%Y%m%d_%H%M%S")
            # 同一秒内连续单包安装也必须各有独立批次（否则 rollback_last 会把同一秒的多次安装当成一批一起回滚）
            batch = batch_id or f"single_{ts}_{os.getpid()}_{time.time_ns() % 1_000_000_000:09d}"
            base_name = f"{comp}-{version}_{ts}_{os.getpid()}"
            bdir = _backup_dir(data_p, base_name)
            suffix = 1
            while bdir.exists():
                bdir = _backup_dir(data_p, f"{base_name}_{suffix}")
                suffix += 1
            bdir.mkdir(parents=True, exist_ok=True)
            backup_files = {}
            digests = {}
            for name in all_names:
                target = root_p / name
                existed = target.is_file()
                backup_files[name] = existed
                if existed:
                    bdest = bdir / "files" / name
                    bdest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(target, bdest)
                    digests["files/" + name] = _file_digest(target)
            rules_file = data_p / "rules.json"
            rules_state = None
            if rules_patch is not None:
                if rules_file.exists():
                    rules_state = "backup"
                    shutil.copy2(rules_file, bdir / "rules.json")
                    digests["rules.json"] = _file_digest(rules_file)
                else:
                    rules_state = "absent"
            _write_json_atomic(bdir / "backup.json", {
                "component": comp, "version_before": prev_ver, "version_after": version,
                "time": ts, "files": backup_files, "rules": rules_state, "batch": batch,
                "digests": digests,
            })
            _restore_backup(bdir, root_p, data_p, check_only=True)
            _journal_add(data_p, batch, bdir.name)
            try:
                for name in all_names:
                    target = root_p / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    tmp = target.with_name(target.name + ".upd_tmp")
                    shutil.copy2(staging / name, tmp)
                    os.replace(tmp, target)
                rules_updated = False
                if rules_patch is not None:
                    existing = {}
                    if rules_file.exists():
                        raw_rules = _read_json(rules_file, {})
                        if isinstance(raw_rules, dict):
                            existing = raw_rules
                    _write_json_atomic(rules_file, _merge_dict(existing, rules_patch))
                    rules_updated = True
                _clear_pycache(root_p / "core")
                _clear_pycache(root_p)
            except Exception as e:
                try:
                    _restore_backup(bdir, root_p, data_p)
                except Exception as restore_error:
                    # journal 必须保留，供下次启动再次恢复；不能误报已恢复。
                    raise UpdateError(f"写入更新失败且自动恢复未完成，保留事务记录待重试：{restore_error}") from e
                _journal_remove(data_p, bdir.name)
                raise UpdateError(f"写入更新文件失败，已恢复原文件：{e}") from e

            restart_required = any(n.endswith(".py") for _, n in members)
            state = load_state(data_p)
            now = time.strftime("%Y-%m-%d %H:%M:%S")
            state["applied"].append({
                "batch": batch, "component": comp, "version": version, "previous": prev_ver,
                "time": now, "backup": bdir.name, "restart_required": restart_required,
                "rules_updated": rules_updated,
            })
            state["history"].append({"action": "apply", "component": comp, "version": version, "time": now})
            _save_state(state, data_p)

            if write_health:
                if restart_required:
                    _write_json_atomic(_health_path(data_p), {
                        "schema": 1, "batch": batch, "backups": [bdir.name], "version": version,
                        "time": now, "attempts": 0,
                    })
                try:
                    _clear_journal(data_p)
                except UpdateError as e:
                    raise UpdateError("更新文件已写入，但事务记录无法清理，请重启软件完成恢复") from e
            return {
                "component": comp, "version": version, "previous": prev_ver,
                "files": len(all_names), "restart_required": restart_required,
                "rules_updated": rules_updated, "backup": bdir.name, "backup_path": str(bdir),
                "batch": batch, "components": [{"component": comp, "version": version, "previous": prev_ver}],
            }
        finally:
            for _i in range(3):  # 偶发文件占用：稍等重试，避免暂存目录残留
                shutil.rmtree(staging, ignore_errors=True)
                if not staging.exists():
                    break
                time.sleep(0.15)


def apply_package(package_path, expected_version=None, expected_component=None, root=None, data=None) -> dict:
    """应用单个更新包（本地导入或单组件安装）。成功后写启动健康检查记录，需重启时由 bootstrap 验证。"""
    _require_install_tree(root)
    _require_idle_update(_data(data))
    res = _apply_one(package_path, expected_version, expected_component, root, data, write_health=True)
    res["version"] = current_version(root)
    return res


def apply_batch(tasks, root=None, data=None) -> dict:
    """按顺序应用一组更新包（核心在前）；任一失败则整批回滚。tasks: [(path, component, version), ...]"""
    if not tasks:
        raise UpdateError("没有可安装的更新")
    root_p, data_p = _root(root), _data(data)
    _require_install_tree(root_p)
    _require_idle_update(data_p)
    batch = f"batch_{time.strftime('%Y%m%d_%H%M%S')}_{os.getpid()}_{time.time_ns()}"
    results = []
    try:
        for path, comp, ver in tasks:
            res = _apply_one(path, ver, comp, root_p, data_p, batch_id=batch, write_health=False)
            results.append(res)
    except Exception as e:
        backups = [r["backup"] for r in results]
        try:
            # 当前组件可能在写入后、返回结果前失败，不能遗漏它的备份。
            if _journal_path(data_p).exists():
                journal = _journal_data(data_p)
                recorded = journal.get("backups")
                if journal.get("batch") != batch or not recorded or recorded[:len(backups)] != backups:
                    raise UpdateError("更新事务记录不完整")
                backups = recorded
            if backups:
                _rollback_backups(backups, root_p, data_p, action="batch_failed")
            _clear_journal(data_p)
        except Exception as rollback_error:
            msg = str(e) if isinstance(e, UpdateError) else f"{type(e).__name__}: {e}"
            raise UpdateError(f"更新失败且整批回滚未完成，事务记录已保留待重试：{rollback_error}") from e
        msg = str(e) if isinstance(e, UpdateError) else f"{type(e).__name__}: {e}"
        raise UpdateError(f"更新失败，已全部回滚：{msg}") from e
    backups = [r["backup"] for r in results]
    restart_required = any(r["restart_required"] for r in results)
    rules_updated = any(r["rules_updated"] for r in results)
    if restart_required:
        _write_json_atomic(_health_path(data_p), {
            "schema": 1, "batch": batch, "backups": backups, "version": current_version(root_p),
            "time": time.strftime("%Y-%m-%d %H:%M:%S"), "attempts": 0,
        })
    try:
        _clear_journal(data_p)
    except UpdateError as e:
        raise UpdateError("更新文件已写入，但事务记录无法清理，请重启软件完成恢复") from e
    return {
        "batch": batch,
        "version": current_version(root_p),
        "components": [{"component": r["component"], "version": r["version"], "previous": r["previous"]} for r in results],
        "files": sum(int(r.get("files") or 0) for r in results),
        "restart_required": restart_required,
        "rules_updated": rules_updated,
        "backups": backups,
        "backup": backups[-1] if backups else "",
        "backup_path": results[-1]["backup_path"] if results else "",
    }


# ------------------------------------------------------------------
# 旧文件自动清理（best-effort：绝不抛异常、绝不删回滚需要的备份）
# ------------------------------------------------------------------
def _safe_child(parent: Path, child: Path) -> bool:
    """child 是否位于 parent 目录内（防误删目录外文件）。"""
    try:
        p_abs = str(parent.resolve()).rstrip("\\/").lower()
        c_abs = str(child.resolve()).lower()
        return c_abs.startswith(p_abs + os.sep)
    except Exception:
        return False


def _file_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def cleanup_old_files(data=None, keep_backups=None, keep_downloads=None, log_keep_days=None, now=None) -> dict:
    """自动清理旧备份 / 旧下载包 / 过期学习日志；任何失败只计数、绝不抛异常。

    - 备份：保留最新 keep_backups 批；健康检查、事务日志、state 最后一批引用的备份无条件保留（保证失败回滚与「恢复上一版本」可用）。
    - 下载：只删 *.zip，保留最新 keep_downloads 个（不动 .part/.tmp/子目录/其他文件）。
    - 日志：只删 data/logs/学习日志_*.txt 中 mtime 早于 log_keep_days 天的文件（log_keep_days<=0 跳过）。
    """
    report = {"backups_removed": 0, "downloads_removed": 0, "logs_removed": 0, "errors": 0}
    try:
        data_p = _data(data)
        kb = max(0, KEEP_BACKUPS if keep_backups is None else int(keep_backups))
        kd = max(0, KEEP_DOWNLOADS if keep_downloads is None else int(keep_downloads))
        ld = LOG_KEEP_DAYS if log_keep_days is None else int(log_keep_days)
        ts = time.time() if now is None else float(now)
    except Exception:
        report["errors"] += 1
        return report

    # ---- 旧备份目录 ----
    try:
        broot = _update_dir(data_p) / "备份"
        if broot.is_dir():
            protect = set()
            state_path = _state_path(data_p)
            # state 缺失表示尚无应用记录；存在但损坏/结构异常时无法证明备份可丢弃。
            raw_state = _read_json(state_path, None)
            state_safe = not state_path.exists()
            if isinstance(raw_state, dict):
                applied_raw = raw_state.get("applied", [])
                state_safe = isinstance(applied_raw, list) and all(isinstance(r, dict) for r in applied_raw)
            if state_path.exists() and not state_safe:
                report["errors"] += 1
            else:
                for path in (_health_path(data_p), _journal_path(data_p)):
                    if not path.exists():
                        continue
                    record = _read_json(path, None)
                    if not isinstance(record, dict):
                        raise UpdateError("恢复记录无法读取，停止清理备份")
                    names = record.get("backups", [])
                    if not isinstance(names, list):
                        raise UpdateError("恢复清单损坏，停止清理备份")
                    if path == _health_path(data_p) and record.get("backup"):
                        names = names + [record["backup"]]
                    if not names or not all(isinstance(b, str) and b.strip() for b in names):
                        raise UpdateError("恢复清单不完整，停止清理备份")
                    protect.update(names)
                try:
                    applied = list((raw_state or {}).get("applied") or [])
                    if applied:
                        last_batch = applied[-1].get("batch")
                        for r in applied:
                            if last_batch and r.get("batch") == last_batch and r.get("backup"):
                                protect.add(str(r.get("backup")))
                except Exception:
                    pass
                dirs = []
                try:
                    for p in broot.iterdir():
                        if p.is_dir() and _safe_child(broot, p):
                            dirs.append(p)
                except Exception:
                    report["errors"] += 1
                dirs.sort(key=lambda p: (_file_mtime(p), p.name), reverse=True)
                for idx, p in enumerate(dirs):
                    if p.name in protect or idx < kb:
                        continue
                    try:
                        shutil.rmtree(p)
                        report["backups_removed"] += 1
                    except Exception:
                        report["errors"] += 1
    except Exception:
        report["errors"] += 1

    # ---- 旧下载包 ----
    try:
        droot = _update_dir(data_p) / "下载"
        if droot.is_dir():
            zips = []
            try:
                for p in droot.iterdir():
                    if p.is_file() and p.suffix.lower() == ".zip":
                        zips.append(p)
            except Exception:
                report["errors"] += 1
            zips.sort(key=lambda p: (_file_mtime(p), p.name), reverse=True)
            for p in zips[kd:]:
                try:
                    p.unlink()
                    report["downloads_removed"] += 1
                except Exception:
                    report["errors"] += 1
    except Exception:
        report["errors"] += 1

    # ---- 过期学习日志 ----
    try:
        if ld > 0:
            lroot = data_p / "logs"
            if lroot.is_dir():
                cutoff = ts - ld * 86400.0
                try:
                    for p in lroot.iterdir():
                        if not (p.is_file() and p.name.startswith(LOG_NAME_PREFIX) and p.name.lower().endswith(".txt")):
                            continue
                        if _file_mtime(p) < cutoff:
                            try:
                                p.unlink()
                                report["logs_removed"] += 1
                            except Exception:
                                report["errors"] += 1
                except Exception:
                    report["errors"] += 1
    except Exception:
        report["errors"] += 1

    return report


# 启动自愈 / 确认 / 回滚
# ------------------------------------------------------------------
def _already_confirmed(h, data):
    history = load_state(data)["history"]
    return any(isinstance(row, dict) and row.get("action") == "boot_confirmed"
               and row.get("health") == h for row in reversed(history))


def _recovery_marked(data, *, health=None, journal=None) -> bool:
    """该健康检查/事务记录对应的回滚是否已经完成（仅清理记录失败）。"""
    for row in reversed(load_state(data)["history"]):
        if not isinstance(row, dict) or row.get("action") not in (
            "crash_recover", "boot_failed_rollback", "emergency_rollback"
        ):
            continue
        if health is not None and row.get("health") == health:
            return True
        if journal is not None and row.get("journal") == journal:
            return True
    return False


def confirm_boot(root=None, data=None) -> bool:
    """软件界面成功启动后调用：清除待确认的健康检查记录。"""
    h = load_health(data)
    if not h:
        return False
    # 先持久化确认，再清理标记。文件被占用时下次启动只重试清理，不回退。
    if not _already_confirmed(h, data):
        st = load_state(data)
        st["history"].append({"action": "boot_confirmed", "health": h, "version": h.get("version"), "time": time.strftime("%Y-%m-%d %H:%M:%S")})
        _save_state(st, data)
    _clear_health(data)
    if _health_path(data).exists():
        raise UpdateError("启动已确认，但健康检查文件仍被占用，请稍后重试")
    try:  # 启动已确认（更新生效）后再清理旧文件；清理失败绝不影响主流程
        cleanup_old_files(data)
    except Exception:
        pass
    return True


def rollback_failed_boot(root=None, data=None) -> bool:
    """更新后启动失败时回滚健康检查记录里的全部备份。"""
    if is_development_tree(root):
        return False
    root_p, data_p = _root(root), _data(data)
    h = load_health(data_p)
    if not h or _already_confirmed(h, data_p):
        return False
    if _recovery_marked(data_p, health=h):
        # 之前已经回滚成功，只是健康检查文件当时被占用；只重试清理，不重复回滚。
        try:
            _clear_health(data_p)
        except UpdateError:
            pass
        return False
    backups = h.get("backups") or ([h["backup"]] if h.get("backup") else [])
    _rollback_backups(backups, root_p, data_p, action="boot_failed_rollback", health=h)
    try:
        _clear_health(data_p)
    except UpdateError:
        pass  # 文件已恢复且已在 state 记录；残留记录只会阻止再次安装，重启后重试清理
    try:
        _add_notice(data_p, {"type": "rolled_back", "version": h.get("version"), "time": time.strftime("%Y-%m-%d %H:%M:%S")})
    except Exception:
        pass
    return True


def prepare_boot(root=None, data=None) -> dict:
    """bootstrap.py 在导入主程序前调用：处理未完成事务、累计启动次数、必要时自动回滚。

    返回 {"rolled_back": bool, "pending": bool}。
    """
    res = {"rolled_back": False, "pending": False}
    if is_development_tree(root):
        return res
    root_p, data_p = _root(root), _data(data)
    # 启动时兜底清理上次更新残留的暂存目录（偶发文件占用导致 rmtree 静默失败）
    try:
        shutil.rmtree(_update_dir(data_p) / "暂存", ignore_errors=True)
    except Exception:
        pass
    journal_path = _journal_path(data_p)
    j = _journal_data(data_p)
    if j:
        backups = j.get("backups") or []
        h = load_health(data_p)
        if h and _already_confirmed(h, data_p):
            h = None
        done = _recovery_marked(data_p, journal=j)
        try:
            if not done:
                _rollback_backups(backups, root_p, data_p, action="crash_recover", health=h, journal=j)
        except Exception:
            # 保留 journal/health 与所有备份，禁止再处理健康检查或清理。
            res["recovery_failed"] = True
            return res
        # 文件已恢复并写入 state：记录文件被占用时不再重复回滚，也不阻止启动。
        try:
            _clear_journal(data_p)
        except UpdateError:
            pass
        if h is not None:
            try:
                _clear_health(data_p)
            except UpdateError:
                pass
        if not done:
            try:
                _add_notice(data_p, {"type": "crash_recover", "time": time.strftime("%Y-%m-%d %H:%M:%S")})
            except Exception:
                pass
        res["rolled_back"] = True
    elif journal_path.exists():
        # 存在但无法解析的 journal 不能当作“没有待恢复事务”。
        res["recovery_failed"] = True
        return res
    h = load_health(data_p)
    if h and _already_confirmed(h, data_p):
        try:
            _clear_health(data_p)
        except UpdateError:
            pass  # 已确认：允许启动，界面会重试清理，期间禁止安装。
        return res
    if _health_path(data_p).exists() and not (h and (h.get("backups") or h.get("backup"))):
        return dict(res, recovery_failed=True)
    if h:
        if _recovery_marked(data_p, health=h):
            # 回滚已完成，仅记录文件仍被占用：重试清理，不重复回滚，不阻止启动。
            try:
                _clear_health(data_p)
            except UpdateError:
                pass
            return res
        attempts = 0
        try:
            attempts = int(h.get("attempts") or 0)
        except Exception:
            attempts = 0
        if attempts >= 1:
            backups = h.get("backups") or ([h["backup"]] if h.get("backup") else [])
            try:
                _rollback_backups(backups, root_p, data_p, action="boot_failed_rollback", health=h)
            except Exception:
                # 与 journal 分支一致：回滚失败时保留 health 与全部备份、不做清理，交由上层处理。
                res["recovery_failed"] = True
                return res
            try:
                _clear_health(data_p)
            except UpdateError:
                pass
            try:
                _add_notice(data_p, {"type": "rolled_back", "version": h.get("version"), "time": time.strftime("%Y-%m-%d %H:%M:%S")})
            except Exception:
                pass
            res["rolled_back"] = True
        else:
            h["attempts"] = 1
            h["last_boot"] = time.strftime("%Y-%m-%d %H:%M:%S")
            try:
                _write_json_atomic(_health_path(data_p), h)
                res["pending"] = True
            except Exception:
                return dict(res, recovery_failed=True)
    try:  # 启动时顺带清理旧文件（未确认/事务中/最近一批备份已受保护）；失败不影响启动
        cleanup_old_files(data_p)
    except Exception:
        pass
    return res


def rollback_last(root=None, data=None) -> dict:
    """撤销最近一批已应用的更新（恢复程序文件、组件版本与规则备份）。"""
    _require_install_tree(root)
    root_p, data_p = _root(root), _data(data)
    state = load_state(data_p)
    applied = list(state.get("applied") or [])
    if not applied:
        raise UpdateError("没有可恢复的上一版本备份")
    if not all(isinstance(r, dict) for r in applied):
        raise UpdateError("更新记录损坏，已停止恢复")
    last = applied[-1]
    batch = last.get("batch")
    batch_recs = [r for r in applied if r.get("batch") == batch] if batch else [last]
    backups = [r.get("backup") for r in batch_recs]
    if not all(isinstance(b, str) and b.strip() for b in backups):
        raise UpdateError("本批备份记录不完整，已停止恢复")
    if not any((_backup_dir(data_p, b) / "backup.json").exists() for b in backups):
        raise UpdateError("没有可恢复的上一版本备份")
    removed = _rollback_backups(backups, root_p, data_p, action="rollback")
    _clear_journal(data_p)
    try:
        _clear_health(data_p)
    except UpdateError:
        pass  # 程序文件已恢复；残留的健康记录下次启动会按已回滚流程清理
    return {
        "from": last.get("version"),
        "version_now": current_version(root_p),
        "restart_required": True,
        "components": [{"component": r.get("component"), "from": r.get("version"), "to": r.get("previous")} for r in removed],
    }


def last_backup_info(data=None) -> dict | None:
    """返回最近一批更新的备份信息；该批备份不完整时返回 None（与 rollback_last 判定一致）。"""
    state = load_state(data)
    applied = list(state.get("applied") or [])
    if not applied or not all(isinstance(r, dict) for r in applied):
        return None
    last = applied[-1]
    batch = last.get("batch")
    batch_recs = [r for r in applied if r.get("batch") == batch] if batch else [last]
    backups = [r.get("backup") for r in batch_recs]
    if not backups or not all(isinstance(b, str) and b.strip() for b in backups):
        return None
    bdirs = [_backup_dir(data, b) for b in backups]
    if not all((b / "backup.json").is_file() for b in bdirs):
        return None
    return dict(last, backup_path=str(bdirs[-1]))

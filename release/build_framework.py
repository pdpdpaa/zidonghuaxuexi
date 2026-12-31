# -*- coding: utf-8 -*-
"""生成老师用的离线绿色框架包（自带 Python 运行时 + 依赖 + 启动 exe）。

用法（用带 tkinter 的 Python 3.14 运行；仅打包机需要，老师电脑什么都不用装）：
    python release/build_framework.py
    python release/build_framework.py --out "D:/发布/离线框架" --python "C:/.../Python314/python.exe"
    不写 --version 时框架版本号按今天日期自动生成（YYYY.MM.DD；同一天已发布过自动追加 .1/.2…），
    只写入构建产物里的 core/__init__.py，不改动项目源码。

产物：
    发布/离线框架/继续教育自动学习工具/         （默认只生成文件夹，不压缩）
        ……

需要压缩包时手动加 `--zip`（本脚本默认绝不自动打包压缩）。

说明：换电脑或需要新版时，重新运行本脚本生成新的完整压缩包。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from release.files import collect_all_program_files  # noqa: E402

PACKAGE_NAME = "继续教育自动学习工具"
RUNTIME_ROOT_FILES = [
    "python.exe", "pythonw.exe", "python3.dll", "python314.dll",
    "vcruntime140.dll", "vcruntime140_1.dll", "vcruntime140_threads.dll",
]
LIB_SKIP_DIRS = {
    "site-packages", "test", "tests", "idlelib", "ensurepip", "lib2to3",
    "turtledemo", "pydoc_data", "venv", "unittest", "__pycache__", "lib2to3",
}
RUNTIME_PACKAGES = [
    "playwright", "greenlet", "pyee", "customtkinter", "darkdetect", "packaging",
    "PIL", "pillow.libs", "charset_normalizer", "typing_extensions.py",
]
DIST_PREFIXES = (
    "playwright-", "greenlet-", "pyee-", "customtkinter-", "darkdetect-",
    "packaging-", "pillow-", "charset_normalizer-", "typing_extensions-",
)
# 运行时用不到的 DLL / 测试扩展（老师端不调用）：不复制，减小离线框架体积
DLL_SKIP_FILES = {
    "sqlite3.dll", "_sqlite3.pyd",           # 不用数据库
    "winsound.pyd", "_wmi.pyd", "_msi.pyd",  # 不用系统声音/WMI/安装器
    "_remote_debugging.pyd",
    "python_lib.cat", "py.ico", "pyc.ico", "pyd.ico",
    "_testcapi.pyd", "_testclinic.pyd", "_testclinic_limited.pyd", "_testconsole.pyd",
    "_testimportmultiple.pyd", "_testinternalcapi.pyd", "_testlimitedcapi.pyd",
    "_testbuffer.pyd", "_testmultiphase.pyd", "_testsinglephase.pyd", "_ctypes_test.pyd",
}
TCL_SKIP_NAMES = {"nmake", "tzdata", "demos"}   # Tcl/Tk 的时区数据、示例、nmake 脚本用不到


def _ignore_pycache(_dir, names):
    return [n for n in names if n == "__pycache__" or n.endswith((".pyc", ".pyo"))]


def _ignore_dlls(_dir, names):
    return [n for n in names if n in DLL_SKIP_FILES]


def _ignore_tcl(_dir, names):
    out = [n for n in names if n == "__pycache__" or n.lower().endswith((".pyc", ".pyo", ".lib", ".sh"))]
    base = os.path.basename(_dir).lower()
    if base in ("tcl8.6", "tk8.6", "tcl", "tcl8"):
        out += [n for n in names if n in TCL_SKIP_NAMES]
    return out


def _make_site_ignore(pkg_root: Path):
    """site-packages 精简：去掉缓存/源码映射/TS 类型声明、Pillow 的 AVIF 扩展（约 7.5MB，本程序用不到）。"""
    root_s = os.path.normcase(os.path.abspath(str(pkg_root)))

    def _ignore(dirpath, names):
        out = [n for n in names if n == "__pycache__" or n.lower().endswith((".pyc", ".pyo", ".map", ".d.ts"))]
        rel = os.path.relpath(os.path.normcase(os.path.abspath(dirpath)), root_s).replace("\\", "/")
        for n in names:
            low = n.lower()
            if low.startswith("_avif") and low.endswith(".pyd"):
                out.append(n)          # Pillow AVIF 解码（7.5MB）用不到
            if n == "types" and rel.endswith("driver/package"):
                out.append(n)          # Playwright 的 TypeScript 类型声明（运行不需要）
        return out

    return _ignore


def framework_version() -> str:
    init = (ROOT / "core" / "__init__.py").read_text(encoding="utf-8")
    m = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', init)
    return m.group(1) if m else "0.0.0"


def adapt_version() -> str:
    try:
        return json.loads((ROOT / "update" / "version.json").read_text(encoding="utf-8")).get("version", "0.0.0")
    except Exception:
        return "0.0.0"


def resolve_framework_version(explicit: str = "", root: Path = ROOT) -> str:
    """框架版本号（日期制）：显式传入优先；否则按今天日期自动生成，
    同一天已发布过（不高于已装版本）时自动追加 .1/.2…，保证版本递增。"""
    from core import updater
    v = str(explicit or "").strip()
    if v:
        try:
            return updater.validate_version(v)
        except updater.UpdateError as exc:
            raise SystemExit(str(exc)) from exc
    return updater.next_version("core", root=root)


def copy_runtime(py_dir: Path, runtime_dir: Path) -> None:
    runtime_dir.mkdir(parents=True, exist_ok=True)
    for name in RUNTIME_ROOT_FILES:
        src = py_dir / name
        if src.is_file():
            shutil.copy2(src, runtime_dir / name)
    for name, ign in (("DLLs", _ignore_dlls), ("tcl", _ignore_tcl)):
        src = py_dir / name
        if src.is_dir():
            shutil.copytree(src, runtime_dir / name, ignore=ign, dirs_exist_ok=True)

    # Lib：只复制标准库，跳过测试/虚拟环境等
    src_lib = py_dir / "Lib"
    dst_lib = runtime_dir / "Lib"
    dst_lib.mkdir(parents=True, exist_ok=True)
    for e in os.scandir(src_lib):
        if e.name in LIB_SKIP_DIRS:
            continue
        if e.is_dir(follow_symlinks=False):
            shutil.copytree(e.path, dst_lib / e.name, ignore=_ignore_pycache, dirs_exist_ok=True)
        elif e.is_file():
            shutil.copy2(e.path, dst_lib / e.name)

    # site-packages：仅复制运行必需包（去掉缓存、类型声明、用不到的扩展）
    src_sp = py_dir / "Lib" / "site-packages"
    dst_sp = dst_lib / "site-packages"
    dst_sp.mkdir(parents=True, exist_ok=True)
    for e in os.scandir(src_sp):
        low = e.name.lower()
        wanted = False
        if e.name in RUNTIME_PACKAGES:
            wanted = True
        elif any(low.startswith(p) and low.endswith(".dist-info") for p in DIST_PREFIXES):
            wanted = True
        if not wanted:
            continue
        target = dst_sp / e.name
        if e.is_dir(follow_symlinks=False):
            shutil.copytree(e.path, target, ignore=_make_site_ignore(Path(e.path)), dirs_exist_ok=True)
        elif e.is_file():
            shutil.copy2(e.path, target)


def prune_runtime(runtime_dir: Path) -> None:
    """清掉运行时里的 __pycache__（自检导入会生成 .pyc，白白占体积）。"""
    for p in list(runtime_dir.rglob("__pycache__")):
        try:
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
        except Exception:
            pass
    for ext in ("*.pyc", "*.pyo"):
        for p in runtime_dir.rglob(ext):
            try:
                p.unlink()
            except Exception:
                pass


def verify_runtime(runtime_dir: Path, root: Path) -> None:
    """用打好的运行时做导入检查，确保不依赖打包机上的 Python 目录。"""
    py = runtime_dir / "python.exe"
    code = (
        "import sys, os\n"
        "import tkinter, customtkinter, PIL, playwright\n"
        "print('PY', sys.executable)\n"
        "print('PATH_FAIL', [p for p in sys.path if p and os.path.normcase(os.path.abspath(p)).startswith("
        f"os.path.normcase(r'{sys.base_prefix}')) and os.path.normcase(os.path.abspath(p)) != os.path.normcase(r'{runtime_dir}')"
        "])\n"
        "print('RUNTIME_OK')\n"
    )
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"     # 自检不生成 .pyc，保持运行时精简
    r = subprocess.run([str(py), "-c", code], cwd=str(root), capture_output=True, text=True, timeout=90, env=env)
    out = (r.stdout or "") + "\n" + (r.stderr or "")
    if r.returncode != 0 or "RUNTIME_OK" not in out or "PATH_FAIL []" not in out:
        raise SystemExit(f"运行时自检失败：\n{out[-2000:]}")
    prune_runtime(runtime_dir)


def dir_size(p: Path) -> int:
    return sum(f.stat().st_size for f in p.rglob("*") if f.is_file()) if p.exists() else 0


def _check_output(path: Path) -> None:
    if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
        raise OSError(f"成品目录是链接，请选择独立的空目录：{path}")
    if os.path.lexists(path / "数据"):
        raise OSError(f"检测到用户数据，拒绝覆盖已使用的程序。请换一个输出目录：{path}")


def replace_staged_directory(staging_pkg: Path, final_pkg: Path, archive=None) -> None:
    """在同一父目录完成成品替换；提交失败时恢复旧目录。"""
    _check_output(final_pkg)
    _check_output(staging_pkg)
    backup_root = Path(tempfile.mkdtemp(prefix=f".{PACKAGE_NAME}.backup_", dir=str(final_pkg.parent)))
    backup_pkg = backup_root / PACKAGE_NAME
    installed = False
    try:
        if final_pkg.exists():
            final_pkg.replace(backup_pkg)
            _check_output(backup_pkg)
        staging_pkg.replace(final_pkg)
        installed = True
        if archive is not None:
            staged_zip, final_zip = archive
            staged_zip.replace(final_zip)
    except Exception:
        try:
            if installed:
                _check_output(final_pkg)
                final_pkg.replace(staging_pkg)
            if backup_pkg.exists():
                backup_pkg.replace(final_pkg)
        except Exception as exc:
            raise OSError(f"成品恢复失败，已保留备份目录：{backup_root}") from exc
        raise
    finally:
        # 恢复失败时只尝试移除空目录，绝不递归删除留存的旧成品。
        try:
            backup_root.rmdir()
        except OSError:
            pass
    if backup_pkg.exists():
        _check_output(backup_pkg)
        shutil.rmtree(backup_root, ignore_errors=True)


def print_size_report(pkg_dir: Path) -> None:
    """打印离线框架体积构成（老师端拿到的是整个文件夹，体积主要来自 runtime）。"""
    items = []
    for e in pkg_dir.iterdir():
        items.append((dir_size(e) if e.is_dir() else e.stat().st_size, e.name))
    for sz, name in sorted(items, reverse=True)[:8]:
        print(f"      {name:28s} {sz / 1048576:7.1f} MB")
    rt = pkg_dir / "runtime"
    if rt.is_dir():
        for sub in ("Lib", "DLLs", "tcl"):
            p = rt / sub
            if p.is_dir():
                print(f"        runtime/{sub:20s} {dir_size(p) / 1048576:7.1f} MB")


def build_launcher(out_exe: Path, python_exe: Path | None = None) -> None:
    """用指定打包解释器的 PyInstaller 把启动器打成单个无控制台 exe。"""
    tmp = Path(tempfile.mkdtemp(prefix="jxjy_launcher_"))
    try:
        cmd = [
            str(python_exe or Path(sys.executable)), "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile",
            "--windowed", "--name", "launcher_build",
            "--distpath", str(tmp / "dist"), "--workpath", str(tmp / "build"),
            "--specpath", str(tmp), str(ROOT / "release" / "launcher.py"),
        ]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        built = tmp / "dist" / "launcher_build.exe"
        if r.returncode != 0 or not built.is_file():
            raise SystemExit("启动器打包失败：\n" + ((r.stdout or "") + (r.stderr or ""))[-2500:])
        out_exe.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(built, out_exe)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def write_readme(dest: Path, fw: str, adapt: str) -> None:
    text = f"""继续教育自动学习工具 · 自动学习 v{fw}（适配版本 v{adapt}）
{('=' * 56)}
本软件仅供学习交流。

【怎么用】
1. 解压整个文件夹（不要只拖出 exe），双击「继续教育自动学习工具.exe」启动；首次运行会在本目录生成「数据」文件夹。
2. 顶部「使用模块」选择：公需课/专业课、教师教育网、暑期研修、灯塔党建，确认或粘贴今年网址。
3. 点「开始学习」，在弹出的 Edge/Chrome 窗口里由你自己手动登录（不保存、不代填账号密码），登录后程序自动看课，可暂停/停止。
4. 右上角「账号」可切换/新建多个账号，各账号独立保存浏览器登录态与学习进度；「常用网站」可添加、改名、改网址、删除（右键可恢复默认）。
5. 「考试处理」只在公需课/专业课与教师教育网显示。

【运行环境】
Windows 10/11，系统自带 Microsoft Edge（或已装 Chrome）；已自带运行环境（runtime 文件夹，勿删），无需安装 Python。

【数据与隐私】
「数据」文件夹保存配置、进度、日志、浏览器登录态，不保存账号密码，不上传任何服务器；换电脑重新登录即可。

【更新】
仅支持手动升级：更新请联系作者获取新版程序，按作者说明手动更换新版程序（软件不联网检查更新）。

【遇到问题】
出错时会在「数据\\bug」生成问题记录（只含错误信息、版本号、系统信息和最近日志，不含密码），可发给作者协助排查。
杀毒软件误报请允许/信任本文件夹；浏览器没弹出请确认已安装 Edge 或 Chrome 并关闭残留的自动化浏览器窗口。
本软件仅供学习交流，请遵守所在平台规则。
"""
    (dest / "使用说明.txt").write_text(text, encoding="utf-8")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="构建离线绿色框架包")
    ap.add_argument("--python", default=sys.executable, help="打包用的 Python 安装目录或 python.exe（需带 tkinter 与依赖）")
    ap.add_argument("--out", default="", help="输出目录（默认 软件/发布/离线框架）")
    ap.add_argument("--zip", action="store_true", help="同时另存 zip 压缩包（默认不压缩，只有明确需要时才加）")
    ap.add_argument("--version", default="",
                    help="框架版本号（日期制，如 2026.12.24；不写则按今天日期自动生成）")
    args = ap.parse_args(argv)

    py_exe = Path(args.python)
    py_dir = py_exe if py_exe.is_dir() else py_exe.parent
    if not (py_dir / "python.exe").is_file() or not (py_dir / "Lib").is_dir():
        raise SystemExit(f"不是有效的 Python 安装目录：{py_dir}")
    for mod in ("tkinter", "customtkinter", "PIL", "playwright", "PyInstaller"):
        r = subprocess.run([str(py_dir / "python.exe"), "-c", f"import {mod}"], capture_output=True, text=True)
        if r.returncode != 0:
            raise SystemExit(f"打包机 Python 缺少依赖 {mod}：{r.stderr[-300:]}")

    src_fw = framework_version()
    if args.version.strip():
        fw = resolve_framework_version(args.version)
        print(f"框架版本号（手动指定）：{fw}")
    else:
        fw = resolve_framework_version()
        print(f"框架版本号（按日期自动生成）：{fw}")
    adapt = adapt_version()
    out_base = Path(args.out) if args.out else (ROOT.parent / "发布" / "离线框架")
    out_base.mkdir(parents=True, exist_ok=True)
    final_pkg_dir = out_base / PACKAGE_NAME
    _check_output(final_pkg_dir)
    staging_root = Path(tempfile.mkdtemp(prefix=f".{PACKAGE_NAME}.staging_", dir=str(out_base)))
    staging_pkg = staging_root / PACKAGE_NAME
    staging_pkg.mkdir(parents=True)
    try:
        pkg_dir = staging_pkg
        print(f"[1/4] 复制 Python 运行时（{py_dir}）…")
        runtime_dir = pkg_dir / "runtime"
        copy_runtime(py_dir, runtime_dir)

        print("[2/4] 复制程序文件…")
        for src, rel in collect_all_program_files():
            dest = pkg_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            if rel == "core/__init__.py" and fw != src_fw:
                # 仅改写构建产物里的版本号，不动项目源码
                text = src.read_text(encoding="utf-8")
                text = re.sub(r'(__version__\s*=\s*["\'])[^"\']+(["\'])',
                              lambda m: m.group(1) + fw + m.group(2), text, count=1)
                dest.write_text(text, encoding="utf-8")
            else:
                shutil.copy2(src, dest)
        (pkg_dir / "update").mkdir(parents=True, exist_ok=True)
        (pkg_dir / "update" / "version.json").write_text(
            json.dumps({"schema": 2, "version": fw}, ensure_ascii=False, indent=2), encoding="utf-8")
        comps_src = ROOT / "update" / "components.json"
        comps = None
        try:
            comps = json.loads(comps_src.read_text(encoding="utf-8")).get("components")
        except Exception:
            comps = None
        if not isinstance(comps, dict):
            comps = {k: adapt for k in ("core", "ylxue", "qlteacher", "smartedu", "dangjian", "sdzb")}
        comps = dict(comps)
        comps["core"] = fw
        from core import updater
        try:
            for name, component_version in comps.items():
                comps[name] = updater.validate_version(component_version)
        except updater.UpdateError as exc:
            raise SystemExit(f"组件 {name}：{exc}") from exc
        (pkg_dir / "update" / "components.json").write_text(
            json.dumps({"schema": 2, "components": comps}, ensure_ascii=False, indent=2), encoding="utf-8")
        # 老师端只带面向老师的「使用说明.txt」；README / 管理说明等内部文档不随包分发
        write_readme(pkg_dir, fw, adapt)

        print("[3/4] 自检运行时并打包启动器…")
        verify_runtime(runtime_dir, pkg_dir)
        build_launcher(pkg_dir / f"{PACKAGE_NAME}.exe", python_exe=py_dir / "python.exe")

        _check_output(pkg_dir)
        prune_runtime(runtime_dir)
        zip_path = staging_root / f"{PACKAGE_NAME}_自动学习_v{fw}.zip"
        final_zip = out_base / zip_path.name
        if args.zip:
            print(f"[4/4] 压缩 {zip_path.name} …")
            with zipfile.ZipFile(zip_path, "x", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
                for p in sorted(pkg_dir.rglob("*")):
                    if p.is_file():
                        zf.write(p, f"{PACKAGE_NAME}/{p.relative_to(pkg_dir).as_posix()}")
            sha = hashlib.sha256(zip_path.read_bytes()).hexdigest()
            print(f"      zip {zip_path.stat().st_size / 1048576:.1f} MB  sha256={sha}")
        else:
            print("[4/4] 未传 --zip，跳过压缩（默认不生成压缩包）")
        total = sum(p.stat().st_size for p in pkg_dir.rglob("*") if p.is_file())
        print_size_report(pkg_dir)
        replace_staged_directory(staging_pkg, final_pkg_dir, (zip_path, final_zip) if args.zip else None)
        print(f"✔ 完成：{final_pkg_dir}（{total / 1048576:.1f} MB）")
        if args.zip:
            print(f"✔ 压缩包：{final_zip}")
        print(f"✔ 已替换成品：{final_pkg_dir}")
        return 0
    finally:
        shutil.rmtree(staging_root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())

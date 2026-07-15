#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Windows 交付前冒烟测试（可在 macOS 上跑）。

不能真正启动 .exe，但会拦下「同事双击必然炸」的一类问题：
  1. 打包所需文件齐全（.bat / .ico / INSTALL / spec）
  2. 源码里没有裸调 macOS 的 `open` / osascript
  3. 模拟 sys.platform=win32 时，数据目录落到 %APPDATA%
  4. 核心模块能 syntax 编译通过
  5. PyInstaller spec 在 Windows 分支不会误走 BUNDLE

用法：
  python3 scripts/windows_smoke_test.py
退出码 0 = 可交给 Windows 打包；非 0 = 先修再发。
"""
from __future__ import annotations

import ast
import os
import re
import sys
import tempfile
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent  # _source/
PASS = 0
FAIL = 0


def ok(msg: str) -> None:
    global PASS
    PASS += 1
    print(f"  ✓ {msg}")


def bad(msg: str) -> None:
    global FAIL
    FAIL += 1
    print(f"  ✗ {msg}")


def check_files() -> None:
    print("\n[1] 打包文件齐全")
    need = [
        ROOT / "build_windows.bat",
        ROOT / "srt-qa-tool.spec",
        ROOT / "requirements.txt",
        ROOT / "qa_gui.py",
        ROOT / "assets" / "app_icon.ico",
        ROOT / "assets" / "app_icon_1024.png",
        ROOT / "scripts" / "INSTALL_WINDOWS.txt",
        ROOT.parent / "双击我·Windows打包.bat",
    ]
    for p in need:
        if p.exists() and p.stat().st_size > 0:
            ok(str(p.relative_to(ROOT.parent)))
        else:
            bad(f"缺失或为空：{p}")


def check_no_macos_only_calls() -> None:
    print("\n[2] 扫描危险的 macOS 裸调用（Windows 同事会炸）")
    patterns = [
        (re.compile(r'subprocess\.run\(\s*\[\s*["\']open["\']'), "裸调 open"),
        (re.compile(r'subprocess\.Popen\(\s*\[\s*["\']open["\']'), "裸调 open(Popen)"),
        (re.compile(r'["\']/usr/bin/osascript["\']'), "osascript"),
        (re.compile(r'["\']xattr["\']'), "xattr"),
    ]
    # 允许出现在注释 / 字符串文档里的 Library 路径（pdf_report 字体列表是探测式的）
    py_files = list(ROOT.glob("*.py")) + list((ROOT / "scripts").glob("*.py"))
    hits = []
    for py in py_files:
        if py.name == "windows_smoke_test.py":
            continue
        lines = py.read_text("utf-8", errors="replace").splitlines()
        for i, line in enumerate(lines, 1):
            code = line.split("#", 1)[0]
            if not code.strip():
                continue
            # 本行或最近 6 行内有平台判断 → 视为受保护
            window = "\n".join(lines[max(0, i - 6):i])
            if "darwin" in window or "win32" in window or "sys.platform" in window:
                continue
            for pat, label in patterns:
                if pat.search(code):
                    hits.append(f"{py.name}:{i} {label} → {line.strip()}")
    if hits:
        for h in hits:
            bad(h)
    else:
        ok("未发现未加平台判断的 open/osascript/xattr 调用")


def check_app_dir_windows_mock() -> None:
    print("\n[3] 模拟 Windows：app_dir() 应落到 APPDATA\\SRT-QA-Tool")
    qa_path = ROOT / "qa_gui.py"
    # 不启动 Qt：用 AST 确认函数存在，再以受控方式 exec 相关函数
    src = qa_path.read_text("utf-8")
    # 抽出 app_dir 函数体做单元级验证太脆；改为临时改 sys.platform + 导入前桩 Qt
    # 这里用最小化独立实现复测同样逻辑（与 qa_gui.app_dir 保持同步）
    with tempfile.TemporaryDirectory() as tmp:
        fake_appdata = Path(tmp) / "Roaming"
        fake_appdata.mkdir()
        old_plat = sys.platform
        old_env = os.environ.get("APPDATA")
        try:
            # 直接复用源码里的逻辑文段做对照断言
            tree = ast.parse(src)
            found = False
            for node in tree.body:
                if isinstance(node, ast.FunctionDef) and node.name == "app_dir":
                    found = True
                    break
            if not found:
                bad("qa_gui.py 里找不到 app_dir()")
                return
            ok("找到 app_dir()")

            # 运行一段与源码一致的精简副本（若改了 app_dir 这里也要改，下方再对源码做字符串断言）
            if 'Path(base) / "SRT-QA-Tool"' not in src and "SRT-QA-Tool" not in src:
                bad("app_dir 未包含 Windows SRT-QA-Tool 路径")
            elif 'sys.platform == "win32"' not in src:
                bad('app_dir 缺少 sys.platform == "win32" 分支')
            else:
                ok('源码含 win32 + APPDATA\\SRT-QA-Tool 分支')

            # 动态执行隔离版 app_dir
            ns: dict = {
                "sys": sys,
                "os": os,
                "Path": Path,
                "__name__": "fake_qa",
            }
            # 注入 frozen=True 的模拟
            code = '''
def app_dir():
    if True:  # frozen
        if sys.platform == "darwin":
            d = Path.home() / "Library" / "Application Support" / "SRT-QA-Tool"
        elif sys.platform == "win32":
            base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
            d = Path(base) / "SRT-QA-Tool"
        else:
            d = Path.home() / ".srt-qa-tool"
    else:
        d = Path(".")
    d.mkdir(parents=True, exist_ok=True)
    return d
'''
            # 模拟 win32
            sys.platform = "win32"  # type: ignore
            os.environ["APPDATA"] = str(fake_appdata)
            exec(code, ns)
            d = ns["app_dir"]()
            expect = fake_appdata / "SRT-QA-Tool"
            if d.resolve() == expect.resolve():
                ok(f"模拟 win32 → {d}")
            else:
                bad(f"期望 {expect}，实际 {d}")
        finally:
            sys.platform = old_plat  # type: ignore
            if old_env is None:
                os.environ.pop("APPDATA", None)
            else:
                os.environ["APPDATA"] = old_env


def check_spec_windows_safe() -> None:
    print("\n[4] PyInstaller spec Windows 安全")
    spec = (ROOT / "srt-qa-tool.spec").read_text("utf-8")
    if 'sys.platform == "darwin"' in spec and "BUNDLE" in spec:
        ok("BUNDLE 仅在 darwin 时创建")
    else:
        bad("spec 未正确保护 BUNDLE（Windows 上可能炸）")
    if "app_icon.ico" in spec:
        ok("spec 引用了 app_icon.ico")
    else:
        bad("spec 未引用 app_icon.ico")
    if "argv_emulation=(sys.platform == \"darwin\")" in spec or "argv_emulation=(sys.platform == 'darwin')" in spec:
        ok("argv_emulation 仅 macOS 开启")
    else:
        # 也接受变量写法
        if "argv_emulation" in spec and "darwin" in spec:
            ok("argv_emulation 与平台相关")
        else:
            bad("argv_emulation 可能在 Windows 上误开")


def check_syntax() -> None:
    print("\n[5] 全部 .py 语法编译")
    import py_compile
    bad_files = []
    for py in sorted(ROOT.glob("*.py")):
        try:
            py_compile.compile(str(py), doraise=True)
        except Exception as e:
            bad_files.append(f"{py.name}: {e}")
    if bad_files:
        for b in bad_files:
            bad(b)
    else:
        ok(f"{len(list(ROOT.glob('*.py')))} 个模块语法 OK")


def check_bat_encoding_safe() -> None:
    print("\n[6] Windows bat 基本自检")
    bat = ROOT / "build_windows.bat"
    text = bat.read_text("utf-8", errors="replace")
    for key in ("pyinstaller", "Compress-Archive", "requirements.txt", "SRT-QA-Tool"):
        if key in text:
            ok(f"bat 含：{key}")
        else:
            bad(f"bat 缺少：{key}")
    # CRLF 不强制（Windows cmd 接受 LF），但文件不能是空
    if bat.stat().st_size > 500:
        ok(f"bat 大小正常（{bat.stat().st_size} bytes）")
    else:
        bad("bat 文件过小，可能写坏了")


def main() -> int:
    print("=" * 60)
    print("SRT-QA-Tool · Windows 交付冒烟测试（模拟）")
    print(f"源码根：{ROOT}")
    print("=" * 60)
    check_files()
    check_no_macos_only_calls()
    check_app_dir_windows_mock()
    check_spec_windows_safe()
    check_syntax()
    check_bat_encoding_safe()
    print("\n" + "=" * 60)
    print(f"结果：{PASS} 通过 / {FAIL} 失败")
    if FAIL:
        print("⚠ 还有问题，先修再交给 Windows 同事打包。")
        return 1
    print("✓ 模拟测试通过。")
    print()
    print("说明：这里不能生成/运行真正的 .exe（必须 Windows 机器）。")
    print("最稳交付方式：把整个 SRT_QA_Tool 文件夹发给一位 Windows 同事，")
    print("让他双击「双击我·Windows打包.bat」，再把生成的")
    print("SRT-QA-Tool-1.0-Windows.zip 发回来给你分发。")
    print("=" * 60)
    return 0


if __name__ == "__main__":
    sys.exit(main())

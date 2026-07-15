# -*- mode: python ; coding: utf-8 -*-
"""
PyInstaller spec for SRT 字幕质检工具

打包命令：
  # macOS
  source venv/bin/activate
  pyinstaller srt-qa-tool.spec --clean --noconfirm

  # Windows（PowerShell / cmd）
  venv\\Scripts\\activate
  pyinstaller srt-qa-tool.spec --clean --noconfirm

产物：
  macOS   → dist/SRT-QA-Tool.app
  Windows → dist/SRT-QA-Tool/SRT-QA-Tool.exe（文件夹版，推荐）

注意：
- Whisper 模型不打包（太大），首次运行自动下载
- 用户数据：
    macOS   → ~/Library/Application Support/SRT-QA-Tool/
    Windows → %APPDATA%\\SRT-QA-Tool\\
"""
import sys
from PyInstaller.utils.hooks import (
    collect_all, collect_data_files, collect_submodules, copy_metadata,
)

# ============ 把麻烦的库一锅端收齐 ============
collected = {"datas": [], "binaries": [], "hiddenimports": []}


def _add(pkg, also_meta=False):
    d, b, h = collect_all(pkg)
    collected["datas"].extend(d)
    collected["binaries"].extend(b)
    collected["hiddenimports"].extend(h)
    if also_meta:
        try:
            collected["datas"].extend(copy_metadata(pkg))
        except Exception:
            pass


# faster-whisper：含 tokenizer.json 等数据 + ctranslate2 原生库
_add("faster_whisper", also_meta=True)
_add("ctranslate2", also_meta=True)
_add("tokenizers", also_meta=True)
_add("huggingface_hub", also_meta=True)

# 音频
_add("librosa", also_meta=True)
_add("soundfile", also_meta=True)
_add("imageio_ffmpeg", also_meta=True)  # 含 ffmpeg 二进制
_add("pydub")

# PDF / 文本
_add("pdfplumber", also_meta=True)
_add("pdfminer")
_add("pypdfium2")
_add("reportlab", also_meta=True)
_add("spellchecker", also_meta=True)  # pyspellchecker（含字典 .gz）
_add("rapidfuzz", also_meta=True)

# Misc
_add("pysrt")
_add("srt", also_meta=True)
_add("pandas")
_add("openpyxl")

# 额外手动塞的隐藏 import
extra_hidden = [
    "scipy.special._cdflib",
    "scipy._lib.array_api_compat.numpy.fft",
    "soxr",
    "numpy",
]
collected["hiddenimports"].extend(extra_hidden)

# 图标：macOS 用 .icns，Windows 用 .ico
_icon = "assets/app_icon.icns" if sys.platform == "darwin" else "assets/app_icon.ico"


a = Analysis(
    ["qa_gui.py"],
    pathex=[],
    binaries=collected["binaries"],
    datas=collected["datas"],
    hiddenimports=collected["hiddenimports"],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        # 减肥：去掉 PySide6 用不上的大模块
        "PySide6.QtWebEngineCore",
        "PySide6.QtWebEngineWidgets",
        "PySide6.QtMultimedia",
        "PySide6.Qt3DAnimation",
        "PySide6.Qt3DCore",
        "PySide6.Qt3DInput",
        "PySide6.Qt3DLogic",
        "PySide6.Qt3DRender",
        "PySide6.QtCharts",
        "PySide6.QtDataVisualization",
        "tkinter",
        "test",
        "unittest",
    ],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="SRT-QA-Tool",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,  # 不要弹终端窗口
    disable_windowed_traceback=False,
    argv_emulation=(sys.platform == "darwin"),
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=_icon,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="SRT-QA-Tool",
)

# macOS .app bundle（Windows 跳过）
if sys.platform == "darwin":
    app = BUNDLE(
        coll,
        name="SRT-QA-Tool.app",
        icon="assets/app_icon.icns",
        bundle_identifier="com.cghx.srt-qa-tool",
        info_plist={
            "CFBundleName": "SRT 字幕质检工具",
            "CFBundleDisplayName": "SRT 字幕质检工具",
            "CFBundleVersion": "1.0",
            "CFBundleShortVersionString": "1.0",
            "NSHighResolutionCapable": True,
            "LSMinimumSystemVersion": "11.0",
            "NSHumanReadableCopyright": "© 2026 SRT QA Tool",
            "NSRemovableVolumesUsageDescription":
                "用于读取你拖入的 SRT、剧本 PDF、音频文件（可能位于外部硬盘）。",
            "NSNetworkVolumesUsageDescription":
                "用于读取你拖入的 SRT、剧本 PDF、音频文件（可能位于网络共享盘）。",
            "NSDesktopFolderUsageDescription":
                "用于读取你从桌面拖入的字幕 / 剧本 / 音频文件。",
            "NSDocumentsFolderUsageDescription":
                "用于读取你从文稿夹拖入的字幕 / 剧本 / 音频文件。",
            "NSDownloadsFolderUsageDescription":
                "用于读取你从下载夹拖入的字幕 / 剧本 / 音频文件。",
            "NSAppTransportSecurity": {"NSAllowsArbitraryLoads": True},
            "NSRequiresAquaSystemAppearance": False,
            "LSApplicationCategoryType": "public.app-category.productivity",
        },
    )

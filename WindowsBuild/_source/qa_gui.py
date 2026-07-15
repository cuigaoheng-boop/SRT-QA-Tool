"""
qa_gui.py — SRT 字幕质检工具 桌面 GUI

把 script_qa.py 的所有功能用 PySide6 包成原生应用：
  - 项目库：扫描 projects/ 列出所有项目，一键运行/查看 PDF
  - 新建项目：拖拽 SRT/PDF/WAV，填项目名，点开始
  - 缓存管理：可视化 Whisper 缓存大小，选中删除
  - 设置：默认 Whisper 模型/语言/帧率

打包：pyinstaller srt-qa-tool.spec
"""
from __future__ import annotations

import io
import json
import os
import sys
import time
import subprocess
import traceback
from pathlib import Path
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from PySide6.QtCore import (
    Qt, Signal, QThread, QSize, QTimer, QUrl, QObject, QRectF, QPointF,
)
from PySide6.QtGui import (
    QFont, QPalette, QColor, QIcon, QDesktopServices, QAction,
    QPixmap, QDragEnterEvent, QDropEvent, QPainter, QPainterPath,
    QLinearGradient, QPen, QBrush, QRadialGradient, QPolygonF,
)
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QPushButton, QLabel, QFileDialog, QListWidget, QListWidgetItem,
    QTabWidget, QStackedWidget, QLineEdit, QComboBox, QSpinBox,
    QDoubleSpinBox, QFormLayout, QGroupBox, QTextEdit, QProgressBar,
    QDialog, QDialogButtonBox, QTableWidget, QTableWidgetItem,
    QHeaderView, QSplitter, QFrame, QMessageBox, QToolBar,
    QSizePolicy, QSpacerItem, QScrollArea, QCheckBox, QStyle,
    QAbstractItemView,
)


APP_NAME = "SRT 字幕质检工具"
APP_VERSION = "1.0"


# ============================================================================
# 应用目录与设置
# ============================================================================

def app_dir() -> Path:
    """返回写入数据的根目录。

    - 开发模式（直接 python qa_gui.py）：使用项目目录
    - 打包后：
        macOS   → ~/Library/Application Support/SRT-QA-Tool/
        Windows → %APPDATA%\\SRT-QA-Tool\\
        其他    → ~/.srt-qa-tool/
    """
    if getattr(sys, "frozen", False):
        if sys.platform == "darwin":
            d = Path.home() / "Library" / "Application Support" / "SRT-QA-Tool"
        elif sys.platform == "win32":
            base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
            d = Path(base) / "SRT-QA-Tool"
        else:
            d = Path.home() / ".srt-qa-tool"
    else:
        # 开发模式：用 qa_gui.py 所在目录
        d = Path(__file__).resolve().parent
    d.mkdir(parents=True, exist_ok=True)
    return d


def projects_dir() -> Path:
    p = app_dir() / "projects"
    p.mkdir(exist_ok=True)
    return p


def reports_dir() -> Path:
    p = app_dir() / "reports"
    p.mkdir(exist_ok=True)
    return p


def settings_path() -> Path:
    return app_dir() / "settings.json"


def cache_dir() -> Path:
    p = app_dir() / ".whisper_cache"
    p.mkdir(exist_ok=True)
    return p


_DEFAULT_SETTINGS: Dict = {
    "model": "small",
    "language": "en",
    "fps": 23.976,
    "whisper_prompt": True,
    "rms": True,
    "proofread": True,
}


def load_settings() -> Dict:
    p = settings_path()
    if p.exists():
        try:
            return {**_DEFAULT_SETTINGS, **json.loads(p.read_text("utf-8"))}
        except Exception:
            pass
    return dict(_DEFAULT_SETTINGS)


def save_settings(s: Dict) -> None:
    settings_path().write_text(json.dumps(s, indent=2, ensure_ascii=False),
                                 encoding="utf-8")


# ============================================================================
# 配色 & 样式（深色优雅风）
# ============================================================================

# ============================================================================
# 主题系统：Light / Dark 自动切换
# 配色参考 Linear / Stripe Dashboard / Notion —— 柔和、降饱和度、有呼吸感
# ============================================================================

LIGHT_THEME: Dict[str, str] = {
    # 背景
    "bg_top":   "#fbfcfe",
    "bg_mid":   "#f4f5f8",
    "bg_bot":   "#eceef2",
    # 文本
    "text":     "#1d1d1f",
    "text_2":   "#5b5b62",
    "text_3":   "#8e8e93",
    # 卡片 / 表面
    "card":     "rgba(255, 255, 255, 0.85)",
    "card_b":   "rgba(0, 0, 0, 0.07)",
    "surface":  "rgba(255, 255, 255, 0.6)",
    # 输入控件
    "input_bg": "rgba(255, 255, 255, 0.95)",
    "input_b":  "rgba(0, 0, 0, 0.12)",
    # 弹出层（下拉菜单 / popup）—— 必须是不透明色
    "popup":    "#ffffff",
    "popup_b":  "rgba(0, 0, 0, 0.14)",
    "popup_hov": "rgba(35, 120, 238, 0.10)",
    # 顶部栏（磨砂玻璃）
    "topbar":   "rgba(255, 255, 255, 0.82)",
    "topbar_b": "rgba(0, 0, 0, 0.07)",
    # 主色（蓝）
    "accent":      "#2378ee",
    "accent_hi":   "#4d9bff",
    "accent_lo":   "#1062d4",
    "accent_soft": "rgba(35, 120, 238, 0.12)",
    # 按钮（默认）
    "btn_bg":      "rgba(255, 255, 255, 0.95)",
    "btn_bg_hi":   "rgba(255, 255, 255, 1.0)",
    "btn_b":       "rgba(0, 0, 0, 0.12)",
    "btn_b_hi":    "rgba(0, 0, 0, 0.20)",
    # 状态色：Linear 风的"淡底+深字"pill
    "ok_bg":   "rgba(16, 167, 127, 0.14)",
    "ok_fg":   "#0f7c5d",
    "warn_bg": "rgba(217, 119, 6, 0.14)",
    "warn_fg": "#a35206",
    "info_bg": "rgba(99, 102, 241, 0.13)",
    "info_fg": "#4f46e5",
    "err_bg":  "rgba(225, 29, 72, 0.13)",
    "err_fg":  "#be123c",
    "neut_bg": "rgba(100, 116, 139, 0.13)",
    "neut_fg": "#475569",
    # 拖拽区
    "drop_bg":     "rgba(247, 248, 251, 0.7)",
    "drop_b":      "#c0c4cc",
    "drop_act_bg": "rgba(218, 232, 255, 0.85)",
    "drop_act_b":  "#2378ee",
    "drop_act_fg": "#2378ee",
    "drop_ok_bg":  "rgba(218, 246, 224, 0.85)",
    "drop_ok_b":   "#10a37f",
    # 日志（黑底，全局保持）
    "log_bg": "#1d1d24",
    "log_fg": "#e6e6eb",
    # 滚动条
    "scroll":    "rgba(0, 0, 0, 0.18)",
    "scroll_hi": "rgba(0, 0, 0, 0.32)",
    # 进度条
    "prog_bg": "rgba(0, 0, 0, 0.07)",
    # 主按钮渐变
    "primary_top": "#4d9bff",
    "primary_mid": "#2378ee",
    "primary_bot": "#1062d4",
    "primary_top_hover": "#5fa8ff",
    "primary_mid_hover": "#3585f5",
    "primary_bot_hover": "#1a6fe0",
    "primary_disabled": "#c5d8f0",
}

DARK_THEME: Dict[str, str] = {
    # 背景：带细微紫调的深灰，不是纯黑
    "bg_top":   "#252529",
    "bg_mid":   "#1f1f23",
    "bg_bot":   "#18181c",
    # 文本：白偏暖
    "text":     "#f3f3f5",
    "text_2":   "#a1a1a6",
    "text_3":   "#6e6e73",
    # 卡片：在深色上叠加微亮白
    "card":     "rgba(255, 255, 255, 0.05)",
    "card_b":   "rgba(255, 255, 255, 0.10)",
    "surface":  "rgba(255, 255, 255, 0.03)",
    # 输入控件
    "input_bg": "rgba(255, 255, 255, 0.06)",
    "input_b":  "rgba(255, 255, 255, 0.12)",
    # 弹出层 —— dark 下用"提亮一档"的灰，比 bg_top 更亮以制造悬浮感
    "popup":    "#2c2c32",
    "popup_b":  "rgba(255, 255, 255, 0.14)",
    "popup_hov": "rgba(95, 168, 255, 0.18)",
    # 顶部栏
    "topbar":   "rgba(255, 255, 255, 0.04)",
    "topbar_b": "rgba(255, 255, 255, 0.08)",
    # 主色：dark 下提亮
    "accent":      "#5fa8ff",
    "accent_hi":   "#7ab8ff",
    "accent_lo":   "#3585f5",
    "accent_soft": "rgba(95, 168, 255, 0.18)",
    # 按钮
    "btn_bg":      "rgba(255, 255, 255, 0.07)",
    "btn_bg_hi":   "rgba(255, 255, 255, 0.12)",
    "btn_b":       "rgba(255, 255, 255, 0.14)",
    "btn_b_hi":    "rgba(255, 255, 255, 0.22)",
    # 状态色：dark 下用半透深底 + 亮字
    "ok_bg":   "rgba(16, 167, 127, 0.22)",
    "ok_fg":   "#5dd5b1",
    "warn_bg": "rgba(217, 119, 6, 0.22)",
    "warn_fg": "#f7be73",
    "info_bg": "rgba(99, 102, 241, 0.22)",
    "info_fg": "#a5a8ff",
    "err_bg":  "rgba(225, 29, 72, 0.22)",
    "err_fg":  "#ff8aa8",
    "neut_bg": "rgba(148, 163, 184, 0.18)",
    "neut_fg": "#cbd5e1",
    # 拖拽区
    "drop_bg":     "rgba(255, 255, 255, 0.03)",
    "drop_b":      "rgba(255, 255, 255, 0.18)",
    "drop_act_bg": "rgba(95, 168, 255, 0.14)",
    "drop_act_b":  "#5fa8ff",
    "drop_act_fg": "#7ab8ff",
    "drop_ok_bg":  "rgba(16, 167, 127, 0.18)",
    "drop_ok_b":   "#5dd5b1",
    # 日志
    "log_bg": "#101013",
    "log_fg": "#e6e6eb",
    # 滚动条
    "scroll":    "rgba(255, 255, 255, 0.18)",
    "scroll_hi": "rgba(255, 255, 255, 0.32)",
    # 进度条
    "prog_bg": "rgba(255, 255, 255, 0.07)",
    # 主按钮：dark 下用更亮的蓝
    "primary_top": "#6db4ff",
    "primary_mid": "#3a8eff",
    "primary_bot": "#1c75ed",
    "primary_top_hover": "#85c1ff",
    "primary_mid_hover": "#519cff",
    "primary_bot_hover": "#2a82f5",
    "primary_disabled": "rgba(95, 168, 255, 0.35)",
}


def make_qss(t: Dict[str, str]) -> str:
    """根据主题 token 字典生成 QSS。"""
    return f"""
/* ============ 主窗口背景：细腻渐变 ============ */
QMainWindow, QDialog {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 {t['bg_top']}, stop:0.5 {t['bg_mid']}, stop:1 {t['bg_bot']});
    color: {t['text']};
}}
QWidget {{
    color: {t['text']};
    font-family: -apple-system, "PingFang SC", "Microsoft YaHei", sans-serif;
    background: transparent;
}}

/* ============ 排版 ============ */
QLabel#h1 {{
    font-size: 28px; font-weight: 600;
    letter-spacing: -0.5px; color: {t['text']};
}}
QLabel#h2 {{ font-size: 17px; font-weight: 600; color: {t['text']}; }}
QLabel#muted {{ color: {t['text_3']}; font-size: 12px; }}
QLabel#empty_title {{
    font-size: 24px; font-weight: 600; color: {t['text']};
    letter-spacing: -0.3px;
}}
QLabel#empty_sub {{
    font-size: 14px; color: {t['text_3']};
}}

/* ============ 按钮：通用（更高、更大字、更圆润） ============ */
QPushButton {{
    background: {t['btn_bg']};
    color: {t['text']};
    border: 1px solid {t['btn_b']};
    border-radius: 9px;
    padding: 9px 18px;
    min-height: 18px;
    font-size: 13px;
    font-weight: 500;
}}
QPushButton:hover {{
    background: {t['btn_bg_hi']};
    border-color: {t['btn_b_hi']};
}}
QPushButton:pressed {{
    background: {t['btn_b']};
}}
QPushButton:disabled {{
    color: {t['text_3']};
    background: {t['btn_bg']};
}}

/* ============ 主按钮（顶部）============ */
QPushButton#primary {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 {t['primary_top']},
        stop:0.5 {t['primary_mid']},
        stop:1 {t['primary_bot']});
    color: white;
    border: 1px solid rgba(0, 0, 0, 0.12);
    border-radius: 9px;
    padding: 9px 22px;
    min-height: 18px;
    font-size: 14px;
    font-weight: 600;
}}
QPushButton#primary:hover {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 {t['primary_top_hover']},
        stop:0.5 {t['primary_mid_hover']},
        stop:1 {t['primary_bot_hover']});
}}
QPushButton#primary:pressed {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 {t['primary_mid']}, stop:1 {t['primary_bot']});
}}
QPushButton#primary:disabled {{
    background: {t['primary_disabled']};
    color: rgba(255, 255, 255, 0.7);
    border: none;
}}

/* ============ 大号主按钮（空状态 CTA）============ */
QPushButton#primary_lg {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 {t['primary_top']},
        stop:0.5 {t['primary_mid']},
        stop:1 {t['primary_bot']});
    color: white;
    border: 1px solid rgba(0, 0, 0, 0.12);
    border-radius: 12px;
    padding: 14px 34px;
    min-height: 24px;
    font-size: 15px;
    font-weight: 600;
}}
QPushButton#primary_lg:hover {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 {t['primary_top_hover']},
        stop:0.5 {t['primary_mid_hover']},
        stop:1 {t['primary_bot_hover']});
}}

/* ============ 危险按钮（玫红渐变，比纯红柔和）============ */
QPushButton#danger {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 #fb6f86, stop:1 #db1f47);
    color: white;
    border: 1px solid rgba(0, 0, 0, 0.10);
    border-radius: 9px;
    font-weight: 600;
    padding: 9px 18px;
}}
QPushButton#danger:hover {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 #fc8295, stop:1 #e62f56);
}}

/* ============ 输入控件 ============ */
QTextEdit, QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {{
    background: {t['input_bg']};
    color: {t['text']};
    border: 1px solid {t['input_b']};
    border-radius: 9px;
    padding: 7px 10px;
    selection-background-color: {t['accent']};
    font-size: 13px;
}}
QLineEdit:focus, QComboBox:focus,
QSpinBox:focus, QDoubleSpinBox:focus {{
    border-color: {t['accent']};
}}
QComboBox::drop-down {{ border: none; width: 22px; }}

/* ============ 下拉菜单 / 弹出层 ============ */
QComboBox QAbstractItemView,
QMenu, QListView#popup {{
    background-color: {t['popup']};
    color: {t['text']};
    border: 1px solid {t['popup_b']};
    border-radius: 8px;
    padding: 4px;
    outline: 0;
    selection-background-color: {t['popup_hov']};
    selection-color: {t['text']};
}}
QComboBox QAbstractItemView::item, QMenu::item {{
    background-color: transparent;
    padding: 7px 14px;
    min-height: 20px;
    border-radius: 4px;
    color: {t['text']};
}}
QComboBox QAbstractItemView::item:selected, QMenu::item:selected {{
    background-color: {t['popup_hov']};
    color: {t['text']};
}}
QMenu::separator {{
    height: 1px;
    background: {t['popup_b']};
    margin: 4px 8px;
}}
QListWidget, QTableWidget {{
    background: {t['input_bg']};
    color: {t['text']};
    border: 1px solid {t['input_b']};
    border-radius: 9px;
    gridline-color: {t['card_b']};
}}
QHeaderView::section {{
    background: {t['surface']};
    color: {t['text_2']};
    padding: 9px 12px;
    border: none;
    border-bottom: 1px solid {t['card_b']};
    font-weight: 600;
    font-size: 12px;
}}

/* ============ 卡片 ============ */
QFrame#card {{
    background: {t['card']};
    border: 1px solid {t['card_b']};
    border-radius: 14px;
}}

/* 状态 pill（柔和淡底 + 深字） */
QLabel[pill="ok"] {{
    background: {t['ok_bg']}; color: {t['ok_fg']};
    padding: 3px 11px; border-radius: 10px;
    font-size: 11px; font-weight: 600;
}}
QLabel[pill="warn"] {{
    background: {t['warn_bg']}; color: {t['warn_fg']};
    padding: 3px 11px; border-radius: 10px;
    font-size: 11px; font-weight: 600;
}}
QLabel[pill="info"] {{
    background: {t['info_bg']}; color: {t['info_fg']};
    padding: 3px 11px; border-radius: 10px;
    font-size: 11px; font-weight: 600;
}}
QLabel[pill="err"] {{
    background: {t['err_bg']}; color: {t['err_fg']};
    padding: 3px 11px; border-radius: 10px;
    font-size: 11px; font-weight: 600;
}}
QLabel[pill="neut"] {{
    background: {t['neut_bg']}; color: {t['neut_fg']};
    padding: 3px 11px; border-radius: 10px;
    font-size: 11px; font-weight: 600;
}}

/* ============ 拖拽区 ============ */
QFrame#dropArea {{
    background: {t['drop_bg']};
    border: 2px dashed {t['drop_b']};
    border-radius: 12px;
    color: {t['text_3']};
}}
QFrame#dropArea[active="true"] {{
    border: 2px dashed {t['drop_act_b']};
    background: {t['drop_act_bg']};
    color: {t['drop_act_fg']};
}}
QFrame#dropArea[filled="true"] {{
    border: 2px solid {t['drop_ok_b']};
    background: {t['drop_ok_bg']};
    color: {t['text']};
}}

/* ============ TabBar：磨砂玻璃 ============ */
QTabWidget::pane {{
    border: none;
    background: transparent;
    top: -1px;
}}
QTabWidget QTabBar {{
    background: {t['topbar']};
    border-bottom: 1px solid {t['topbar_b']};
}}
QTabBar::tab {{
    background: transparent;
    padding: 13px 22px;
    border: none;
    color: {t['text_3']};
    font-size: 13px;
    font-weight: 500;
}}
QTabBar::tab:hover {{ color: {t['text']}; }}
QTabBar::tab:selected {{
    color: {t['text']};
    font-weight: 600;
    border-bottom: 2px solid {t['accent']};
}}

/* ============ 进度条 ============ */
QProgressBar {{
    background: {t['prog_bg']};
    border-radius: 4px;
    height: 8px;
    text-align: center;
    border: none;
}}
QProgressBar::chunk {{
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
        stop:0 {t['accent_hi']}, stop:1 {t['accent']});
    border-radius: 4px;
}}

/* ============ 终端日志 ============ */
QTextEdit#log {{
    background: {t['log_bg']};
    color: {t['log_fg']};
    font-family: "SF Mono", "Menlo", monospace;
    font-size: 11px;
    border: 1px solid rgba(255, 255, 255, 0.06);
    border-radius: 9px;
    padding: 12px;
}}

/* ============ Checkbox ============ */
QCheckBox {{ color: {t['text']}; spacing: 8px; }}
QCheckBox::indicator {{
    width: 16px; height: 16px;
    border-radius: 4px;
    border: 1.5px solid {t['input_b']};
    background: {t['input_bg']};
}}
QCheckBox::indicator:checked {{
    background: {t['accent']};
    border-color: {t['accent']};
    image: none;
}}

/* ============ MessageBox ============ */
QMessageBox {{
    background: {t['bg_mid']};
    color: {t['text']};
}}
QMessageBox QLabel {{ color: {t['text']}; }}

/* ============ 滚动条 ============ */
QScrollBar:vertical {{
    background: transparent; width: 10px; margin: 0;
}}
QScrollBar::handle:vertical {{
    background: {t['scroll']};
    border-radius: 5px; min-height: 32px;
}}
QScrollBar::handle:vertical:hover {{ background: {t['scroll_hi']}; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
    background: transparent;
}}
QScrollBar:horizontal {{
    background: transparent; height: 10px; margin: 0;
}}
QScrollBar::handle:horizontal {{
    background: {t['scroll']};
    border-radius: 5px; min-width: 32px;
}}
QScrollBar::handle:horizontal:hover {{ background: {t['scroll_hi']}; }}
"""


def detect_dark_mode(app: "QApplication") -> bool:
    """检测系统是否在暗色模式。Qt 6.5+ 支持。"""
    try:
        from PySide6.QtCore import Qt as _Qt
        scheme = app.styleHints().colorScheme()
        return scheme == _Qt.ColorScheme.Dark
    except Exception:
        return False


def apply_theme(app: "QApplication", dark: bool):
    """应用主题，并把 token dict 暴露到 app 上供 widget 引用颜色。"""
    tokens = DARK_THEME if dark else LIGHT_THEME
    app.setStyleSheet(make_qss(tokens))
    app.setProperty("theme_tokens", tokens)
    app.setProperty("is_dark", dark)


# ============================================================================
# 工具函数
# ============================================================================

def humansize(n: int) -> str:
    if n is None:
        return "?"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def open_in_finder(path: str) -> None:
    """在文件管理器中显示并选中该文件。"""
    if sys.platform == "darwin":
        subprocess.run(["open", "-R", path], check=False)
    elif sys.platform == "win32":
        subprocess.run(["explorer", "/select,", os.path.normpath(path)], check=False)
    else:
        subprocess.run(["xdg-open", str(Path(path).parent)], check=False)


def open_folder(path: str) -> None:
    """打开文件夹（不选中具体文件）。"""
    p = str(Path(path))
    if sys.platform == "darwin":
        subprocess.run(["open", p], check=False)
    elif sys.platform == "win32":
        subprocess.run(["explorer", os.path.normpath(p)], check=False)
    else:
        subprocess.run(["xdg-open", p], check=False)


def open_file(path: str) -> None:
    QDesktopServices.openUrl(QUrl.fromLocalFile(path))


def load_project_file(path: Path) -> Optional[Dict]:
    try:
        return json.loads(path.read_text("utf-8"))
    except Exception:
        return None


def list_projects() -> List[Dict]:
    """扫描 projects/ 下所有 .qaproj 文件。"""
    out = []
    for p in sorted(projects_dir().glob("*.qaproj")):
        data = load_project_file(p)
        if data:
            data["__path__"] = str(p)
            out.append(data)
    return out


# ============================================================================
# 空状态插画 —— QPainter 手绘，矢量、retina 友好
# ============================================================================

def _is_dark(widget: QWidget) -> bool:
    """从 QApplication 拿当前主题。"""
    app = QApplication.instance()
    if app is None:
        return False
    return bool(app.property("is_dark"))


def _paint_themed_bg(widget: QWidget):
    """把主题 token 的渐变画到 widget 上。供 QMainWindow / QDialog 的
    paintEvent 调用 —— Qt 的 QTabWidget pane 会盖住 QSS 渐变。"""
    app = QApplication.instance()
    tokens = (app.property("theme_tokens") if app else None) or LIGHT_THEME
    p = QPainter(widget)
    grad = QLinearGradient(0, 0, 0, widget.height())
    grad.setColorAt(0, QColor(tokens["bg_top"]))
    grad.setColorAt(0.5, QColor(tokens["bg_mid"]))
    grad.setColorAt(1, QColor(tokens["bg_bot"]))
    p.fillRect(widget.rect(), grad)


class EmptyStateIllustration(QWidget):
    """3D 风格文件夹 + 字幕卡片 + 搜索 + 勾的组合插画。
    light/dark 双主题自适应配色。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(280, 200)
        self.setAttribute(Qt.WA_TranslucentBackground)

    def paintEvent(self, _event):
        dark = _is_dark(self)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)

        p.translate(0, 6)
        cx, cy = self.width() / 2, self.height() / 2 + 4

        # ===== 地面阴影 =====
        sh = QRadialGradient(QPointF(cx, cy + 70), 100)
        if dark:
            sh.setColorAt(0, QColor(0, 0, 0, 130))
            sh.setColorAt(1, QColor(0, 0, 0, 0))
        else:
            sh.setColorAt(0, QColor(60, 80, 130, 60))
            sh.setColorAt(1, QColor(60, 80, 130, 0))
        p.setBrush(QBrush(sh))
        p.setPen(Qt.NoPen)
        p.drawEllipse(QPointF(cx, cy + 70), 100, 16)

        # ===== 字幕卡片堆叠（右上）=====
        self._draw_subtitle_card(p, cx + 36, cy - 38, 86, 14, 58,
                                   accent=False, dark=dark)
        self._draw_subtitle_card(p, cx + 48, cy - 20, 82, 14, 46,
                                   accent=False, dark=dark)
        self._draw_subtitle_card(p, cx + 60, cy - 2, 78, 14, 50,
                                   accent=True, dark=dark)

        # ===== 中央文件夹 =====
        self._draw_folder(p, cx - 60, cy - 28, dark)

        # ===== 左下放大镜 =====
        self._draw_magnifier(p, cx - 60, cy + 36, dark)

        # ===== 右上勾徽章 =====
        self._draw_check_badge(p, cx - 26, cy - 70, dark)

    def _draw_folder(self, p: QPainter, x: float, y: float, dark: bool):
        # 后页（深色衬底）
        back_grad = QLinearGradient(0, y, 0, y + 96)
        if dark:
            back_grad.setColorAt(0, QColor(110, 130, 175))
            back_grad.setColorAt(1, QColor(78, 96, 138))
        else:
            back_grad.setColorAt(0, QColor(170, 188, 215))
            back_grad.setColorAt(1, QColor(132, 155, 192))
        p.setBrush(QBrush(back_grad))
        p.setPen(Qt.NoPen)

        back = QPainterPath()
        back.moveTo(x, y + 14)
        back.lineTo(x + 36, y + 14)
        back.lineTo(x + 46, y + 4)
        back.lineTo(x + 110, y + 4)
        back.arcTo(x + 100, y + 4, 20, 20, 90, -90)
        back.lineTo(x + 120, y + 86)
        back.arcTo(x + 100, y + 76, 20, 20, 0, -90)
        back.lineTo(x + 10, y + 96)
        back.arcTo(x, y + 76, 20, 20, -90, -90)
        back.lineTo(x, y + 24)
        back.arcTo(x, y + 14, 20, 20, 180, -90)
        back.closeSubpath()
        p.drawPath(back)

        # 文档纸
        doc = QPainterPath()
        doc.addRoundedRect(QRectF(x + 12, y + 22, 96, 62), 4, 4)
        if dark:
            p.setBrush(QBrush(QColor(45, 48, 58, 245)))
        else:
            p.setBrush(QBrush(QColor(255, 255, 255, 240)))
        p.drawPath(doc)
        p.setPen(QPen(
            QColor(120, 130, 150) if dark else QColor(200, 208, 222), 2,
        ))
        for i, w in enumerate([60, 70, 50]):
            p.drawLine(int(x + 22), int(y + 36 + i * 10),
                        int(x + 22 + w), int(y + 36 + i * 10))

        # 前页
        front_grad = QLinearGradient(0, y + 18, 0, y + 100)
        if dark:
            front_grad.setColorAt(0, QColor(155, 175, 215))
            front_grad.setColorAt(0.5, QColor(125, 148, 195))
            front_grad.setColorAt(1, QColor(95, 118, 168))
        else:
            front_grad.setColorAt(0, QColor(220, 230, 250))
            front_grad.setColorAt(0.5, QColor(195, 210, 240))
            front_grad.setColorAt(1, QColor(165, 185, 220))
        p.setBrush(QBrush(front_grad))
        p.setPen(QPen(QColor(255, 255, 255, 110 if dark else 140), 1))

        front = QPainterPath()
        front.addRoundedRect(QRectF(x - 2, y + 30, 124, 66), 8, 8)
        p.drawPath(front)

        # 高光
        p.setPen(Qt.NoPen)
        gloss = QLinearGradient(0, y + 30, 0, y + 50)
        gloss.setColorAt(0, QColor(255, 255, 255, 80 if dark else 110))
        gloss.setColorAt(1, QColor(255, 255, 255, 0))
        p.setBrush(QBrush(gloss))
        gp = QPainterPath()
        gp.addRoundedRect(QRectF(x - 2, y + 30, 124, 20), 8, 8)
        p.drawPath(gp)

    def _draw_subtitle_card(self, p: QPainter, x: float, y: float,
                              w: float, h: float, text_w: float,
                              accent: bool, dark: bool):
        if dark:
            p.setPen(QPen(QColor(255, 255, 255, 28), 1))
            if accent:
                grad = QLinearGradient(0, y, 0, y + h)
                grad.setColorAt(0, QColor(60, 64, 74))
                grad.setColorAt(1, QColor(48, 52, 62))
                p.setBrush(QBrush(grad))
            else:
                p.setBrush(QBrush(QColor(48, 52, 60, 235)))
        else:
            p.setPen(QPen(QColor(0, 0, 0, 22), 1))
            if accent:
                grad = QLinearGradient(0, y, 0, y + h)
                grad.setColorAt(0, QColor(255, 255, 255))
                grad.setColorAt(1, QColor(245, 248, 255))
                p.setBrush(QBrush(grad))
            else:
                p.setBrush(QBrush(QColor(255, 255, 255, 235)))
        path = QPainterPath()
        path.addRoundedRect(QRectF(x, y, w, h), 4, 4)
        p.drawPath(path)
        p.setPen(QPen(
            QColor(140, 150, 168) if dark else QColor(155, 165, 185), 2,
        ))
        p.drawLine(int(x + 18), int(y + h / 2),
                    int(x + 18 + text_w * 0.6), int(y + h / 2))
        p.setPen(Qt.NoPen)
        accent_color = QColor(95, 168, 255) if dark else QColor(35, 120, 238)
        p.setBrush(QBrush(accent_color if accent else QColor(
            150, 160, 180,
        )))
        p.drawEllipse(QRectF(x + 6, y + h / 2 - 3, 6, 6))

    def _draw_magnifier(self, p: QPainter, x: float, y: float, dark: bool):
        # 镜柄
        p.setPen(QPen(
            QColor(80, 110, 175) if dark else QColor(60, 95, 165),
            5, Qt.SolidLine, Qt.RoundCap,
        ))
        p.drawLine(int(x + 26), int(y + 26), int(x + 36), int(y + 36))

        # 镜片
        grad = QLinearGradient(x, y, x + 26, y + 26)
        if dark:
            grad.setColorAt(0, QColor(140, 190, 255))
            grad.setColorAt(1, QColor(95, 168, 255))
        else:
            grad.setColorAt(0, QColor(110, 170, 255))
            grad.setColorAt(1, QColor(35, 120, 238))
        p.setBrush(QBrush(grad))
        p.setPen(QPen(
            QColor(50, 110, 200) if dark else QColor(35, 90, 175), 2,
        ))
        p.drawEllipse(QRectF(x, y, 26, 26))

        p.setPen(Qt.NoPen)
        gloss = QRadialGradient(QPointF(x + 8, y + 8), 8)
        gloss.setColorAt(0, QColor(255, 255, 255, 180))
        gloss.setColorAt(1, QColor(255, 255, 255, 0))
        p.setBrush(QBrush(gloss))
        p.drawEllipse(QPointF(x + 9, y + 9), 6, 6)

    def _draw_check_badge(self, p: QPainter, x: float, y: float, dark: bool):
        p.setPen(Qt.NoPen)
        sh = QRadialGradient(QPointF(x + 13, y + 22), 12)
        sh.setColorAt(0, QColor(0, 0, 0, 130) if dark
                        else QColor(40, 80, 50, 90))
        sh.setColorAt(1, QColor(0, 0, 0, 0))
        p.setBrush(QBrush(sh))
        p.drawEllipse(QPointF(x + 13, y + 22), 12, 4)

        # 圆背：sage / teal 风的绿，不是麦绿
        grad = QLinearGradient(x, y, x, y + 26)
        grad.setColorAt(0, QColor(60, 207, 168))   # teal-mint
        grad.setColorAt(1, QColor(16, 167, 127))   # emerald
        p.setBrush(QBrush(grad))
        p.setPen(QPen(QColor(255, 255, 255, 200), 2))
        p.drawEllipse(QRectF(x, y, 26, 26))

        p.setPen(QPen(QColor(255, 255, 255), 2.6,
                       Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        path = QPainterPath()
        path.moveTo(x + 7, y + 13)
        path.lineTo(x + 11.5, y + 17.5)
        path.lineTo(x + 19, y + 9.5)
        p.drawPath(path)


# ============================================================================
# Worker：在后台跑 script_qa.main()
# ============================================================================

class StdoutSignal(io.IOBase):
    """把 print 出来的内容转发到 Qt 信号。"""

    def __init__(self, signal):
        super().__init__()
        self._sig = signal
        self._buf = ""

    def write(self, data):
        if not isinstance(data, str):
            data = str(data)
        self._buf += data
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            try:
                self._sig.emit(line)
            except RuntimeError:
                pass  # signal owner was destroyed
        return len(data)

    def flush(self):
        if self._buf:
            try:
                self._sig.emit(self._buf)
            except RuntimeError:
                pass
            self._buf = ""

    def isatty(self):
        return False


class QAWorker(QThread):
    progress = Signal(str)
    finished_ok = Signal(dict)
    finished_err = Signal(str)

    def __init__(self, argv: List[str], parent=None):
        super().__init__(parent)
        self.argv = argv

    def run(self):
        old_out, old_err = sys.stdout, sys.stderr
        try:
            sig = StdoutSignal(self.progress)
            sys.stdout = sig
            sys.stderr = sig

            # 延迟导入：减少启动时间
            import script_qa  # noqa: WPS433
            rc = script_qa.main(self.argv)
            if rc == 0:
                self.finished_ok.emit({})
            else:
                self.finished_err.emit(f"工具返回非零: {rc}")
        except Exception as e:
            self.finished_err.emit(f"{type(e).__name__}: {e}\n\n"
                                    f"{traceback.format_exc()}")
        finally:
            sys.stdout = old_out
            sys.stderr = old_err


# ============================================================================
# 拖拽区
# ============================================================================

class DropArea(QFrame):
    """拖拽区。multi=True 时支持选/拖多个文件。"""
    files_chosen = Signal(list)  # 始终发 list[str]

    def __init__(self, title: str, ext_hint: str, multi: bool = False,
                  parent=None):
        super().__init__(parent)
        self.setObjectName("dropArea")
        self.setAcceptDrops(True)
        self.setMinimumHeight(96)
        self.setProperty("active", False)
        self.setProperty("filled", False)
        self._title = title
        self._ext_hint = ext_hint
        self._multi = multi
        self._paths: List[str] = []

        lay = QVBoxLayout(self)
        lay.setAlignment(Qt.AlignCenter)
        lay.setSpacing(6)
        self.lbl_title = QLabel(title)
        self.lbl_title.setObjectName("h2")
        self.lbl_title.setAlignment(Qt.AlignCenter)
        hint = (
            f"拖入文件（可多选），或点击下方按钮\n（{ext_hint}）"
            if multi else
            f"拖入文件，或点击下方按钮选择\n（{ext_hint}）"
        )
        self.lbl_status = QLabel(hint)
        self.lbl_status.setObjectName("muted")
        self.lbl_status.setAlignment(Qt.AlignCenter)
        self.lbl_status.setWordWrap(True)
        self.btn = QPushButton("选择文件…")
        self.btn.setCursor(Qt.PointingHandCursor)
        self.btn.clicked.connect(self._browse)
        lay.addWidget(self.lbl_title)
        lay.addWidget(self.lbl_status)
        lay.addWidget(self.btn, alignment=Qt.AlignCenter)

    def _browse(self):
        title = f"选择 {self._title}"
        filt = f"{self._title} ({self._ext_hint})"
        if self._multi:
            paths, _ = QFileDialog.getOpenFileNames(self, title, "", filt)
            if paths:
                self.set_paths(paths)
        else:
            path, _ = QFileDialog.getOpenFileName(self, title, "", filt)
            if path:
                self.set_paths([path])

    def set_paths(self, paths: List[str]):
        self._paths = list(paths)
        if not paths:
            self.clear()
            return
        if len(paths) == 1:
            self.lbl_status.setText(Path(paths[0]).name)
        else:
            names = [Path(p).name for p in paths[:2]]
            extra = (f"   等 {len(paths)} 个文件"
                     if len(paths) > 2 else "")
            self.lbl_status.setText(
                f"{len(paths)} 个文件已选择\n" + " · ".join(names) + extra
            )
        self.setProperty("filled", True)
        self.style().unpolish(self)
        self.style().polish(self)
        self.files_chosen.emit(self._paths)

    def set_path(self, path: str):
        self.set_paths([path])

    def paths(self) -> List[str]:
        return list(self._paths)

    def path(self) -> Optional[str]:
        return self._paths[0] if self._paths else None

    def clear(self):
        self._paths = []
        hint = (
            f"拖入文件（可多选），或点击下方按钮\n（{self._ext_hint}）"
            if self._multi else
            f"拖入文件，或点击下方按钮选择\n（{self._ext_hint}）"
        )
        self.lbl_status.setText(hint)
        self.setProperty("filled", False)
        self.style().unpolish(self)
        self.style().polish(self)
        self.files_chosen.emit([])

    def dragEnterEvent(self, event: QDragEnterEvent):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            self.setProperty("active", True)
            self.style().unpolish(self)
            self.style().polish(self)

    def dragLeaveEvent(self, event):
        self.setProperty("active", False)
        self.style().unpolish(self)
        self.style().polish(self)

    def dropEvent(self, event: QDropEvent):
        self.setProperty("active", False)
        urls = event.mimeData().urls()
        if urls:
            paths = [u.toLocalFile() for u in urls if u.toLocalFile()]
            if not self._multi:
                paths = paths[:1]
            self.set_paths(paths)
        self.style().unpolish(self)
        self.style().polish(self)


# ============================================================================
# 运行对话框：阶段时间轴 + 折叠日志 + 完成状态
# ============================================================================

# 状态常量
_S_PENDING, _S_ACTIVE, _S_DONE, _S_ERROR = range(4)


class StageIndicator(QWidget):
    """22×22 的小圆圈，根据状态显示数字 / 勾 / 旋转。"""

    def __init__(self, index: int, parent=None):
        super().__init__(parent)
        self.setFixedSize(26, 26)
        self.index = index
        self.state = _S_PENDING
        self._spin = 0
        self._timer = QTimer(self)
        self._timer.setInterval(60)
        self._timer.timeout.connect(self._tick)

    def set_state(self, state: int):
        if self.state == state:
            return
        self.state = state
        if state == _S_ACTIVE:
            self._timer.start()
        else:
            self._timer.stop()
        self.update()

    def _tick(self):
        self._spin = (self._spin + 1) % 360
        self.update()

    def paintEvent(self, _e):
        dark = _is_dark(self)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        rect = QRectF(2, 2, 22, 22)

        accent = QColor("#5fa8ff") if dark else QColor("#2378ee")
        teal = QColor("#3ccfa8")
        amber = QColor("#f59e0b")
        pending_bg = QColor(255, 255, 255, 22) if dark else QColor(0, 0, 0, 18)
        pending_fg = QColor("#a1a1a6") if dark else QColor("#86868b")

        if self.state == _S_PENDING:
            p.setBrush(QBrush(pending_bg))
            p.setPen(Qt.NoPen)
            p.drawEllipse(rect)
            p.setPen(QPen(pending_fg))
            f = QFont(self.font())
            f.setPixelSize(11)
            f.setWeight(QFont.DemiBold)
            p.setFont(f)
            p.drawText(rect, Qt.AlignCenter, str(self.index))
        elif self.state == _S_ACTIVE:
            # 渐变蓝填充 + 旋转高光弧
            grad = QLinearGradient(0, 2, 0, 24)
            grad.setColorAt(0, accent.lighter(115))
            grad.setColorAt(1, accent.darker(115))
            p.setBrush(QBrush(grad))
            p.setPen(Qt.NoPen)
            p.drawEllipse(rect)
            # 旋转弧
            p.setPen(QPen(QColor(255, 255, 255, 235), 2.4,
                           Qt.SolidLine, Qt.RoundCap))
            arc_rect = QRectF(5, 5, 16, 16)
            start = self._spin * 16
            p.drawArc(arc_rect, -start, 120 * 16)
        elif self.state == _S_DONE:
            grad = QLinearGradient(0, 2, 0, 24)
            grad.setColorAt(0, teal.lighter(110))
            grad.setColorAt(1, teal.darker(108))
            p.setBrush(QBrush(grad))
            p.setPen(Qt.NoPen)
            p.drawEllipse(rect)
            # 勾
            p.setPen(QPen(QColor(255, 255, 255), 2.4,
                           Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            path = QPainterPath()
            path.moveTo(8, 14)
            path.lineTo(12, 18)
            path.lineTo(18, 9)
            p.drawPath(path)
        else:  # ERROR
            grad = QLinearGradient(0, 2, 0, 24)
            grad.setColorAt(0, amber.lighter(115))
            grad.setColorAt(1, amber.darker(115))
            p.setBrush(QBrush(grad))
            p.setPen(Qt.NoPen)
            p.drawEllipse(rect)
            p.setPen(QPen(QColor(255, 255, 255), 2.4,
                           Qt.SolidLine, Qt.RoundCap))
            p.drawLine(9, 9, 17, 17)
            p.drawLine(17, 9, 9, 17)


class _StageProgress(QWidget):
    """阶段右侧的细进度条：marquee（不定）/ determinate（百分比）/ done / error。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(8)
        self.setMinimumWidth(140)
        self.setMaximumWidth(220)
        self._state = _S_PENDING
        self._value = -1  # -1 = 不定
        self._anim = 0
        self._timer = QTimer(self)
        self._timer.setInterval(40)
        self._timer.timeout.connect(self._tick)

    def set_state(self, state: int):
        self._state = state
        if state == _S_ACTIVE and self._value < 0:
            self._timer.start()
        else:
            self._timer.stop()
        self.update()

    def set_value(self, pct: float):
        self._value = max(0.0, min(100.0, float(pct)))
        if self._state == _S_ACTIVE:
            self._timer.stop()
        self.update()

    def reset(self):
        self._value = -1
        self._state = _S_PENDING
        self._timer.stop()
        self.update()

    def _tick(self):
        self._anim = (self._anim + 4) % 200
        self.update()

    def paintEvent(self, _e):
        dark = _is_dark(self)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        w, h = self.width(), self.height()
        r = h / 2

        track = QColor(255, 255, 255, 24) if dark else QColor(0, 0, 0, 22)
        p.setPen(Qt.NoPen)
        p.setBrush(QBrush(track))
        p.drawRoundedRect(QRectF(0, 0, w, h), r, r)

        if self._state == _S_DONE:
            grad = QLinearGradient(0, 0, w, 0)
            grad.setColorAt(0, QColor("#52d6b0"))
            grad.setColorAt(1, QColor("#3ccfa8"))
            p.setBrush(QBrush(grad))
            p.drawRoundedRect(QRectF(0, 0, w, h), r, r)
        elif self._state == _S_ERROR:
            p.setBrush(QBrush(QColor("#f59e0b")))
            p.drawRoundedRect(QRectF(0, 0, w, h), r, r)
        elif self._state == _S_ACTIVE:
            accent = QColor("#5fa8ff") if dark else QColor("#2378ee")
            if self._value >= 0:
                fw = w * self._value / 100.0
                grad = QLinearGradient(0, 0, w, 0)
                grad.setColorAt(0, accent.lighter(118))
                grad.setColorAt(1, accent)
                p.setBrush(QBrush(grad))
                p.drawRoundedRect(QRectF(0, 0, fw, h), r, r)
            else:
                seg_w = w * 0.42
                offs = (self._anim / 200.0) * (w + seg_w) - seg_w
                grad = QLinearGradient(offs, 0, offs + seg_w, 0)
                trans = QColor(accent.red(), accent.green(), accent.blue(), 0)
                grad.setColorAt(0.0, trans)
                grad.setColorAt(0.5, accent)
                grad.setColorAt(1.0, trans)
                p.setBrush(QBrush(grad))
                p.setClipRect(QRectF(0, 0, w, h))
                p.drawRoundedRect(QRectF(offs, 0, seg_w, h), r, r)


class StageRow(QWidget):
    """单行：指示器 + 阶段名 + 子状态 + 右侧实时进度条。"""

    def __init__(self, index: int, label: str, parent=None):
        super().__init__(parent)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 8, 0, 8)
        lay.setSpacing(14)

        self.indicator = StageIndicator(index)
        lay.addWidget(self.indicator)

        text_col = QVBoxLayout()
        text_col.setSpacing(2)
        self.lbl_title = QLabel(label)
        text_col.addWidget(self.lbl_title)
        self.lbl_sub = QLabel("")
        self.lbl_sub.hide()
        text_col.addWidget(self.lbl_sub)
        lay.addLayout(text_col, 1)

        self.progress = _StageProgress()
        lay.addWidget(self.progress, 0, Qt.AlignVCenter)

        self._state = _S_PENDING
        self._apply_style()

    def _apply_style(self):
        app = QApplication.instance()
        t = (app.property("theme_tokens") if app else None) or LIGHT_THEME
        title_color = t["text_3"] if self._state == _S_PENDING else t["text"]
        weight = 600 if self._state == _S_ACTIVE else 500
        self.lbl_title.setStyleSheet(
            f"font-size: 14px; font-weight: {weight};"
            f" color: {title_color}; background: transparent;"
        )
        self.lbl_sub.setStyleSheet(
            f"font-size: 12px; color: {t['text_3']}; background: transparent;"
        )

    def set_state(self, state: int, sub: str = ""):
        if state == _S_PENDING and self._state != _S_PENDING:
            self.progress.reset()
        self._state = state
        self.indicator.set_state(state)
        self.progress.set_state(state)
        self._apply_style()
        if sub:
            self.lbl_sub.setText(sub)
            self.lbl_sub.show()
        elif state != _S_ACTIVE:
            self.lbl_sub.hide()

    def set_progress(self, pct: float):
        self.progress.set_value(pct)


class RunDialog(QDialog):
    """完整的运行视图：阶段时间轴 + 计时 + 折叠日志 + 完成态。"""

    # 6 个主阶段 + 关键词触发
    STAGES = [
        ("解析剧本 PDF",      ["剧本解析", "[1/", "提取人物对白"]),
        ("Whisper 音频转写",  ["[2/", "Whisper", "转写", "缓存命中"]),
        ("三方文本对齐",      ["[3/", "对齐", "三方"]),
        ("音频能量分析",      ["[RMS]", "音频能量", "RMS"]),
        ("文本校对",          ["[文本校对]", "拼写", "标点"]),
        ("生成报告",          ["[去重]", "已导出 CSV", "已导出 PDF",
                              "项目档案", "[6/", "生成报告"]),
    ]

    def __init__(self, argv: List[str], project_name: str,
                 expected_pdf: Optional[str] = None, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"运行中 · {project_name}")
        self.setMinimumSize(700, 560)
        self._expected_pdf = expected_pdf
        self._success = False
        self._current_stage_idx = -1
        self._start_ts = time.time()
        self._issue_count = None  # 完成时显示

        outer = QVBoxLayout(self)
        outer.setContentsMargins(28, 22, 28, 22)
        outer.setSpacing(16)

        # === 标题 ===
        self.lbl_title = QLabel(project_name)
        self.lbl_title.setObjectName("h1")
        outer.addWidget(self.lbl_title)

        self.lbl_subtitle = QLabel("正在初始化…")
        self.lbl_subtitle.setObjectName("muted")
        outer.addWidget(self.lbl_subtitle)

        outer.addSpacing(4)

        # === 阶段时间轴 ===
        timeline_card = QFrame()
        timeline_card.setObjectName("card")
        tlay = QVBoxLayout(timeline_card)
        tlay.setContentsMargins(22, 18, 22, 18)
        tlay.setSpacing(2)

        self.stage_rows: List[StageRow] = []
        for i, (label, _) in enumerate(self.STAGES, start=1):
            row = StageRow(i, label)
            self.stage_rows.append(row)
            tlay.addWidget(row)

        outer.addWidget(timeline_card)

        # === 计时（只剩计时显示，无日志按钮） ===
        bar = QHBoxLayout()
        self.lbl_time = QLabel("已用时  00:00")
        self.lbl_time.setObjectName("muted")
        bar.addWidget(self.lbl_time)
        bar.addStretch()
        outer.addLayout(bar)

        # 日志只在内存里缓冲，错误时写文件并弹 QMessageBox
        self._log_lines: List[str] = []

        outer.addStretch(1)

        # === 底部按钮 ===
        btn_row = QHBoxLayout()
        btn_row.addStretch()
        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.setCursor(Qt.PointingHandCursor)
        self.btn_cancel.clicked.connect(self._cancel)
        btn_row.addWidget(self.btn_cancel)
        self.btn_close = QPushButton("关闭")
        self.btn_close.setCursor(Qt.PointingHandCursor)
        self.btn_close.clicked.connect(self.accept)
        self.btn_close.hide()
        btn_row.addWidget(self.btn_close)
        self.btn_open_pdf = QPushButton("打开 PDF 报告")
        self.btn_open_pdf.setObjectName("primary")
        self.btn_open_pdf.setCursor(Qt.PointingHandCursor)
        self.btn_open_pdf.clicked.connect(self._open_pdf)
        self.btn_open_pdf.hide()
        btn_row.addWidget(self.btn_open_pdf)
        outer.addLayout(btn_row)

        # 计时器
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._update_time)
        self._timer.start(500)

        # 启动 worker
        self.worker = QAWorker(argv, self)
        self.worker.progress.connect(self._on_progress)
        self.worker.finished_ok.connect(self._on_ok)
        self.worker.finished_err.connect(self._on_err)
        QTimer.singleShot(50, self.worker.start)

        self.setAttribute(Qt.WA_StyledBackground, True)

    def paintEvent(self, event):
        _paint_themed_bg(self)
        super().paintEvent(event)

    # ---- 阶段推进 ----
    def _detect_stage(self, line: str) -> int:
        """返回这条日志命中的阶段 index（0-based），-1 = 未命中。"""
        for idx, (_, keys) in enumerate(self.STAGES):
            for k in keys:
                if k in line:
                    return idx
        return -1

    def _advance_to(self, idx: int, sub: str = ""):
        if idx < 0:
            return
        if idx > self._current_stage_idx:
            # 把前面的全部标记为 done
            for i in range(self._current_stage_idx + 1, idx):
                self.stage_rows[i].set_state(_S_DONE)
            # 老的 active 标记为 done
            if self._current_stage_idx >= 0:
                self.stage_rows[self._current_stage_idx].set_state(_S_DONE)
            self.stage_rows[idx].set_state(_S_ACTIVE, sub)
            self._current_stage_idx = idx
            self.lbl_subtitle.setText(self.STAGES[idx][0])
        elif idx == self._current_stage_idx and sub:
            self.stage_rows[idx].set_state(_S_ACTIVE, sub)

    def _on_progress(self, line: str):
        line = line.rstrip()
        if not line:
            return
        self._log_lines.append(line)
        # 计算阶段
        hit = self._detect_stage(line)
        if hit >= 0:
            sub = line
            for prefix in ("✓ ", "▶ ", "⏳ ", "📁 ", "📄 ",
                            "[1/", "[2/", "[3/", "[4/", "[5/", "[6/"):
                if sub.startswith(prefix):
                    sub = sub[len(prefix):]
            if len(sub) > 64:
                sub = sub[:64] + "…"
            self._advance_to(hit, sub.strip())

        # Whisper 阶段实时百分比："已处理 8.5/33.0 分钟 (25%)"
        import re as _re
        if self._current_stage_idx == 1:  # Whisper
            m_pct = _re.search(r"\((\d{1,3})\s*%\)", line)
            if m_pct:
                self.stage_rows[1].set_progress(int(m_pct.group(1)))
            else:
                # 兜底：用 "已处理 X/Y" 自己算
                m_dur = _re.search(
                    r"已处理\s*([\d.]+)\s*/\s*([\d.]+)", line)
                if m_dur:
                    try:
                        done = float(m_dur.group(1))
                        total = float(m_dur.group(2))
                        if total > 0:
                            self.stage_rows[1].set_progress(
                                done / total * 100)
                    except Exception:
                        pass

        # 抓「发现 N 个问题」之类的关键指标，留给完成展示
        if "问题" in line and "发现" in line:
            try:
                m = _re.search(r"(\d+)", line)
                if m:
                    self._issue_count = int(m.group(1))
            except Exception:
                pass

    def _on_ok(self, _data):
        self._timer.stop()
        # 推进剩余阶段全部 done
        for i in range(self._current_stage_idx + 1, len(self.stage_rows)):
            self.stage_rows[i].set_state(_S_DONE)
        if self._current_stage_idx >= 0:
            self.stage_rows[self._current_stage_idx].set_state(_S_DONE)
        elapsed = self._fmt_time(int(time.time() - self._start_ts))
        if self._issue_count is not None:
            sub_text = (f"完成 · 用时 {elapsed} · "
                          f"发现 {self._issue_count} 处可疑问题")
        else:
            sub_text = f"完成 · 用时 {elapsed}"
        self.lbl_subtitle.setText(sub_text)
        self.btn_cancel.hide()
        self.btn_close.show()
        if self._expected_pdf and os.path.exists(self._expected_pdf):
            self.btn_open_pdf.show()
        self._success = True

    def _on_err(self, msg: str):
        self._timer.stop()
        if self._current_stage_idx >= 0:
            self.stage_rows[self._current_stage_idx].set_state(_S_ERROR)
        self.lbl_subtitle.setText("出错了")
        # 把完整日志写到 reports/<name>.error.log 方便排查
        log_path = self._dump_error_log(msg)
        QMessageBox.critical(
            self, "运行出错",
            f"质检过程出错：\n\n{msg.strip()[:600]}\n\n"
            f"完整日志已保存到：\n{log_path}",
        )
        self.btn_cancel.hide()
        self.btn_close.show()

    def _dump_error_log(self, err_msg: str) -> str:
        try:
            name = self.windowTitle().replace("运行中 · ", "")
            safe = "".join(c if c.isalnum() or c in "._- " else "_"
                            for c in name)
            log_path = reports_dir() / f"{safe}.error.log"
            with open(log_path, "w", encoding="utf-8") as f:
                f.write("\n".join(self._log_lines))
                f.write("\n\n──── 错误 ────\n")
                f.write(err_msg)
            return str(log_path)
        except Exception:
            return "(写入失败)"

    def _update_time(self):
        elapsed = int(time.time() - self._start_ts)
        self.lbl_time.setText(f"已用时  {self._fmt_time(elapsed)}")

    @staticmethod
    def _fmt_time(seconds: int) -> str:
        m, s = divmod(seconds, 60)
        h, m = divmod(m, 60)
        if h > 0:
            return f"{h:d}:{m:02d}:{s:02d}"
        return f"{m:02d}:{s:02d}"

    def _cancel(self):
        if self.worker.isRunning():
            self.worker.terminate()
            self.worker.wait(2000)
        self._timer.stop()
        self.reject()

    def _open_pdf(self):
        if self._expected_pdf:
            open_file(self._expected_pdf)

    def closeEvent(self, event):
        if self.worker.isRunning():
            ans = QMessageBox.question(
                self, "确认取消", "QA 还在运行中，确定要中止吗？",
                QMessageBox.Yes | QMessageBox.No,
            )
            if ans == QMessageBox.Yes:
                self.worker.terminate()
                self.worker.wait(2000)
                self._timer.stop()
                event.accept()
            else:
                event.ignore()
        else:
            self._timer.stop()
            event.accept()


# ============================================================================
# 批量运行对话框
# ============================================================================

class BatchRunDialog(QDialog):
    """顺序跑多个项目，复用 6 阶段时间轴。"""

    STAGES = RunDialog.STAGES

    def __init__(self, jobs: List[Tuple[str, List[str], str]], parent=None):
        """jobs = [(name, argv, expected_pdf), ...]"""
        super().__init__(parent)
        self.setWindowTitle(f"批量运行 · {len(jobs)} 个项目")
        self.setMinimumSize(720, 620)
        self.setAttribute(Qt.WA_StyledBackground, True)

        self.jobs = jobs
        self.current_idx = 0
        self.success_pdfs: List[str] = []  # 已生成的 PDF 路径
        self.failed: List[str] = []        # 失败的项目名
        self._issue_count = None
        self._start_ts = time.time()
        self._project_start_ts = time.time()
        self._current_stage_idx = -1
        # 每个项目独立结果跟踪
        # 元素: {status: 'pending'/'running'/'ok'/'err',
        #        elapsed: '03:24', pdf: str, issues: int,
        #        error_msg: str, log_path: str}
        self.project_results: List[Dict[str, Any]] = [
            {"status": "pending"} for _ in jobs
        ]

        outer = QVBoxLayout(self)
        outer.setContentsMargins(28, 22, 28, 22)
        outer.setSpacing(14)

        # 标题 + 进度点
        head = QHBoxLayout()
        self.lbl_title = QLabel(jobs[0][0])
        self.lbl_title.setObjectName("h1")
        head.addWidget(self.lbl_title)
        head.addStretch()
        self.lbl_progress = QLabel(f"项目 1 / {len(jobs)}")
        self.lbl_progress.setStyleSheet("font-size: 13px; font-weight: 600;")
        head.addWidget(self.lbl_progress)
        outer.addLayout(head)

        # 进度点（可点击查看每个项目的结果）
        self.dots_widget = _ProgressDots(len(jobs))
        self.dots_widget.clicked.connect(self._on_dot_clicked)
        outer.addWidget(self.dots_widget)

        self.lbl_hint = QLabel("点击上方进度块可查看每个项目的结果")
        self.lbl_hint.setStyleSheet(
            "font-size: 11px; color: rgba(150, 150, 160, 0.7);"
            " background: transparent;")
        outer.addWidget(self.lbl_hint)

        self.lbl_subtitle = QLabel("正在初始化…")
        self.lbl_subtitle.setObjectName("muted")
        outer.addWidget(self.lbl_subtitle)

        # 阶段时间轴
        card = QFrame()
        card.setObjectName("card")
        cl = QVBoxLayout(card)
        cl.setContentsMargins(22, 16, 22, 16)
        cl.setSpacing(2)
        self.stage_rows: List[StageRow] = []
        for i, (label, _) in enumerate(self.STAGES, start=1):
            row = StageRow(i, label)
            self.stage_rows.append(row)
            cl.addWidget(row)
        outer.addWidget(card)

        # 计时（无日志按钮）
        bar = QHBoxLayout()
        self.lbl_time = QLabel("已用时  00:00")
        self.lbl_time.setObjectName("muted")
        bar.addWidget(self.lbl_time)
        bar.addStretch()
        outer.addLayout(bar)

        self._log_lines: List[str] = []

        outer.addStretch(1)

        # 底部按钮
        btn_row = QHBoxLayout()
        btn_row.addStretch()
        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.setCursor(Qt.PointingHandCursor)
        self.btn_cancel.clicked.connect(self._cancel)
        btn_row.addWidget(self.btn_cancel)
        self.btn_close = QPushButton("关闭")
        self.btn_close.setCursor(Qt.PointingHandCursor)
        self.btn_close.clicked.connect(self.accept)
        self.btn_close.hide()
        btn_row.addWidget(self.btn_close)
        self.btn_open_reports = QPushButton("打开报告目录")
        self.btn_open_reports.setObjectName("primary")
        self.btn_open_reports.setCursor(Qt.PointingHandCursor)
        self.btn_open_reports.clicked.connect(self._open_reports)
        self.btn_open_reports.hide()
        btn_row.addWidget(self.btn_open_reports)
        outer.addLayout(btn_row)

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._update_time)
        self._timer.start(500)

        self.worker = None
        QTimer.singleShot(50, self._start_next)

    def paintEvent(self, event):
        _paint_themed_bg(self)
        super().paintEvent(event)

    # -------- 阶段推进 --------
    def _detect_stage(self, line: str) -> int:
        for idx, (_, keys) in enumerate(self.STAGES):
            for k in keys:
                if k in line:
                    return idx
        return -1

    def _advance_stage(self, idx: int, sub: str = ""):
        if idx < 0:
            return
        if idx > self._current_stage_idx:
            for i in range(self._current_stage_idx + 1, idx):
                self.stage_rows[i].set_state(_S_DONE)
            if self._current_stage_idx >= 0:
                self.stage_rows[self._current_stage_idx].set_state(_S_DONE)
            self.stage_rows[idx].set_state(_S_ACTIVE, sub)
            self._current_stage_idx = idx
            self.lbl_subtitle.setText(self.STAGES[idx][0])
        elif idx == self._current_stage_idx and sub:
            self.stage_rows[idx].set_state(_S_ACTIVE, sub)

    # -------- 项目切换 --------
    def _start_next(self):
        if self.current_idx >= len(self.jobs):
            self._all_done()
            return
        name, argv, _pdf = self.jobs[self.current_idx]
        self.lbl_title.setText(name)
        self.lbl_progress.setText(
            f"项目 {self.current_idx + 1} / {len(self.jobs)}"
        )
        self.dots_widget.set_current(self.current_idx)
        for row in self.stage_rows:
            row.set_state(_S_PENDING)
        self._current_stage_idx = -1
        self._project_start_ts = time.time()
        # 标记当前正在跑
        self.project_results[self.current_idx]["status"] = "running"
        self.project_results[self.current_idx]["name"] = name
        # 当前项目日志起始位置（便于后面切片导出）
        self.project_results[self.current_idx]["log_offset"] = len(
            self._log_lines)
        self._log_lines.append(
            f"\n===== 项目 {self.current_idx + 1} / "
            f"{len(self.jobs)}: {name} ====="
        )
        self.lbl_subtitle.setText("正在初始化…")
        self.lbl_subtitle.setStyleSheet("")  # 清掉红字样式

        self.worker = QAWorker(argv, self)
        self.worker.progress.connect(self._on_progress)
        self.worker.finished_ok.connect(self._on_job_ok)
        self.worker.finished_err.connect(self._on_job_err)
        self.worker.start()

    def _on_progress(self, line: str):
        line = line.rstrip()
        if not line:
            return
        self._log_lines.append(line)
        hit = self._detect_stage(line)
        if hit >= 0:
            sub = line
            for prefix in ("✓ ", "▶ ", "⏳ ", "📁 ", "📄 ",
                            "[1/", "[2/", "[3/", "[4/", "[5/", "[6/"):
                if sub.startswith(prefix):
                    sub = sub[len(prefix):]
            if len(sub) > 64:
                sub = sub[:64] + "…"
            self._advance_stage(hit, sub.strip())

        # 抓「发现 N 处可疑问题」存到当前项目结果
        if "问题" in line and "发现" in line:
            import re as _re
            m = _re.search(r"(\d+)", line)
            if m:
                self.project_results[self.current_idx]["issues"] = int(
                    m.group(1))

        # Whisper 阶段实时进度
        import re as _re
        if self._current_stage_idx == 1:
            m_pct = _re.search(r"\((\d{1,3})\s*%\)", line)
            if m_pct:
                self.stage_rows[1].set_progress(int(m_pct.group(1)))
            else:
                m_dur = _re.search(
                    r"已处理\s*([\d.]+)\s*/\s*([\d.]+)", line)
                if m_dur:
                    try:
                        done = float(m_dur.group(1))
                        total = float(m_dur.group(2))
                        if total > 0:
                            self.stage_rows[1].set_progress(
                                done / total * 100)
                    except Exception:
                        pass

    def _proj_elapsed(self) -> str:
        return RunDialog._fmt_time(
            int(time.time() - self._project_start_ts))

    def _on_job_ok(self, _data):
        for i in range(len(self.stage_rows)):
            self.stage_rows[i].set_state(_S_DONE)
        name, _, expected_pdf = self.jobs[self.current_idx]
        if expected_pdf and os.path.exists(expected_pdf):
            self.success_pdfs.append(expected_pdf)
        # 记录结果
        r = self.project_results[self.current_idx]
        r["status"] = "ok"
        r["elapsed"] = self._proj_elapsed()
        r["pdf"] = expected_pdf if (expected_pdf and
                                       os.path.exists(expected_pdf)) else ""
        r["name"] = name
        self.dots_widget.set_state(self.current_idx, _S_DONE)
        self.current_idx += 1
        QTimer.singleShot(120, self._start_next)

    def _on_job_err(self, msg: str):
        if self._current_stage_idx >= 0:
            self.stage_rows[self._current_stage_idx].set_state(_S_ERROR)
        self.dots_widget.set_state(self.current_idx, _S_ERROR)
        name = self.jobs[self.current_idx][0]
        self.failed.append(name)
        self._log_lines.append(f"\n──── {name} 出错 ────\n{msg}")
        # 单项目错误日志落盘
        log_path = self._dump_project_log(self.current_idx, name, msg)
        # 记录结果
        r = self.project_results[self.current_idx]
        r["status"] = "err"
        r["elapsed"] = self._proj_elapsed()
        r["error_msg"] = msg.strip()
        r["log_path"] = log_path
        r["name"] = name
        # 立刻在副标题处弹个红字提示，不等到最后
        short = msg.strip().split("\n")[0][:80]
        self.lbl_subtitle.setText(
            f"⚠️ 「{name}」失败：{short}"
            f" — 点上方进度块查看详情"
        )
        self.lbl_subtitle.setStyleSheet(
            "color: #f59e0b; font-weight: 500;")
        self.current_idx += 1
        QTimer.singleShot(200, self._start_next)

    def _dump_project_log(self, idx: int, name: str, err_msg: str) -> str:
        try:
            safe = "".join(c if c.isalnum() or c in "._- " else "_"
                            for c in name)
            log_path = reports_dir() / f"{safe}.error.log"
            offset = self.project_results[idx].get("log_offset", 0)
            with open(log_path, "w", encoding="utf-8") as f:
                f.write("\n".join(self._log_lines[offset:]))
                f.write("\n\n──── 错误 ────\n")
                f.write(err_msg)
            return str(log_path)
        except Exception:
            return ""

    def _on_dot_clicked(self, idx: int):
        if not (0 <= idx < len(self.project_results)):
            return
        r = self.project_results[idx]
        name = r.get("name") or self.jobs[idx][0]
        status = r.get("status", "pending")
        if status == "pending":
            QMessageBox.information(
                self, f"项目 {idx + 1} · {name}",
                "这个项目还没开始跑。")
            return
        if status == "running":
            QMessageBox.information(
                self, f"项目 {idx + 1} · {name}",
                "这个项目正在跑（就是当前显示的进度）。")
            return
        if status == "ok":
            elapsed = r.get("elapsed", "?")
            issues = r.get("issues")
            pdf = r.get("pdf", "")
            text = f"✓ 已完成 · 用时 {elapsed}"
            if issues is not None:
                text += f"\n发现 {issues} 处可疑问题"
            if pdf:
                text += f"\n\n报告：{pdf}"
            box = QMessageBox(self)
            box.setWindowTitle(f"项目 {idx + 1} · {name}")
            box.setText(text)
            box.setIcon(QMessageBox.Information)
            if pdf:
                btn_open = box.addButton(
                    "打开 PDF 报告", QMessageBox.AcceptRole)
            box.addButton(QMessageBox.Close)
            box.exec()
            if pdf and box.clickedButton() and \
                    box.clickedButton().text().startswith("打开"):
                open_file(pdf)
            return
        if status == "err":
            elapsed = r.get("elapsed", "?")
            err = r.get("error_msg", "(无信息)")
            log_path = r.get("log_path", "")
            text = (f"✗ 失败 · 用时 {elapsed}\n\n"
                     f"{err[:600]}\n\n"
                     f"完整日志：{log_path or '(未保存)'}")
            box = QMessageBox(self)
            box.setWindowTitle(f"项目 {idx + 1} · {name}（失败）")
            box.setText(text)
            box.setIcon(QMessageBox.Warning)
            if log_path and os.path.exists(log_path):
                box.addButton("打开日志", QMessageBox.AcceptRole)
            box.addButton(QMessageBox.Close)
            box.exec()
            if log_path and box.clickedButton() and \
                    box.clickedButton().text() == "打开日志":
                open_file(log_path)
            return

    def _all_done(self):
        self._timer.stop()
        elapsed = RunDialog._fmt_time(int(time.time() - self._start_ts))
        ok_n = len(self.success_pdfs)
        fail_n = len(self.failed)
        if fail_n == 0:
            self.lbl_subtitle.setText(
                f"全部完成 · 用时 {elapsed} · "
                f"{ok_n} 个项目报告已生成"
            )
        else:
            self.lbl_subtitle.setText(
                f"完成 · 用时 {elapsed} · 成功 {ok_n} · 失败 {fail_n}"
                f"（{', '.join(self.failed)}）"
            )
        self.lbl_title.setText("批量运行完成")
        self.lbl_subtitle.setStyleSheet("")  # 复原
        self.btn_cancel.hide()
        self.btn_close.show()
        if self.success_pdfs:
            self.btn_open_reports.show()
        # 失败的日志已经在 _on_job_err 各自落盘了，这里就不再弹整体 dialog
        # 用户可以直接点上面的橙色进度块查看每个失败项目的详情

    def _update_time(self):
        total = int(time.time() - self._start_ts)
        self.lbl_time.setText(f"已用时  {RunDialog._fmt_time(total)}")

    def _cancel(self):
        if self.worker and self.worker.isRunning():
            self.worker.terminate()
            self.worker.wait(2000)
        self._timer.stop()
        self.reject()

    def _open_reports(self):
        open_folder(str(reports_dir()))

    def closeEvent(self, event):
        if self.worker and self.worker.isRunning():
            ans = QMessageBox.question(
                self, "确认取消",
                f"批量任务正在跑（{self.current_idx + 1}/{len(self.jobs)}），"
                "确定要中止吗？",
                QMessageBox.Yes | QMessageBox.No,
            )
            if ans == QMessageBox.Yes:
                self.worker.terminate()
                self.worker.wait(2000)
                self._timer.stop()
                event.accept()
            else:
                event.ignore()
        else:
            self._timer.stop()
            event.accept()


class _ProgressDots(QWidget):
    """批量项目的进度小点。可点击查看每个项目的结果。"""

    clicked = Signal(int)  # 用户点了第 i 个 dot

    def __init__(self, n: int, parent=None):
        super().__init__(parent)
        self.n = n
        self.current = 0
        self.states = [_S_PENDING] * n
        self.setFixedHeight(14)
        self.setMouseTracking(True)
        self.setCursor(Qt.PointingHandCursor)
        self._hover = -1

    def _seg_rect(self, i: int) -> QRectF:
        gap = 8
        seg_w = (self.width() - (self.n - 1) * gap) / max(self.n, 1)
        x = i * (seg_w + gap)
        return QRectF(x, 3, seg_w, 8)

    def _hit(self, pos) -> int:
        for i in range(self.n):
            if self._seg_rect(i).contains(pos):
                return i
        return -1

    def mouseMoveEvent(self, ev):
        i = self._hit(ev.position())
        if i != self._hover:
            self._hover = i
            self.update()

    def leaveEvent(self, _ev):
        self._hover = -1
        self.update()

    def mousePressEvent(self, ev):
        if ev.button() == Qt.LeftButton:
            i = self._hit(ev.position())
            if i >= 0:
                self.clicked.emit(i)

    def set_current(self, i: int):
        self.current = i
        if i < self.n:
            self.states[i] = _S_ACTIVE
        self.update()

    def set_state(self, i: int, state: int):
        if 0 <= i < self.n:
            self.states[i] = state
            self.update()

    def paintEvent(self, _e):
        dark = _is_dark(self)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        accent = QColor("#5fa8ff") if dark else QColor("#2378ee")
        teal = QColor("#3ccfa8")
        amber = QColor("#f59e0b")
        pending = QColor(255, 255, 255, 22) if dark else QColor(0, 0, 0, 18)
        for i in range(self.n):
            rect = self._seg_rect(i)
            st = self.states[i]
            if st == _S_DONE:
                color = teal
            elif st == _S_ACTIVE:
                color = accent
            elif st == _S_ERROR:
                color = amber
            else:
                color = pending
            if i == self._hover:
                color = color.lighter(118)
            p.setPen(Qt.NoPen)
            p.setBrush(QBrush(color))
            p.drawRoundedRect(rect, 4, 4)


# ============================================================================
# 项目库 widget
# ============================================================================

def _ago_text(iso_str: str) -> str:
    """把 ISO timestamp 转成「X 分钟前/小时前/天前」。"""
    try:
        dt = datetime.fromisoformat(iso_str)
    except Exception:
        return "?"
    delta = datetime.now() - dt
    sec = int(delta.total_seconds())
    if sec < 60:
        return "刚刚"
    if sec < 3600:
        return f"{sec // 60} 分钟前"
    if sec < 86400:
        return f"{sec // 3600} 小时前"
    days = sec // 86400
    if days <= 30:
        return f"{days} 天前"
    months = days // 30
    return f"{months} 个月前"


def _status_for_project(project: Dict) -> Dict[str, str]:
    """返回 {label, pill}（pill = ok / warn / info / err）。"""
    pdf = project.get("output", {}).get("pdf", "")
    if not pdf or not os.path.exists(pdf):
        return {"label": "未运行", "pill": "info"}
    last = project.get("last_run_at")
    if not last:
        return {"label": "已完成", "pill": "ok"}
    try:
        dt = datetime.fromisoformat(last)
        days = (datetime.now() - dt).days
    except Exception:
        return {"label": "已完成", "pill": "ok"}
    if days >= 7:
        return {"label": f"{_ago_text(last)} · 建议重跑", "pill": "warn"}
    return {"label": f"已完成 · {_ago_text(last)}", "pill": "ok"}


class ProjectCard(QFrame):
    """单个项目的卡片。"""
    run_requested = Signal(dict)
    delete_requested = Signal(dict)

    def __init__(self, project: Dict, parent=None):
        super().__init__(parent)
        self.setObjectName("card")
        self.project = project

        lay = QHBoxLayout(self)
        lay.setContentsMargins(20, 16, 20, 16)
        lay.setSpacing(16)

        # === 左侧：标题 + pill + 详情 ===
        left = QVBoxLayout()
        left.setSpacing(6)

        title_row = QHBoxLayout()
        title_row.setSpacing(10)
        name = project.get("name", "未命名")
        title = QLabel(name)
        title.setObjectName("h2")
        title_row.addWidget(title)
        status = _status_for_project(project)
        pill = QLabel(status["label"])
        pill.setProperty("pill", status["pill"])
        title_row.addWidget(pill)
        title_row.addStretch()
        left.addLayout(title_row)

        src = project.get("sources", {})
        srt = Path(src.get("srt", "")).name
        wav = Path(src.get("audio", "")).name if src.get("audio") else ""
        info = QLabel(f"字幕  {srt}      音频  {wav}")
        info.setObjectName("muted")
        info.setTextInteractionFlags(Qt.TextSelectableByMouse)
        left.addWidget(info)

        pdf = project.get("output", {}).get("pdf", "")
        has_pdf = pdf and os.path.exists(pdf)
        last = project.get("last_run_at")
        meta_text = (
            f"上次运行  {_ago_text(last) if last else '从未'}"
            f"      报告  {'已生成' if has_pdf else '未生成'}"
        )
        meta = QLabel(meta_text)
        meta.setObjectName("muted")
        left.addWidget(meta)

        lay.addLayout(left, 1)

        # === 右侧：按钮列 ===
        btns = QVBoxLayout()
        btns.setSpacing(6)
        btns.addStretch(1)
        b_run = QPushButton("▶  运行")
        b_run.setObjectName("primary")
        b_run.setCursor(Qt.PointingHandCursor)
        b_run.setMinimumWidth(110)
        b_run.clicked.connect(lambda: self.run_requested.emit(self.project))
        btns.addWidget(b_run)

        if has_pdf:
            b_pdf = QPushButton("打开 PDF")
            b_pdf.setCursor(Qt.PointingHandCursor)
            b_pdf.setMinimumWidth(110)
            b_pdf.clicked.connect(lambda: open_file(pdf))
            btns.addWidget(b_pdf)

        b_del = QPushButton("删除")
        b_del.setCursor(Qt.PointingHandCursor)
        b_del.setMinimumWidth(110)
        b_del.clicked.connect(
            lambda: self.delete_requested.emit(self.project)
        )
        btns.addWidget(b_del)
        btns.addStretch(1)

        lay.addLayout(btns)


class _CornerSparkle(QWidget):
    """右下角的小装饰菱形闪光。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(50, 50)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)

    def paintEvent(self, _event):
        dark = _is_dark(self)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        cx, cy = self.width() / 2, self.height() / 2

        base = QColor(95, 168, 255) if dark else QColor(35, 120, 238)
        for size, alpha in [(16, 90), (10, 140)]:
            path = QPainterPath()
            path.moveTo(cx, cy - size)
            path.cubicTo(cx + size * 0.18, cy - size * 0.18,
                          cx + size * 0.18, cy - size * 0.18,
                          cx + size, cy)
            path.cubicTo(cx + size * 0.18, cy + size * 0.18,
                          cx + size * 0.18, cy + size * 0.18,
                          cx, cy + size)
            path.cubicTo(cx - size * 0.18, cy + size * 0.18,
                          cx - size * 0.18, cy + size * 0.18,
                          cx - size, cy)
            path.cubicTo(cx - size * 0.18, cy - size * 0.18,
                          cx - size * 0.18, cy - size * 0.18,
                          cx, cy - size)
            c = QColor(base)
            c.setAlpha(alpha)
            p.setBrush(QBrush(c))
            p.setPen(Qt.NoPen)
            p.drawPath(path)


class ProjectLibrary(QWidget):
    """项目库 tab。"""
    new_project_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(28, 18, 28, 18)
        lay.setSpacing(14)

        # 顶栏
        head = QHBoxLayout()
        head.setSpacing(10)
        title = QLabel("项目库")
        title.setObjectName("h1")
        head.addWidget(title)
        head.addStretch()
        btn_new = QPushButton("＋   新建项目")
        btn_new.setObjectName("primary")
        btn_new.setCursor(Qt.PointingHandCursor)
        btn_new.clicked.connect(self.new_project_requested.emit)
        head.addWidget(btn_new)
        btn_refresh = QPushButton("↻   刷新")
        btn_refresh.setCursor(Qt.PointingHandCursor)
        btn_refresh.clicked.connect(self.refresh)
        head.addWidget(btn_refresh)
        lay.addLayout(head)

        # ---- 空状态容器 ----
        self.empty_widget = QWidget()
        empty_lay = QVBoxLayout(self.empty_widget)
        empty_lay.setAlignment(Qt.AlignCenter)
        empty_lay.setSpacing(14)
        empty_lay.addStretch(1)

        self.illustration = EmptyStateIllustration()
        empty_lay.addWidget(self.illustration,
                              alignment=Qt.AlignHCenter)

        empty_lay.addSpacing(8)

        title_lbl = QLabel("欢迎使用！还没有项目。")
        title_lbl.setObjectName("empty_title")
        title_lbl.setAlignment(Qt.AlignCenter)
        empty_lay.addWidget(title_lbl)

        sub_lbl = QLabel(
            "点击右上角「+ 新建项目」或下方按钮，开始您的第一次字幕质检。"
        )
        sub_lbl.setObjectName("empty_sub")
        sub_lbl.setAlignment(Qt.AlignCenter)
        empty_lay.addWidget(sub_lbl)

        empty_lay.addSpacing(10)

        cta = QPushButton("＋   新建项目")
        cta.setObjectName("primary_lg")
        cta.setCursor(Qt.PointingHandCursor)
        cta.clicked.connect(self.new_project_requested.emit)
        empty_lay.addWidget(cta, alignment=Qt.AlignHCenter)

        empty_lay.addStretch(2)

        lay.addWidget(self.empty_widget, 1)

        # ---- 项目卡片滚动区 ----
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setStyleSheet("QScrollArea { background: transparent; } "
                                    "QScrollArea > QWidget > QWidget "
                                    "{ background: transparent; }")
        self.scroll_inner = QWidget()
        self.scroll_layout = QVBoxLayout(self.scroll_inner)
        self.scroll_layout.setSpacing(10)
        self.scroll_layout.setContentsMargins(0, 4, 0, 4)
        self.scroll_layout.addStretch(1)
        self.scroll.setWidget(self.scroll_inner)
        lay.addWidget(self.scroll, 1)

        # 右下角点缀（绝对定位在父 widget 上）
        self.sparkle = _CornerSparkle(self)
        self.sparkle.lower()

        self.refresh()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # 把 sparkle 固定到右下角
        self.sparkle.move(self.width() - 70, self.height() - 60)

    def refresh(self):
        # 清空旧卡片
        for i in reversed(range(self.scroll_layout.count())):
            item = self.scroll_layout.takeAt(i)
            w = item.widget()
            if w:
                w.deleteLater()

        projects = list_projects()
        if not projects:
            self.empty_widget.show()
            self.scroll.hide()
            return
        self.empty_widget.hide()
        self.scroll.show()

        for proj in projects:
            card = ProjectCard(proj, self)
            card.run_requested.connect(self._on_run)
            card.delete_requested.connect(self._on_delete)
            self.scroll_layout.addWidget(card)
        self.scroll_layout.addStretch(1)

    def _on_run(self, project: Dict):
        # 用 --project 跑（带上可写的缓存目录，避免打包后落到只读根目录）
        argv = ["--project", project["__path__"],
                "--cache-dir", str(cache_dir())]
        pdf = project.get("output", {}).get("pdf")
        dlg = RunDialog(argv, project.get("name", "?"),
                          expected_pdf=pdf, parent=self)
        dlg.exec()
        self.refresh()

    def _on_delete(self, project: Dict):
        ans = QMessageBox.question(
            self, "确认删除",
            f"确定要删除项目档案？\n{project.get('name')}\n\n"
            "（仅删除 .qaproj 档案，源文件和报告 PDF 都不会动）",
            QMessageBox.Yes | QMessageBox.No,
        )
        if ans == QMessageBox.Yes:
            try:
                os.remove(project["__path__"])
            except Exception as e:
                QMessageBox.warning(self, "删除失败", str(e))
            self.refresh()


# ============================================================================
# 新建项目 widget
# ============================================================================

def _basename_stem(path: str) -> str:
    """文件名去扩展名，全小写。"""
    return Path(path).stem.lower()


def _similarity(a: str, b: str) -> float:
    """两个字符串的相似度，用 SequenceMatcher。"""
    from difflib import SequenceMatcher
    return SequenceMatcher(None, a, b).ratio()


def auto_pair_audio(srt_paths: List[str],
                      wav_paths: List[str]) -> List[Optional[str]]:
    """按文件名相似度把每个 SRT 配对到一个 WAV。"""
    if len(srt_paths) != len(wav_paths):
        return [None] * len(srt_paths)
    # 贪心：相似度最高的对先配
    remaining = list(wav_paths)
    pairs: Dict[int, str] = {}
    for _ in range(len(srt_paths)):
        best = (-1.0, -1, "")
        for i, srt in enumerate(srt_paths):
            if i in pairs:
                continue
            srt_stem = _basename_stem(srt)
            for w in remaining:
                s = _similarity(srt_stem, _basename_stem(w))
                if s > best[0]:
                    best = (s, i, w)
        if best[1] < 0:
            break
        pairs[best[1]] = best[2]
        remaining.remove(best[2])
    return [pairs.get(i) for i in range(len(srt_paths))]


class NewProject(QWidget):
    project_created = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._build()

    def _build(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(28, 18, 28, 18)
        lay.setSpacing(16)

        title = QLabel("新建项目")
        title.setObjectName("h1")
        lay.addWidget(title)
        self.lbl_tip = QLabel(
            "拖入字幕 / 剧本 / 音频 三个文件 → 自动开始质检。\n"
            "字幕和音频都可多选，按文件名自动配对成多个项目。"
            "Whisper 模型、语言、帧率等参数请到「设置」修改。"
        )
        self.lbl_tip.setObjectName("muted")
        self.lbl_tip.setWordWrap(True)
        lay.addWidget(self.lbl_tip)

        # === 拖拽区 ===
        drop_row = QHBoxLayout()
        drop_row.setSpacing(14)
        self.drop_srt = DropArea("SRT 字幕", "*.srt", multi=True)
        self.drop_pdf = DropArea("剧本 PDF", "*.pdf")
        self.drop_wav = DropArea("音频 WAV/MP3", "*.wav *.mp3 *.m4a *.flac",
                                   multi=True)
        for d in (self.drop_srt, self.drop_pdf, self.drop_wav):
            d.files_chosen.connect(self._on_paths_change)
            drop_row.addWidget(d, 1)
        lay.addLayout(drop_row)

        # === 批量模式预览（默认隐藏，N>1 时显示）===
        self.batch_card = QFrame()
        self.batch_card.setObjectName("card")
        bclay = QVBoxLayout(self.batch_card)
        bclay.setContentsMargins(20, 14, 20, 14)
        self.lbl_batch_head = QLabel()
        self.lbl_batch_head.setObjectName("h2")
        bclay.addWidget(self.lbl_batch_head)
        self.batch_table = QTableWidget(0, 2)
        self.batch_table.setHorizontalHeaderLabels(["项目名 (SRT)",
                                                       "配对音频"])
        self.batch_table.horizontalHeader().setStretchLastSection(True)
        self.batch_table.horizontalHeader().setSectionResizeMode(
            0, QHeaderView.Stretch,
        )
        self.batch_table.verticalHeader().setVisible(False)
        self.batch_table.verticalHeader().setDefaultSectionSize(34)
        self.batch_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.batch_table.setSelectionMode(QAbstractItemView.NoSelection)
        self.batch_table.setMinimumHeight(200)
        self.batch_table.setMaximumHeight(360)
        self.batch_table.setSizePolicy(QSizePolicy.Expanding,
                                         QSizePolicy.Preferred)
        bclay.addWidget(self.batch_table)
        self.batch_card.hide()
        lay.addWidget(self.batch_card)

        lay.addStretch(1)

        # === 底部按钮行 ===
        btn_row = QHBoxLayout()
        self.lbl_status = QLabel()
        self.lbl_status.setObjectName("muted")
        btn_row.addWidget(self.lbl_status)
        btn_row.addStretch()
        self.btn_start = QPushButton("开始质检")
        self.btn_start.setObjectName("primary_lg")
        self.btn_start.setMinimumWidth(200)
        self.btn_start.setCursor(Qt.PointingHandCursor)
        self.btn_start.clicked.connect(self._start)
        self.btn_start.setEnabled(False)
        btn_row.addWidget(self.btn_start)
        lay.addLayout(btn_row)

    def _is_batch(self) -> bool:
        return len(self.drop_srt.paths()) > 1

    def _on_paths_change(self, _):
        srts = self.drop_srt.paths()
        wavs = self.drop_wav.paths()
        pdf = self.drop_pdf.path()

        if self._is_batch():
            if len(wavs) == len(srts):
                pairs = auto_pair_audio(srts, wavs)
            else:
                pairs = [None] * len(srts)
            self._batch_pairs = list(zip(srts, pairs))
            self.batch_card.show()
            self.lbl_batch_head.setText(
                f"批量模式 · 将创建 {len(srts)} 个项目"
            )
            self.batch_table.setRowCount(len(srts))
            for i, (srt, wav) in enumerate(self._batch_pairs):
                name_item = QTableWidgetItem(Path(srt).stem)
                self.batch_table.setItem(i, 0, name_item)
                wav_text = (Path(wav).name if wav
                            else "✗ 未配对（音频数量不一致）")
                wav_item = QTableWidgetItem(wav_text)
                if not wav:
                    wav_item.setForeground(QColor("#d92e25"))
                self.batch_table.setItem(i, 1, wav_item)
            ok = bool(pdf) and all(w is not None for _, w in self._batch_pairs)
            self.btn_start.setText(
                f"开始批量质检（{len(srts)} 个项目）"
            )
            if not ok:
                if not pdf:
                    self.lbl_status.setText("还差：剧本 PDF")
                elif len(wavs) != len(srts):
                    self.lbl_status.setText(
                        f"音频数量不匹配：{len(wavs)} 个音频 / "
                        f"{len(srts)} 个字幕"
                    )
                else:
                    self.lbl_status.setText("音频未全部配对")
            else:
                self.lbl_status.setText("")
            self.btn_start.setEnabled(ok)
        else:
            self._batch_pairs = []
            self.batch_card.hide()
            self.btn_start.setText("开始质检")
            ok = bool(self.drop_srt.path()) and bool(pdf) \
                 and bool(self.drop_wav.path())
            self.btn_start.setEnabled(ok)
            self.lbl_status.setText("" if ok else "")

    def _build_argv(self, name: str, srt: str, pdf: str, wav: str) -> Tuple[
        List[str], Path, Path,
    ]:
        s = load_settings()
        safe = "".join(c if (c.isalnum() or c in "._- ") else "_"
                        for c in name)
        proj_path = projects_dir() / f"{safe}.qaproj"
        rep = reports_dir()
        csv_path = rep / f"{safe}.csv"
        pdf_path = rep / f"{safe}.pdf"
        argv = [
            srt, pdf,
            "--audio", wav,
            "--csv", str(csv_path),
            "--pdf", str(pdf_path),
            "--project-name", name,
            "--save-project", str(proj_path),
            "--model", s.get("model", "small"),
            "--style", "claude",
            "--cache-dir", str(cache_dir()),
        ]
        lang = s.get("language", "en")
        if lang and lang != "auto":
            argv.extend(["--language", lang])
        argv.append("--whisper-prompt" if s.get("whisper_prompt", True)
                     else "--no-whisper-prompt")
        argv.append("--rms" if s.get("rms", True) else "--no-rms")
        argv.append("--proofread" if s.get("proofread", True)
                     else "--no-proofread")
        return argv, csv_path, pdf_path

    def _start(self):
        pdf_src = self.drop_pdf.path()
        if not pdf_src:
            return

        if self._is_batch():
            jobs: List[Tuple[str, List[str], str]] = []
            for srt, wav in self._batch_pairs:
                if not wav:
                    continue
                name = Path(srt).stem
                argv, _csv, pdfp = self._build_argv(name, srt, pdf_src, wav)
                jobs.append((name, argv, str(pdfp)))
            dlg = BatchRunDialog(jobs, parent=self)
            dlg.exec()
            self.project_created.emit()
            self._reset()
            return

        srt = self.drop_srt.path()
        wav = self.drop_wav.path()
        name = Path(srt).stem
        argv, _csv, pdfp = self._build_argv(name, srt, pdf_src, wav)
        dlg = RunDialog(argv, name, expected_pdf=str(pdfp), parent=self)
        dlg.exec()
        if pdfp.exists():
            self._reset()
            self.project_created.emit()

    def _reset(self):
        self.drop_srt.clear()
        self.drop_pdf.clear()
        self.drop_wav.clear()
        self.btn_start.setEnabled(False)


# ============================================================================
# 缓存管理 widget
# ============================================================================

class CacheManager(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 16, 24, 16)

        head = QHBoxLayout()
        title = QLabel("Whisper 转写缓存")
        title.setObjectName("h1")
        head.addWidget(title)
        head.addStretch()
        b_refresh = QPushButton("刷新")
        b_refresh.clicked.connect(self.refresh)
        head.addWidget(b_refresh)
        self.b_del_sel = QPushButton("删除选中")
        self.b_del_sel.clicked.connect(self._delete_selected)
        head.addWidget(self.b_del_sel)
        self.b_del_all = QPushButton("全部清空")
        self.b_del_all.setObjectName("danger")
        self.b_del_all.clicked.connect(self._delete_all)
        head.addWidget(self.b_del_all)
        lay.addLayout(head)

        self.lbl_summary = QLabel()
        self.lbl_summary.setObjectName("muted")
        lay.addWidget(self.lbl_summary)

        self.tbl = QTableWidget()
        self.tbl.setColumnCount(4)
        self.tbl.setHorizontalHeaderLabels(
            ["文件名", "大小", "音频时长", "修改时间"]
        )
        self.tbl.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tbl.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tbl.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeToContents
        )
        self.tbl.horizontalHeader().setStretchLastSection(True)
        lay.addWidget(self.tbl, 1)

        self.refresh()

    def refresh(self):
        d = cache_dir()
        files = sorted([f for f in os.listdir(d)
                          if f.startswith("whisper_") and f.endswith(".json")])
        self.tbl.setRowCount(len(files))
        total = 0
        for i, fname in enumerate(files):
            fp = d / fname
            sz = fp.stat().st_size
            total += sz
            try:
                data = json.loads(fp.read_text("utf-8"))
                last_end = max(
                    (w["end"] for s in data.get("segments", [])
                     for w in s.get("words", [])), default=0,
                )
                dur = f"{last_end/60:.1f} 分钟"
            except Exception:
                dur = "(损坏)"
            mt = datetime.fromtimestamp(fp.stat().st_mtime)
            self.tbl.setItem(i, 0, QTableWidgetItem(fname))
            self.tbl.setItem(i, 1, QTableWidgetItem(humansize(sz)))
            self.tbl.setItem(i, 2, QTableWidgetItem(dur))
            self.tbl.setItem(i, 3, QTableWidgetItem(
                mt.strftime("%Y-%m-%d %H:%M")
            ))
        self.lbl_summary.setText(
            f"共 {len(files)} 个缓存文件 · {humansize(total)}"
            + (f"  ·  位置：{d}" if len(files) > 0 else "")
        )

    def _delete_selected(self):
        rows = sorted({r.row() for r in self.tbl.selectedIndexes()})
        if not rows:
            QMessageBox.information(self, "提示", "请先选中要删除的行")
            return
        ans = QMessageBox.question(
            self, "确认", f"确定要删除 {len(rows)} 个缓存？",
            QMessageBox.Yes | QMessageBox.No,
        )
        if ans != QMessageBox.Yes:
            return
        d = cache_dir()
        for r in rows:
            fn = self.tbl.item(r, 0).text()
            try:
                os.remove(d / fn)
            except Exception:
                pass
        self.refresh()

    def _delete_all(self):
        d = cache_dir()
        files = [f for f in os.listdir(d)
                 if f.startswith("whisper_") and f.endswith(".json")]
        if not files:
            return
        ans = QMessageBox.question(
            self, "全部清空",
            f"确定要删除全部 {len(files)} 个缓存？\n"
            "下次运行将重新转写音频（耗时几分钟）。",
            QMessageBox.Yes | QMessageBox.No,
        )
        if ans != QMessageBox.Yes:
            return
        for fname in files:
            try:
                os.remove(d / fname)
            except Exception:
                pass
        self.refresh()


# ============================================================================
# 设置 widget
# ============================================================================

class SettingsWidget(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        s = load_settings()
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 16, 24, 16)

        title = QLabel("默认设置")
        title.setObjectName("h1")
        lay.addWidget(title)
        lay.addWidget(QLabel("「新建项目」时这些值会作为默认值预填。"))

        card = QFrame()
        card.setObjectName("card")
        form = QFormLayout(card)
        form.setContentsMargins(20, 20, 20, 20)

        self.cb_model = QComboBox()
        self.cb_model.addItems(["tiny", "base", "small", "medium", "large-v3"])
        self.cb_model.setCurrentText(s.get("model", "small"))
        form.addRow("Whisper 模型：", self.cb_model)

        self.cb_lang = QComboBox()
        self.cb_lang.addItems(["en", "zh", "auto"])
        self.cb_lang.setCurrentText(s.get("language", "en") or "auto")
        form.addRow("音频语言：", self.cb_lang)

        self.sp_fps = QDoubleSpinBox()
        self.sp_fps.setRange(1, 120)
        self.sp_fps.setDecimals(3)
        self.sp_fps.setValue(s.get("fps", 23.976))
        form.addRow("视频帧率：", self.sp_fps)

        self.chk_rms = QCheckBox("启用 RMS 音频能量交叉验证")
        self.chk_rms.setChecked(s.get("rms", True))
        self.chk_pf = QCheckBox("启用文本层校对")
        self.chk_pf.setChecked(s.get("proofread", True))
        self.chk_wp = QCheckBox("用剧本人名做 Whisper 提示词")
        self.chk_wp.setChecked(s.get("whisper_prompt", True))
        form.addRow("默认检查项：", self.chk_rms)
        form.addRow("", self.chk_pf)
        form.addRow("", self.chk_wp)

        lay.addWidget(card)

        btn = QPushButton("保存")
        btn.setObjectName("primary")
        btn.clicked.connect(self._save)
        lay.addWidget(btn, alignment=Qt.AlignRight)

        # 路径信息
        info = QFrame()
        info.setObjectName("card")
        info_lay = QVBoxLayout(info)
        info_lay.setContentsMargins(20, 14, 20, 14)
        info_lay.addWidget(QLabel("<b>数据目录</b>"))
        info_lay.addWidget(self._info_row("项目档案：", str(projects_dir())))
        info_lay.addWidget(self._info_row("PDF/CSV 报告：", str(reports_dir())))
        info_lay.addWidget(self._info_row("Whisper 缓存：", str(cache_dir())))
        open_label = "在资源管理器中打开数据目录" if sys.platform == "win32" else "在访达里打开数据目录"
        b_open = QPushButton(open_label)
        b_open.clicked.connect(lambda: open_folder(str(app_dir())))
        info_lay.addWidget(b_open, alignment=Qt.AlignLeft)
        lay.addWidget(info)
        lay.addStretch()

    def _info_row(self, label: str, value: str) -> QWidget:
        w = QWidget()
        lay = QHBoxLayout(w)
        lay.setContentsMargins(0, 2, 0, 2)
        lbl = QLabel(label)
        lbl.setMinimumWidth(120)
        ed = QLineEdit(value)
        ed.setReadOnly(True)
        lay.addWidget(lbl)
        lay.addWidget(ed, 1)
        return w

    def _save(self):
        save_settings({
            "model": self.cb_model.currentText(),
            "language": self.cb_lang.currentText(),
            "fps": self.sp_fps.value(),
            "rms": self.chk_rms.isChecked(),
            "proofread": self.chk_pf.isChecked(),
            "whisper_prompt": self.chk_wp.isChecked(),
        })
        QMessageBox.information(self, "已保存", "设置已生效。")


# ============================================================================
# 主窗口
# ============================================================================

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"{APP_NAME} v{APP_VERSION}")
        self.resize(1100, 720)
        # 关键：自动填充背景关闭，让 paintEvent 完全控制
        self.setAttribute(Qt.WA_StyledBackground, True)

        tabs = QTabWidget()
        tabs.setDocumentMode(True)
        tabs.setTabPosition(QTabWidget.North)

        self.lib = ProjectLibrary()
        self.new = NewProject()
        self.cache = CacheManager()
        self.settings = SettingsWidget()

        tabs.addTab(self.lib, "项目库")
        tabs.addTab(self.new, "新建项目")
        tabs.addTab(self.cache, "缓存")
        tabs.addTab(self.settings, "设置")

        self.lib.new_project_requested.connect(
            lambda: tabs.setCurrentIndex(1)
        )
        self.new.project_created.connect(self.lib.refresh)
        # 切到项目库 / 缓存 tab 时自动刷新
        def _on_tab(i):
            if i == 0:
                self.lib.refresh()
            elif i == 2:
                self.cache.refresh()
        tabs.currentChanged.connect(_on_tab)

        self.setCentralWidget(tabs)

    def paintEvent(self, event):
        _paint_themed_bg(self)
        super().paintEvent(event)


# ============================================================================
# 入口
# ============================================================================

def main():
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setApplicationDisplayName(APP_NAME)

    # 主题：跟随系统 light/dark，并监听切换
    apply_theme(app, detect_dark_mode(app))

    def _on_scheme(_):
        is_dark = detect_dark_mode(app)
        apply_theme(app, is_dark)
        # 强制 repaint：让 QPainter 绘制的 widget（插画/sparkle）重新读颜色
        for w in app.allWidgets():
            w.update()

    try:
        app.styleHints().colorSchemeChanged.connect(_on_scheme)
    except Exception:
        pass

    win = MainWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()

"""
pdf_report.py
=============

将 script_qa 的 result（issues + 统计）渲染成 PDF 质检报告，
方便分享给客户 / 团队。

页面结构（与终端报告对齐）：
  1. 封面 + 项目信息 + 总体评级
  2. 优先修正清单（高优先级，一张表）
  3. 环节 1·字幕校对 详情
  4. 环节 2·听校 详情
  5. 环节 3·时间轴 详情
  6. 复合问题清单（多环节同时有问题的字幕）
  7. 推荐工作流

字体：自动检测 macOS 系统字体（STHeiti / Hiragino），
其他平台则尝试常见路径，失败时回退到 ReportLab CID 字体。
"""

from __future__ import annotations

import os
import re
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import cm, mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    BaseDocTemplate, Frame, PageBreak, PageTemplate, Paragraph,
    Spacer, Table, TableStyle,
)


# ============================================================================
# 字体注册：跨平台中文字体
# ============================================================================

# 备选字体路径（按优先级）
CHINESE_FONT_PATHS = [
    # macOS
    ("/System/Library/Fonts/STHeiti Medium.ttc", 0),
    ("/System/Library/Fonts/STHeiti Light.ttc", 0),
    ("/System/Library/Fonts/Hiragino Sans GB.ttc", 0),
    ("/System/Library/Fonts/Supplemental/Songti.ttc", 0),
    # macOS 用户字体
    (os.path.expanduser("~/Library/Fonts/PingFang.ttc"), 0),
    # Linux 常见
    ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", 0),
    ("/usr/share/fonts/truetype/wqy/wqy-microhei.ttc", 0),
    # Windows
    ("C:/Windows/Fonts/msyh.ttc", 0),       # 微软雅黑
    ("C:/Windows/Fonts/msyhbd.ttc", 0),     # 微软雅黑 Bold
    ("C:/Windows/Fonts/simhei.ttf", None),  # 黑体
    ("C:/Windows/Fonts/simsun.ttc", 0),     # 宋体
    ("C:/Windows/Fonts/simfang.ttf", None), # 仿宋
]

FONT_NAME = "CJK"
FONT_BOLD = "CJKBold"


def _register_fonts() -> Tuple[str, str]:
    """注册中文字体，返回 (regular_name, bold_name)。失败时返回 CID 兜底。"""
    for path, subfont in CHINESE_FONT_PATHS:
        if os.path.exists(path):
            try:
                if subfont is not None:
                    pdfmetrics.registerFont(TTFont(FONT_NAME, path, subfontIndex=subfont))
                else:
                    pdfmetrics.registerFont(TTFont(FONT_NAME, path))
                # 同 ttc 里第 1 个 face 通常是粗体（STHeiti 是 Light/Medium，没有真粗体）
                # 简化：粗体复用同字体（ReportLab 用 <b> 时会自动加描边）
                pdfmetrics.registerFont(TTFont(FONT_BOLD, path,
                                               subfontIndex=subfont or 0))
                return FONT_NAME, FONT_BOLD
            except Exception:
                continue
    # 兜底：CID 字体（不需要 ttf 文件；外观一般）
    try:
        pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
        return "STSong-Light", "STSong-Light"
    except Exception:
        return "Helvetica", "Helvetica-Bold"


# ============================================================================
# 颜色 / 样式
# ============================================================================

COLOR_PRIMARY = colors.HexColor("#0E5FA3")     # 标题蓝
COLOR_ACCENT = colors.HexColor("#D4341A")      # 红
COLOR_WARN = colors.HexColor("#E59800")        # 黄
COLOR_INFO = colors.HexColor("#1F77B4")        # 蓝
COLOR_DIM = colors.HexColor("#7F7F7F")         # 灰
COLOR_BG = colors.HexColor("#F5F7FA")          # 背景灰
COLOR_OK = colors.HexColor("#1B7F4D")          # 绿

SEVERITY_COLOR = {
    "high":   COLOR_ACCENT,
    "medium": COLOR_WARN,
    "info":   COLOR_INFO,
    "warn":   COLOR_DIM,
}
SEVERITY_LABEL_ZH = {
    "high":   "● 优先修正",
    "medium": "● 待复核",
    "info":   "○ 备注信息",
    "warn":   "○ 低置信",
}

# 匹配 emoji / 符号扩展区（PDF 字体大多不含 glyph）
_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001FAFF"   # 各类 emoji
    "\U00002600-\U000027BF"   # 杂项符号 + dingbats
    "\U0001F1E6-\U0001F1FF"   # 国旗
    "\u200D\uFE0F"             # ZWJ / VS-16
    "]+",
    flags=re.UNICODE,
)


def _strip_emoji(s: str) -> str:
    """剥离 emoji（PDF 字体不含），保留普通中英文 / 标点。"""
    if not s:
        return s
    return _EMOJI_RE.sub("", s).strip(" ·-—　")


# ============================================================================
# 主入口
# ============================================================================

def export_pdf_report(result: Dict, pdf_path: str,
                       project_name: Optional[str] = None,
                       max_per_section: int = 60) -> None:
    """
    将 script_qa 的 result 导出为 PDF。

    Args:
        result: run_three_way_qa + apply_rms_timing_checks + apply_text_proofread
                后的字典；至少需要 'issues' / 'srt_count' / 'matched_count' /
                'script_count' / 'audio_offset' 字段
        pdf_path: 输出 PDF 路径
        project_name: 项目名（封面用，默认根据 _audio_path 推断）
        max_per_section: 每个环节子表最多展示多少条（防止 PDF 太厚）
    """
    font_reg, font_bold = _register_fonts()
    styles = _make_styles(font_reg, font_bold)

    # 项目名推断
    if not project_name:
        ap = result.get("_audio_path", "")
        project_name = Path(ap).stem if ap else "字幕 QC 项目"

    # 构造文档
    doc = BaseDocTemplate(
        pdf_path,
        pagesize=A4,
        leftMargin=1.8 * cm,
        rightMargin=1.8 * cm,
        topMargin=2.0 * cm,
        bottomMargin=2.2 * cm,
        title=f"{project_name} - SRT QC 报告",
        author="SRT QA Tool",
    )

    # 页脚 + 页眉
    def _on_page(canvas, doc_obj):
        canvas.saveState()
        canvas.setFont(font_reg, 8)
        canvas.setFillColor(COLOR_DIM)
        # 页脚：项目名 | 页码 | 生成时间
        canvas.drawString(
            doc.leftMargin, 1.2 * cm,
            f"{project_name}  ·  SRT QC 质检报告",
        )
        canvas.drawCentredString(
            A4[0] / 2, 1.2 * cm,
            f"— {doc_obj.page} —",
        )
        canvas.drawRightString(
            A4[0] - doc.rightMargin, 1.2 * cm,
            datetime.now().strftime("%Y-%m-%d"),
        )
        # 页眉横线
        canvas.setStrokeColor(COLOR_BG)
        canvas.setLineWidth(0.5)
        canvas.line(doc.leftMargin, A4[1] - 1.4 * cm,
                    A4[0] - doc.rightMargin, A4[1] - 1.4 * cm)
        canvas.restoreState()

    frame = Frame(doc.leftMargin, doc.bottomMargin,
                  A4[0] - doc.leftMargin - doc.rightMargin,
                  A4[1] - doc.topMargin - doc.bottomMargin,
                  id="main")
    doc.addPageTemplates([PageTemplate(id="page", frames=[frame],
                                         onPage=_on_page)])

    story = []

    # ----- 第 1 页：封面 + 项目信息 + 评级 -----
    _build_cover(story, styles, result, project_name)
    story.append(PageBreak())

    # ----- 第 2 页起：优先修正清单 -----
    _build_priority_list(story, styles, result,
                          max_rows_per_section=max_per_section)

    # ----- 各环节详情 -----
    departments = _departments_for_pdf()
    grouped = _group_issues(result["issues"])

    for dept_title, dept_desc, dept_color, dept_labels in departments:
        # 该环节是否有内容
        dept_total = sum(len(grouped.get(lab, [])) for lab in dept_labels)
        if dept_total == 0:
            continue
        story.append(PageBreak())
        _build_department(story, styles, dept_title, dept_desc, dept_color,
                           dept_labels, grouped, max_per_section)

    # ----- 复合问题清单 -----
    story.append(PageBreak())
    _build_multi_issue(story, styles, result["issues"], max_rows=30)

    # ----- 推荐工作流 -----
    story.append(PageBreak())
    _build_workflow(story, styles, result)

    doc.build(story)


# ============================================================================
# 样式
# ============================================================================

def _make_styles(font_reg: str, font_bold: str) -> Dict[str, ParagraphStyle]:
    base = getSampleStyleSheet()
    s = {}
    s["h1"] = ParagraphStyle(
        "h1", parent=base["Heading1"], fontName=font_bold, fontSize=22,
        textColor=COLOR_PRIMARY, leading=28, spaceAfter=12,
    )
    s["h2"] = ParagraphStyle(
        "h2", parent=base["Heading2"], fontName=font_bold, fontSize=15,
        textColor=COLOR_PRIMARY, leading=20, spaceAfter=8, spaceBefore=6,
    )
    s["h3"] = ParagraphStyle(
        "h3", parent=base["Heading3"], fontName=font_bold, fontSize=12,
        textColor=COLOR_PRIMARY, leading=16, spaceAfter=4, spaceBefore=4,
    )
    s["body"] = ParagraphStyle(
        "body", parent=base["BodyText"], fontName=font_reg, fontSize=10,
        textColor=colors.black, leading=14,
    )
    s["small"] = ParagraphStyle(
        "small", parent=s["body"], fontSize=8.5, leading=11,
        textColor=COLOR_DIM,
    )
    s["table_cell"] = ParagraphStyle(
        "table_cell", parent=s["body"], fontSize=8.5, leading=11,
    )
    s["table_cell_sm"] = ParagraphStyle(
        "table_cell_sm", parent=s["body"], fontSize=7.5, leading=9.5,
    )
    s["grade_big"] = ParagraphStyle(
        "grade_big", parent=base["Heading1"], fontName=font_bold, fontSize=48,
        leading=54, alignment=1,  # center
    )
    s["caption"] = ParagraphStyle(
        "caption", parent=s["body"], fontSize=9, textColor=COLOR_DIM,
        leading=12, spaceAfter=8,
    )
    return s


# ============================================================================
# 封面
# ============================================================================

def _build_cover(story, styles, result, project_name):
    # 大标题
    story.append(Spacer(1, 1.5 * cm))
    story.append(Paragraph("SRT 字幕 QC 质检报告", styles["h1"]))
    story.append(Paragraph(
        '<font color="#7F7F7F">Subtitle Quality Check Report</font>',
        styles["body"],
    ))
    story.append(Spacer(1, 0.5 * cm))

    # 项目信息
    info_rows = [
        ["项目名称", project_name],
        ["生成时间", datetime.now().strftime("%Y-%m-%d %H:%M")],
        ["剧本对白", f"{result.get('script_count', 0)} 条"],
        ["SRT 字幕", f"{result.get('srt_count', 0)} 条"],
        ["完全干净", f"{result.get('matched_count', 0)} 条"],
        ["音频对齐", f"{result.get('audio_offset', 0):+.2f}s "
                       "（自动识别片头 slate + 集数标记）"],
    ]
    if "_rms_stats" in result:
        s = result["_rms_stats"]
        info_rows.append([
            "RMS 能量验证",
            f"新增 IN {s['in_issues']} + OUT {s['out_issues']} 偏差；"
            f"漏译确认 {s['gap_confirmed']} / 降级 {s['gap_rejected']}",
        ])

    info_table = Table(info_rows, colWidths=[3.5 * cm, 12.5 * cm])
    info_table.setStyle(TableStyle([
        ("FONT", (0, 0), (-1, -1), FONT_NAME, 10),
        ("TEXTCOLOR", (0, 0), (0, -1), COLOR_DIM),
        ("ALIGN", (0, 0), (0, -1), "RIGHT"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("BACKGROUND", (0, 0), (-1, -1), COLOR_BG),
        ("LINEBELOW", (0, 0), (-1, -2), 0.5, colors.white),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    story.append(info_table)
    story.append(Spacer(1, 0.8 * cm))

    # 总体评级
    story.append(Paragraph("总体评级", styles["h2"]))
    sev_buckets = {"high": 0, "medium": 0, "info": 0, "warn": 0}
    for it in result["issues"]:
        sev_buckets[it.get("severity", "info")] = sev_buckets.get(
            it.get("severity", "info"), 0) + 1

    health = 0
    if result.get("srt_count", 0) > 0:
        health = int(round(result["matched_count"] / result["srt_count"] * 100))

    if health >= 90:
        grade, gc = "A · 优秀", COLOR_OK
    elif health >= 75:
        grade, gc = "B · 良好", COLOR_OK
    elif health >= 60:
        grade, gc = "C · 一般", COLOR_WARN
    elif health >= 40:
        grade, gc = "D · 需要修改", COLOR_WARN
    else:
        grade, gc = "E · 急需修改", COLOR_ACCENT

    grade_table = Table([
        [
            Paragraph(f'<font color="{gc.hexval()}"><b>{health}%</b></font>',
                       styles["grade_big"]),
            Paragraph(
                f'<font color="{gc.hexval()}" size="14"><b>{grade}</b></font><br/>'
                f'<font color="#7F7F7F" size="9">'
                f'{result["matched_count"]}/{result["srt_count"]} 条字幕完全干净'
                f'</font>',
                styles["body"],
            ),
        ]
    ], colWidths=[4.5 * cm, 11.5 * cm])
    grade_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), COLOR_BG),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (0, 0), (0, -1), "CENTER"),
        ("TOPPADDING", (0, 0), (-1, -1), 14),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 14),
        ("LEFTPADDING", (0, 0), (-1, -1), 14),
    ]))
    story.append(grade_table)
    story.append(Spacer(1, 0.6 * cm))

    # 严重度分布
    sev_rows = [
        [SEVERITY_LABEL_ZH["high"], f"{sev_buckets['high']} 处",
         "多源证据交叉验证（必改，准确率最高）"],
        [SEVERITY_LABEL_ZH["medium"], f"{sev_buckets['medium']} 处",
         "单源证据（建议人工复核后决定）"],
        [SEVERITY_LABEL_ZH["info"], f"{sev_buckets['info']} 处",
         "演员临场改词，字幕已忠实记录（参考用）"],
        [SEVERITY_LABEL_ZH["warn"], f"{sev_buckets['warn']} 处",
         "无音频佐证，多为非言语声（一般可忽略）"],
    ]
    sev_table = Table(sev_rows, colWidths=[3.5 * cm, 2.0 * cm, 10.5 * cm])
    style_cmds = [
        ("FONT", (0, 0), (-1, -1), FONT_NAME, 10),
        ("ALIGN", (1, 0), (1, -1), "RIGHT"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ("LINEBELOW", (0, 0), (-1, -2), 0.3, colors.lightgrey),
    ]
    # 给每行第一列上色
    for i, (sev_key, _) in enumerate([("high", 0), ("medium", 1),
                                       ("info", 2), ("warn", 3)]):
        style_cmds.append(("TEXTCOLOR", (0, i), (1, i),
                           SEVERITY_COLOR[sev_key]))
    sev_table.setStyle(TableStyle(style_cmds))
    story.append(sev_table)


# ============================================================================
# 优先修正清单
# ============================================================================

TYPE_SHORT = {
    "字幕错听":     "听写错误",
    "三方不符":     "三方不符",
    "字幕漏译":     "漏字幕",
    "时间码出早":   "IN 出早",
    "时间码出晚":   "IN 出晚",
    "字幕出晚":     "OUT 出晚",
    "字幕出晚_R":   "OUT 出晚",
    "字幕出早_R":   "OUT 出早",
    "演员改词字幕沿用": "演员改词",
    "A类_文本不符": "A·改词",
    "B类_拼写错误": "B·拼写",
    "C类_语法错误": "C·语法",
    "D类_标点大小写": "D·标点",
    "E类_格式问题": "E·格式",
    "F类_断句残留":  "F·断句",
    "无音频":       "无音频",
}


def _split_note(note: str) -> Tuple[str, str]:
    """note 第一行=主建议；其余=证据小字（用于 PDF/HTML 排版）。"""
    if not note:
        return "—", ""
    parts = note.split("\n", 1)
    main = parts[0].strip()
    detail = parts[1].strip() if len(parts) > 1 else ""
    return main, detail


def _format_note_for_pdf(note: str) -> str:
    """渲染为：『主建议（大字）<br/><small>证据 / 子项（小字、灰色）</small>』
    
    多条 bullet（如『2 处问题需核对\\n· xxx\\n· yyy』）会逐行换行展示。
    """
    main, detail = _split_note(note)
    if detail:
        # 保留 detail 里的换行（多 bullet 时一行一条）
        detail_html = detail.replace("\n", "<br/>")
        return (
            f'<b>{main}</b><br/>'
            f'<font size="7" color="{COLOR_DIM.hexval()}">{detail_html}</font>'
        )
    return main


# 优先级权重：数字越小越靠前
# 文本类（不依赖 ASR）置顶；ASR 衍生的延后
_PRIORITY_RANK: Dict[str, int] = {
    # === 文本类（不依赖音频识别）→ 置顶 ===
    "F类_断句残留":    10,  # 断句残留是清晰的客观错
    "A类_文本不符":    20,  # 含撇号/缩写等剧本对照差异
    "B类_拼写错误":    30,
    "C类_语法错误":    40,
    "D类_标点大小写":  50,
    "E类_格式问题":    60,
    # === 字幕漏译（gap）→ 文本之后也优先（评审反馈点 4）===
    "字幕漏译":       70,
    # === ASR 衍生（不靠谱，延后）===
    "字幕错听":       200,
    "三方不符":       210,
    "演员改词字幕沿用": 220,
    "演员临场改词":   230,
    "时间码出早":     300,
    "时间码出晚":     310,
    "字幕出晚":       320,
    "字幕出晚_R":     320,
    "字幕出早_R":     330,
    "无音频":         400,
}


def _priority_sort_key(it: Dict) -> Tuple[int, str]:
    """优先级排序键：先按类型权重，再按时间码。"""
    rank = _PRIORITY_RANK.get(it.get("type"), 500)
    return (rank, it.get("pr_in", ""))


# 这些类型不进首页优先清单（ASR 衍生、可信度低）
_PRIORITY_EXCLUDE_TYPES = {
    "字幕错听", "三方不符",
    "演员改词字幕沿用", "演员临场改词",
    "时间码出早", "时间码出晚",
    "字幕出晚", "字幕出晚_R", "字幕出早_R",
    "无音频",
}


# 类型 → 该类小节的展示标题
_PRIORITY_SECTION_TITLE: Dict[str, str] = {
    "F类_断句残留":    "F 类·相邻字幕断句残留",
    "A类_文本不符":    "A 类·与剧本字符级不符（撇号 / 冠词 / 词序）",
    "B类_拼写错误":    "B 类·拼写错误",
    "C类_语法错误":    "C 类·语法错误",
    "D类_标点大小写":  "D 类·标点 / 首字母大小写",
    "E类_格式问题":    "E 类·格式 / 结构问题",
    "字幕漏译":       "漏字幕（间隙有语音）",
}

_PRIORITY_SECTION_HINT: Dict[str, str] = {
    "F类_断句残留":    "前一条末尾和后一条开头有重复词；建议删除前一条尾巴",
    "A类_文本不符":    "字幕和剧本字符级不一致；多数为撇号/冠词/缩写细节",
    "B类_拼写错误":    "字典里查不到，多半是错字；直接按建议改",
    "C类_语法错误":    "语法启发式发现的问题；请参考建议",
    "D类_标点大小写":  "句末标点缺失 / 首字母大小写",
    "E类_格式问题":    "格式 / 结构层面的瑕疵",
    "字幕漏译":       "音频在此区间检测到语音但 SRT 没字幕；强烈建议补译",
}


def _build_priority_list(story, styles, result, max_rows_per_section: int = 30):
    issues = result["issues"]
    # 评审反馈点 1+4+8：首页只保留文本类 + 漏译，ASR 衍生的延后到详情区
    top = [
        it for it in issues
        if it.get("severity") == "high"
        and it.get("type") not in _PRIORITY_EXCLUDE_TYPES
    ]

    story.append(Paragraph(
        f"优先修正清单（{len(top)} 处）",
        styles["h1"],
    ))
    story.append(Paragraph(
        "按问题类型分组聚合 — 老师可一类一类批量处理，无需在不同类型间来回切换。"
        "<br/>分组顺序：断句残留 → 与剧本不符 → 拼写 → 语法 → 标点 → 漏字幕。"
        "音频对照与时间轴相关建议见后面环节详情。",
        styles["caption"],
    ))

    if not top:
        story.append(Paragraph("✓ 无需优先修正的字幕。", styles["body"]))
        return

    # ---- 按类型分组，每类独立成一张小表 ----
    by_type: Dict[str, List[Dict]] = {}
    for it in top:
        t = it.get("type", "?")
        by_type.setdefault(t, []).append(it)

    # 按优先级权重排序类型
    sorted_types = sorted(
        by_type.keys(),
        key=lambda t: _PRIORITY_RANK.get(t, 999),
    )

    for t in sorted_types:
        items = by_type[t]
        # 组内仍按时间码排（方便在 Pr 里按时间顺序定位）
        items.sort(key=lambda x: x.get("pr_in", ""))

        section_title = _PRIORITY_SECTION_TITLE.get(t, t)
        hint = _PRIORITY_SECTION_HINT.get(t, "")

        # 小节标题：「类别 (N 处)」+ 灰色说明
        story.append(Paragraph(
            f"{section_title}（{len(items)} 处）",
            styles["h3"],
        ))
        if hint:
            story.append(Paragraph(hint, styles["caption"]))

        headers = ["PR 时间码", "SRT#", "SRT 字幕", "修改建议"]
        rows = [headers]
        for it in items[:max_rows_per_section]:
            note_html = _format_note_for_pdf(it.get("note") or "")
            srt_text = (it.get("srt_text") or "-").replace("\n", " ")
            rows.append([
                it.get("pr_in", "-"),
                str(it.get("srt_index", "-")),
                Paragraph(srt_text, styles["table_cell_sm"]),
                Paragraph(note_html, styles["table_cell_sm"]),
            ])
        if len(items) > max_rows_per_section:
            rows.append(["…", "—",
                         Paragraph(
                             f"<i>仅显示前 {max_rows_per_section} 条，"
                             f"还有 {len(items) - max_rows_per_section} 条详见 CSV</i>",
                             styles["table_cell_sm"]),
                         ""])

        tbl = Table(
            rows,
            colWidths=[2.6 * cm, 1.3 * cm, 5.8 * cm, 7.1 * cm],
            repeatRows=1,
        )
        _apply_data_table_style(tbl, header_color=COLOR_ACCENT)
        story.append(tbl)
        story.append(Spacer(1, 4 * mm))


# ============================================================================
# 环节定义（与终端版一致）
# ============================================================================

def _departments_for_pdf() -> List[Tuple[str, str, "colors.Color", List[str]]]:
    # 评审反馈点 1：把音频识别衍生的发现都延后到文本类之后，避免干扰人工修改判断
    return [
        (
            "环节 1 · 字幕校对（Proofreading）",
            "字幕本身的拼写、语法、撇号、标点 — 不依赖音频/视频，纯文本核对",
            COLOR_PRIMARY,
            [
                "🔤 B 类·拼写错误",
                "📐 C 类·语法错误",
                "✂️ F 类·相邻字幕断句残留",
                "📝 A 类·与剧本字符级不符（撇号/冠词/词序）",
                "✏️ D 类·标点 / 首字母大小写",
                "🔧 E 类·格式 / 结构问题",
            ],
        ),
        (
            "环节 2 · 疑似漏字幕（Gap Detection）",
            "音频在 SRT 间隙中检测到语音 — 即使 ASR 文本可能不准确，"
            "「这一段没有字幕」本身是高确定的事实",
            COLOR_WARN,
            [
                "⚠️  疑似漏字幕（间隙有语音）",
            ],
        ),
        (
            "环节 3 · 时间轴（Spotting / Timing）",
            "SRT IN/OUT 时间点和实际语音对齐情况 — Pr 里批量微调；"
            "本环节依赖 Whisper 词级时间戳，若发现明显偏差请先听原音验证",
            COLOR_WARN,
            [
                "📍 时间码出早（字幕过早出现）",
                "📍 时间码出晚（字幕晚于语音）",
                "📍 字幕出晚（OUT 过早消失）",
                "📍 字幕出早（OUT 拖延）",
            ],
        ),
        (
            "环节 4 · 听校（Audio Reference Check）",
            "对照演员实际表演核对字幕翻译准确性 — 戴耳机听；"
            "⚠️ 本环节最依赖 ASR 准确度，可信度相对较低，建议作为复核参考、"
            "不要直接采纳",
            COLOR_INFO,
            [
                "🎯 字幕与音频明显不符",
                "❓ 三方都不一致（需复核）",
                "✍️ 字幕跟随剧本但演员改词",
                "ℹ️  演员临场改词（字幕已忠实）",
            ],
        ),
        (
            "附录 · 低置信清单",
            "Whisper 未识别到有效语音（多为耳光/吼叫等非言语声）",
            COLOR_DIM,
            ["⚠️  无音频佐证"],
        ),
    ]


def _group_issues(issues: List[Dict]) -> Dict[str, List[Dict]]:
    """复用与终端报告一样的 type→label 映射。"""
    from script_qa import _print_classified_report  # noqa: F401（保证一致）

    type_to_label = {
        "时间码出早": "📍 时间码出早（字幕过早出现）",
        "时间码出晚": "📍 时间码出晚（字幕晚于语音）",
        "字幕出晚":   "📍 字幕出晚（OUT 过早消失）",
        "字幕出晚_R": "📍 字幕出晚（OUT 过早消失）",
        "字幕出早_R": "📍 字幕出早（OUT 拖延）",
        "字幕错听":   "🎯 字幕与音频明显不符",
        "三方不符":   "❓ 三方都不一致（需复核）",
        "字幕漏译":   "⚠️  疑似漏字幕（间隙有语音）",
        "演员改词字幕沿用": "✍️ 字幕跟随剧本但演员改词",
        "演员临场改词":     "ℹ️  演员临场改词（字幕已忠实）",
        "无音频":     "⚠️  无音频佐证",
        "A类_文本不符": "📝 A 类·与剧本字符级不符（撇号/冠词/词序）",
        "B类_拼写错误": "🔤 B 类·拼写错误",
        "C类_语法错误": "📐 C 类·语法错误",
        "D类_标点大小写": "✏️ D 类·标点 / 首字母大小写",
        "E类_格式问题": "🔧 E 类·格式 / 结构问题",
        "F类_断句残留": "✂️ F 类·相邻字幕断句残留",
    }
    grouped: Dict[str, List[Dict]] = {}
    seen_per_label: Dict[str, set] = {}
    for it in issues:
        label = type_to_label.get(it.get("type"), it.get("type", "?"))
        # 同 SRT 同 label 去重（取严重度最高）
        idx = it.get("srt_index")
        if idx is not None:
            key = f"{label}|{idx}"
            seen = seen_per_label.setdefault(label, {})
            sev_rank = {"high": 3, "medium": 2, "info": 1, "warn": 0}
            prev = seen.get(idx)
            if prev is None or sev_rank.get(it.get("severity"), 0) > \
                    sev_rank.get(prev.get("severity"), 0):
                seen[idx] = it
        else:
            grouped.setdefault(label, []).append(it)
    # 把 seen_per_label 合到 grouped
    for label, dct in seen_per_label.items():
        grouped.setdefault(label, []).extend(dct.values())
    return grouped


# ============================================================================
# 环节详情
# ============================================================================

def _build_department(story, styles, title, desc, color,
                       labels, grouped, max_per_section):
    """渲染单个环节的所有子分类。"""
    story.append(Paragraph(
        f'<font color="{color.hexval()}">{title}</font>',
        styles["h1"],
    ))
    story.append(Paragraph(desc, styles["caption"]))

    for label in labels:
        items = grouped.get(label)
        if not items:
            continue
        # 按严重度 + 时间排序
        sev_rank = {"high": 0, "medium": 1, "info": 2, "warn": 3}
        items.sort(key=lambda x: (sev_rank.get(x.get("severity"), 5),
                                    x.get("pr_in", "")))

        total = len(items)
        suffix = f"，仅显示前 {max_per_section}" if total > max_per_section else ""
        story.append(Spacer(1, 0.2 * cm))
        story.append(Paragraph(
            f"{_strip_emoji(label)}（{total} 条{suffix}）",
            styles["h3"],
        ))

        headers = ["PR 时间码", "SRT#", "SRT 字幕", "线索 / 建议"]
        rows = [headers]
        for it in items[:max_per_section]:
            srt_disp = str(it["srt_index"]) if it.get("srt_index") else "—"
            srt_txt = (it.get("srt_text") or "—").replace("\n", " ")[:120]
            # 主建议（粗体大字） + 证据（小字灰色）
            note_html = _format_note_for_pdf(it.get("note") or "")
            # 听校类带上音频/剧本对比（保留 emoji 前缀作判断依据）
            if any(label.startswith(prefix)
                   for prefix in ("🎯", "❓", "✍️", "ℹ️")):
                a = (it.get("audio_text") or "").strip()[:80]
                p_text = (it.get("script_text") or "").strip()[:80]
                extra = []
                if a and a != "-":
                    extra.append(f"音频: {a}")
                if p_text and p_text != "-":
                    extra.append(f"剧本: {p_text}")
                if extra:
                    note_html += (
                        f'<br/><font size="7" color="{COLOR_DIM.hexval()}">'
                        f'{" │ ".join(extra)}</font>'
                    )

            sev = it.get("severity", "info")
            sev_color = SEVERITY_COLOR.get(sev, colors.black)
            srt_disp_p = (f'<font color="{sev_color.hexval()}"><b>{srt_disp}</b>'
                          f'</font>')
            rows.append([
                it.get("pr_in", "—"),
                Paragraph(srt_disp_p, styles["table_cell_sm"]),
                Paragraph(srt_txt, styles["table_cell_sm"]),
                Paragraph(note_html, styles["table_cell_sm"]),
            ])
        if total > max_per_section:
            rows.append([
                "…", "—",
                Paragraph(f"<i>仅显示前 {max_per_section} 条，"
                           f"剩余 {total - max_per_section} 条详见 CSV</i>",
                           styles["table_cell_sm"]),
                "",
            ])
        tbl = Table(rows, colWidths=[2.5 * cm, 1.2 * cm, 6.0 * cm, 7.3 * cm],
                     repeatRows=1)
        _apply_data_table_style(tbl, header_color=color)
        story.append(tbl)


# ============================================================================
# 复合问题清单
# ============================================================================

def _build_multi_issue(story, styles, issues, max_rows: int = 30):
    """汇总同一 SRT 跨多个 type 的问题。"""
    by_srt: Dict[int, List[Dict]] = {}
    for it in issues:
        idx = it.get("srt_index")
        if idx is None or it.get("type") == "无音频":
            continue
        by_srt.setdefault(idx, []).append(it)

    multi = [(idx, lst) for idx, lst in by_srt.items()
              if len({x.get("type") for x in lst}) >= 2]
    if not multi:
        return

    sev_rank = {"high": 3, "medium": 2, "info": 1, "warn": 0}
    multi.sort(key=lambda p: (
        -sum(1 for x in p[1] if x.get("severity") == "high"),
        p[1][0].get("pr_in", ""),
    ))

    story.append(Paragraph(
        f"复合问题清单 — 多环节同时有问题的字幕（{len(multi)} 条）",
        styles["h1"],
    ))
    story.append(Paragraph(
        "一条 SRT 在多个环节都有问题（如『拼写错』+『OUT 出晚』）。"
        "在 Pr 里定位一次，把所有错一起修完。",
        styles["caption"],
    ))

    for idx, lst in multi[:max_rows]:
        first = lst[0]
        pr_in = first.get("pr_in", "—")
        srt_text = (first.get("srt_text") or "—").replace("\n", " ")[:120]
        lst_sorted = sorted(lst,
                             key=lambda x: -sev_rank.get(x.get("severity"), 0))
        n_high = sum(1 for x in lst_sorted if x.get("severity") == "high")

        # 卡片头
        header_html = (
            f'<font color="{COLOR_PRIMARY.hexval()}"><b>SRT #{idx}</b></font>'
            f'  <font color="#7F7F7F">{pr_in}</font>'
        )
        if n_high > 0:
            header_html += (f'  <font color="{COLOR_ACCENT.hexval()}">'
                             f'● {n_high} 条优先</font>')
        story.append(Spacer(1, 0.18 * cm))
        story.append(Paragraph(header_html, styles["body"]))
        story.append(Paragraph(
            f'<font color="#333333">"{srt_text}"</font>',
            styles["small"],
        ))

        # 问题列表（小表格）
        sub_rows = []
        for it in lst_sorted:
            sev = it.get("severity", "info")
            sev_color = SEVERITY_COLOR.get(sev, colors.black)
            sev_glyph = {"high": "●", "medium": "●",
                          "info": "○", "warn": "○"}.get(sev, "·")
            sev_html = (f'<font color="{sev_color.hexval()}">'
                        f'{sev_glyph}</font>')
            tshort = TYPE_SHORT.get(it.get("type"), it.get("type", "?"))
            note_html = _format_note_for_pdf(it.get("note") or "")
            sub_rows.append([
                Paragraph(sev_html, styles["table_cell_sm"]),
                Paragraph(f"<b>{tshort}</b>", styles["table_cell_sm"]),
                Paragraph(note_html, styles["table_cell_sm"]),
            ])
        if sub_rows:
            sub_tbl = Table(sub_rows,
                             colWidths=[0.7 * cm, 1.8 * cm, 14.5 * cm])
            sub_tbl.setStyle(TableStyle([
                ("FONT", (0, 0), (-1, -1), FONT_NAME, 8.5),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 4),
                ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                ("TOPPADDING", (0, 0), (-1, -1), 2),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
            ]))
            story.append(sub_tbl)

    if len(multi) > max_rows:
        story.append(Spacer(1, 0.4 * cm))
        story.append(Paragraph(
            f'<i>…还有 {len(multi) - max_rows} 条复合问题字幕，'
            f'详见 CSV 报告</i>',
            styles["small"],
        ))


# ============================================================================
# 推荐工作流
# ============================================================================

def _build_workflow(story, styles, result):
    story.append(Paragraph("推荐工作流", styles["h1"]))
    story.append(Paragraph(
        "建议按以下顺序处理质检发现，效率最高。",
        styles["caption"],
    ))

    steps = [
        ("Step 1", "优先修正清单",
         "先把 <b>优先修正清单</b> 里红色的全部修完（多源证据，准确率最高）。"),
        ("Step 2", "字幕校对",
         "B 类拼写最简单 — 照「→ 改为」直接改；C 类语法看建议；"
         "A 类与剧本不符需核对剧本（也可能是剧本 PDF 解析瑕疵）。"),
        ("Step 3", "听校",
         "戴耳机配合 Pr 时间码逐条听；字幕错听 / 漏字幕需要补译。"),
        ("Step 4", "时间轴",
         "Pr 里按 IN 出早 / IN 出晚 / OUT 出晚的列表，批量微调时间点。"),
        ("Step 5", "复合问题清单",
         "一条 SRT 在多个环节都有问题时，在 Pr 里定位一次全部修完。"),
        ("Step 6", "数据导出",
         "用 Excel/Numbers 打开同时生成的 CSV，按 Pr_In 列定位时间线。"),
    ]
    for step, title, desc in steps:
        story.append(Spacer(1, 0.3 * cm))
        title_html = (
            f'<font color="{COLOR_WARN.hexval()}"><b>{step}</b></font>'
            f'  <font color="{COLOR_PRIMARY.hexval()}"><b>{title}</b></font>'
        )
        story.append(Paragraph(title_html, styles["body"]))
        story.append(Paragraph(
            f'<font color="#444444">{desc}</font>',
            styles["small"],
        ))

    # 末尾联络
    story.append(Spacer(1, 1 * cm))
    story.append(Paragraph(
        '<font color="#999999"><i>本报告由 SRT QA Tool 自动生成。'
        '完整数据请参见同时生成的 CSV 报告。</i></font>',
        styles["caption"],
    ))


# ============================================================================
# 表格通用样式
# ============================================================================

def _apply_data_table_style(tbl: Table, header_color: "colors.Color"):
    tbl.setStyle(TableStyle([
        # 表头
        ("BACKGROUND", (0, 0), (-1, 0), header_color),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONT", (0, 0), (-1, 0), FONT_BOLD, 9),
        ("ALIGN", (0, 0), (-1, 0), "LEFT"),
        ("BOTTOMPADDING", (0, 0), (-1, 0), 6),
        ("TOPPADDING", (0, 0), (-1, 0), 6),
        # 数据
        ("FONT", (0, 1), (-1, -1), FONT_NAME, 8.5),
        ("VALIGN", (0, 1), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 1), (-1, -1), 5),
        ("RIGHTPADDING", (0, 1), (-1, -1), 5),
        ("TOPPADDING", (0, 1), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 1), (-1, -1), 4),
        # 斑马纹
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, COLOR_BG]),
        ("LINEBELOW", (0, 0), (-1, -1), 0.25, colors.lightgrey),
    ]))


# ============================================================================
# CLI（独立运行）
# ============================================================================

if __name__ == "__main__":
    import argparse
    import pickle
    parser = argparse.ArgumentParser(
        description="从 script_qa 的 pickle 结果生成 PDF（一般通过 --pdf 参数调用）"
    )
    parser.add_argument("input_pickle", help="result.pickle 路径")
    parser.add_argument("output_pdf", help="输出 PDF 路径")
    parser.add_argument("--project", help="项目名（默认从音频文件名推断）")
    args = parser.parse_args()
    with open(args.input_pickle, "rb") as f:
        result = pickle.load(f)
    export_pdf_report(result, args.output_pdf, project_name=args.project)
    print(f"✓ PDF 已生成: {args.output_pdf}")

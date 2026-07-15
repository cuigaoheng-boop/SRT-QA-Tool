"""
script_qa.py
============

SRT 字幕的质检工具，支持「文本对比」和「3 方对比」两种模式。

模式 A：文本对比模式 (SRT ↔ 剧本)
    只用 PDF 剧本作为参考，词级流式对齐 + 差异检测。

模式 B：3 方对比模式 (SRT ↔ 音频(Whisper) ↔ 剧本)  ★推荐★
    用 faster-whisper 转写音频得到"演员真实说了什么"作为事实标准，
    然后做 3 方比对，按严重度分类问题：

      🔴 字幕错听/错译     : SRT ≠ 音频，且音频 ≈ 剧本（演员念剧本，字幕错了）
      🟡 演员改词但字幕沿用 : SRT ≈ 剧本，音频 ≠ 两者（演员临场改了，字幕没跟上）
      🟠 三方不符          : SRT/音频/剧本互不一致（需要人工复核）
      ℹ️  演员临场改词      : SRT ≈ 音频 ≠ 剧本（演员改了，字幕忠实，一般 OK）
      ⚠️  无音频佐证        : SRT 时段内 Whisper 没识别出有效语音

工作哲学：
    字幕的"真相"是音频（演员表演），剧本只是参考。
    优先级：字幕与音频一致 > 字幕与剧本一致。
    重点报警：字幕和音频不符 + 音频能在剧本里找到对应（高置信度字幕错误）。

用法：
    # 模式 A：纯文本对比
    python script_qa.py my.srt my_script.pdf

    # 模式 B：3 方对比（加 --audio 参数）
    python script_qa.py my.srt my_script.pdf --audio my.wav

    # 只解析剧本看格式
    python script_qa.py my.srt my_script.pdf --dump-script

    # 导出 CSV
    python script_qa.py my.srt my_script.pdf --audio my.wav --csv report.csv
"""

from __future__ import annotations

import argparse
import difflib
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pdfplumber
import pysrt
from rapidfuzz import fuzz

from text_qa import load_srt


# ============================================================================
# 数据结构
# ============================================================================

@dataclass
class ScriptDialogue:
    """剧本里一条对白：角色名 + 完整台词文本。"""

    episode: Optional[str] = None
    scene: Optional[str] = None
    character: str = ""
    text: str = ""
    page: int = 0


# ============================================================================
# 文本归一化
# ============================================================================

def normalize_text(s: str) -> str:
    """统一引号、破折号、空白，便于 SRT 和剧本的精确比对。"""
    s = s.replace("\u2019", "'").replace("\u2018", "'")
    s = s.replace("\u201c", '"').replace("\u201d", '"')
    s = s.replace("\u2014", "-").replace("\u2013", "-")
    s = re.sub(r"\s+", " ", s).strip()
    return s


def word_tokens(text: str) -> List[str]:
    """分词：保留英文/中文/数字，去标点 + 小写。"""
    text = normalize_text(text).lower()
    return re.findall(r"[a-z0-9\u4e00-\u9fff']+", text)


# ---- 语义等价规范化（用于相似度比较，不改变报告原文） ----

# 撇号缩写 → 展开（默认形式，对相似度比较足够；歧义如 'd=had/would、's=is/has 不影响）
_CONTRACTION_SUFFIX: List[Tuple[str, str]] = [
    ("n't", "not"),
    ("'re", "are"),
    ("'ve", "have"),
    ("'ll", "will"),
    ("'d",  "would"),
    ("'m",  "am"),
    ("'s",  "is"),
]

# 英文数字 → 阿拉伯数字（"eighteen" → "18"），统一映射方向
_NUM_WORDS: Dict[str, str] = {
    "zero": "0", "one": "1", "two": "2", "three": "3", "four": "4",
    "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9",
    "ten": "10", "eleven": "11", "twelve": "12", "thirteen": "13",
    "fourteen": "14", "fifteen": "15", "sixteen": "16",
    "seventeen": "17", "eighteen": "18", "nineteen": "19",
    "twenty": "20", "thirty": "30", "forty": "40", "fifty": "50",
    "sixty": "60", "seventy": "70", "eighty": "80", "ninety": "90",
    "hundred": "100", "thousand": "1000", "million": "1000000",
    "first": "1st", "second": "2nd", "third": "3rd", "fourth": "4th",
    "fifth": "5th", "sixth": "6th", "seventh": "7th", "eighth": "8th",
    "ninth": "9th", "tenth": "10th",
}

# 英 ↔ 美拼写统一（统一映射到美式）
_SPELLING_EQUIV: Dict[str, str] = {
    "colour": "color", "colours": "colors", "coloured": "colored",
    "favour": "favor", "favours": "favors", "favourite": "favorite",
    "honour": "honor", "honours": "honors",
    "neighbour": "neighbor", "neighbours": "neighbors",
    "behaviour": "behavior", "behaviours": "behaviors",
    "labour": "labor", "harbour": "harbor", "humour": "humor",
    "realise": "realize", "realised": "realized", "realising": "realizing",
    "organise": "organize", "organised": "organized",
    "recognise": "recognize", "recognised": "recognized",
    "apologise": "apologize", "apologised": "apologized",
    "centre": "center", "centres": "centers",
    "theatre": "theater", "theatres": "theaters",
    "metre": "meter", "metres": "meters",
    "litre": "liter", "litres": "liters",
    "judgement": "judgment",
    "travelling": "traveling", "travelled": "traveled",
    "cancelled": "canceled", "cancelling": "canceling",
    "grey": "gray", "tyre": "tire", "tyres": "tires",
    "aluminium": "aluminum",
    "defence": "defense", "offence": "offense", "licence": "license",
    "practise": "practice",
    "mum": "mom", "mummy": "mommy",
    "whilst": "while", "amongst": "among", "amidst": "amid",
}


def _expand_one(tok: str) -> List[str]:
    """对单个 token 做缩写展开（其它规范化在外层做）。"""
    if "'" not in tok:
        return [tok]
    for suffix, full in _CONTRACTION_SUFFIX:
        if tok.endswith(suffix) and len(tok) > len(suffix):
            base = tok[: -len(suffix)]
            # 防止把 "o'clock" 这种拆掉：base 至少要有字母
            if base and base[-1].isalnum():
                return [base, full]
    return [tok]


def equiv_tokens(text: str) -> List[str]:
    """语义等价 token 化（仅用于相似度/diff 比较）：

    - 撇号缩写展开：she's → ["she", "is"]、don't → ["do", "not"]
    - 数字 ↔ 单词统一：eighteen → 18、twenty → 20
    - 英 ↔ 美拼写统一：colour → color、realise → realize
    """
    out: List[str] = []
    for tok in word_tokens(text):
        for sub in _expand_one(tok):
            sub = _SPELLING_EQUIV.get(sub, sub)
            sub = _NUM_WORDS.get(sub, sub)
            out.append(sub)
    return out


# ============================================================================
# 剧本 PDF 解析器
# ============================================================================

RE_PAGE_MARKER = re.compile(r"^--\s*\d+\s*of\s*\d+\s*--\s*$")
RE_PAGE_FOOTER = re.compile(r"^(blue|white|pink|yellow|green|gold|buff|salmon)\s*rev\.?",
                            re.IGNORECASE)
RE_EPISODE = re.compile(r"^(episode)\s+\d+", re.IGNORECASE)
# 场景头可能有前缀场景号，例如 "1 INT. LEGACY PREP HIGH - CAFETERIA - DAY 1 *"
RE_SCENE_HEADER = re.compile(r"^\s*\d*\s*(int|ext|int\.?/ext\.?|i/e)\.?\s+",
                             re.IGNORECASE)

# 对白列的最大行宽（字符数）。
# 剧本里对白和动作描述用 x 位置区分，但 pdfplumber.extract_text() 不保留 x 坐标，
# 因此用 "行宽" 作启发式：对白窄(~35)、动作宽(>50)。
# 超过这个阈值的行视为动作描述，触发对白收集结束。
DIALOGUE_MAX_WIDTH = 45

# 角色提示行允许的"短括号"标记（V.O.=voice over, O.S.=off screen 等）
VALID_CUE_MARKERS = {
    "V.O.", "VO", "O.S.", "OS", "O.C.", "OC",
    "CONT'D", "CONT.", "CONTD", "CONT",
    "V.O.S.", "PRELAP", "OVER PHONE", "ON PHONE",
}


def is_character_cue(line: str) -> bool:
    """
    判断一行是否"角色提示行"。

    真正的角色提示：
        ELLE
        NERO (V.O.)
        CASSANDRA (CONT'D)

    要排除的"假提示"：
        ELLE BUCHANAN (17, F, pretty high school student...)   ← 长括号是角色介绍
        IMPORTANT SHOT: Nero pulls...                            ← 含冒号
        CLOSE-UP                                                  ← 镜头提示，全大写但可能误判
    """
    s = line.strip()
    if not s:
        return False

    # 拒绝含冒号的（场景描述/镜头提示常含冒号）
    if ":" in s:
        return False

    # 提取括号内容
    paren_match = re.search(r"\(([^)]*)\)", s)
    if paren_match:
        inside = paren_match.group(1).strip().upper()
        # 只允许已知的角色提示标记
        if inside not in VALID_CUE_MARKERS:
            return False

    # 去掉所有括号，名字部分必须全大写
    base = re.sub(r"\([^)]*\)", "", s).strip()
    if not base or len(base) > 30:
        return False

    # 名字允许：大写字母、空格、撇号、连字符、点（如 J.J. ABRAMS）
    if not re.fullmatch(r"[A-Z][A-Z\s'\-\.]*", base):
        return False

    # 至少包含 2 个字母（避免把单字母误判为人名）
    letters = re.findall(r"[A-Z]", base)
    if len(letters) < 2:
        return False

    # 排除已知的镜头/编辑指示词
    blacklist = {"CUT TO", "FADE IN", "FADE OUT", "FADE TO BLACK",
                 "DISSOLVE TO", "SMASH CUT", "MATCH CUT", "INTERCUT",
                 "THE END", "END", "BACK TO", "ANGLE ON", "CLOSE ON",
                 "WIDE", "CLOSE UP", "INSERT", "MONTAGE",
                 "CONTINUED", "PRELAP", "CONTINUOUS"}
    if base.strip(".") in blacklist:
        return False

    return True


def extract_character_name(line: str) -> str:
    """从角色提示行提取纯角色名（去掉 V.O. / CONT'D 等标记）。"""
    base = re.sub(r"\([^)]*\)", "", line).strip()
    return base


def looks_like_action(line: str, known_chars: set) -> bool:
    """
    判断一行短文本是否是动作描述（混在对白里的）。

    动作描述常以"角色名(Title Case) + 小写动词"开头：
        "Dante eyes Nero, serious."      ← 动作（eyes 小写）
        "Elle walks to the door."         ← 动作（walks 小写）
        "Nero turns around."              ← 动作（turns 小写）
        "Elle's eyes water."              ← 动作（所有格 + eyes 小写）

    对白里出现角色名的情况：
        (1) 呼语/感叹/提问/省略：首词后带标点
            "Dante, please come here."    ← 对白
            "Elle! Over here!"            ← 对白
            "Nero? Are you there?"        ← 对白
        (2) 说全名：第二词也是 Title Case
            "Nero Caruso thinks..."       ← 对白
            "Elle Buchanan is here."      ← 对白
    """
    if not line:
        return False
    tokens = line.split()
    if len(tokens) < 2:
        return False
    first_raw = tokens[0]
    second_raw = tokens[1]

    # 首词以非字母结尾（标点）→ 是对白（呼语/感叹/提问/省略）
    last_char = first_raw[-1]
    if not last_char.isalpha() and last_char != "'":
        return False

    # 去掉所有格 's 后缀，得到纯角色名
    first = re.sub(r"'s$", "", first_raw, flags=re.IGNORECASE)
    first = re.sub(r"[^A-Za-z]", "", first)
    if not first:
        return False

    # 首词必须是 Title Case（首字母大写，其余小写）
    if first != first.capitalize() or first == first.upper():
        return False

    # 首词必须是已知角色名
    if first.upper() not in known_chars:
        return False

    # 第二词必须以小写字母开头（动词形态）
    # 如果第二词是 Title Case（如 "Caruso", "Buchanan"），说明在说全名 → 对白
    if not second_raw or not second_raw[0].islower():
        return False

    return True


def parse_script(pdf_path: str, verbose: bool = False) -> List[ScriptDialogue]:
    """
    解析剧本 PDF，按出现顺序返回所有对白。

    解析逻辑（状态机）：
      - 遇到 "EPISODE N"           → 记录当前集
      - 遇到 "INT./EXT. ..."       → 记录当前场景，刷新对白缓冲
      - 遇到"角色提示行"            → 刷新对白缓冲，开始收集新对白
      - 遇到 "(angrily)" 这种括号注释 → 跳过
      - 遇到空行/页码/页脚         → 刷新对白缓冲
      - 遇到其他普通行：
          * 如果当前有角色 → 视为台词延续
          * 如果当前没角色 → 视为动作描述，跳过
    """
    dialogues: List[ScriptDialogue] = []
    current_episode: Optional[str] = None
    current_scene: Optional[str] = None
    current_char: Optional[str] = None
    current_dialogue: List[str] = []
    current_page = 0
    in_paren = False
    in_script = False  # 还没看到第一个场景头之前，跳过封面页
    known_characters: set = set()  # 已遇到的角色名，用来识别"短行动作描述"

    def flush() -> None:
        nonlocal current_char, current_dialogue
        if current_char and current_dialogue:
            text = " ".join(current_dialogue).strip()
            text = re.sub(r"\s+", " ", text)
            text = normalize_text(text)
            if text:
                dialogues.append(ScriptDialogue(
                    episode=current_episode,
                    scene=current_scene,
                    character=current_char,
                    text=text,
                    page=current_page,
                ))
        current_char = None
        current_dialogue = []

    with pdfplumber.open(pdf_path) as pdf:
        for page_num, page in enumerate(pdf.pages, start=1):
            current_page = page_num
            text = page.extract_text() or ""
            for raw_line in text.split("\n"):
                # 去掉修订标记和制表符干扰
                line = raw_line.replace("\t", " ").rstrip()
                # 去掉行尾的 * 修订标记
                line = re.sub(r"\s*\*+\s*$", "", line)
                # 去掉行内的 (CONT'D) 标记
                line = re.sub(r"\(CONT'?D\)", "", line, flags=re.IGNORECASE)
                stripped = line.strip()

                if not stripped:
                    flush()
                    in_paren = False
                    continue

                # 页码
                if RE_PAGE_MARKER.match(stripped):
                    flush()
                    in_paren = False
                    continue

                # 页脚（"Blue Rev. (mm/dd/yy)  2."）
                if RE_PAGE_FOOTER.search(stripped):
                    flush()
                    in_paren = False
                    continue

                # 集数标记
                if RE_EPISODE.match(stripped):
                    flush()
                    current_episode = stripped
                    in_paren = False
                    continue

                # 场景标头
                if RE_SCENE_HEADER.match(stripped):
                    flush()
                    current_scene = stripped
                    in_paren = False
                    in_script = True
                    continue

                # 还没进正文（封面页），跳过
                if not in_script:
                    continue

                # 括号注释（如 "(turns to Nero with a smile)"）
                if stripped.startswith("("):
                    if stripped.endswith(")"):
                        in_paren = False
                    else:
                        in_paren = True
                    continue
                if in_paren:
                    if stripped.endswith(")"):
                        in_paren = False
                    continue

                # 角色提示行
                if is_character_cue(stripped):
                    flush()
                    current_char = extract_character_name(stripped)
                    known_characters.add(current_char)
                    continue

                # 普通行：综合两个启发式区分对白 vs 动作描述
                #   (a) 行宽 > 45 字符 → 动作（对白通常更窄）
                #   (b) 短行以「角色名(Title Case) + 动词」开头 → 动作
                if current_char:
                    if len(stripped) > DIALOGUE_MAX_WIDTH:
                        flush()
                    elif looks_like_action(stripped, known_characters):
                        flush()
                    else:
                        current_dialogue.append(stripped)
                # else: 当前没在收集对白，纯动作描述，跳过

    flush()
    return dialogues


# ============================================================================
# 词级流式对齐 (Needleman-Wunsch 思想，用 difflib)
# ============================================================================

@dataclass
class WordStream:
    """词流：把所有文本展平成一长串词，同时记住每个词属于哪条字幕/对白。"""
    words: List[str] = field(default_factory=list)
    # 每个词对应的源索引 (item_idx)
    word_to_item: List[int] = field(default_factory=list)
    # 每个 item 在词流里的 [start, end) 区间
    item_ranges: List[Tuple[int, int]] = field(default_factory=list)


def _build_word_stream(items, text_func) -> WordStream:
    """把一组 item（SRT subs 或 ScriptDialogue 列表）展开成词流。

    使用 equiv_tokens 做语义等价规范化，让 is/'s、18/eighteen、colour/color
    等等价形式在词流对齐阶段就能匹配上。
    """
    ws = WordStream()
    for i, item in enumerate(items):
        start = len(ws.words)
        for w in equiv_tokens(text_func(item)):
            ws.words.append(w)
            ws.word_to_item.append(i)
        end = len(ws.words)
        ws.item_ranges.append((start, end))
    return ws


def align_word_streams(
    subs: List,
    script_dialogues: List[ScriptDialogue],
) -> Dict:
    """
    对 SRT 词流和剧本词流做全局对齐，返回每个词的状态。

    Returns:
      {
        'srt_stream':       WordStream for SRT
        'script_stream':    WordStream for script
        'opcodes':          difflib opcodes [(op, i1, i2, j1, j2), ...]
        'srt_word_status':  [op|None for each SRT word]  ('equal'/'replace'/'delete')
        'srt_to_script':    [script_word_idx|None for each SRT word with equal match]
        'script_word_status': [op|None for each script word] ('equal'/'replace'/'insert')
      }
    """
    srt_stream = _build_word_stream(subs, lambda s: s.text)
    script_stream = _build_word_stream(script_dialogues, lambda d: d.text)

    matcher = difflib.SequenceMatcher(
        None, srt_stream.words, script_stream.words, autojunk=False
    )
    opcodes = matcher.get_opcodes()

    srt_word_status: List[Optional[str]] = [None] * len(srt_stream.words)
    srt_to_script: List[Optional[int]] = [None] * len(srt_stream.words)
    script_word_status: List[Optional[str]] = [None] * len(script_stream.words)

    for op, i1, i2, j1, j2 in opcodes:
        for k in range(i1, i2):
            srt_word_status[k] = op
            if op == "equal":
                srt_to_script[k] = j1 + (k - i1)
        for k in range(j1, j2):
            script_word_status[k] = op

    return {
        "srt_stream": srt_stream,
        "script_stream": script_stream,
        "opcodes": opcodes,
        "srt_word_status": srt_word_status,
        "srt_to_script": srt_to_script,
        "script_word_status": script_word_status,
    }


def _diff_pair(srt_text: str, script_text: str) -> Dict:
    """对一对 SRT/剧本文本做词级 diff（用于 per-entry 报告）。"""
    srt_w = equiv_tokens(srt_text)
    script_w = equiv_tokens(script_text)
    matcher = difflib.SequenceMatcher(None, srt_w, script_w)
    extra: List[str] = []
    missing: List[str] = []
    changed: List[Dict[str, str]] = []
    for op, i1, i2, j1, j2 in matcher.get_opcodes():
        if op == "equal":
            continue
        elif op == "delete":
            extra.extend(srt_w[i1:i2])
        elif op == "insert":
            missing.extend(script_w[j1:j2])
        elif op == "replace":
            changed.append({
                "srt": " ".join(srt_w[i1:i2]),
                "script": " ".join(script_w[j1:j2]),
            })
    similarity = int(round(fuzz.ratio(" ".join(srt_w), " ".join(script_w))))
    return {"similarity": similarity, "changed": changed, "extra": extra, "missing": missing}


# ============================================================================
# 主流程
# ============================================================================

def run_script_qa(
    srt_path: str,
    pdf_path: str,
    ok_threshold: int = 90,
    match_threshold: int = 60,  # 保留参数兼容旧 CLI，但新算法不直接使用
    report_missed: bool = True,
) -> Dict:
    """
    跑 SRT vs 剧本对比（v2：词级流式对齐）。

    Returns:
      {
        'issues':        [...],
        'script_count':  剧本对白总数,
        'srt_count':     SRT 字幕总数,
        'matched_count': 完全匹配的 SRT 条数,
      }
    """
    print(f"[1/4] 解析剧本 PDF: {pdf_path}")
    script_dialogues = parse_script(pdf_path)
    print(f"      共提取 {len(script_dialogues)} 条对白")

    if not script_dialogues:
        print("⚠️  没解析出任何对白！请用 --dump-script 看看 PDF 格式")
        return {"issues": [], "script_count": 0, "srt_count": 0, "matched_count": 0}

    print(f"[2/4] 加载 SRT: {srt_path}")
    subs = load_srt(srt_path)
    print(f"      共 {len(subs)} 条字幕")

    print(f"[3/4] 词级流式对齐 (SequenceMatcher)")
    alignment = align_word_streams(subs, script_dialogues)
    srt_stream = alignment["srt_stream"]
    script_stream = alignment["script_stream"]
    srt_word_status = alignment["srt_word_status"]
    srt_to_script = alignment["srt_to_script"]
    script_word_status = alignment["script_word_status"]
    print(
        f"      SRT 共 {len(srt_stream.words)} 词, "
        f"剧本共 {len(script_stream.words)} 词"
    )

    print(f"[4/4] 生成差异报告")
    issues: List[Dict] = []
    matched_count = 0

    # ====== 逐条 SRT 字幕分析 ======
    for sub_idx, sub in enumerate(subs):
        sw_start, sw_end = srt_stream.item_ranges[sub_idx]
        word_count = sw_end - sw_start
        if word_count == 0:
            continue  # SRT 这条没有词

        # 统计这条字幕里每个词的命运
        equal_count = sum(
            1 for k in range(sw_start, sw_end) if srt_word_status[k] == "equal"
        )
        replace_count = sum(
            1 for k in range(sw_start, sw_end) if srt_word_status[k] == "replace"
        )
        delete_count = sum(
            1 for k in range(sw_start, sw_end) if srt_word_status[k] == "delete"
        )

        # 这条字幕匹配上的剧本词位置（用 equal 锚点）
        anchored_script_idxs = [
            srt_to_script[k] for k in range(sw_start, sw_end)
            if srt_to_script[k] is not None
        ]

        # ---- 情况 1：所有词都精确匹配 → OK ----
        if equal_count == word_count:
            matched_count += 1
            continue

        # ---- 情况 2：完全没有匹配（全是 delete） → 加台词 ----
        if equal_count == 0 and replace_count == 0:
            issues.append({
                "type": "加台词",
                "srt_index": sub.index,
                "srt_text": sub.text.replace("\n", " "),
                "script_character": None,
                "script_text": None,
                "similarity": 0,
                "note": "整条字幕在剧本里找不到（可能即兴台词/翻译重写）",
            })
            continue

        # ---- 情况 3：有部分匹配或全部替换 → 改词/加词/漏词 ----
        # 找出"对应的剧本台词"：通过 anchor 词找最相关的剧本对白
        if anchored_script_idxs:
            # 用 anchor 的覆盖范围确定剧本词区间
            sj_min = min(anchored_script_idxs)
            sj_max = max(anchored_script_idxs)
        else:
            # 全是 replace（没有 anchor）：从 opcodes 找 replace 对应的剧本范围
            sj_min, sj_max = _find_replace_script_range(
                sw_start, sw_end, alignment["opcodes"]
            )

        if sj_min is None or sj_max is None:
            # 找不到对应剧本 → 当作加台词
            issues.append({
                "type": "加台词",
                "srt_index": sub.index,
                "srt_text": sub.text.replace("\n", " "),
                "script_character": None,
                "script_text": None,
                "similarity": 0,
                "note": "整条字幕在剧本里找不到（可能即兴台词）",
            })
            continue

        # 确定"主要对应"的剧本对白（按 anchor 多数派；没 anchor 就取范围中点）
        if anchored_script_idxs:
            dlg_counter: Dict[int, int] = {}
            for k in anchored_script_idxs:
                dlg_counter[script_stream.word_to_item[k]] = (
                    dlg_counter.get(script_stream.word_to_item[k], 0) + 1
                )
            script_dlg_idx = max(dlg_counter, key=dlg_counter.get)
        else:
            mid = (sj_min + sj_max) // 2
            script_dlg_idx = script_stream.word_to_item[mid]
        script_dlg = script_dialogues[script_dlg_idx]

        # 对应剧本词区间扩展到完整词（左右对齐到 anchor 端点）
        srt_text_str = " ".join(srt_stream.words[sw_start:sw_end])
        script_text_str = " ".join(script_stream.words[sj_min : sj_max + 1])
        diff = _diff_pair(srt_text_str, script_text_str)

        note_parts: List[str] = []
        if diff["changed"]:
            issue_type = "改词"
            for c in diff["changed"][:3]:
                note_parts.append(f"'{c['srt']}' → 剧本 '{c['script']}'")
        elif diff["missing"] and diff["extra"]:
            issue_type = "改词"
            note_parts.append(f"少说: {' '.join(diff['missing'][:5])}")
            note_parts.append(f"多说: {' '.join(diff['extra'][:5])}")
        elif diff["missing"]:
            issue_type = "漏词"
            note_parts.append(f"少说了: {' '.join(diff['missing'][:8])}")
        elif diff["extra"]:
            issue_type = "加词"
            note_parts.append(f"多说了: {' '.join(diff['extra'][:8])}")
        else:
            issue_type = "措辞差异"

        # 整体相似度足够高就跳过（说明只是断句不同）
        if diff["similarity"] >= ok_threshold and not diff["changed"]:
            matched_count += 1
            continue

        issues.append({
            "type": issue_type,
            "srt_index": sub.index,
            "srt_text": sub.text.replace("\n", " "),
            "script_character": script_dlg.character,
            "script_text": script_dlg.text,
            "similarity": diff["similarity"],
            "note": "; ".join(note_parts) if note_parts else "无明显差异",
        })

    # ====== 逐条剧本对白分析 → 忘台词 ======
    if report_missed:
        for dlg_idx, dlg in enumerate(script_dialogues):
            dw_start, dw_end = script_stream.item_ranges[dlg_idx]
            word_count = dw_end - dw_start
            if word_count < 3:
                continue  # 跳过太短的（如 "Yes." "OK."）容易误判
            equal_count = sum(
                1 for k in range(dw_start, dw_end)
                if script_word_status[k] == "equal"
            )
            coverage = equal_count / word_count if word_count else 0
            if coverage >= 0.3:
                continue  # 至少 30% 的词被对上，认为这条剧本台词在 SRT 里出现了
            issues.append({
                "type": "忘台词",
                "srt_index": None,
                "srt_text": None,
                "script_character": dlg.character,
                "script_text": dlg.text,
                "similarity": int(coverage * 100),
                "note": f"剧本里 {dlg.character} 这句话 SRT 里几乎没出现（覆盖 {int(coverage*100)}%）",
            })

    return {
        "issues": issues,
        "script_count": len(script_dialogues),
        "srt_count": len(subs),
        "matched_count": matched_count,
    }


def _find_replace_script_range(
    sw_start: int, sw_end: int, opcodes,
) -> Tuple[Optional[int], Optional[int]]:
    """对全是 replace 的 SRT 区间，找它对应的剧本词范围。"""
    sj_min = None
    sj_max = None
    for op, i1, i2, j1, j2 in opcodes:
        if op != "replace":
            continue
        if i2 <= sw_start or i1 >= sw_end:
            continue
        sj_min = j1 if sj_min is None else min(sj_min, j1)
        sj_max = j2 - 1 if sj_max is None else max(sj_max, j2 - 1)
    return sj_min, sj_max


# ============================================================================
# 3 方对比：SRT ↔ 音频(Whisper) ↔ 剧本
# ============================================================================

# 3 方对比的判定阈值
THREE_WAY_SAME = 80   # 相似度 ≥ 此值视为"一致"
THREE_WAY_DIFF = 55   # 相似度 < 此值视为"明显不同"
# 漏译检测：间隙音频里至少有几个词才报警（避免单个语气词误报）
GAP_MISSED_MIN_WORDS = 3
# 边界吸附：Whisper 词中心若距离某条 SRT 边界 ≤ 此值，吸附到该 SRT
# 原因：剪辑师常把 IN 点比演员开口稍晚一点点，导致第 1 个词的中心略早于 SRT.start
SNAP_TO_SUB_DISTANCE = 0.25
# 字幕出晚阈值：本条 SRT 末词的结束时间 > SRT.end + 此值 → 字幕过早消失
OUT_LATE_THRESHOLD = 0.25
# Premiere 帧率（23.976 = NTSC 电影流媒体标准）
DEFAULT_FPS = 23.976

# RMS 路线的"必修"门槛：偏差超过这个值才升到 high
RMS_IN_HIGH_THRESHOLD = 0.30   # 7 帧 @ 23.976
RMS_OUT_HIGH_THRESHOLD = 0.40  # 10 帧
# RMS + Whisper 双重佐证时，issue 才升到 high severity
# 单凭 RMS 一个证据 → medium
# 单凭 Whisper（旧逻辑） → medium


# ===== 时间码格式化（Pr 友好）=====

def seconds_to_pr_timecode(seconds: float, fps: float = DEFAULT_FPS) -> str:
    """
    秒数 → Premiere 风格时间码 HH:MM:SS:FF（NDF，23.976fps 用 0-23 帧显示）。
    
    Args:
        seconds: 绝对秒数（含 SRT 起始的 1 小时偏移，如果有的话）
        fps:     帧率，默认 23.976
    
    Returns:
        "HH:MM:SS:FF" 字符串
    """
    if seconds is None or seconds < 0:
        seconds = 0.0
    # 每秒显示的帧数（23.976 也是 24 帧显示，只是慢一点）
    fps_int = int(round(fps)) if fps > 0 else 24
    total_frames = int(round(seconds * fps))
    secs = total_frames // fps_int
    frames = total_frames % fps_int
    hours = secs // 3600
    minutes = (secs % 3600) // 60
    s = secs % 60
    return f"{hours:02d}:{minutes:02d}:{s:02d}:{frames:02d}"


def srt_time_to_pr_timecode(srt_time, fps: float = DEFAULT_FPS) -> str:
    """pysrt SubRipTime → HH:MM:SS:FF。"""
    from audio_qa import srt_time_to_seconds
    return seconds_to_pr_timecode(srt_time_to_seconds(srt_time), fps=fps)


def assign_audio_words_to_subs(
    audio_words, subs,
    snap_distance: float = SNAP_TO_SUB_DISTANCE,
) -> Tuple[List[List], List[List]]:
    """
    把每个 Whisper 词按"词中心时间"分派到一条 SRT 字幕（或两条字幕之间的间隙）。
    
    两阶段算法：
      1. 严格分派：词中心严格落在 SRT [start, end] 内才归该 SRT
      2. 边界吸附：落在 gap 中、但距离最近 SRT 边界 ≤ snap_distance 的词
         吸附到那条 SRT（避免因 IN/OUT 微小偏差造成的首尾词丢失）
    
    Args:
        audio_words:    已对齐到 SRT 坐标系的 Whisper 词列表
        subs:           pysrt 字幕列表
        snap_distance:  边界吸附最大距离（秒），默认 0.25s
    
    Returns:
        per_sub_words: List[List[Word]]
            长度 = len(subs)；第 i 项是分派给第 i 条 SRT 的词
        gap_words: List[List[Word]]
            长度 = len(subs) + 1；
            gap[0]    = 第 1 条 SRT 之前的词
            gap[i]    = 第 i-1 条和第 i 条 SRT 之间的词 (1 ≤ i ≤ len-1)
            gap[len]  = 最后一条 SRT 之后的词
    """
    from audio_qa import srt_time_to_seconds

    sub_ranges: List[Tuple[float, float]] = [
        (srt_time_to_seconds(s.start), srt_time_to_seconds(s.end)) for s in subs
    ]

    per_sub_words: List[List] = [[] for _ in subs]
    gap_words: List[List] = [[] for _ in range(len(subs) + 1)]

    # ---- 阶段 1: 严格分派 ----
    for word in audio_words:
        center = (word.start + word.end) / 2
        placed = False
        for i, (s_start, s_end) in enumerate(sub_ranges):
            if center < s_start:
                gap_words[i].append(word)
                placed = True
                break
            if center <= s_end:
                per_sub_words[i].append(word)
                placed = True
                break
        if not placed:
            gap_words[len(subs)].append(word)

    # ---- 阶段 2: 边界吸附 ----
    # gap_idx 含义：gap[gap_idx] 在 sub[gap_idx-1] 之后、sub[gap_idx] 之前
    for gap_idx in range(len(gap_words)):
        if not gap_words[gap_idx]:
            continue
        left_sub_idx = gap_idx - 1            # -1 表示开头 gap，无左侧
        right_sub_idx = gap_idx               # len(subs) 表示结尾 gap，无右侧
        remaining: List = []

        for word in gap_words[gap_idx]:
            center = (word.start + word.end) / 2
            d_left = None   # 词中心距左侧 SRT 结尾的距离（须为正）
            d_right = None  # 词中心距右侧 SRT 开头的距离（须为正）

            if 0 <= left_sub_idx < len(subs):
                d_left = center - sub_ranges[left_sub_idx][1]
                if d_left < 0 or d_left > snap_distance:
                    d_left = None
            if right_sub_idx < len(subs):
                d_right = sub_ranges[right_sub_idx][0] - center
                if d_right < 0 or d_right > snap_distance:
                    d_right = None

            if d_left is None and d_right is None:
                remaining.append(word)
                continue
            # 取距离最小的一侧
            if d_left is not None and (d_right is None or d_left <= d_right):
                per_sub_words[left_sub_idx].append(word)
            else:
                per_sub_words[right_sub_idx].append(word)

        gap_words[gap_idx] = remaining

    # 吸附后可能打乱顺序，按时间排序
    for words in per_sub_words:
        words.sort(key=lambda w: w.start)

    return per_sub_words, gap_words


def _words_to_text(words) -> str:
    """词列表 → 拼接字符串。"""
    return " ".join(w.text.strip() for w in words).strip()


# 常见英文感叹词/语气词；SRT 为这类短词时，Whisper 经常识别不到或听岔，
# 它们不是真正的"质检问题"，应该从误报里剔除。
INTERJECTIONS = {
    "oh", "no", "yes", "wow", "ow", "ouch", "hey", "hmm", "ugh", "ah", "eh",
    "um", "uh", "huh", "ha", "haha", "shit", "fuck", "damn", "god", "jesus",
    "christ", "well", "so", "what", "stop", "wait", "go", "now", "okay",
    "ok", "yeah", "yep", "nope", "nah", "alright", "please", "sorry", "thanks",
    "hello", "hi", "bye", "fine", "great", "really", "sure", "yep", "mmm",
    "mhm", "psst", "shh", "oof", "ouf", "ack", "yikes", "whoa", "phew",
}


def is_short_interjection(text: str) -> bool:
    """
    判断 SRT 是不是非言语的感叹词/语气词（如 Oh! No no no! Shit shit shit!）。
    
    标准：所有词都属于感叹词集合（含重复，比如 'No, no, no.'）。
    这类短词 Whisper 经常识别不到或听岔，不应视为"质检问题"。
    
    会过滤掉的例子：
        Oh!  No!  Ow!  No, no, no.  Oh shit.  Shit shit shit!  Yeah yeah.
    不会过滤掉的例子：
        Oh, look at this.   →  含 'look'，非感叹词
        Let me go!          →  含 'let'，非感叹词
        Stop the car!       →  含 'car'，非感叹词
    """
    if not text:
        return True
    tokens = word_tokens(text)
    if not tokens:
        return True
    return all(t.lower() in INTERJECTIONS for t in tokens)


def classify_three_way(srt_text: str, audio_text: str,
                       script_text: Optional[str]) -> Dict:
    """
    3 方对比的核心分类逻辑。
    
    Returns:
        {
          'category':     '字幕错听' / '演员改词字幕沿用' / '三方不符' /
                          '演员临场改词' / 'OK' / '无音频',
          'severity':     'high' / 'medium' / 'info' / 'warn' / 'ok',
          'sim_sa':       SRT ↔ Audio 相似度
          'sim_sp':       SRT ↔ Script 相似度
          'sim_ap':       Audio ↔ Script 相似度
        }
    """
    s = " ".join(equiv_tokens(srt_text))
    a = " ".join(equiv_tokens(audio_text)) if audio_text else ""
    p = " ".join(equiv_tokens(script_text)) if script_text else ""

    if not a:
        # 音频窗口内 Whisper 没识别到内容
        return {
            "category": "无音频", "severity": "warn",
            "sim_sa": 0, "sim_sp": int(fuzz.ratio(s, p)) if p else 0, "sim_ap": 0,
        }

    sim_sa = int(fuzz.ratio(s, a))
    sim_sp = int(fuzz.ratio(s, p)) if p else 0
    sim_ap = int(fuzz.ratio(a, p)) if p else 0

    if sim_sa >= THREE_WAY_SAME:
        # SRT 和音频一致：字幕忠实于演员的表演 ✓
        if not p:
            return {"category": "OK", "severity": "ok",
                    "sim_sa": sim_sa, "sim_sp": 0, "sim_ap": 0}
        if sim_sp >= THREE_WAY_SAME or sim_ap >= THREE_WAY_SAME:
            # 剧本也一致 → 完美
            return {"category": "OK", "severity": "ok",
                    "sim_sa": sim_sa, "sim_sp": sim_sp, "sim_ap": sim_ap}
        if sim_sp < THREE_WAY_DIFF and sim_ap < THREE_WAY_DIFF:
            # 剧本不一致，但 SRT 和音频对得上 → 演员临场改词
            return {"category": "演员临场改词", "severity": "info",
                    "sim_sa": sim_sa, "sim_sp": sim_sp, "sim_ap": sim_ap}
        # 中间地带
        return {"category": "OK", "severity": "ok",
                "sim_sa": sim_sa, "sim_sp": sim_sp, "sim_ap": sim_ap}

    # SRT 和音频不一致 → 可能有问题
    if p and sim_ap >= THREE_WAY_SAME:
        # 音频和剧本一致，但 SRT 不一致 → 字幕错了（最严重）
        return {"category": "字幕错听", "severity": "high",
                "sim_sa": sim_sa, "sim_sp": sim_sp, "sim_ap": sim_ap}
    if p and sim_sp >= THREE_WAY_SAME:
        # SRT 和剧本一致，但音频不一致 → 演员改了，字幕没跟上
        return {"category": "演员改词字幕沿用", "severity": "medium",
                "sim_sa": sim_sa, "sim_sp": sim_sp, "sim_ap": sim_ap}
    # 三方互不一致：可能是 Whisper 识别局限，降级到 medium
    # 严重度提升条件：有剧本对照 且 音频文本不太短（≥ SRT 的一半词数）
    s_tokens = len(word_tokens(srt_text))
    a_tokens = len(word_tokens(audio_text))
    if p and a_tokens >= max(3, s_tokens // 2):
        # 有剧本 且 音频识别相对完整 → 真不一致，建议复核
        severity = "high"
    else:
        # 无剧本对照 或 音频识别太短 → 很可能是 Whisper 识别局限
        severity = "medium"
    return {"category": "三方不符", "severity": severity,
            "sim_sa": sim_sa, "sim_sp": sim_sp, "sim_ap": sim_ap}


def _build_script_prompt(dialogues: List[ScriptDialogue], max_words: int = 60) -> str:
    """从剧本提取专有名词作为 Whisper 的 initial_prompt。

    包含：角色名 + 角色名（不重复，按出现频率排序，每个最多取 max_words 个）。
    人物名识别更准（"Nero" 不会被识别成 "Niro/Narrow"），是 ASR 准确率最大的杠杆。
    """
    from collections import Counter

    counter: Counter = Counter()
    for dlg in dialogues:
        char = (dlg.character or "").strip()
        if not char:
            continue
        # 过滤掉描述类（"NERO (V.O.)"→"NERO"；多人名"NERO/JOE"→ 拆开）
        for piece in re.split(r"[/\s\(\),]+", char):
            piece = piece.strip("(){}[]\"'`,. ")
            # 只保留以大写开头、≥3 字母的（避免 V.O. / O.S. 等标记）
            if len(piece) >= 3 and piece[0].isupper() and piece.isalpha():
                counter[piece.title()] += 1

    if not counter:
        return ""

    top = [name for name, _ in counter.most_common(max_words)]
    # 组成自然的句子上下文，给 Whisper 更多语义提示
    return (
        "The characters in this scene include "
        + ", ".join(top[:-1])
        + (" and " + top[-1] if len(top) > 1 else "")
        + "."
    )


def run_three_way_qa(
    srt_path: str,
    pdf_path: str,
    audio_path: str,
    model_size: str = "small",
    language: Optional[str] = None,
    use_script_prompt: bool = True,
    cache_dir: Optional[str] = None,
) -> Dict:
    """
    3 方对比质检的主流程。

    步骤：
      [1] 解析剧本 PDF
      [2] 读取 SRT
      [3] 转写音频（faster-whisper）—— 若 use_script_prompt=True，则把
          剧本里的角色名作为 initial_prompt 喂给 Whisper（显著提升人名识别）
      [4] 自动检测音频偏移（slate/leader），对齐时间坐标
      [5] 对 SRT/剧本做词级流式对齐（找到每条 SRT 对应的剧本台词）
      [6] 对每条 SRT 抽取同时段的 Whisper 文本，做 3 方对比并分类
    """
    # 延迟导入：只在 3 方模式才加载 faster-whisper
    from audio_qa import transcribe_audio_cached, auto_detect_offset, shift_words

    print(f"[1/6] 解析剧本 PDF: {pdf_path}")
    script_dialogues = parse_script(pdf_path)
    print(f"      共提取 {len(script_dialogues)} 条对白")

    print(f"[2/6] 加载 SRT: {srt_path}")
    subs = load_srt(srt_path)
    print(f"      共 {len(subs)} 条字幕")

    # 提取剧本专有名词作 ASR 提示词
    script_prompt = ""
    if use_script_prompt and script_dialogues:
        script_prompt = _build_script_prompt(script_dialogues)

    print(f"[3/6] 音频转写: {audio_path}")
    _kw = {"initial_prompt": script_prompt or None}
    if cache_dir:
        _kw["cache_dir"] = cache_dir
    _, audio_words = transcribe_audio_cached(
        audio_path, model_size=model_size, language=language, **_kw
    )
    print(f"      Whisper 共识别 {len(audio_words)} 个词")

    print(f"[4/6] 自动检测音频偏移")
    offset, confidence, _ = auto_detect_offset(subs, audio_words)
    if offset is None:
        print(f"      ⚠️  无法检测到稳定偏移，假设音频与 SRT 时码一致")
        offset = 0.0
    else:
        print(
            f"      🔍 音频偏移 {offset:+.2f}s "
            f"(可信度 {int(confidence*100)}%) 已对齐"
        )
    audio_words = shift_words(audio_words, offset)

    print(f"[5/6] 词级流式对齐 (SRT ↔ 剧本)")
    alignment = align_word_streams(subs, script_dialogues)
    srt_stream = alignment["srt_stream"]
    script_stream = alignment["script_stream"]
    srt_to_script = alignment["srt_to_script"]

    # 把每个 Whisper 词按"词中心时间"分派到一条 SRT 或两条 SRT 之间的间隙
    per_sub_audio_words, gap_audio_words = assign_audio_words_to_subs(
        audio_words, subs,
    )

    print(f"[6/6] 3 方对比 + 分类")
    from audio_qa import srt_time_to_seconds, seconds_to_frames

    issues: List[Dict] = []
    matched_count = 0

    for sub_idx, sub in enumerate(subs):
        sw_start, sw_end = srt_stream.item_ranges[sub_idx]
        if sw_start == sw_end:
            continue  # 空字幕

        # 找到这条 SRT 对应的剧本台词（用 anchor 多数派）
        anchored_script_idxs = [
            srt_to_script[k] for k in range(sw_start, sw_end)
            if srt_to_script[k] is not None
        ]
        script_dlg = None
        script_excerpt = None
        if anchored_script_idxs:
            dlg_counter: Dict[int, int] = {}
            for k in anchored_script_idxs:
                dlg_idx = script_stream.word_to_item[k]
                dlg_counter[dlg_idx] = dlg_counter.get(dlg_idx, 0) + 1
            script_dlg_idx = max(dlg_counter, key=dlg_counter.get)
            script_dlg = script_dialogues[script_dlg_idx]
            sj_min = min(anchored_script_idxs)
            sj_max = max(anchored_script_idxs)
            script_excerpt = " ".join(
                script_stream.words[sj_min : sj_max + 1]
            )

        # 本条 SRT 专属的音频文本（用词中心分派，不会被邻居字幕污染）
        words_in_sub = per_sub_audio_words[sub_idx]
        audio_text = _words_to_text(words_in_sub)

        # SRT 时间码 + Pr 时间码（每条 issue 都用得到）
        sub_start_sec = srt_time_to_seconds(sub.start)
        sub_end_sec = srt_time_to_seconds(sub.end)
        pr_in = seconds_to_pr_timecode(sub_start_sec)
        pr_out = seconds_to_pr_timecode(sub_end_sec)

        # ========== 字幕出晚检测（OUT 点过早，演员还在说话） ==========
        # 关键：不依赖 snap 后的归属。直接看是否有"真正属于本条"的 Whisper 词
        # 跨越了 sub.end。"真正属于"= 该词与 sub 区间重叠 ≥ 50% 的词时长。
        sub_duration = max(0.001, sub_end_sec - sub_start_sec)
        late_word = None
        max_delta = 0.0
        for w in audio_words:
            # 必须有跨越 sub.end 的迹象
            if w.end <= sub_end_sec + OUT_LATE_THRESHOLD:
                continue
            # 词起点须在本条范围内（含小容差）
            if not (sub_start_sec - 0.1 <= w.start < sub_end_sec):
                continue
            # 词的归属判定：与本条 SRT 的时间重叠 ≥ 50% 词长
            word_dur = max(0.001, w.end - w.start)
            overlap = max(0.0, min(w.end, sub_end_sec) - max(w.start, sub_start_sec))
            if overlap / word_dur < 0.5:
                continue
            delta = w.end - sub_end_sec
            if delta > max_delta:
                max_delta = delta
                late_word = w

        if late_word is not None:
            frame_shift = seconds_to_frames(max_delta, fps=DEFAULT_FPS)
            late_word_text = late_word.text.strip()
            issues.append({
                "type": "字幕出晚",
                "severity": "medium",
                "srt_index": sub.index,
                "srt_text": sub.text.replace("\n", " "),
                "audio_text": audio_text or "(无)",
                "script_character": script_dlg.character if script_dlg else "-",
                "script_text": script_dlg.text if script_dlg else "-",
                "sim_sa": 0, "sim_sp": 0, "sim_ap": 0,
                "note": (
                    f"出点后移约 {frame_shift} 帧（+{max_delta:.2f}s）\n"
                    f"Whisper 佐证 · 演员仍在说『{late_word_text}』"
                ),
                "pr_in": pr_in,
                "pr_out": pr_out,
                "delta_sec": round(max_delta, 3),
                "frame_shift": frame_shift,
            })
            # 注意：不 continue，继续做 3 方文本分类（同一条字幕可能既出晚又错听）

        # 3 方分类
        classification = classify_three_way(
            sub.text, audio_text,
            script_excerpt or (script_dlg.text if script_dlg else None),
        )

        if classification["category"] == "OK":
            matched_count += 1
            continue

        # 短感叹词过滤：Oh! No! Ow! 这类非言语 SRT，
        # 不应该被 Whisper 识别困难/边界误差等噪音污染报告
        if is_short_interjection(sub.text) and classification["category"] in (
            "无音频", "三方不符", "演员改词字幕沿用",
        ):
            matched_count += 1   # 当作"已对齐"算到健康度里
            continue

        # 生成具体的差异说明
        note_parts: List[str] = []
        if classification["category"] == "字幕错听":
            diff_sa = _diff_pair(sub.text, audio_text)
            for c in diff_sa["changed"][:3]:
                note_parts.append(f"字幕『{c['srt']}』音频却是『{c['script']}』")
            if diff_sa["missing"]:
                note_parts.append(f"漏译: {' '.join(diff_sa['missing'][:5])}")
            if diff_sa["extra"]:
                note_parts.append(f"多译: {' '.join(diff_sa['extra'][:5])}")
        elif classification["category"] == "演员改词字幕沿用":
            note_parts.append("字幕跟随剧本，但演员实际改了台词")
        elif classification["category"] == "演员临场改词":
            note_parts.append("演员临场改词，字幕已忠实记录（一般无问题）")
        elif classification["category"] == "三方不符":
            note_parts.append("SRT/音频/剧本三方都不同，建议人工复核")
        elif classification["category"] == "无音频":
            note_parts.append("该时段 Whisper 未识别到有效语音")

        # 附加剧本原文+页码（评审反馈点 2+5）
        if script_dlg and script_dlg.text:
            scr_excerpt = script_dlg.text.replace("\n", " ").strip()
            if len(scr_excerpt) > 100:
                scr_excerpt = scr_excerpt[:97] + "…"
            page_tag = f"(P.{script_dlg.page})" if getattr(script_dlg, "page", 0) else ""
            note_parts.append(
                f"剧本{page_tag}｜{script_dlg.character or '?'}: {scr_excerpt}"
            )

        # 把"剧本原文"这条单独用换行分隔，让 PDF 渲染为下方小字
        if note_parts:
            note_str = note_parts[0]
            if len(note_parts) > 1:
                note_str = note_parts[0] + "\n" + "\n".join(note_parts[1:])
        else:
            note_str = ""

        issues.append({
            "type": classification["category"],
            "severity": classification["severity"],
            "srt_index": sub.index,
            "srt_text": sub.text.replace("\n", " "),
            "audio_text": audio_text or "(无)",
            "script_character": script_dlg.character if script_dlg else "-",
            "script_text": script_dlg.text if script_dlg else "-",
            "script_page": getattr(script_dlg, "page", 0) if script_dlg else 0,
            "script_excerpt": (
                (script_dlg.text or "").replace("\n", " ").strip()
                if script_dlg else ""
            ),
            "sim_sa": classification["sim_sa"],
            "sim_sp": classification["sim_sp"],
            "sim_ap": classification["sim_ap"],
            "note": note_str,
            "pr_in": pr_in,
            "pr_out": pr_out,
        })

    # ========== 字幕间隙漏译检测 ==========
    # gap_audio_words[i] 是第 i-1 条和第 i 条 SRT 之间的音频词
    # 若 gap 里有 ≥3 个词，说明这段时间演员在说话但没字幕 → 漏译
    for i, gap_ws in enumerate(gap_audio_words):
        if len(gap_ws) < GAP_MISSED_MIN_WORDS:
            continue
        if i == 0:
            position = "开头"
            ctx_after = subs[0].index
            ctx_before = None
        elif i == len(subs):
            position = "结尾"
            ctx_before = subs[-1].index
            ctx_after = None
        else:
            position = f"#{subs[i-1].index} 和 #{subs[i].index} 之间"
            ctx_before = subs[i - 1].index
            ctx_after = subs[i].index
        gap_text = _words_to_text(gap_ws)
        gap_start = gap_ws[0].start
        gap_end = gap_ws[-1].end
        issues.append({
            "type": "字幕漏译",
            "severity": "high",
            "srt_index": None,
            "srt_text": f"[间隙: {position}]",
            "audio_text": gap_text,
            "script_character": "-",
            "script_text": "-",
            "sim_sa": 0, "sim_sp": 0, "sim_ap": 0,
            "note": (
                f"音频在此区间有 {len(gap_ws)} 个词但没有对应字幕"
            ),
            "gap_position": position,
            "ctx_before": ctx_before,
            "ctx_after": ctx_after,
            "pr_in": seconds_to_pr_timecode(gap_start),
            "pr_out": seconds_to_pr_timecode(gap_end),
            "_gap_audio_start": gap_start,
            "_gap_audio_end": gap_end,
        })

    return {
        "mode": "3way",
        "issues": issues,
        "script_count": len(script_dialogues),
        "srt_count": len(subs),
        "matched_count": matched_count,
        "audio_offset": offset,
        "_subs": subs,
        "_audio_path": audio_path,
        "_audio_words_shifted": audio_words,
        # 供文本层质检（text_proofread）使用的对齐结果
        "_script_dialogues": script_dialogues,
        "_srt_stream": srt_stream,
        "_script_stream": script_stream,
        "_srt_to_script": srt_to_script,
    }


# ============================================================================
# RMS 交叉验证：在 3 方分析结果上叠加纯音频能量的 IN/OUT/gap 证据
# ============================================================================

def apply_rms_timing_checks(result: Dict, verbose: bool = True) -> Dict:
    """
    在 run_three_way_qa 的结果上叠加 RMS 路线的发现：
      - 对每条 SRT 用 ±0.3s 上升事件法检测 IN 偏差
      - 对每条 SRT 用下降事件法检测 OUT 偏差
      - 对已发现的"字幕漏译"做 RMS gap voice activity 二次验证（cross-check）

    新增 issue 类型：
      - "时间码出早"  (IN 字幕在演员开口前 >0.15s 出现)
      - "时间码出晚"  (IN 字幕晚于演员开口 >0.15s)
      - "字幕出晚_R" (OUT 字幕过早消失，RMS 证据)
      - "字幕出早_R" (OUT 字幕拖延，RMS 证据)

    既有的 Whisper 路线 "字幕出晚"/"字幕漏译" 不会被覆盖，
    而是与 RMS 结果合并：两条证据都命中 → severity 升级。
    """
    from audio_rms import AudioRMSAnalyzer
    from audio_qa import srt_time_to_seconds, seconds_to_frames

    subs = result.get("_subs")
    audio_path = result.get("_audio_path")
    audio_words_all = result.get("_audio_words_shifted") or []
    if subs is None or audio_path is None:
        if verbose:
            print("⚠️  跳过 RMS 交叉验证（缺少 subs/audio_path）")
        return result

    # SRT 时间 → 音频时间 的换算偏移。
    # shift_words 用法：srt_time = audio_time - offset → audio_time = srt_time + offset
    audio_offset = result.get("audio_offset", 0.0)

    def _whisper_in_offset(sub_start: float) -> Optional[float]:
        """返回 Whisper 在 SRT 入点附近见到的第一个词的偏差（SRT 坐标）。"""
        cand = [w for w in audio_words_all
                if w.start >= sub_start - 0.5 and w.start <= sub_start + 0.7]
        if not cand:
            return None
        first = min(cand, key=lambda w: w.start)
        return first.start - sub_start

    def _whisper_out_offset(sub_start: float, sub_end: float) -> Optional[float]:
        """
        返回"真正属于本 SRT"的最后一个 Whisper 词相对 sub_end 的偏差。

        "真正属于" = 词的起点在 [sub_start, sub_end] 内（即词在本 SRT 时段内开口）。
        排除下一条 SRT 的开头词污染本条 OUT 判定。
        """
        cand = [w for w in audio_words_all
                if w.start >= sub_start - 0.1 and w.start <= sub_end]
        if not cand:
            return None
        last = max(cand, key=lambda w: w.end)
        return last.end - sub_end

    if verbose:
        print(f"[RMS] 启动音频能量交叉验证（SRT→音频偏移 {audio_offset:+.2f}s）…")
    analyzer = AudioRMSAnalyzer(audio_path, verbose=verbose)

    issues: List[Dict] = list(result["issues"])
    whisper_out_late_indexes = {
        it["srt_index"] for it in issues
        if it.get("type") == "字幕出晚" and it.get("srt_index") is not None
    }
    # 漏译的 gap 区间 —— 注意：这里的 gap_start/end 来自 Whisper 词时间（已对齐到 SRT 坐标）
    # 转回音频坐标传给 RMS
    whisper_gap_intervals = [
        (it["_gap_audio_start"] + audio_offset,
         it["_gap_audio_end"] + audio_offset,
         it)
        for it in issues if it.get("type") == "字幕漏译"
        and "_gap_audio_start" in it
    ]

    rms_in_issues = 0
    rms_out_issues = 0
    rms_gap_confirmed = 0
    rms_gap_rejected = 0

    for sub in subs:
        in_sec_srt = srt_time_to_seconds(sub.start)
        out_sec_srt = srt_time_to_seconds(sub.end)
        if in_sec_srt < 0:
            continue
        # 转到音频坐标
        in_sec = in_sec_srt + audio_offset
        out_sec = out_sec_srt + audio_offset
        if in_sec < 0 or out_sec > analyzer.info.duration_sec:
            continue

        pr_in = seconds_to_pr_timecode(in_sec_srt)
        pr_out = seconds_to_pr_timecode(out_sec_srt)

        # ---- IN 偏差 ----
        r_in = analyzer.detect_in_offset(in_sec)
        if r_in and r_in.get("verdict") in ("srt_early", "srt_late"):
            offset = r_in["offset_sec"]
            abs_offset = abs(offset)
            frame_shift = seconds_to_frames(abs_offset, fps=DEFAULT_FPS)

            # ★ Whisper 同向交叉验证：必须 Whisper 也指向同一方向且差距 ≥ 0.15s
            # 双重门槛：仅当 |RMS_offset| ≥ 0.20 且 |Whisper_offset| ≥ 0.15 才报警
            whisper_off = _whisper_in_offset(in_sec_srt)
            if whisper_off is None:
                pass  # Whisper 不知道 → 不报
            elif (offset > 0 and whisper_off < 0.15) or \
                 (offset < 0 and whisper_off > -0.15):
                pass  # 方向不一致或 Whisper 偏差太小 → 不报
            else:
                # 两方一致才报警
                if r_in["verdict"] == "srt_early":
                    typ = "时间码出早"
                    note = (
                        f"入点后移约 {frame_shift} 帧（+{abs_offset:.2f}s）\n"
                        f"双重佐证 · 字幕早于语音（Whisper 首词偏 {whisper_off:+.2f}s）"
                    )
                else:
                    typ = "时间码出晚"
                    note = (
                        f"入点前移约 {frame_shift} 帧（-{abs_offset:.2f}s）\n"
                        f"双重佐证 · 字幕晚于语音（Whisper 首词偏 {whisper_off:+.2f}s）"
                    )

                severity = "high" if abs_offset >= RMS_IN_HIGH_THRESHOLD else "medium"

                issues.append({
                    "type": typ,
                    "severity": severity,
                    "srt_index": sub.index,
                    "srt_text": sub.text.replace("\n", " "),
                    "audio_text": "-",
                    "script_character": "-",
                    "script_text": "-",
                    "sim_sa": 0, "sim_sp": 0, "sim_ap": 0,
                    "note": note,
                    "pr_in": pr_in,
                    "pr_out": pr_out,
                    "delta_sec": round(offset, 3),
                    "frame_shift": frame_shift,
                    "whisper_delta_sec": round(whisper_off, 3),
                    "_rms_evidence": True,
                })
                rms_in_issues += 1

        # ---- OUT 偏差 ----
        r_out = analyzer.detect_out_anomaly(in_sec, out_sec)
        if r_out and r_out.get("verdict") in ("out_early", "out_late"):
            delta = r_out["delta_sec"]
            abs_delta = abs(delta)
            frame_shift = seconds_to_frames(abs_delta, fps=DEFAULT_FPS)

            # ★ Whisper 同向交叉验证（OUT 用更严格的门槛）
            # OUT 太敏感，需要 Whisper 强证据：方向一致 且 偏差 ≥ 0.20s
            # 同时 RMS 偏差 ≥ 0.30s 才认为是"明显"问题
            if abs_delta < 0.30:
                continue
            whisper_off = _whisper_out_offset(in_sec_srt, out_sec_srt)
            keep = False
            if whisper_off is not None:
                if r_out["verdict"] == "out_early" and whisper_off >= 0.20:
                    keep = True
                elif r_out["verdict"] == "out_late" and whisper_off <= -0.20:
                    keep = True

            if not keep:
                pass  # 单凭 RMS 不够稳，跳过
            else:
                if r_out["verdict"] == "out_early":
                    typ = "字幕出晚_R"
                    note = (
                        f"出点后移约 {frame_shift} 帧（+{abs_delta:.2f}s）\n"
                        f"双重佐证 · 演员仍在说话"
                    )
                    severity = "high" if abs_delta >= 0.40 else "medium"
                else:
                    typ = "字幕出早_R"
                    note = (
                        f"出点前移约 {frame_shift} 帧（-{abs_delta:.2f}s）\n"
                        f"双重佐证 · 演员已停说话"
                    )
                    severity = "medium"  # OUT 拖延一般不致命

                issues.append({
                    "type": typ,
                    "severity": severity,
                    "srt_index": sub.index,
                    "srt_text": sub.text.replace("\n", " "),
                    "audio_text": "-",
                    "script_character": "-",
                    "script_text": "-",
                    "sim_sa": 0, "sim_sp": 0, "sim_ap": 0,
                    "note": note,
                    "pr_in": pr_in,
                    "pr_out": pr_out,
                    "delta_sec": round(delta, 3),
                    "frame_shift": frame_shift,
                    "whisper_delta_sec": round(whisper_off, 3),
                    "_rms_evidence": True,
                })
                rms_out_issues += 1

    # ---- 已有"字幕漏译" gap 的 RMS 二次验证 ----
    for gap_start, gap_end, gap_issue in whisper_gap_intervals:
        rms_check = analyzer.gap_voice_activity(gap_start, gap_end)
        if rms_check.get("has_voice"):
            gap_issue["severity"] = "high"
            gap_issue["note"] += (
                f"（RMS 同样确认：间隙内 "
                f"{int(rms_check['voiced_ratio']*100)}% 帧有人声活动）"
            )
            rms_gap_confirmed += 1
        else:
            # RMS 不同意：降级到 medium，避免误报
            gap_issue["severity"] = "medium"
            gap_issue["note"] += (
                f"（RMS 不同意：间隙内仅 "
                f"{int(rms_check.get('voiced_ratio', 0)*100)}% 帧有人声，"
                f"可能 Whisper 在嘈杂背景里"
                f"幻听）"
            )
            rms_gap_rejected += 1

    if verbose:
        print(
            f"[RMS] 新增 IN 偏差 {rms_in_issues} 条 + OUT 偏差 {rms_out_issues} 条；"
            f"漏译交叉验证：确认 {rms_gap_confirmed} 条 / 降级 {rms_gap_rejected} 条"
        )

    result["issues"] = issues
    result["_rms_stats"] = {
        "in_issues": rms_in_issues,
        "out_issues": rms_out_issues,
        "gap_confirmed": rms_gap_confirmed,
        "gap_rejected": rms_gap_rejected,
    }
    return result


# ============================================================================
# 报告输出
# ============================================================================

def _print_report(result: Dict, limit_per_type: int = 25) -> None:
    """统一报告打印；自动识别 2 方/3 方模式并选择合适的表格。"""
    if result.get("mode") == "3way":
        _print_three_way_report(result, limit_per_type)
        return
    _print_text_only_report(result, limit_per_type)


def _print_text_only_report(result: Dict, limit_per_type: int = 25) -> None:
    """文本对比模式（SRT ↔ 剧本）报告。"""
    from rich.console import Console
    from rich.table import Table

    console = Console()
    issues = result["issues"]
    console.print()
    console.print(f"[bold cyan]文本对比质检 (SRT ↔ 剧本)[/bold cyan]")
    console.print(
        f"剧本对白 [yellow]{result['script_count']}[/yellow] 条 | "
        f"SRT 字幕 [yellow]{result['srt_count']}[/yellow] 条 | "
        f"高相似匹配 [green]{result['matched_count']}[/green] 条"
    )
    console.print(f"共发现 [bold red]{len(issues)}[/bold red] 处可疑问题\n")

    if not issues:
        console.print("[green]✓ SRT 与剧本基本一致[/green]")
        return

    by_type: Dict[str, List[Dict]] = {}
    type_order = ["改词", "加词", "漏词", "措辞差异", "加台词", "忘台词"]
    for it in issues:
        by_type.setdefault(it["type"], []).append(it)

    for typ in type_order:
        if typ not in by_type:
            continue
        items = by_type[typ]
        total = len(items)
        shown = min(total, limit_per_type)

        console.print(
            f"\n[bold yellow]== {typ} ({total} 条"
            f"{'，仅显示前 ' + str(shown) if total > limit_per_type else ''}) ==[/bold yellow]"
        )
        table = Table(show_lines=True, expand=True, header_style="bold magenta")
        table.add_column("SRT#", style="cyan", no_wrap=True, width=5)
        table.add_column("SRT 字幕", overflow="fold", ratio=3)
        table.add_column("角色", style="magenta", no_wrap=True, width=10)
        table.add_column("剧本台词", overflow="fold", ratio=3)
        table.add_column("相似", justify="right", no_wrap=True, width=5)
        table.add_column("说明", overflow="fold", ratio=3)

        for it in items[:limit_per_type]:
            table.add_row(
                str(it["srt_index"]) if it["srt_index"] else "-",
                (it["srt_text"] or "-")[:200],
                it["script_character"] or "-",
                (it["script_text"] or "-")[:200],
                f"{it['similarity']}%" if it["similarity"] else "-",
                it["note"],
            )
        console.print(table)


def _print_three_way_report(result: Dict, limit_per_type: int = 25) -> None:
    """3 方对比模式（SRT ↔ 音频 ↔ 剧本）报告。"""
    from rich.console import Console
    from rich.table import Table

    console = Console()
    issues = result["issues"]
    console.print()
    console.print(f"[bold cyan]3 方对比质检 (SRT ↔ 音频 ↔ 剧本)[/bold cyan]")
    console.print(
        f"剧本对白 [yellow]{result['script_count']}[/yellow] 条 | "
        f"SRT 字幕 [yellow]{result['srt_count']}[/yellow] 条 | "
        f"完全一致 [green]{result['matched_count']}[/green] 条 | "
        f"音频偏移 [magenta]{result.get('audio_offset', 0):+.2f}s[/magenta]"
    )
    console.print(f"共发现 [bold red]{len(issues)}[/bold red] 处可疑问题\n")

    if not issues:
        console.print("[green]✓ 字幕完美：与音频和剧本三方一致[/green]")
        return

    # 按严重度优先排序：high → medium → info → warn
    severity_meta = {
        "字幕错听":        ("🔴 字幕错听/错译",          "red",     "high"),
        "字幕漏译":        ("🔴 字幕漏译（间隙有声）",   "red",     "high"),
        "字幕出晚":        ("🟠 字幕出晚（OUT 点过早）", "yellow",  "medium"),
        "三方不符":        ("🟠 三方不符（需复核）",     "yellow",  "high"),
        "演员改词字幕沿用": ("🟡 演员改词但字幕沿用剧本",  "yellow",  "medium"),
        "演员临场改词":     ("ℹ️  演员临场改词（字幕忠实）", "blue",   "info"),
        "无音频":          ("⚠️  无音频佐证",           "white",   "warn"),
    }
    type_order = ["字幕错听", "字幕漏译", "字幕出晚", "三方不符",
                  "演员改词字幕沿用", "演员临场改词", "无音频"]

    by_type: Dict[str, List[Dict]] = {}
    for it in issues:
        by_type.setdefault(it["type"], []).append(it)

    for typ in type_order:
        if typ not in by_type:
            continue
        items = by_type[typ]
        total = len(items)
        shown = min(total, limit_per_type)
        label, color, _ = severity_meta.get(typ, (typ, "white", "info"))

        console.print(
            f"\n[bold {color}]== {label} ({total} 条"
            f"{'，仅显示前 ' + str(shown) if total > limit_per_type else ''}) ==[/bold {color}]"
        )
        table = Table(show_lines=True, expand=True, header_style="bold magenta")
        table.add_column("#", style="cyan", no_wrap=True, width=4)
        table.add_column("SRT 字幕", overflow="fold", ratio=3)
        table.add_column("音频实际", overflow="fold", ratio=3, style="green")
        table.add_column("剧本", overflow="fold", ratio=3, style="dim")
        table.add_column("S↔A", justify="right", no_wrap=True, width=5)
        table.add_column("A↔P", justify="right", no_wrap=True, width=5)
        table.add_column("说明", overflow="fold", ratio=3)

        for it in items[:limit_per_type]:
            # 字幕漏译没有 srt_index，用 gap_position 代替
            idx_display = (
                str(it["srt_index"]) if it.get("srt_index") else
                (it.get("gap_position", "-")[:10] if typ == "字幕漏译" else "-")
            )
            table.add_row(
                idx_display,
                (it["srt_text"] or "-")[:200],
                (it["audio_text"] or "-")[:200],
                (it["script_text"] or "-")[:120],
                f"{it.get('sim_sa', 0)}%",
                f"{it.get('sim_ap', 0)}%",
                it["note"],
            )
        console.print(table)

    # 友情提醒
    console.print()
    console.print(
        "[dim]说明: S↔A = SRT 与音频相似度（>80% 表示字幕忠实于演员的表演），"
        "A↔P = 音频与剧本相似度（>80% 表示演员忠实于剧本）[/dim]"
    )

    # ========= 末尾摘要面板（必修 / 建议修 / 信息）=========
    sev_buckets: Dict[str, int] = {"high": 0, "medium": 0, "info": 0, "warn": 0}
    for it in issues:
        sev_buckets[it.get("severity", "info")] = sev_buckets.get(
            it.get("severity", "info"), 0,
        ) + 1
    health = 0
    if result["srt_count"] > 0:
        health = int(round(result["matched_count"] / result["srt_count"] * 100))

    console.print()
    console.print(f"[bold]━━━ 整体健康度 ━━━[/bold]")
    console.print(
        f"字幕健康度 [bold green]{health}%[/bold green] "
        f"(完全干净 {result['matched_count']}/{result['srt_count']})"
    )
    if sev_buckets["high"] > 0:
        console.print(
            f"[bold red]🔴 必修: {sev_buckets['high']} 处[/bold red]"
            f"（字幕错听/漏译/三方不符）"
        )
    if sev_buckets["medium"] > 0:
        console.print(
            f"[yellow]🟡 建议修: {sev_buckets['medium']} 处[/yellow]"
            f"（字幕出晚 / 演员改词字幕沿用）"
        )
    if sev_buckets["info"] > 0:
        console.print(
            f"[blue]ℹ️  信息: {sev_buckets['info']} 处[/blue]"
            f"（演员临场改词，字幕已忠实）"
        )
    if sev_buckets["warn"] > 0:
        console.print(
            f"[dim]⚠️  提示: {sev_buckets['warn']} 处[/dim]"
            f"（无音频佐证，多为耳光/吼叫等非言语声）"
        )
    if sev_buckets["high"] == 0:
        console.print(f"[bold green]✓ 没有必修问题，可以放心交付[/bold green]")


def _print_classified_report(result: Dict, limit_per_type: int = 50) -> None:
    """
    医院体检报告样式的字幕质检报告：

      第 1 部分  基本信息（文件、帧率、音频偏移）
      第 2 部分  总体健康度（评分 + 严重度计数）
      第 3 部分  🔴 第一急诊（必修速览，跨科室合并按时间排序）
      第 4 部分  【科室一：文本科】拼写 / 语法 / 字符级不符 / 标点
      第 5 部分  【科室二：音频对照科】字幕错听 / 漏字幕 / 演员改词 / 三方不符
      第 6 部分  【科室三：时间码科】IN 出早出晚 / OUT 出早出晚
      第 7 部分  📋 综合诊断（同一 SRT 跨科室都有问题的"重症患者"清单）
      第 8 部分  附录：无音频佐证
      第 9 部分  医嘱：建议处理顺序

    设计哲学：工具是侦探，给线索；不当法官，不下判决。
    """
    from rich.console import Console
    from rich.table import Table
    from rich.panel import Panel
    from rich.text import Text

    console = Console()
    issues = result["issues"]

    # ============ 第 1 部分：报告头 + 项目信息 ============
    console.print()
    console.print("[bold cyan]"
                  "═══════════════════════════════════════════════════════════"
                  "[/bold cyan]")
    console.print("[bold cyan]"
                  "          🎬 SRT 字幕 QC 质检报告"
                  "[/bold cyan]")
    console.print("[bold cyan]          Subtitle Quality Check Report"
                  "[/bold cyan]")
    console.print("[bold cyan]"
                  "═══════════════════════════════════════════════════════════"
                  "[/bold cyan]")

    info_table = Table(show_header=False, box=None, padding=(0, 1))
    info_table.add_column(style="dim", no_wrap=True)
    info_table.add_column()
    info_table.add_row("剧本对白:", f"[yellow]{result['script_count']}[/yellow] 条")
    info_table.add_row("SRT 字幕:", f"[yellow]{result['srt_count']}[/yellow] 条")
    info_table.add_row("无问题字幕:", f"[green]{result['matched_count']}[/green] 条")
    info_table.add_row("音频对齐:",
                       f"[magenta]{result.get('audio_offset', 0):+.2f}s[/magenta] "
                       "(自动识别片头 slate + 集数标记)")
    if "_rms_stats" in result:
        s = result["_rms_stats"]
        info_table.add_row(
            "RMS 能量验证:",
            f"新增 IN {s['in_issues']} + OUT {s['out_issues']} 偏差; "
            f"漏译确认 {s['gap_confirmed']} / 降级 {s['gap_rejected']}",
        )
    console.print(info_table)
    console.print()

    if not issues:
        console.print("[bold green]✓ 字幕通过所有检查，无可疑点[/bold green]")
        return

    # ============ 第 2 部分：总体健康度 ============
    sev_buckets = {"high": 0, "medium": 0, "info": 0, "warn": 0}
    for it in issues:
        sev_buckets[it.get("severity", "info")] = sev_buckets.get(
            it.get("severity", "info"), 0) + 1
    health = 0
    if result["srt_count"] > 0:
        health = int(round(result["matched_count"] / result["srt_count"] * 100))

    # 评分等级
    if health >= 90:
        grade, grade_color = "A·优秀", "green"
    elif health >= 75:
        grade, grade_color = "B·良好", "green"
    elif health >= 60:
        grade, grade_color = "C·一般", "yellow"
    elif health >= 40:
        grade, grade_color = "D·需要修改", "yellow"
    else:
        grade, grade_color = "E·急需修改", "red"

    # 进度条样式
    filled = int(health / 2.5)   # 0~40 块
    bar = "█" * filled + "░" * (40 - filled)

    console.print("[bold]━━ 总体评级 ━━[/bold]")
    console.print(
        f"  [{grade_color}]{bar}[/{grade_color}]  "
        f"[bold {grade_color}]{health}%[/bold {grade_color}]  "
        f"[bold {grade_color}]{grade}[/bold {grade_color}]"
        f"  [dim](无问题字幕占比)[/dim]"
    )

    sev_table = Table(show_header=False, box=None, padding=(0, 2))
    sev_table.add_column()
    sev_table.add_column(justify="right")
    sev_table.add_column()
    sev_table.add_row(
        "[bold red]🔴 优先修正[/bold red]",
        f"[bold red]{sev_buckets['high']}[/bold red] 处",
        "多源证据交叉验证（必改，准确率高）",
    )
    sev_table.add_row(
        "[yellow]🟡 待复核[/yellow]",
        f"[yellow]{sev_buckets['medium']}[/yellow] 处",
        "单源证据（建议人工复核后决定）",
    )
    sev_table.add_row(
        "[blue]ℹ️  备注信息[/blue]",
        f"[blue]{sev_buckets['info']}[/blue] 处",
        "演员临场改词，字幕已忠实记录（参考用）",
    )
    sev_table.add_row(
        "[dim]⚠️  低置信[/dim]",
        f"[dim]{sev_buckets['warn']}[/dim] 处",
        "无音频佐证，多为非言语声（一般可忽略）",
    )
    console.print(sev_table)
    console.print()

    if not issues:
        console.print("[green]✓ 字幕通过所有检查[/green]")
        return

    # ============ 第 3 部分：第一急诊（必修速览）============
    type_short = {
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
        "F类_断句残留": "F·断句",
    }

    top_issues = [it for it in issues if it.get("severity") == "high"]
    top_issues.sort(key=lambda x: x.get("pr_in", ""))
    if top_issues:
        console.print(
            "[bold red]━━ 🔴 优先修正清单 "
            f"({len(top_issues)} 处，按时间码排序) ━━[/bold red]"
        )
        console.print(
            "[dim]→ 多源证据交叉验证的字幕问题，建议先把这些处理掉。[/dim]"
        )
        top_table = Table(show_lines=False, expand=True,
                          header_style="bold red", padding=(0, 1))
        top_table.add_column("PR 时间码", style="cyan", no_wrap=True, width=14)
        top_table.add_column("SRT#", justify="right", no_wrap=True, width=5)
        top_table.add_column("环节", no_wrap=True, width=12)
        top_table.add_column("SRT 字幕", overflow="fold", ratio=2)
        top_table.add_column("修改建议", overflow="fold", ratio=2)

        for it in top_issues[:30]:
            tshort = type_short.get(it["type"], it["type"])
            note = it.get("note", "")
            # 第一行=主建议；这是新格式（如 "出点后移约 10 帧（+0.41s）"）
            # 兼容旧格式：尝试抽取『建议』段
            hint = note.split("\n", 1)[0].strip()[:60]
            if not hint and ";" in note:
                seg = [p for p in note.split(";") if "建议" in p]
                hint = seg[0].strip()[:60] if seg else note.split(";")[0][:60]
            top_table.add_row(
                it.get("pr_in", "—"),
                str(it.get("srt_index", "—")),
                tshort,
                (it.get("srt_text") or "—")[:60],
                hint or "—",
            )
        if len(top_issues) > 30:
            top_table.add_row("—", "—", "—",
                              f"…还有 {len(top_issues)-30} 处优先修正，"
                              f"详见下方各环节",
                              "")
        console.print(top_table)
        console.print()

    # ---- 把内部 issue 类型映射到 Claude 风格大类 ----
    # (Claude 风格大类, 颜色, 工作流提示)
    type_groups = {
        "时间码出早": ("📍 时间码出早（字幕过早出现）", "yellow",
                       "建议批量调整 IN 点后移"),
        "时间码出晚": ("📍 时间码出晚（字幕晚于语音）", "yellow",
                       "建议批量调整 IN 点前移"),
        "字幕出晚":   ("📍 字幕出晚（OUT 过早消失）", "yellow",
                       "建议调整 OUT 点后移；演员仍在说话"),
        "字幕出晚_R": ("📍 字幕出晚（OUT 过早消失）", "yellow",
                       "建议调整 OUT 点后移；演员仍在说话"),
        "字幕出早_R": ("📍 字幕出早（OUT 拖延）",    "yellow",
                       "建议调整 OUT 点前移；演员已停说话"),
        "字幕错听":   ("🎯 字幕与音频明显不符",      "red",
                       "建议戴耳机核对音频后修正字幕"),
        "三方不符":   ("❓ 三方都不一致（需复核）",   "red",
                       "建议人工核对音频/剧本"),
        "演员改词字幕沿用": ("✍️ 字幕跟随剧本但演员改词", "yellow",
                              "建议根据演员实际表演修字幕"),
        "演员临场改词":     ("ℹ️  演员临场改词（字幕已忠实）", "blue",
                              "一般可保留，仅供参考"),
        "字幕漏译":   ("⚠️  疑似漏字幕（间隙有语音）", "red",
                       "建议复听间隙音频并补字幕"),
        "无音频":     ("⚠️  无音频佐证",             "dim",
                       "多为耳光/吼叫等非言语声，多数可忽略"),
        # ---- 文本层质检（apply_text_proofread 产生）----
        "A类_文本不符": ("📝 A 类·与剧本字符级不符（撇号/冠词/词序）", "yellow",
                          "建议比对剧本细节修正"),
        "B类_拼写错误": ("🔤 B 类·拼写错误",          "red",
                          "建议按建议词修正或人工核对"),
        "C类_语法错误": ("📐 C 类·语法错误",          "yellow",
                          "建议人工复核语法"),
        "D类_标点大小写": ("✏️ D 类·标点 / 首字母大小写", "blue",
                            "建议补齐句末标点 / 改大写"),
        "E类_格式问题": ("🔧 E 类·格式 / 结构问题",  "blue",
                          "建议按字幕规范修正格式"),
        "F类_断句残留": ("✂️ F 类·相邻字幕断句残留",  "red",
                          "前一条末尾和后一条开头有重复词，建议删除前一条尾巴"),
    }

    # ---- 按大类分桶 ----
    # 把 "字幕出晚" 和 "字幕出晚_R" 合并到同一桶，去重（同 SRT 优先取 _R 版）
    grouped: Dict[str, List[Dict]] = {}
    for it in issues:
        label, _, _ = type_groups.get(it["type"], (it["type"], "white", ""))
        grouped.setdefault(label, []).append(it)

    # 桶内去重：同 SRT 序号 + 同大类，只保留最严重的一条
    for label, items in grouped.items():
        if "字幕出晚" not in label and "时间码" not in label:
            continue
        by_idx: Dict[int, Dict] = {}
        sev_rank = {"high": 3, "medium": 2, "info": 1, "warn": 0, "ok": 0}
        for it in items:
            idx = it.get("srt_index")
            if idx is None:
                # 无 srt_index 的（如漏译）保留原样
                continue
            prev = by_idx.get(idx)
            if prev is None:
                by_idx[idx] = it
            else:
                if sev_rank.get(it.get("severity"), 0) > sev_rank.get(
                        prev.get("severity"), 0):
                    by_idx[idx] = it
        # 把无 srt_index 的也加回去
        no_idx = [it for it in items if it.get("srt_index") is None]
        grouped[label] = list(by_idx.values()) + no_idx

    # ---- 后期工作流环节定义 ----
    # (环节标题, 说明, 颜色, 该环节的 label 列表)
    # 评审反馈点 1：音频识别衍生项延后到文本类之后
    departments = [
        (
            "✏️  环节 1 · 字幕校对（Proofreading）",
            "检查字幕本身的拼写、语法、撇号、标点 —— 不依赖音频/视频，纯文本核对",
            "magenta",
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
            "⚠️  环节 2 · 疑似漏字幕（Gap Detection）",
            "音频在 SRT 间隙中检测到语音 —— 即使 ASR 文本可能不准，"
            "「这一段没字幕」本身是高确定的事实",
            "red",
            [
                "⚠️  疑似漏字幕（间隙有语音）",
            ],
        ),
        (
            "⏱️  环节 3 · 时间轴（Spotting / Timing）",
            "检查 SRT 的 IN/OUT 时间点和实际语音对齐情况 —— Pr 里批量微调",
            "yellow",
            [
                "📍 时间码出早（字幕过早出现）",
                "📍 时间码出晚（字幕晚于语音）",
                "📍 字幕出晚（OUT 过早消失）",
                "📍 字幕出早（OUT 拖延）",
            ],
        ),
        (
            "🎙️  环节 4 · 听校（Audio Reference Check）",
            "对照演员实际表演（音频）核对字幕翻译准确性 —— "
            "⚠️ 本环节最依赖 ASR 准确度，可信度相对较低，建议作为复核参考",
            "cyan",
            [
                "🎯 字幕与音频明显不符",
                "❓ 三方都不一致（需复核）",
                "✍️ 字幕跟随剧本但演员改词",
                "ℹ️  演员临场改词（字幕已忠实）",
            ],
        ),
        (
            "📎 低置信清单",
            "Whisper 未识别到有效语音的字幕（多为耳光/吼叫/非言语声）",
            "dim",
            [
                "⚠️  无音频佐证",
            ],
        ),
    ]
    # 兼容旧代码：展开成扁平 label_order
    label_order: List[str] = []
    for _, _, _, labels in departments:
        label_order.extend(labels)

    # ---- 渲染每个科室 ----
    severity_order_within = {"high": 0, "medium": 1, "info": 2, "warn": 3, "ok": 4}

    for dept_title, dept_desc, dept_color, dept_labels in departments:
        # 该科室是否有内容
        dept_total = sum(len(grouped.get(lab, [])) for lab in dept_labels)
        if dept_total == 0:
            continue

        # 科室标题（粗体大标）
        console.print()
        console.print(
            f"[bold {dept_color}]"
            "═══════════════════════════════════════════════════════════"
            f"[/bold {dept_color}]"
        )
        console.print(
            f"[bold {dept_color}]{dept_title}  ({dept_total} 处)[/bold {dept_color}]"
        )
        console.print(f"[dim]{dept_desc}[/dim]")
        console.print(
            f"[bold {dept_color}]"
            "═══════════════════════════════════════════════════════════"
            f"[/bold {dept_color}]"
        )

        # 该科室下的各分类
        for label in dept_labels:
            if label not in grouped:
                continue
            items = grouped[label]
            if not items:
                continue
            items.sort(key=lambda x: (
                severity_order_within.get(x.get("severity"), 5),
                x.get("pr_in", ""),
            ))

            color = "white"
            hint = ""
            for _, (lab, c, h) in type_groups.items():
                if lab == label:
                    color = c
                    hint = h
                    break

            total = len(items)
            shown = min(total, limit_per_type)
            suffix = f"，仅显示前 {shown}" if total > limit_per_type else ""
            console.print(
                f"\n[bold {color}]── {label}（{total} 条{suffix}）──[/bold {color}]"
            )
            if hint:
                console.print(f"[dim]→ 处理建议：{hint}[/dim]")

            table = Table(show_lines=False, expand=True, header_style="bold magenta",
                          padding=(0, 1))
            table.add_column("PR 时间码", style="cyan", no_wrap=True, width=14)
            table.add_column("SRT#", justify="right", no_wrap=True, width=5)
            table.add_column("SRT 字幕", overflow="fold", ratio=3)
            table.add_column("线索 / 建议", overflow="fold", ratio=4)

            for it in items[:limit_per_type]:
                srt_disp = str(it["srt_index"]) if it.get("srt_index") else "—"
                srt_txt = (it.get("srt_text") or "—").replace("\n", " ")[:90]
                note = it.get("note", "") or "—"

                # 若是字幕错听/三方不符等，把音频/剧本对比也带上
                if label.startswith(("🎯", "❓", "✍️", "ℹ️")):
                    a = (it.get("audio_text") or "").strip()[:60]
                    p = (it.get("script_text") or "").strip()[:60]
                    extra = []
                    if a and a != "-":
                        extra.append(f"音频听到: {a}")
                    if p and p != "-":
                        extra.append(f"剧本写的: {p}")
                    if extra:
                        note = note + "  │  " + "  │  ".join(extra)

                table.add_row(
                    it.get("pr_in", "—"),
                    srt_disp,
                    srt_txt,
                    note,
                )
            console.print(table)

    # ============ 复合问题清单（同一 SRT 跨环节都有问题）============
    _print_multi_issue_summary(console, issues, type_short)

    # ============ 推荐工作流 ============
    console.print()
    console.print("[bold green]"
                  "═══════════════════════════════════════════════════════════"
                  "[/bold green]")
    console.print("[bold green]🛠️  推荐工作流[/bold green]")
    console.print("[bold green]"
                  "═══════════════════════════════════════════════════════════"
                  "[/bold green]")
    advice = [
        ("Step 1", "🔴 优先修正清单",
         "先把上面 52 条红色的全部修完（多源证据，准确率最高）"),
        ("Step 2", "✏️  字幕校对",
         "B 类拼写最简单——照「→ 改为」直接改；C 类语法看建议；"
         "A 类与剧本不符需核对剧本（也可能是剧本 PDF 解析瑕疵）"),
        ("Step 3", "🎙️  听校",
         "戴耳机配合 Pr 时间码逐条听；字幕错听 / 漏字幕需要补译"),
        ("Step 4", "⏱️  时间轴",
         "Pr 里按 IN 出早 / IN 出晚 / OUT 出晚的列表批量微调时间点"),
        ("Step 5", "📋 复合问题清单",
         "一条 SRT 在多个环节都有问题时，在 Pr 里定位一次修完所有错"),
        ("Step 6", "📊 数据导出",
         "Excel 打开 CSV，按 Pr_In 列定位 Premiere 时间线"),
    ]
    for step, title, desc in advice:
        console.print(
            f"  [bold yellow]{step}[/bold yellow]  "
            f"[bold cyan]{title}[/bold cyan]"
        )
        console.print(f"          [dim]{desc}[/dim]")

    console.print()


def _print_multi_issue_summary(console, issues: List[Dict],
                                 type_short: Dict[str, str]) -> None:
    """
    复合问题清单：把同一条 SRT 跨多个环节出现的问题汇总到一起。

    动机：
        如果 SRT #156 同时有「A 类多词 the」+「OUT 出晚」两个问题，
        前面分环节章节会把它们分散到两个表里。在 Pr 里修字幕时需要
        前后翻找。本节把这种字幕集中列出，一条 SRT 一张小卡片，
        所有问题排在一起 —— 定位一次，全部修完。

    入口条件：一条 SRT 至少有 2 个不同类型的问题。
    """
    from rich.table import Table

    # 聚合：srt_index → list of (type, severity, note, pr_in)
    by_srt: Dict[int, List[Dict]] = {}
    for it in issues:
        idx = it.get("srt_index")
        if idx is None:
            continue
        # 跳过无音频佐证（多数是非言语声，不算"问题"）
        if it.get("type") == "无音频":
            continue
        by_srt.setdefault(idx, []).append(it)

    # 只保留有≥2个不同 type 的 SRT
    multi: List[Tuple[int, List[Dict]]] = []
    for idx, lst in by_srt.items():
        unique_types = {x.get("type") for x in lst}
        if len(unique_types) >= 2:
            multi.append((idx, lst))

    if not multi:
        return

    # 按"严重度 + 时间码"排序：先 high 数多的，再 time
    sev_rank = {"high": 3, "medium": 2, "info": 1, "warn": 0}

    def sort_key(pair):
        idx, lst = pair
        high_count = sum(1 for x in lst if x.get("severity") == "high")
        pr_in = lst[0].get("pr_in", "")
        return (-high_count, pr_in)
    multi.sort(key=sort_key)

    console.print()
    console.print("[bold magenta]"
                  "═══════════════════════════════════════════════════════════"
                  "[/bold magenta]")
    console.print(
        f"[bold magenta]📋 复合问题清单 — 多环节同时有问题的字幕（{len(multi)} 条）"
        f"[/bold magenta]"
    )
    console.print("[dim]"
                  "一条 SRT 在多个环节都有问题（如『拼写错』+『OUT 出晚』）。"
                  "建议在 Pr 里定位后，一次性把所有错都修完。"
                  "[/dim]")
    console.print("[bold magenta]"
                  "═══════════════════════════════════════════════════════════"
                  "[/bold magenta]")

    # 每条 SRT 一个紧凑表格（最多展示前 20 条多问题 SRT）
    shown = 0
    for idx, lst in multi[:20]:
        # 取该 SRT 的 PR 时间码和文本（任意一条都行，取第一条）
        first = lst[0]
        pr_in = first.get("pr_in", "—")
        srt_text = (first.get("srt_text") or "—").replace("\n", " ")

        # 按严重度排
        lst_sorted = sorted(lst, key=lambda x: -sev_rank.get(x.get("severity"), 0))

        # 顶部一行：SRT# + 时间码 + 内容 + 问题数
        n_high = sum(1 for x in lst_sorted if x.get("severity") == "high")
        sev_tag = ""
        if n_high > 0:
            sev_tag = f" [bold red]🔴{n_high} 条必修[/bold red]"
        console.print(
            f"\n[bold yellow]▌ SRT #{idx}[/bold yellow]  "
            f"[cyan]{pr_in}[/cyan]  "
            f"\"{srt_text[:80]}\""
            f"{sev_tag}"
        )

        # 逐条问题（紧凑列表）—— 仅显示主建议第一行
        for it in lst_sorted:
            sev = it.get("severity", "info")
            sev_emoji = {"high": "🔴", "medium": "🟡",
                          "info": "ℹ️ ", "warn": "⚠️ "}.get(sev, "·")
            tshort = type_short.get(it.get("type"), it.get("type", "?"))
            note_main = (it.get("note") or "").split("\n", 1)[0][:90]
            console.print(f"  {sev_emoji} [bold]{tshort:<10}[/bold]  {note_main}")
        shown += 1

    if len(multi) > 20:
        console.print(
            f"\n[dim]…还有 {len(multi)-20} 条多问题 SRT；"
            f"详见各科室分组或 CSV 报告[/dim]"
        )


def _dump_script(pdf_path: str, limit: int = 0) -> None:
    """只解析剧本并打印，用于检查解析器是否正确。"""
    from rich.console import Console
    from rich.table import Table

    console = Console()
    console.print(f"[cyan]解析剧本: {pdf_path}[/cyan]")
    dialogues = parse_script(pdf_path)
    console.print(f"共提取 [yellow]{len(dialogues)}[/yellow] 条对白\n")

    table = Table(show_lines=True, expand=True, header_style="bold magenta")
    table.add_column("#", style="cyan", width=5)
    table.add_column("集", no_wrap=True, width=12)
    table.add_column("角色", style="magenta", width=12)
    table.add_column("台词", overflow="fold", ratio=4)

    rows = dialogues if limit <= 0 else dialogues[:limit]
    for i, d in enumerate(rows, start=1):
        table.add_row(
            str(i),
            (d.episode or "-")[:12],
            d.character or "-",
            d.text[:300] + ("..." if len(d.text) > 300 else ""),
        )
    console.print(table)


# ============================================================================
# 文本层质检：拼写 / 字符级与剧本不符 / 标点 / 语法启发式
# ============================================================================

def _merge_duplicate_issues(issues: List[Dict],
                              verbose: bool = False) -> List[Dict]:
    """
    全局去重：把「同 SRT_# + 同 Type」的多条 issue 合并成 1 条。
    
    场景：一条字幕里有多处和剧本不符（如同时缺撇号+词序错），
          代码会为每处生成 1 个 issue。对校对老师来说应该是
          『这一条字幕需要处理（包含 N 个具体问题）』而非
          『这一条字幕要处理 N 次』。
    
    合并规则：
      - severity 取桶内最高（high > medium > info > warn）
      - note：N>1 时用「N 处问题需核对\\n· 主建议 1\\n· 主建议 2 ...」
              N=1 时保留原 note（含证据小字）
      - 其它字段以首条为准
      - 保留原 issues 顺序
      - srt_index=None 的（如漏字幕 gap）不参与合并
    """
    sev_rank = {"high": 3, "medium": 2, "info": 1, "warn": 0}

    # 第一遍：按 key 收集
    buckets: Dict[Tuple, List[Dict]] = {}
    for it in issues:
        idx = it.get("srt_index")
        if idx is None:
            continue
        key = (idx, it.get("type"))
        buckets.setdefault(key, []).append(it)

    # 第二遍：按原顺序输出，每个 key 只输出一次
    merged: List[Dict] = []
    emitted_keys: set = set()
    merge_count = 0

    for it in issues:
        idx = it.get("srt_index")
        if idx is None:
            merged.append(it)
            continue
        key = (idx, it.get("type"))
        if key in emitted_keys:
            continue
        emitted_keys.add(key)

        lst = buckets[key]
        if len(lst) == 1:
            merged.append(lst[0])
            continue

        # 多条 → 合并
        merge_count += 1
        base = dict(lst[0])
        for it2 in lst[1:]:
            if sev_rank.get(it2.get("severity"), 0) > \
                    sev_rank.get(base.get("severity"), 0):
                base["severity"] = it2.get("severity")

        seen_main = set()
        collected: List[str] = []
        for it2 in lst:
            note = (it2.get("note") or "").strip()
            if not note:
                continue
            main_line = note.split("\n", 1)[0].strip()
            if main_line and main_line not in seen_main:
                seen_main.add(main_line)
                collected.append(main_line)

        if len(collected) == 1:
            base["note"] = collected[0]
        elif len(collected) > 1:
            header = f"{len(collected)} 处问题需核对"
            body = "\n".join(f"· {x}" for x in collected)
            base["note"] = f"{header}\n{body}"
        base["_merged_count"] = len(lst)
        merged.append(base)

    if verbose and merge_count > 0:
        saved = len(issues) - len(merged)
        print(f"[去重] 合并了 {merge_count} 组同 SRT 同类问题（少了 {saved} 行）")

    # ===== 跨类去重：同 SRT 同词 A 类 vs B 类 =====
    # 评审反馈点 3：当 A 类（与剧本不符）和 B 类（拼写）指同一个词时，
    # 只保留 B（拼写建议更具体），A 类多半是因为 OCR/对齐错而误关联
    word_re = re.compile(r"『([^』]+)』")

    def _first_word(note: str) -> Optional[str]:
        m = word_re.search(note or "")
        if m:
            return m.group(1).strip().lower()
        return None

    # 收集每个 SRT 的 B 类涉及单词
    b_words_by_srt: Dict[int, set] = {}
    for it in merged:
        if it.get("type") == "B类_拼写错误":
            idx = it.get("srt_index")
            if idx is None:
                continue
            w = _first_word(it.get("note") or "")
            if w:
                b_words_by_srt.setdefault(idx, set()).add(w)

    # 过滤 A 类：如果该 SRT 的 B 类中存在同一个词，删 A
    cross_dedup = 0
    final: List[Dict] = []
    for it in merged:
        if it.get("type") == "A类_文本不符":
            idx = it.get("srt_index")
            b_words = b_words_by_srt.get(idx, set())
            if b_words:
                a_word = _first_word(it.get("note") or "")
                if a_word and a_word in b_words:
                    cross_dedup += 1
                    continue  # 跳过这条 A，B 已经覆盖
        final.append(it)

    if verbose and cross_dedup > 0:
        print(f"[去重] 跨类去重 {cross_dedup} 条 A↔B 同词重复")

    return final


def apply_text_proofread(result: Dict, extra_proper_nouns=None,
                          verbose: bool = True) -> Dict:
    """
    在 run_three_way_qa（或 run_script_qa）的结果上叠加文本层质检：
      A 类：与剧本字符级不符（撇号、冠词、词序等剧本里有但 SRT 写错的细微差）
      B 类：拼写错误（pyspellchecker + 自动从剧本提取的专有名词字典）
      C 类：语法错误（启发式：take off + 名词缺代词、动名词前 to 等）
      D 类：标点 / 首字母大小写
    
    Args:
        result: run_three_way_qa 返回的字典；需有 _subs / _script_dialogues /
                _srt_stream / _script_stream / _srt_to_script
        extra_proper_nouns: 额外白名单（人名/地名/品牌名）
    
    Returns:
        新 result（issues 列表已追加文本层发现）
    """
    from text_proofread import run_text_proofread

    subs = result.get("_subs")
    if not subs:
        if verbose:
            print("[text_proofread] 缺少 _subs，跳过")
        return result

    script_dialogues = result.get("_script_dialogues")
    srt_stream = result.get("_srt_stream")
    script_stream = result.get("_script_stream")
    srt_to_script = result.get("_srt_to_script")

    srt_stream_word_to_item = (
        srt_stream.word_to_item if srt_stream is not None else None
    )

    new_issues = run_text_proofread(
        subs,
        script_dialogues=script_dialogues,
        srt_to_script=srt_to_script,
        srt_stream_word_to_item=srt_stream_word_to_item,
        script_stream=script_stream,
        extra_proper_nouns=extra_proper_nouns,
        fps=DEFAULT_FPS,
    )

    if verbose:
        by_cat: Dict[str, int] = {}
        for it in new_issues:
            label = it.get("category_label", "?")
            by_cat[label] = by_cat.get(label, 0) + 1
        if by_cat:
            print(f"[text_proofread] 共 {len(new_issues)} 条文本层发现：")
            for label, n in sorted(by_cat.items()):
                print(f"    {label}: {n} 条")
        else:
            print("[text_proofread] 未发现文本层问题")

    result = dict(result)
    result["issues"] = list(result.get("issues", [])) + new_issues
    return result


def _export_csv(result: Dict, csv_path: str) -> None:
    """
    导出 Premiere 友好的 CSV 报告。
    
    生成的列：
        Pr_In / Pr_Out (HH:MM:SS:FF 23.976fps NDF) — 可直接对照 Pr 时间线
        Type / Severity                            — 问题类型和严重度
        SRT_# / SRT_Text                           — SRT 原文（漏译时为间隙位置）
        Audio_Actual                               — Whisper 听到的内容
        Script_Text                                — 剧本台词
        S_A_Sim / A_P_Sim                          — 相似度（%）
        Note                                       — 详细说明
        Delta_Sec / Frame_Shift                    — 字幕出晚专用，需要后移的秒/帧
    """
    import pandas as pd

    severity_label = {
        "high": "高 (必修)",
        "medium": "中 (建议修)",
        "info": "低 (信息)",
        "warn": "提示",
    }

    rows = []
    for it in result["issues"]:
        rows.append({
            "Pr_In":         it.get("pr_in", "-"),
            "Pr_Out":        it.get("pr_out", "-"),
            "Type":          it.get("type", ""),
            "Severity":      severity_label.get(it.get("severity", ""), it.get("severity", "")),
            "SRT_#":         it.get("srt_index") if it.get("srt_index") is not None else "-",
            "SRT_Text":      (it.get("srt_text", "") or "").replace("\n", " "),
            "Audio_Actual":  (it.get("audio_text", "") or "").replace("\n", " "),
            "Script_Char":   it.get("script_character", "-"),
            "Script_Text":   (it.get("script_text", "") or "").replace("\n", " "),
            "S_A_Sim":       f"{it.get('sim_sa', 0)}%",
            "A_P_Sim":       f"{it.get('sim_ap', 0)}%",
            "Note":          it.get("note", ""),
            "Delta_Sec":     it.get("delta_sec", ""),
            "Frame_Shift":   it.get("frame_shift", ""),
        })
    df = pd.DataFrame(rows)
    df.to_csv(csv_path, index=False, encoding="utf-8-sig")
    print(f"📄 已导出 CSV 报告: {csv_path}（共 {len(df)} 行）")
    print(f"   提示: 用 Excel/Numbers 打开；Pr 里按 Pr_In 列的时间码定位")


# ============================================================================
# 项目档案 (.qaproj.json)
# ============================================================================

QAPROJ_SCHEMA_VERSION = 1


def _load_project_file(path: str) -> Dict:
    """加载 .qaproj.json 项目档案。"""
    import json
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if data.get("schema_version", 0) > QAPROJ_SCHEMA_VERSION:
        print(f"⚠️  项目文件版本 {data.get('schema_version')} 比当前工具版本 "
              f"{QAPROJ_SCHEMA_VERSION} 新，可能不兼容")
    # 检查源文件是否存在
    sources = data.get("sources", {})
    missing = [k for k, v in sources.items() if v and not os.path.exists(v)]
    if missing:
        print(f"⚠️  项目里的源文件缺失: {missing}")
        print(f"     SRT:   {sources.get('srt')}")
        print(f"     PDF:   {sources.get('pdf')}")
        print(f"     Audio: {sources.get('audio')}")
        print(f"     如果服务器盘没挂载，请先挂载后再跑")
    return data


def _save_project_file(path: str, args, *, last_run_at: Optional[str] = None) -> None:
    """把当前 CLI 配置保存为 .qaproj.json。"""
    import json
    from datetime import datetime as _dt

    data: Dict = {
        "schema_version": QAPROJ_SCHEMA_VERSION,
        "name": args.project_name or "未命名项目",
        "fps": args.fps,
        "language": args.language,
        "sources": {
            "srt":   os.path.abspath(args.srt) if args.srt else None,
            "pdf":   os.path.abspath(args.script) if args.script else None,
            "audio": os.path.abspath(args.audio) if args.audio else None,
        },
        "asr": {
            "model": args.model,
            "whisper_prompt": args.whisper_prompt,
        },
        "checks": {
            "rms": args.rms,
            "proofread": args.proofread,
            "extra_words": (
                [w.strip() for w in args.extra_words.split(",") if w.strip()]
                if args.extra_words else []
            ),
        },
        "output": {
            "csv": os.path.abspath(args.csv) if args.csv else None,
            "pdf": os.path.abspath(args.pdf) if args.pdf else None,
        },
        "created_at": last_run_at or _dt.now().isoformat(timespec="seconds"),
        "last_run_at": last_run_at or _dt.now().isoformat(timespec="seconds"),
    }
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    print(f"📁 项目档案已保存: {path}")
    print(f"   下次直接跑: python script_qa.py --project {path}")


def _apply_project_to_args(args, project_data: Dict) -> None:
    """把项目档案的值写回 args（仅在 args 没设置时；CLI 显式参数优先）。"""
    sources = project_data.get("sources", {})
    if not args.srt and sources.get("srt"):
        args.srt = sources["srt"]
    if not args.script and sources.get("pdf"):
        args.script = sources["pdf"]
    if not args.audio and sources.get("audio"):
        args.audio = sources["audio"]
    asr = project_data.get("asr", {})
    if args.model == "small" and asr.get("model"):
        args.model = asr["model"]
    if asr.get("whisper_prompt") is not None and args.whisper_prompt is True:
        args.whisper_prompt = asr["whisper_prompt"]
    checks = project_data.get("checks", {})
    if checks.get("extra_words") and not args.extra_words:
        args.extra_words = ",".join(checks["extra_words"])
    output = project_data.get("output", {})
    if not args.csv and output.get("csv"):
        args.csv = output["csv"]
    if not args.pdf and output.get("pdf"):
        args.pdf = output["pdf"]
    if not args.project_name and project_data.get("name"):
        args.project_name = project_data["name"]
    if project_data.get("fps") and args.fps == DEFAULT_FPS:
        args.fps = project_data["fps"]
    if project_data.get("language") and not args.language:
        args.language = project_data["language"]


# ============================================================================
# Whisper 缓存管理
# ============================================================================

def _cache_dir_default() -> str:
    return ".whisper_cache"


def _cache_info(cache_dir: str = None) -> int:
    """列出所有缓存文件 + 占用 + 内容摘要。"""
    import json
    cache_dir = cache_dir or _cache_dir_default()
    if not os.path.isdir(cache_dir):
        print(f"📭 缓存目录不存在: {cache_dir}")
        return 0
    files = [f for f in sorted(os.listdir(cache_dir))
             if f.startswith("whisper_") and f.endswith(".json")]
    if not files:
        print(f"📭 没有 Whisper 转写缓存（{cache_dir}/ 是空的）")
        return 0
    total_size = 0
    print(f"📦 Whisper 转写缓存目录: {cache_dir}/")
    print(f"{'文件名':<35s} {'大小':>10s} {'时长':>8s} {'修改时间':>20s}")
    print("-" * 80)
    for fname in files:
        fp = os.path.join(cache_dir, fname)
        sz = os.path.getsize(fp)
        total_size += sz
        try:
            with open(fp, "r", encoding="utf-8") as f:
                data = json.load(f)
            segs = data.get("segments", [])
            last_end = max(
                (w["end"] for s in segs for w in s.get("words", [])),
                default=0,
            )
            dur_str = f"{last_end/60:.1f}m" if last_end else "?"
        except Exception:
            dur_str = "损坏"
        from datetime import datetime as _dt
        mtime = _dt.fromtimestamp(os.path.getmtime(fp))
        print(f"{fname:<35s} {_humansize(sz):>10s} {dur_str:>8s} "
              f"{mtime.strftime('%Y-%m-%d %H:%M'):>20s}")
    print("-" * 80)
    print(f"{'共计':<35s} {_humansize(total_size):>10s}")
    return 0


def _humansize(nbytes: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if nbytes < 1024:
            return f"{nbytes:.1f} {unit}" if unit != "B" else f"{nbytes} B"
        nbytes /= 1024
    return f"{nbytes:.1f} TB"


def _cache_cleanup(days: int = 0, cache_dir: str = None,
                    force: bool = False) -> int:
    """清理 Whisper 缓存。days=0 表示删全部；否则删 N 天前的。"""
    import time
    cache_dir = cache_dir or _cache_dir_default()
    if not os.path.isdir(cache_dir):
        print(f"📭 缓存目录不存在: {cache_dir}")
        return 0
    files = [f for f in os.listdir(cache_dir)
             if f.startswith("whisper_") and f.endswith(".json")]
    cutoff = time.time() - days * 86400 if days > 0 else float("inf")
    victims = []
    for fname in files:
        fp = os.path.join(cache_dir, fname)
        if days == 0 or os.path.getmtime(fp) < cutoff:
            victims.append((fp, os.path.getsize(fp)))
    if not victims:
        print(f"✓ 没有符合条件的缓存可清理")
        return 0
    total_size = sum(sz for _, sz in victims)
    if days == 0:
        msg = f"将删除全部 {len(victims)} 个缓存文件 (共 {_humansize(total_size)})"
    else:
        msg = (f"将删除 {len(victims)} 个超过 {days} 天的缓存文件 "
               f"(共 {_humansize(total_size)})")
    print(msg)
    if not force:
        ans = input("确认删除？[y/N] ").strip().lower()
        if ans != "y":
            print("已取消")
            return 0
    for fp, _ in victims:
        os.remove(fp)
    print(f"✓ 删除了 {len(victims)} 个文件，腾出 {_humansize(total_size)}")
    return 0


# ============================================================================
# CLI
# ============================================================================

def _parse_args(argv=None):
    p = argparse.ArgumentParser(
        description="SRT 字幕质检 (支持 2 方文本 / 3 方音频对比)\n\n"
                    "三种用法：\n"
                    "  1) 单次跑分：    python script_qa.py SRT PDF --audio WAV ...\n"
                    "  2) 项目档案跑分：python script_qa.py --project foo.qaproj\n"
                    "  3) 缓存管理：    python script_qa.py --cache-info / --cache-cleanup",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("srt", nargs="?", help="SRT 字幕文件 (--project 模式下可省略)")
    p.add_argument("script", nargs="?", help="剧本 PDF 文件 (--project 模式下可省略)")
    p.add_argument("--project",
                   help="加载 .qaproj.json 项目档案；档案里的路径/参数会替代缺失项")
    p.add_argument("--save-project",
                   help="把这次跑的配置保存为 .qaproj.json，方便重跑")
    p.add_argument("--cache-info", action="store_true",
                   help="列出 Whisper 缓存（文件 + 大小 + 时长）后退出")
    p.add_argument("--cache-cleanup", action="store_true",
                   help="清理 Whisper 缓存（配合 --days N 限定天数，默认全删）")
    p.add_argument("--cache-dir", default=None,
                   help="Whisper 转写缓存目录（绝对路径优先；不指定则用 "
                        "工作目录下的 .whisper_cache）")
    p.add_argument("--days", type=int, default=0,
                   help="--cache-cleanup 时仅删超过 N 天的（默认 0=全部）")
    p.add_argument("--force", action="store_true",
                   help="--cache-cleanup 时跳过确认提示（脚本场景）")
    p.add_argument("--audio",
                   help="WAV/MP3 音频文件，提供后启用 3 方对比模式 (推荐)")
    p.add_argument("--model", default="small",
                   help="Whisper 模型大小: tiny/base/small/medium/large-v3 "
                        "(默认 small；建议提交客户报告前用 medium 重跑一次)")
    p.add_argument("--language", default=None,
                   help="音频语言代码 (如 en, zh) 加速识别；不指定则自动检测")
    p.add_argument("--whisper-prompt", action="store_true",
                   help="把剧本里的角色名作为 Whisper 提示词，显著提升人名识别 (默认开)")
    p.add_argument("--no-whisper-prompt", dest="whisper_prompt",
                   action="store_false",
                   help="关闭剧本人名提示词（重新跑无提示版的转写）")
    p.set_defaults(whisper_prompt=True)
    p.add_argument("--dump-script", action="store_true",
                   help="只解析并打印剧本（用来确认 PDF 解析正确）")
    p.add_argument("--dump-limit", type=int, default=0,
                   help="--dump-script 时最多打印多少条 (0=全部)")
    p.add_argument("--ok-threshold", type=int, default=90,
                   help="[文本模式] 相似度 ≥ 此值视为完全一致 (默认 90)")
    p.add_argument("--match-threshold", type=int, default=60,
                   help="[文本模式] 相似度 ≥ 此值认为找到对应剧本台词 (默认 60)")
    p.add_argument("--no-missed", action="store_true",
                   help="[文本模式] 不报告『忘台词』问题（只关心 SRT 里出现的）")
    p.add_argument("--csv", help="导出 Pr 友好的 CSV 报告（含 HH:MM:SS:FF 时间码）")
    p.add_argument("--pdf",
                   help="导出可分享的 PDF 报告（彩色 / 中文友好 / 分环节）")
    p.add_argument("--project-name",
                   help="项目名（用于 PDF 封面，默认从音频文件名推断）")
    p.add_argument("--fps", type=float, default=DEFAULT_FPS,
                   help=f"视频帧率（默认 {DEFAULT_FPS}）用于 CSV 时间码")
    p.add_argument("--rms", action="store_true",
                   help="启用 RMS 音频能量交叉验证（推荐！会增加 IN/OUT/漏译的精度）")
    p.add_argument("--no-rms", dest="rms", action="store_false",
                   help="关闭 RMS 交叉验证（旧行为）")
    p.set_defaults(rms=True)   # 默认启用
    p.add_argument("--style", choices=["original", "claude"], default="claude",
                   help="报告样式：original=按严重度，claude=按问题类型 (推荐)")
    p.add_argument("--proofread", action="store_true",
                   help="启用文本层质检（拼写/语法/标点/与剧本字符级不符），推荐！")
    p.add_argument("--no-proofread", dest="proofread", action="store_false",
                   help="关闭文本层质检")
    p.set_defaults(proofread=True)
    p.add_argument("--extra-words",
                   help="自定义白名单（人名/地名/品牌名，逗号分隔）")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = _parse_args(argv)

    # ===== 缓存管理子命令（最先处理，不需要 srt/pdf）=====
    if args.cache_info:
        return _cache_info(cache_dir=args.cache_dir)
    if args.cache_cleanup:
        return _cache_cleanup(days=args.days, force=args.force,
                                cache_dir=args.cache_dir)

    # ===== --project 加载档案 =====
    if args.project:
        project_data = _load_project_file(args.project)
        _apply_project_to_args(args, project_data)
        print(f"📁 已加载项目档案: {args.project}")
        print(f"     SRT:    {args.srt}")
        print(f"     剧本:   {args.script}")
        print(f"     音频:   {args.audio or '(无)'}")
        print(f"     输出:   {args.csv or '?'} / {args.pdf or '?'}")

    # 校验必需参数
    if not args.srt or not args.script:
        print("❌ 缺少 SRT 或剧本 PDF 路径")
        print("   方式 A: python script_qa.py SRT.srt SCRIPT.pdf --audio AUDIO.wav")
        print("   方式 B: python script_qa.py --project foo.qaproj")
        print("   缓存:   python script_qa.py --cache-info")
        return 1

    if args.dump_script:
        _dump_script(args.script, limit=args.dump_limit)
        return 0

    if args.audio:
        # ★ 3 方对比模式
        result = run_three_way_qa(
            srt_path=args.srt,
            pdf_path=args.script,
            audio_path=args.audio,
            model_size=args.model,
            language=args.language,
            use_script_prompt=args.whisper_prompt,
            cache_dir=args.cache_dir,
        )
        if args.rms:
            result = apply_rms_timing_checks(result, verbose=True)
        if args.proofread:
            extra_words = None
            if args.extra_words:
                extra_words = [w.strip() for w in args.extra_words.split(",")
                                if w.strip()]
            result = apply_text_proofread(
                result, extra_proper_nouns=extra_words, verbose=True,
            )

        # 所有 issue 收集完后做一次全局去重：同 SRT + 同 Type → 合并
        # 减少校对老师工作量
        result["issues"] = _merge_duplicate_issues(
            result["issues"], verbose=True,
        )
    else:
        # 文本对比模式
        result = run_script_qa(
            srt_path=args.srt,
            pdf_path=args.script,
            ok_threshold=args.ok_threshold,
            match_threshold=args.match_threshold,
            report_missed=not args.no_missed,
        )

    if args.style == "claude" and result.get("mode") == "3way":
        _print_classified_report(result)
    else:
        _print_report(result)

    if args.csv:
        _export_csv(result, args.csv)

    if args.pdf:
        try:
            from pdf_report import export_pdf_report
            export_pdf_report(result, args.pdf,
                               project_name=args.project_name)
            print(f"📄 已导出 PDF 报告: {args.pdf}")
        except ImportError as e:
            print("⚠️  pdf_report 模块未找到（依赖 reportlab）；"
                  "请运行: pip install reportlab")
        except Exception as e:
            print(f"⚠️  PDF 生成失败: {e}")

    if args.save_project:
        _save_project_file(args.save_project, args)

    return 0


if __name__ == "__main__":
    sys.exit(main())

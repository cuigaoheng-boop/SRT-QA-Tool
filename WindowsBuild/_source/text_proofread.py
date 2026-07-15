"""
text_proofread.py
=================

纯文本层质检：拼写、字符级精确比对、标点/大小写。不依赖音频/Whisper。

类型对应 Claude 校对报告：
  A 类：台词与剧本字符级精确不符（演员实际表演可能也有出入）
  B 类：拼写错误（pyspellchecker + 自动从剧本提取的专有名词词典）
  C 类：语法错误（轻量启发式：take off + 名词缺主语代词等）
  D 类：标点 / 首字母大小写
  E 类：格式 / 结构问题（已在 text_qa.py 里）

设计原则：
  - 不依赖 fuzz 相似度（容易把"ture"看作"true"）
  - 字符级精确（SequenceMatcher get_opcodes）
  - 自动从剧本提取角色名 + 用户可补充自定义词
  - 提示用的："建议改为 / 疑似 / 请核对"
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from rapidfuzz import fuzz


# ===== 常量 =====

# 字符级 diff 的报警阈值：编辑距离 ≤ 30% 字符数 即认为是"修改"而非"完全不同"
DIFF_RATIO_MIN = 0.70
# 不进入拼写检查的"白名单 token"
SPELL_WHITELIST: Set[str] = {
    # 常见非词典口语/语气词（小写形式）
    "uh", "um", "uhm", "uhh", "hmm", "mmhmm", "mhm", "mm", "ohh", "ahh",
    "yeah", "yep", "yup", "nope", "nah", "ugh", "tsk", "psh", "shh", "wha",
    "ow", "ouch", "yikes", "whoa", "phew", "oof", "ouf", "aww", "awww",
    "shh", "shhh", "huh", "ha", "hehe", "haha", "ouchy", "ya", "yo",
    "gonna", "gotta", "wanna", "kinda", "sorta", "lemme", "gimme",
    "outta", "dunno", "y'all", "ain't", "ya'll",
    "okay", "ok", "yep", "yup", "alright",
    # 常见街头/口语词（含粗口）
    "skank", "ho", "hos", "bro", "bros", "sis", "sup", "yo", "dude",
    "fuckin", "fuckin'", "stuffin'", "comin'", "goin'", "doin'", "thinkin'",
    "lookin'", "talkin'", "askin'", "workin'", "movin'", "tryin'",
    "nothin", "somethin", "everythin", "anythin",
    "lit", "liiiiit", "ho", "huh", "wha",
    # 现代复合名词（pyspellchecker 词典常缺这类新词）
    "screenshot", "screenshots", "selfie", "selfies", "facetime",
    "smartphone", "smartphones", "laptop", "laptops", "podcast", "podcasts",
    "playlist", "playlists", "blog", "blogs", "vlog", "vlogs",
    "username", "usernames", "wifi", "voicemail", "hotline",
    "checkout", "login", "logout", "logins", "logouts",
    "okay", "okeydokey",
    # 常见欢呼/惊呼语气词
    "yay", "yaay", "yayy", "yayyy", "yass", "yaass", "whee", "woohoo",
    "yikes", "yipe", "argh", "blah", "bleh", "meh", "pfft", "tsk",
}
# 常见简写的"标准形式"对照
CONTRACTION_FIXES = {
    "dont":   "don't",
    "cant":   "can't",
    "wont":   "won't",
    "doesnt": "doesn't",
    "didnt":  "didn't",
    "isnt":   "isn't",
    "wasnt":  "wasn't",
    "werent": "weren't",
    "havent": "haven't",
    "hasnt":  "hasn't",
    "hadnt":  "hadn't",
    "shouldnt": "shouldn't",
    "couldnt":  "couldn't",
    "wouldnt":  "wouldn't",
    "youre":  "you're",
    "youll":  "you'll",
    "youve":  "you've",
    "theyre": "they're",
    "theyll": "they'll",
    "theyve": "they've",
    "ill":    "I'll",
    "im":     "I'm",
    "ive":    "I've",
    "thats":  "that's",
    "whats":  "what's",
    "wheres": "where's",
    "hes":    "he's",
    "shes":   "she's",
    "lets":   "let's",
}


# ===== 数据结构 =====

@dataclass
class TextIssue:
    """单条文本质检发现。"""
    srt_index: int
    category: str           # "A" / "B" / "C" / "D" / "E"
    pr_in: str = ""
    pr_out: str = ""
    original: str = ""      # 原 SRT 文本
    suggested: str = ""     # 建议改为（可空）
    note: str = ""          # 说明


# ===== 拼写检查 =====

def build_custom_dictionary(script_dialogues, extra_words: Optional[List[str]] = None
                            ) -> Set[str]:
    """
    从剧本里自动提取专有名词（角色名 + Title Case 词组）作为白名单。
    避免把 "Nero"、"Caruso" 这类剧本特有名字误报为拼写错误。

    Args:
        script_dialogues: List[ScriptDialogue]
        extra_words: 用户额外补充的白名单

    Returns:
        小写化的词集合，可直接喂给 spellchecker.word_frequency.load_words
    """
    words: Set[str] = set()

    if script_dialogues:
        for dlg in script_dialogues:
            # 角色名（含可能的 V.O./CONT'D 等标记，剔除）
            if dlg.character:
                for raw in dlg.character.split():
                    cleaned = re.sub(r"[^A-Za-z']", "", raw)
                    if cleaned and cleaned.lower() not in {"vo", "os", "oc", "cont",
                                                            "contd"}:
                        words.add(cleaned.lower())
            # 对白里 Title Case 的连续词块（多半是地名/品牌/角色名）
            if dlg.text:
                for m in re.finditer(r"\b([A-Z][a-z]+(?:\s+[A-Z][a-z]+){0,3})\b",
                                     dlg.text):
                    for w in m.group(1).split():
                        if len(w) > 2:
                            words.add(w.lower())

    if extra_words:
        for w in extra_words:
            words.add(w.lower().strip())

    return words


def _smart_correction(low: str, spell, custom_dict: Set[str]
                       ) -> Tuple[Optional[str], str]:
    """
    比 pyspellchecker.correction 更聪明的拼写建议。

    返回 (correction, reason)：
      reason 之一: "transposition" (字母顺序写反，最高置信度)
                  "doubled"        (重复字母多/少了)
                  "single_sub"     (单字符替换)
                  "single_ins"     (少打一个字母)
                  "single_del"     (多打一个字母)
                  "ed_match"       (其它编辑距离匹配)
                  "no_candidate"   (找不到合理建议)

    优先级：transposition > doubled > single_*_match > ed_match
    """
    if not low or low in spell or low in custom_dict:
        return None, ""

    # 注意：custom_dict 是用来"白名单 SRT 中出现的剧本专有名词/角色名"的，
    # 不应过滤拼写建议词。所以这里只用 spell 字典判断建议是否合法。

    # Strategy 1: 字母顺序换反（最常见英语 typo）
    for i in range(len(low) - 1):
        if low[i] == low[i + 1]:
            continue
        swapped = low[:i] + low[i + 1] + low[i] + low[i + 2:]
        if swapped in spell:
            return swapped, "transposition"

    # Strategy 2: 缺/多重复字母（occured→occurred 等）
    for i in range(len(low) - 1):
        if low[i] == low[i + 1]:
            deduped = low[:i] + low[i + 1:]
            if deduped in spell:
                return deduped, "doubled"
    for i in range(len(low)):
        doubled = low[:i] + low[i] + low[i:]
        if doubled in spell:
            return doubled, "doubled"

    # Strategy 3: 单字符替换 (okey→okay)
    cands = list(spell.candidates(low) or set())
    if not cands:
        return None, "no_candidate"

    # 把 ed=1 的优先（单次编辑可达）
    ed1 = [c for c in cands if _edit_distance(c, low) == 1]
    if ed1:
        def freq(w):
            try:
                return spell.word_usage_frequency(w) or 0.0
            except Exception:
                return 0.0

        def rank(c):
            # 1) 优先保留首字母（避免 okey→key 这种剪头建议）
            same_first = 0 if c[:1] == low[:1] else 1
            # 2) 优先保留末字母（避免 ture→tur 这种剪尾）
            same_last = 0 if c[-1:] == low[-1:] else 1
            # 3) 优先长度等于原词（替换 > 增删）
            len_diff = abs(len(c) - len(low))
            # 4) 词频高优先
            f = -freq(c)
            return (same_first, same_last, len_diff, f)

        ed1.sort(key=rank)
        best = ed1[0]
        if len(best) == len(low):
            return best, "single_sub"
        elif len(best) == len(low) + 1:
            return best, "single_ins"
        elif len(best) == len(low) - 1:
            return best, "single_del"
        return best, "ed_match"

    # Strategy 4: 兜底 ed=2
    cands.sort(key=lambda c: (_edit_distance(c, low),
                                -(spell.word_usage_frequency(c) or 0.0)))
    if cands:
        return cands[0], "ed_match"
    return None, "no_candidate"


REASON_HINT = {
    "transposition": "字母顺序写反",
    "doubled":       "疑似多/少 1 个重复字母",
    "single_sub":    "1 个字母拼错",
    "single_ins":    "少打了 1 个字母",
    "single_del":    "多打了 1 个字母",
    "ed_match":      "拼写疑似错误",
    "no_candidate":  "无合理建议",
}


def _is_likely_inflection(low: str, spell) -> bool:
    """是否是其它合法词的常见词形变化（复数 / 过去式 / 动名词 / 副词）。

    `pyspellchecker` 默认词典对很多名词复数、动词时态覆盖不全
    （timelines / deadlines / screenshots / messaged / ...），
    用这个 helper 兜底，避免合法词被误报为拼写错误。
    """
    n = len(low)

    # 复数 / 第三人称单数 -s / -es
    if low.endswith("s") and n > 3:
        if low[:-1] in spell:                     # timelines → timeline
            return True
        if low.endswith("es") and low[:-2] in spell:  # boxes → box
            return True
        if low.endswith("ies") and n > 4 and (low[:-3] + "y") in spell:
            return True                            # parties → party

    # 过去式 / 过去分词 -ed
    if low.endswith("ed") and n > 3:
        # 先排查"漏写双辅音"的常见错（occured → occurred / referd → referred）
        # 如果 word+last_letter+ed 也在词典里，说明正确形式是双辅音版本
        doubled_form = low[:-2] + low[-3] + "ed"
        if doubled_form != low and doubled_form in spell:
            pass  # 让它走到 _smart_correction 去给建议
        elif low[:-2] in spell:                   # walked → walk
            return True
        elif low[:-1] in spell:                   # baked → bake
            return True
        elif n >= 5 and low[-3] == low[-4] and low[:-3] in spell:
            return True                            # stopped → stop

    # 动名词 / 现在分词 -ing
    if low.endswith("ing") and n > 4:
        # 同上：referring 才对，refering 是错
        doubled_form = low[:-3] + low[-4] + "ing"
        if doubled_form != low and doubled_form in spell:
            pass
        elif low[:-3] in spell:                   # walking → walk
            return True
        elif (low[:-3] + "e") in spell:           # baking → bake
            return True
        elif n >= 6 and low[-4] == low[-5] and low[:-4] in spell:
            return True                            # running → run

    # 副词 -ly
    if low.endswith("ly") and n > 4:
        if low[:-2] in spell:                     # quickly → quick
            return True
        if (low[:-2] + "e") in spell:             # lovely → love
            return True
        if low.endswith("ily") and (low[:-3] + "y") in spell:
            return True                            # happily → happy

    return False


def _is_british_spelling(low: str, spell) -> bool:
    """检测常见英式拼写变体（避免被误报为拼错）。

    `pyspellchecker` 默认词典以美式为主，英式拼写如 favour / colour /
    realise / theatre 会被当成拼写错误。这里通过比对「美式化形式
    是否在词典里」来识别英式变体并放行。
    """
    n = len(low)

    # -our → -or (colour, favour, honour, neighbour, behaviour)
    if low.endswith("our") and n > 4 and (low[:-3] + "or") in spell:
        return True
    if low.endswith("ours") and n > 5 and (low[:-4] + "ors") in spell:
        return True
    if low.endswith("oured") and n > 6 and (low[:-5] + "ored") in spell:
        return True
    if low.endswith("ouring") and n > 7 and (low[:-6] + "oring") in spell:
        return True

    # -re → -er (centre, theatre, metre, fibre, litre)
    if low.endswith("re") and n > 3 and (low[:-2] + "er") in spell:
        return True
    if low.endswith("res") and n > 4 and (low[:-3] + "ers") in spell:
        return True

    # -ise → -ize (realise, organise, recognise)
    if low.endswith("ise") and n > 4 and (low[:-3] + "ize") in spell:
        return True
    if low.endswith("ised") and n > 5 and (low[:-4] + "ized") in spell:
        return True
    if low.endswith("ising") and n > 6 and (low[:-5] + "izing") in spell:
        return True
    if low.endswith("isation") and n > 8 and (low[:-7] + "ization") in spell:
        return True

    # -yse → -yze (analyse, paralyse, catalyse)
    if low.endswith("yse") and n > 4 and (low[:-3] + "yze") in spell:
        return True
    if low.endswith("ysed") and n > 5 and (low[:-4] + "yzed") in spell:
        return True
    if low.endswith("ysing") and n > 6 and (low[:-5] + "yzing") in spell:
        return True

    # -ence (英) ↔ -ense (美)  (defence/defense, offence/offense)
    if low.endswith("ence") and n > 5 and (low[:-4] + "ense") in spell:
        return True
    if low.endswith("enced") and n > 6 and (low[:-5] + "ensed") in spell:
        return True

    return False


def check_spelling(text: str, spell, custom_dict: Set[str]
                   ) -> List[Tuple[str, Optional[str], str]]:
    """
    对一段文本做拼写检查。

    Returns: list of (原词, 建议改成的词或 None, 原因/说明)
    """
    issues: List[Tuple[str, Optional[str], str]] = []
    for token in re.findall(r"[A-Za-z][A-Za-z']*", text):
        low = token.lower().strip("'")
        if not low or len(low) < 3:
            continue
        if low in SPELL_WHITELIST:
            continue
        if low in custom_dict:
            continue
        if token.isupper() and len(token) <= 4:
            continue
        # 含撇号的整体先看：don't / you're / she's 等
        if "'" in low:
            if low in spell:
                continue
            main = low.split("'")[0]
            if main in spell or main in custom_dict:
                continue
            # 撇号词不认识：直接给整体建议
            sug, reason = _smart_correction(low, spell, custom_dict)
            issues.append((token, sug, reason))
            continue
        if low in spell:
            continue
        # 词形变化兜底：复数/过去式/动名词等（避免 timelines / deadlines 等误报）
        if _is_likely_inflection(low, spell):
            continue
        # 英式拼写兜底：favour / colour / realise / theatre 等（不算拼错）
        if _is_british_spelling(low, spell):
            continue
        sug, reason = _smart_correction(low, spell, custom_dict)
        # 如果建议词和原词太相似但也不像（比如 prop → prop 自身）就跳过
        if sug and sug == low:
            continue
        issues.append((token, sug, reason))
    return issues


def _edit_distance(a: str, b: str) -> int:
    """简单 Levenshtein 距离（用于拼写建议剪枝）。"""
    if a == b:
        return 0
    if abs(len(a) - len(b)) > 2:
        return 99
    m, n = len(a), len(b)
    if m < n:
        a, b, m, n = b, a, n, m
    cur = list(range(n + 1))
    for i, ca in enumerate(a, 1):
        prev, cur = cur, [i] + [0] * n
        for j, cb in enumerate(b, 1):
            cur[j] = min(
                prev[j] + 1,            # delete
                cur[j - 1] + 1,         # insert
                prev[j - 1] + (ca != cb),  # replace
            )
    return cur[n]


# ===== 字符级精确比对 =====

def diff_words(srt_text: str, script_text: str) -> List[Dict]:
    """
    对一对 SRT / 剧本文本做词级 diff。

    返回 list of operations，每个 op 是 dict：
      {"op": "replace" / "insert" / "delete",
       "srt_part": "...",       # SRT 里的内容
       "script_part": "...",    # 剧本里的内容
       "kind": "apostrophe" / "article" / "word_order" / "other"}

    用 SequenceMatcher 在 token 级别比对，自动识别常见错误模式。
    """
    import difflib

    srt_tokens = re.findall(r"\S+", srt_text)
    sp_tokens = re.findall(r"\S+", script_text)
    sm = difflib.SequenceMatcher(a=srt_tokens, b=sp_tokens, autojunk=False)

    ops: List[Dict] = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        srt_part = " ".join(srt_tokens[i1:i2])
        sp_part = " ".join(sp_tokens[j1:j2])
        kind = _classify_diff(srt_part, sp_part)
        ops.append({
            "op": tag,
            "srt_part": srt_part,
            "script_part": sp_part,
            "kind": kind,
        })
    return ops


def _classify_diff(srt_part: str, script_part: str) -> str:
    """识别 diff 的种类（用于更精准的提示文案）。"""
    a = srt_part.strip().lower()
    b = script_part.strip().lower()
    # 撇号差异（去撇号后相等）
    if a.replace("'", "") == b.replace("'", "") and a != b:
        return "apostrophe"
    # 冠词/代词缺失：剧本多出 the / a / an / his / her / your / my / his
    if not a and b in {"the", "a", "an", "to", "his", "her", "your", "my", "their"}:
        return "missing_article"
    # 冠词/代词多余：SRT 多出 the / a / an
    if not b and a in {"the", "a", "an"}:
        return "extra_article"
    # 单词替换且编辑距离 ≤ 2（拼写错；如 lucas→lucca, ture→true, okey→okay）
    # 比对时去掉撇号，避免 "lucas'" vs "lucca's" 被算成距离 3
    a_clean = a.replace("'", "")
    b_clean = b.replace("'", "")
    if a_clean and b_clean and " " not in a_clean and " " not in b_clean \
            and _edit_distance(a_clean, b_clean) <= 2 and len(a_clean) >= 4:
        return "spelling"
    # 词序变化
    if sorted(a.split()) == sorted(b.split()) and a != b:
        return "word_order"
    return "other"


# ===== 标点/大小写 =====

PUNCT_END_RE = re.compile(r"[\.\!\?\,\;\:\—\-\…\"\)\]]$")


# 常见停用词（单个重叠时不报警，避免误报 "I" / "the" 之类）
_OVERLAP_STOPWORDS: Set[str] = {
    "i", "a", "an", "the", "and", "or", "of", "to", "in", "on", "at",
    "is", "am", "are", "be", "it", "he", "she", "we", "you", "they",
    "my", "his", "her", "our", "your", "their",
    "but", "so", "if", "as", "for", "no", "not", "do",
}


def check_adjacent_overlap(prev_text: str, curr_text: str,
                            time_gap_sec: float) -> Optional[str]:
    """检测相邻 SRT「断句残留」：前一条末尾的几个词与当前条开头的几个词重复。

    典型 case：
      前一条: "Two weeks ago, I witnessed"
      当前条: "I witnessed a murder."
      演员只说了一次 "I witnessed"，字幕厂断句时忘删前一条的尾巴。

    Args:
        prev_text:    前一条 SRT 文本（已去换行）
        curr_text:    当前条 SRT 文本（已去换行）
        time_gap_sec: 两条字幕时间间隔（秒）

    Returns:
        提示文案 or None
    """
    if not prev_text or not curr_text:
        return None
    # 时间间隔太大可能是不同场景，不算字幕厂断句失误
    if time_gap_sec > 3.0:
        return None
    # 双轨/对话格式（开头/结尾有 - – —）一般是不同说话人，不算
    stripped_curr = curr_text.lstrip()
    stripped_prev = prev_text.rstrip()
    if stripped_curr.startswith(("-", "–", "—")):
        return None
    if stripped_prev.endswith(("-", "–", "—")):
        return None
    # 强分隔（前一条以句号/感叹号/问号结尾）说明是完整句子结束 → 故意重复（强调）
    # 比如 "Stop!" / "Stop!"，不算字幕厂失误
    if stripped_prev[-1:] in ".!?":
        return None

    prev_words = re.findall(r"[A-Za-z']+", prev_text)
    curr_words = re.findall(r"[A-Za-z']+", curr_text)
    if not prev_words or not curr_words:
        return None

    # 找最大 k 使 prev[-k:] (case-insensitive) == curr[:k]
    max_k = min(len(prev_words), len(curr_words), 6)
    match_k = 0
    for k in range(1, max_k + 1):
        prev_tail = [w.lower() for w in prev_words[-k:]]
        curr_head = [w.lower() for w in curr_words[:k]]
        if prev_tail == curr_head:
            match_k = k
    if match_k == 0:
        return None

    overlap = " ".join(curr_words[:match_k])

    # 重叠 ≥ 2 个词：基本可以确定是断句残留
    if match_k >= 2:
        return (f"与下一条字幕首部重复『{overlap}』"
                f"（演员只说了一次；建议删除本条末尾的『…{overlap}』）")

    # 单词重叠：只对非停用词、长度 ≥ 3 报警（避免 "I" / "the" 误报）
    one_word = curr_words[0].lower()
    if one_word in _OVERLAP_STOPWORDS or len(one_word) < 3:
        return None
    return (f"本条末尾与下一条开头都是『{overlap}』，"
            f"疑似字幕厂断句残留，请人工核对")


# 续行词字典：本条末尾出现 = 句子未结束；下一条以这些词开头 = 续行
# 涵盖：连词、关系代词、介词、助动词、不定式 to、比较 than/as、限定词
SENTENCE_CONTINUES: Set[str] = {
    # 协调连词 / 从属连词
    "and", "but", "or", "so", "yet", "nor", "for", "because", "since",
    "though", "although", "while", "whereas", "whether",
    # 关系代词 / wh- 引导词
    "that", "which", "who", "whom", "whose", "what", "whatever",
    "whichever", "whoever",
    # 时间 / 条件
    "when", "whenever", "until", "before", "after", "once",
    "if", "unless",
    # 介词
    "to", "of", "in", "on", "at", "with", "without", "from",
    "into", "onto", "about", "over", "under", "by", "through",
    "across", "along", "around", "off", "up", "down", "near",
    "beside", "behind", "beneath", "between", "beyond", "past",
    # 比较 / 程度
    "than", "as",
    # 冠词 / 限定词 / 时间或位置修饰
    "the", "a", "an", "my", "your", "his", "her", "our", "their",
    "its", "this", "these", "those",
    "last", "next", "every", "each", "all", "both", "some", "any",
    "another", "other", "such", "same",
    # be / have / do / 情态动词
    "is", "am", "are", "was", "were", "be", "been", "being",
    "have", "has", "had", "having",
    "do", "does", "did", "doing",
    "will", "would", "shall", "should", "may", "might",
    "must", "can", "could",
    # 引导从句的常见 verb（reporting verbs）
    "said", "told", "asked", "thought", "knew", "believed",
    "wondered", "realized", "noticed",
}

# 「下一条开头是这些词」= 一定是续行（不构成新句）
NEXT_LINE_CONTINUATIONS: Set[str] = {
    "and", "but", "or", "so", "yet", "nor",
    "because", "since", "though", "although", "while", "whereas",
    "that", "which", "who", "whom", "whose",
    "when", "whenever", "until", "before", "after", "once",
    "if", "unless",
    "than", "as",
    "to",   # 不定式（"to realize" / "to know"）
}

# 「I」家族 —— 这些首词大写不是新句标志（英语里"我"任何时候都大写）
PRONOUN_I_FORMS: Set[str] = {
    "i", "i'm", "i'll", "i've", "i'd",
}

# 常见头衔 —— 上一条末尾如果是这些词，下一条大写多半是人名（"Queen Cassandra"）
NAME_TITLES: Set[str] = {
    "queen", "king", "mr", "mrs", "ms", "miss", "dr", "lord", "lady",
    "sir", "madam", "ma'am", "president", "general", "prince",
    "princess", "count", "countess", "duke", "duchess", "captain",
    "sergeant", "officer", "judge", "father", "mother", "uncle",
    "aunt", "professor", "prof", "rev", "saint", "st",
}


def _next_looks_like_new_sentence(next_text: str) -> bool:
    """下一条字幕看起来是「新句开头」吗？

    判断标准（按人脑思考方式）：
    - 必须以字母开头且大写
    - 不能是"I/I'm/I'll/..."（这些任何时候都大写，不是新句标志）
    - 不能是续行词（and/but/that/which/when/to/than/...）
    """
    nc = next_text.strip()
    if not nc:
        return False
    first_tok = nc.split()[0] if nc.split() else ""
    if not first_tok or not first_tok[0].isalpha():
        return False
    if not first_tok[0].isupper():
        return False
    bare = first_tok.rstrip(",.!?:;").lower()
    if bare in PRONOUN_I_FORMS:
        return False
    if bare in NEXT_LINE_CONTINUATIONS:
        return False
    return True


def check_punctuation(
    text: str,
    prev_text: Optional[str] = None,
    next_text: Optional[str] = None,
) -> List[str]:
    """
    检查标点/大小写。按"人脑判断断句"的思维：

    1. 句尾缺标点：只在**多重证据**都指向新句开头时才报：
       - 本条没有 .!? 结尾
       - 本条以大写字母开头（自身像一句话的开头）
       - 本条末词不是连接词/介词/助动词（不是续行收尾）
       - 下一条以大写开头且不是 I/I'm 这种代词、也不是 and/but/that 这类续行词

    2. 首字母小写：仅当上一条以 . ! ? 结束（明确句末）时才报。

    3. 简写丢撇号：dont → don't 等。
    """
    issues: List[str] = []
    cleaned = text.strip()
    if not cleaned:
        return issues

    # 1. 句尾缺标点
    if not PUNCT_END_RE.search(cleaned):
        words = cleaned.split()
        # 至少 2 个词；1 词的（"OK"、"Hmm"）跳过，多半是感叹/应答
        if len(words) >= 2:
            last_word = words[-1].lower().strip("'.,;:")
            first_char = cleaned[0]

            # 多重证据：必须本条像「完整句子」且下一条像「新句开头」
            self_looks_complete = (
                first_char.isalpha() and first_char.isupper() and
                last_word not in SENTENCE_CONTINUES and
                last_word not in NAME_TITLES   # "Queen" → 下一条大概率是人名
            )
            next_starts_new = (next_text is not None and
                                _next_looks_like_new_sentence(next_text))

            if self_looks_complete and next_starts_new:
                issues.append(
                    "句尾缺标点（本条像完整句子且下一条是新句开头）"
                )

    # 2. 首字母小写
    first = cleaned[0]
    if first.isalpha() and first.islower():
        if prev_text:
            prev_clean = prev_text.strip()
            if prev_clean and prev_clean[-1] in {".", "!", "?"}:
                issues.append(
                    "首字母小写（但上一条已以 . ! ? 结束，应大写）"
                )

    # 3. 常见简写丢撇号
    for token in re.findall(r"\b[A-Za-z]+\b", cleaned):
        low = token.lower()
        if low in CONTRACTION_FIXES:
            issues.append(f"『{token}』应改为『{CONTRACTION_FIXES[low]}』")
    return issues


# ===== 语法启发式（轻量，不调外部服务）=====

GRAMMAR_PATTERNS = [
    # take off / pull on + 不带 his/her/my 的名词 → 可能缺代词
    (re.compile(r"\b(take|pull|put|throw)\s+(off|on|away|down|up)\s+"
                r"(pants|shirt|jacket|clothes|hat|coat|shoes|tie|dress|hand|hands|"
                r"head|hair|face|eyes|mouth|book)\b",
                re.IGNORECASE),
     "动词短语后可能缺主语代词（his/her/my）"),
    # 介词后接动名词的常见 typo："you to sitting" → "you sitting"
    (re.compile(r"\byou\s+to\s+(sitting|standing|kneeling|coming|going|"
                r"running|walking|lying|sleeping|dreaming)\b",
                re.IGNORECASE),
     "动名词前不该有 to（建议删除 to）"),
    # 双重否定：can't no
    (re.compile(r"\bcan'?t\s+no\b", re.IGNORECASE),
     "可能存在双重否定（can't no → can't any 或 can no）"),
    # 主谓不一致：I/you/we/they has → have
    (re.compile(r"\b(I|you|we|they)\s+has\b", re.IGNORECASE),
     "主谓不一致（has 应为 have）"),
    # 主谓不一致：he/she/it have → has （排除 "have to" 这种助动词用法）
    (re.compile(r"\b(he|she|it)\s+have\b(?!\s+to\b)", re.IGNORECASE),
     "主谓不一致（have 应为 has）"),
]


def check_grammar(text: str) -> List[str]:
    """启发式语法检查，返回提示列表。"""
    issues: List[str] = []
    for pattern, hint in GRAMMAR_PATTERNS:
        if pattern.search(text):
            issues.append(hint)
    return issues


# ===== 主流程 =====

def run_text_proofread(
    subs,
    script_dialogues: Optional[List] = None,
    srt_to_script: Optional[Dict[int, int]] = None,
    srt_stream_word_to_item=None,
    script_stream=None,
    extra_proper_nouns: Optional[List[str]] = None,
    fps: float = 23.976,
) -> List[Dict]:
    """
    对一份 SRT 做文本层质检。

    Args:
        subs: pysrt.SubRipFile 字幕列表
        script_dialogues: 已解析的剧本（可选；用于 A 类 + 词典扩充）
        srt_to_script: 词级流式对齐 srt_to_script 索引（用于精准定位剧本台词）
        srt_stream_word_to_item, script_stream: 同上配套
        extra_proper_nouns: 用户额外提供的专有名词
        fps: 帧率（用于 PR 时间码）

    Returns:
        list of issue dict（同 script_qa.run_three_way_qa 的 issue 格式）
    """
    from spellchecker import SpellChecker
    from audio_qa import srt_time_to_seconds
    from script_qa import seconds_to_pr_timecode

    spell = SpellChecker(language="en")
    custom_dict = build_custom_dictionary(script_dialogues or [], extra_proper_nouns)
    # 注意：custom_dict 仅用于"识别 SRT 中合法的专有名词不报错"，
    # 不应该 load 进 spell 字典（否则会被当成建议词候选，污染拼写建议）。

    issues: List[Dict] = []

    # 预提取所有 SRT 文本（用于 next_text lookahead）
    sub_texts: List[str] = []
    for sub in subs:
        sub_texts.append(sub.text.replace("\n", " ").strip())

    for sub_idx, sub in enumerate(subs):
        srt_text = sub_texts[sub_idx]
        if not srt_text:
            continue
        prev_text = sub_texts[sub_idx - 1] if sub_idx > 0 else None
        next_text = sub_texts[sub_idx + 1] if sub_idx + 1 < len(sub_texts) else None

        in_sec = srt_time_to_seconds(sub.start)
        out_sec = srt_time_to_seconds(sub.end)
        pr_in = seconds_to_pr_timecode(in_sec, fps=fps)
        pr_out = seconds_to_pr_timecode(out_sec, fps=fps)

        # ---- B 类：拼写（有具体建议词时为 high；否则 medium） ----
        spell_findings = check_spelling(srt_text, spell, custom_dict)
        for original, suggestion, reason in spell_findings:
            if suggestion:
                hint = REASON_HINT.get(reason, "拼写疑似错误")
                # 清晰直白：原词 → 建议词（原因）
                sug_text = f"『{original}』 → 改为『{suggestion}』（{hint}）"
                sev = "high"
            else:
                sug_text = (f"『{original}』 → 疑似拼写错误，但找不到合理建议词，"
                            f"请人工核对（也可能是俚语或专有名词，"
                            f"用 --extra-words 加入白名单）")
                sev = "medium"
            issues.append(_make_text_issue(
                sub, "B", "拼写错误", srt_text, original, sug_text, pr_in, pr_out,
                severity=sev,
            ))

        # ---- D 类：标点/大小写（始终 medium，不进必修） ----
        for note in check_punctuation(srt_text, prev_text=prev_text,
                                        next_text=next_text):
            issues.append(_make_text_issue(
                sub, "D", "标点/大小写", srt_text, "", note, pr_in, pr_out,
                severity="medium",
            ))

        # ---- C 类：启发式语法（具体模式命中是 high） ----
        for note in check_grammar(srt_text):
            issues.append(_make_text_issue(
                sub, "C", "语法错误", srt_text, "", note, pr_in, pr_out,
                severity="high",
            ))

        # ---- F 类：与下一条字幕的尾首重叠（字幕厂断句残留）----
        # 报到「应被删尾」的本条 SRT
        if next_text and sub_idx + 1 < len(subs):
            next_sub = subs[sub_idx + 1]
            gap = (srt_time_to_seconds(next_sub.start) - out_sec)
            ov_note = check_adjacent_overlap(srt_text, next_text, gap)
            if ov_note:
                issues.append(_make_text_issue(
                    sub, "F", "断句残留", srt_text, "", ov_note,
                    pr_in, pr_out, severity="high",
                ))

    # ---- A 类：字符级与剧本不符 ----
    # 用 script_qa 提供的对齐结果，找出"高相似但有具体 diff"的 SRT
    if script_dialogues and srt_to_script is not None and \
            srt_stream_word_to_item is not None and script_stream is not None:
        a_issues = _run_strict_diff_with_script(
            subs, script_dialogues, srt_to_script,
            srt_stream_word_to_item, script_stream, fps,
        )
        issues.extend(a_issues)

    return issues


def _run_strict_diff_with_script(
    subs, script_dialogues, srt_to_script,
    srt_stream_word_to_item, script_stream, fps,
) -> List[Dict]:
    """对每条 SRT 找它在剧本里对应的对白，做字符级 diff。"""
    from audio_qa import srt_time_to_seconds
    from script_qa import seconds_to_pr_timecode, word_tokens
    from spellchecker import SpellChecker

    issues: List[Dict] = []
    _spell = SpellChecker(language="en")

    def _is_valid_english(w: str) -> bool:
        """判断一个词或词组是不是合法英语（每个 token 都在词典里）。"""
        toks = re.findall(r"[a-z]+", w.lower())
        if not toks:
            return False
        return all(t in _spell for t in toks)

    # 用 word_to_item 映射找出每条 SRT 对应的剧本台词索引（多数派）
    # 这里我们直接重新算一下 SRT 词索引 → 剧本对白索引
    # 实际上 srt_stream_word_to_item: List[int] (sub_idx 对每个 SRT word)
    # script_stream.word_to_item: 同理
    # 我们需要 sub_idx -> dlg_idx
    sub_idx_to_dlg_idx: Dict[int, int] = {}
    for w_idx, sub_idx in enumerate(srt_stream_word_to_item):
        j = srt_to_script.get(w_idx) if isinstance(srt_to_script, dict) \
            else srt_to_script[w_idx]
        if j is None:
            continue
        dlg_idx = script_stream.word_to_item[j]
        # 多数派
        sub_idx_to_dlg_idx.setdefault(sub_idx, {})
        sub_idx_to_dlg_idx[sub_idx][dlg_idx] = \
            sub_idx_to_dlg_idx[sub_idx].get(dlg_idx, 0) + 1

    for sub_idx, sub in enumerate(subs):
        srt_text = sub.text.replace("\n", " ").strip()
        if not srt_text:
            continue
        counter = sub_idx_to_dlg_idx.get(sub_idx)
        if not counter:
            continue
        # 必须 ≥ 70% 的 SRT 词都对齐到同一个剧本 dialogue，才允许做 strict diff
        # 否则跨 dialogue 的拼接会产生错位错报
        total_anchored = sum(counter.values())
        dlg_idx = max(counter, key=counter.get)
        if counter[dlg_idx] / max(1, total_anchored) < 0.7:
            continue
        # 同时 anchored 词数应占 SRT 词数 ≥ 50%（否则字幕主体在其他台词里）
        srt_word_count = len(word_tokens(srt_text))
        if srt_word_count == 0 or total_anchored / srt_word_count < 0.5:
            continue

        dlg = script_dialogues[dlg_idx]
        if not dlg.text:
            continue

        srt_toks = word_tokens(srt_text)
        dlg_toks = word_tokens(dlg.text)
        if not srt_toks or not dlg_toks:
            continue
        a, b = " ".join(srt_toks), " ".join(dlg_toks)
        sim = fuzz.partial_ratio(a, b) / 100.0
        # 提高阈值到 0.80：只有"明显是同一句但有小差异"才做 strict diff
        if sim < 0.80:
            continue

        # 在剧本台词里找最相近的片段（用 fuzz.partial_ratio_alignment）
        # 关键：把字符级 dest_start/dest_end snap 到词边界，避免切坏单词，
        #       也避免把整段前/后的相邻词错误地"包"进来
        try:
            align = fuzz.partial_ratio_alignment(a, b)
            ds, de = align.dest_start, align.dest_end
            # ---- 左端 snap ----
            # 先跳过 ds 处的前导空格（避免向左多吞一个词）
            while ds < len(b) and b[ds] == " ":
                ds += 1
            # 若 ds 在词中央（前一个不是空格、也不是开头），回退到词首
            while ds > 0 and b[ds - 1] != " ":
                ds -= 1
            # ---- 右端 snap ----
            # 先跳过 de 处的后导空格
            while de > 0 and de <= len(b) and b[de - 1] == " ":
                de -= 1
            # 若 de 在词中央（当前不是空格也不是结尾），前进到词尾
            while de < len(b) and b[de] != " ":
                de += 1
            best_b = b[ds:de].strip()
        except Exception:
            best_b = b

        # diff srt_text vs best_b（都已 word_token 化）
        ops = diff_words(a, best_b)

        # 只报"非琐碎"的修改
        for op in ops:
            kind = op["kind"]
            srt_part = op["srt_part"]
            sp_part = op["script_part"]

            # 跳过太长的（多半是说人改词，已被 3 方流程覆盖）
            if op["op"] == "replace" and len(srt_part.split()) > 4:
                continue
            if op["op"] in ("delete", "insert") and len(srt_part.split() or sp_part.split()) > 3:
                continue

            severity = "medium"
            srt_valid = _is_valid_english(srt_part)
            sp_valid = _is_valid_english(sp_part)

            # 判断是否含撇号/缩写：'s / 'll / n't / 's / 've / 'd / 'm / 're 等
            involves_contraction = ("'" in srt_part) or ("'" in sp_part)

            if kind == "apostrophe":
                note = f"『{srt_part}』 → 改为『{sp_part}』（撇号差异，按剧本写法）"
                cat_name = "撇号/缩写"
                severity = "high"
            elif kind == "missing_article":
                note = f"附近 → 可能漏了『{sp_part}』（剧本里有此词，SRT 缺）"
                cat_name = "缺词"
                severity = "high"
            elif kind == "extra_article":
                note = f"删除『{srt_part}』（剧本里没有此词，SRT 多打了）"
                cat_name = "多词"
                severity = "high"
            elif kind == "spelling":
                # 关键守护：如果 SRT 词是合法英文且剧本词不是英文（OCR 错），
                # 多半是剧本 PDF 解析瑕疵，不是字幕错
                if srt_valid and not sp_valid:
                    continue  # 跳过（剧本侧是坏数据）
                # 如果两个都是合法英文词（asked vs ask、whole vs wholes），
                # 多半是编辑选择或 PDF 解析瑕疵
                if srt_valid and sp_valid:
                    note = (f"『{srt_part}』 → 剧本写的是『{sp_part}』，"
                            f"两者都是合法英文，请人工核对")
                    cat_name = "可能编辑差异"
                    # 含缩写的差异升级到 high（评审反馈：这种最影响理解）
                    severity = "high" if involves_contraction else "medium"
                else:
                    note = f"『{srt_part}』 → 改为『{sp_part}』（拼写不一致，按剧本写法）"
                    cat_name = "拼写差异"
                    severity = "high"
            elif kind == "word_order":
                note = f"『{srt_part}』 → 调整为『{sp_part}』（词序与剧本不同）"
                cat_name = "词序"
                severity = "high" if involves_contraction else severity
            else:
                if op["op"] == "replace":
                    # 同样：如果 SRT 是合法英文剧本不是，跳过
                    if srt_valid and not sp_valid:
                        continue
                    note = f"『{srt_part}』 → 剧本写『{sp_part}』，请核对"
                    # 含缩写的升级（评审反馈点 8）
                    if involves_contraction:
                        severity = "high"
                elif op["op"] == "insert":
                    if not sp_valid:
                        continue
                    note = f"剧本里有『{sp_part}』，SRT 可能漏译，请核对"
                else:
                    if not srt_valid:
                        continue
                    note = f"删除『{srt_part}』（剧本里没有此词）"
                cat_name = "与剧本不符"

            # 加剧本原文摘录（截断后注入到 note，便于一眼看出剧本写什么；
            # 同时保留 script_page/script_excerpt 字段供 PDF 渲染时摆位）
            script_excerpt = (dlg.text or "").replace("\n", " ").strip()
            if len(script_excerpt) > 80:
                script_excerpt_short = script_excerpt[:77] + "…"
            else:
                script_excerpt_short = script_excerpt
            page_str = f"P.{dlg.page}" if getattr(dlg, "page", 0) else ""
            note_with_ctx = (
                f"{note}\n"
                f"剧本{('(' + page_str + ')') if page_str else ''}"
                f"｜{dlg.character or '?'}: {script_excerpt_short}"
            )

            issues.append({
                "type": "A类_文本不符",
                "category_label": f"A 类·{cat_name}",
                "severity": severity,
                "srt_index": sub.index,
                "srt_text": srt_text,
                "audio_text": "-",
                "script_character": dlg.character or "-",
                "script_text": dlg.text,
                "script_page": getattr(dlg, "page", 0) or 0,
                "script_excerpt": script_excerpt,
                "sim_sa": 0, "sim_sp": int(sim * 100), "sim_ap": 0,
                "note": note_with_ctx,
                "pr_in": seconds_to_pr_timecode(srt_time_to_seconds(sub.start), fps=fps),
                "pr_out": seconds_to_pr_timecode(srt_time_to_seconds(sub.end), fps=fps),
            })

    return issues


def _make_text_issue(sub, cat_code, cat_label, srt_text, original, note,
                     pr_in, pr_out, severity: str = "medium") -> Dict:
    type_map = {
        "A": "A类_文本不符",
        "B": "B类_拼写错误",
        "C": "C类_语法错误",
        "D": "D类_标点大小写",
        "E": "E类_格式问题",
        "F": "F类_断句残留",
    }
    return {
        "type": type_map.get(cat_code, "其它"),
        "category_label": f"{cat_code} 类·{cat_label}",
        "severity": severity,
        "srt_index": sub.index,
        "srt_text": srt_text,
        "audio_text": original,
        "script_character": "-",
        "script_text": "-",
        "sim_sa": 0, "sim_sp": 0, "sim_ap": 0,
        "note": note,
        "pr_in": pr_in,
        "pr_out": pr_out,
    }


# ===== 独立测试 =====

if __name__ == "__main__":
    import argparse
    from text_qa import load_srt

    parser = argparse.ArgumentParser(description="纯文本层 SRT 质检")
    parser.add_argument("srt", help="SRT 字幕文件")
    parser.add_argument("--script", help="剧本 PDF（可选，启用 A 类检查 + 角色名词典）")
    parser.add_argument("--extra-words", help="自定义白名单（逗号分隔）")
    args = parser.parse_args()

    subs = load_srt(args.srt)
    script_dialogues = None
    if args.script:
        from script_qa import parse_script
        script_dialogues = parse_script(args.script)

    extra = (args.extra_words or "").split(",") if args.extra_words else []
    extra = [w.strip() for w in extra if w.strip()]

    issues = run_text_proofread(
        subs, script_dialogues=script_dialogues, extra_proper_nouns=extra,
    )
    print(f"共发现 {len(issues)} 处文本层问题\n")
    # 按 category 分桶打印
    by_cat: Dict[str, List[Dict]] = {}
    for it in issues:
        by_cat.setdefault(it.get("category_label", "其它"), []).append(it)
    for label, items in sorted(by_cat.items()):
        print(f"\n== {label} ({len(items)} 条) ==")
        for it in items[:30]:
            print(f"  #{it['srt_index']:<4} {it['pr_in']} | {it['srt_text'][:50]:<50} | {it['note']}")
        if len(items) > 30:
            print(f"  …还有 {len(items)-30} 条")

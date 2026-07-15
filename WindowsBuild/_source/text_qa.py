"""
text_qa.py
SRT 字幕文本质检模块

提供以下质检规则：
1. 专有名词拼写检查（基于模糊匹配）
2. 连字符/断句错误（如 Help-help me!）
3. 孤立单词检查（一行只有一个词）
4. 双轨台词格式检查（'- ' 对话格式）
5. 末尾缺标点检查

使用方式：
    python text_qa.py <srt 文件路径> [专有名词1] [专有名词2] ...
示例：
    python text_qa.py sample.srt Lucca Marle Crono
"""

from __future__ import annotations

import re
import sys
from pprint import pprint
from typing import Dict, List, Optional

import pysrt
from rapidfuzz import fuzz


# 句末合法标点（中英文混合）
END_PUNCTUATIONS = set(".?!…—。？！；：")
# 末尾包裹符（先剥掉这些再判断末尾字符）
WRAPPING_CHARS = '"\')]」』）"\''
# 双轨对话破折号的识别正则：行首、空格或句末标点后跟 '-' 再跟内容
# 加入 .?! 是为了识别 "Hi there.- How are you?" 这种紧贴在句末标点后的对话
DASH_DIALOG_RE = re.compile(r"(?:^|[\s.?!。？！])-\s*\S")


# ===== 通用工具 =====

def make_issue(srt_index: int, original: str, issue_type: str, suggestion: str) -> Dict:
    """统一构造一条问题记录，方便后续写入报告。"""
    return {
        "srt_index": srt_index,
        "original": original,
        "issue_type": issue_type,
        "suggestion": suggestion,
    }


def load_srt(srt_path: str) -> pysrt.SubRipFile:
    """加载 SRT 文件；UTF-8 失败时自动探测编码（兼容 GBK 等老格式）。"""
    try:
        return pysrt.open(srt_path, encoding="utf-8")
    except UnicodeDecodeError:
        import chardet
        with open(srt_path, "rb") as f:
            detected = chardet.detect(f.read())
        return pysrt.open(srt_path, encoding=detected.get("encoding") or "gbk")


# ===== 规则 1：专有名词拼写检查 =====

def check_proper_nouns(
    sub: pysrt.SubRipItem,
    correct_names: List[str],
    similarity_threshold: int = 80,
) -> List[Dict]:
    """
    在字幕中寻找疑似拼错的专有名词。

    例：correct_names=['Lucca'] → 字幕里出现 'Lucas' 会被标记。

    similarity_threshold 越高越严格（建议 75–90）。
    """
    issues: List[Dict] = []
    text = sub.text
    words = set(re.findall(r"[A-Za-z][A-Za-z'\-]*", text))
    for word in words:
        for correct in correct_names:
            if word == correct:
                continue
            # 太短或长度差距过大都跳过，避免无意义比对
            if len(word) < 3 or len(correct) < 3:
                continue
            if abs(len(word) - len(correct)) > 2:
                continue
            ratio = fuzz.ratio(word.lower(), correct.lower())
            if similarity_threshold <= ratio < 100:
                issues.append(make_issue(
                    sub.index, text,
                    "专有名词拼写疑似错误",
                    f"'{word}' 与正确名字 '{correct}' 相似度 {ratio}%，"
                    f"是否应为 '{correct}'？",
                ))
                break  # 每个单词只匹配一次最相近的人名
    return issues


# ===== 规则 2a：连字符误用 =====

def check_dash_misuse(sub: pysrt.SubRipItem) -> List[Dict]:
    """
    检查"单词中间用连字符"的可疑情况，如 'Help-help me!'。

    启发式：连字符两侧词形相同（忽略大小写）→ 大概率是误用，
    应该是两个独立句子（'Help! Help me!'）。
    """
    issues: List[Dict] = []
    for left, right in re.findall(r"\b([A-Za-z]+)-([A-Za-z]+)\b", sub.text):
        if left.lower() == right.lower():
            issues.append(make_issue(
                sub.index, sub.text,
                "可疑连字符（重复词）",
                f"'{left}-{right}' 疑似断句错误，建议改为 "
                f"'{left.capitalize()}! {right.capitalize()}'",
            ))
    return issues


# ===== 规则 2b：孤立单词 =====

def check_isolated_word(sub: pysrt.SubRipItem) -> List[Dict]:
    """
    检查孤立单词：某一行字幕只有一个词，可能是断句不合理。

    会跳过以 '-' 开头的对话行，避免与双轨台词冲突。
    """
    issues: List[Dict] = []
    for line_no, raw_line in enumerate(sub.text.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("-"):
            continue
        if len(stripped.split()) == 1:
            issues.append(make_issue(
                sub.index, sub.text,
                "孤立单词",
                f"第 {line_no} 行只有一个词 '{stripped}'，断句可能不合理",
            ))
    return issues


# ===== 规则 3：双轨台词格式检查 =====

def check_dual_dialogue_format(sub: pysrt.SubRipItem) -> List[Dict]:
    """
    当一条字幕里出现 2 处及以上 '-' 起头的对话时，按规范检查：
      - 每句对话应单独占一行
      - '-' 必须在行首
      - '-' 后面必须有一个空格
    """
    issues: List[Dict] = []
    text = sub.text
    if len(DASH_DIALOG_RE.findall(text)) < 2:
        return issues  # 不是双轨对话，跳过

    for i, line in enumerate(text.splitlines(), start=1):
        stripped = line.lstrip()

        # (a) 同一行挤了多句对话
        if len(DASH_DIALOG_RE.findall(line)) >= 2:
            issues.append(make_issue(
                sub.index, text,
                "双轨台词：多句对话挤在同一行",
                f"第 {i} 行包含多句对话，应拆成多行，每行以 '- ' 开头",
            ))
            continue

        # (b) 行内有"独立"的 '-' 但不在行首（排除 word-word 这种合法连字符）
        if re.search(r"(?<![A-Za-z])-(?![A-Za-z])", line) and not stripped.startswith("-"):
            issues.append(make_issue(
                sub.index, text,
                "双轨台词：'-' 应在行首",
                f"第 {i} 行的对话破折号不在行首",
            ))

        # (c) 行首是 '-' 但后面没空格（如 "-Hi."）
        if stripped.startswith("-") and not re.match(r"^-\s+\S", stripped):
            issues.append(make_issue(
                sub.index, text,
                "双轨台词：'-' 后缺空格",
                f"第 {i} 行 '{stripped[:30]}' 应改为 '- ...'（破折号后加空格）",
            ))
    return issues


# ===== 规则 4：缺标点 =====

def check_missing_punctuation(sub: pysrt.SubRipItem) -> List[Dict]:
    """检查整条字幕末尾是否缺少句末标点。"""
    issues: List[Dict] = []
    text = sub.text.strip()
    if not text:
        return issues
    # 去掉末尾的引号 / 括号等包裹符再判断
    end = text.rstrip(WRAPPING_CHARS)
    if not end:
        return issues
    last_char = end[-1]
    if last_char in END_PUNCTUATIONS:
        return issues
    # 末尾是字母 / 数字 / 汉字 → 提示缺标点
    if last_char.isalnum() or "\u4e00" <= last_char <= "\u9fff":
        issues.append(make_issue(
            sub.index, sub.text,
            "缺少结尾标点",
            f"末尾字符 '{last_char}' 不是标点，建议补充 句号/问号/感叹号",
        ))
    return issues


# ===== 主流程 =====

def run_text_qa(
    srt_path: str,
    correct_names: Optional[List[str]] = None,
    similarity_threshold: int = 80,
) -> List[Dict]:
    """
    对一个 SRT 文件运行全部文本质检规则。

    返回值: 问题列表，每项是 dict，键为
        srt_index / original / issue_type / suggestion
    """
    correct_names = correct_names or []
    subs = load_srt(srt_path)

    all_issues: List[Dict] = []
    for sub in subs:
        all_issues.extend(check_proper_nouns(sub, correct_names, similarity_threshold))
        all_issues.extend(check_dash_misuse(sub))
        all_issues.extend(check_isolated_word(sub))
        all_issues.extend(check_dual_dialogue_format(sub))
        all_issues.extend(check_missing_punctuation(sub))
    return all_issues


def _print_report(issues: List[Dict]) -> None:
    """用 rich 在终端输出彩色表格；没有 rich 时退化为 pprint。"""
    try:
        from rich.console import Console
        from rich.table import Table

        console = Console()
        console.print(f"\n[bold]共发现 {len(issues)} 处问题[/bold]\n")
        if not issues:
            return
        table = Table(show_lines=True)
        table.add_column("SRT #", style="cyan", no_wrap=True)
        table.add_column("问题类型", style="yellow")
        table.add_column("原文")
        table.add_column("建议", style="green")
        for it in issues:
            table.add_row(
                str(it["srt_index"]),
                it["issue_type"],
                it["original"].replace("\n", " ⏎ "),
                it["suggestion"],
            )
        console.print(table)
    except ImportError:
        pprint(issues)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("用法: python text_qa.py <srt 文件路径> [专有名词1] [专有名词2] ...")
        print("示例: python text_qa.py sample.srt Lucca Marle Crono")
        sys.exit(1)

    srt_file = sys.argv[1]
    names = sys.argv[2:]

    print(f"正在质检：{srt_file}")
    if names:
        print(f"专有名词白名单：{names}")

    found = run_text_qa(srt_file, correct_names=names)
    _print_report(found)

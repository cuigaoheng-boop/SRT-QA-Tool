"""
audio_qa.py
SRT 字幕与音频时间轴对齐质检模块

主要功能：
1. 用 faster-whisper 转写音频，得到每句话和每个词的精确时间戳
2. 通过"词级对齐"找出每条 SRT 字幕真正的语音开始时间
3. 检测"字幕出早"（IN 点早于实际语音）的情况
4. 按帧率换算出"应该后移多少帧"的修复建议

为什么是"词级"而不是"句子级"：
    Whisper 按自然停顿切句，可能把一长串 voice-over 合并为一个大段，
    而 SRT 是按观众阅读节奏切，一段 voice-over 可能拆成 5-10 条字幕。
    用"句级时间"会误判；用"词级时间"就能精确定位每条字幕第一个词的位置。

使用方式：
    python audio_qa.py <音频文件> <字幕文件> [--model small] [--fps 24]
示例：
    python audio_qa.py test_clip.wav test_clip.srt --language en
"""

from __future__ import annotations

import argparse
import os
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import pysrt
from faster_whisper import WhisperModel
from rapidfuzz import fuzz

from text_qa import load_srt


# ===== 默认配置 =====
DEFAULT_MODEL_SIZE = "small"
DEFAULT_FPS = 23.976           # NTSC/Pr 流媒体片段标准帧率（24 × 1000/1001）
DEFAULT_THRESHOLD = 0.2
DEFAULT_DEVICE = "cpu"
DEFAULT_COMPUTE_TYPE = "int8"

# 词级搜索窗口（不对称：往前容忍小抖动，往后才是"出早"检测的真正范围）
BACKWARD_SEARCH_SEC = 0.5
FORWARD_SEARCH_SEC = 3.0
# 加权平均相似度门槛
MATCH_SCORE_THRESHOLD = 70
# 首词相似度门槛（首词决定起始时间，必须更严格）
FIRST_WORD_THRESHOLD = 80
# 其它词最低相似度门槛（防止"a waitress" 误匹配成 "a traitor"）
OTHER_WORD_THRESHOLD = 55

# 自动偏移检测：在音频前 X 秒内找 SRT 前 N 条字幕（用于跳过 slate/leader）
AUTO_OFFSET_SEARCH_SEC = 120.0
AUTO_OFFSET_SAMPLE_COUNT = 20   # 多取样本，抗个别污染
AUTO_OFFSET_TRIM_RATIO = 0.2    # 截尾比例：丢弃头尾各 20% 的离群值再取中位数


# ===== 数据结构 =====

@dataclass
class Word:
    """Whisper 识别出的一个词，带时间戳。"""
    start: float
    end: float
    text: str


@dataclass
class SpeechSegment:
    """Whisper 切出的一句话。"""
    start: float
    end: float
    text: str
    words: List[Word] = field(default_factory=list)


# ===== 音频转写 =====

def transcribe_audio(
    audio_path: str,
    model_size: str = DEFAULT_MODEL_SIZE,
    language: Optional[str] = None,
    device: str = DEFAULT_DEVICE,
    compute_type: str = DEFAULT_COMPUTE_TYPE,
    initial_prompt: Optional[str] = None,
) -> Tuple[List[SpeechSegment], List[Word]]:
    """
    转写音频，同时返回 (句子列表, 词列表)。

    词列表是把所有句子里的词扁平化后的总列表，按时间排序。

    initial_prompt: 可选；提供剧本里的专有名词（人名/地名/品牌）作为
                    Whisper 上下文，能显著提升人名识别准确率（"Nero"
                    不再被识别为"Niro/Narrow"等）。建议来源：剧本 PDF
                    解析后从 ScriptDialogue.character 字段聚合。
    """
    print(f"[1/3] 加载 Whisper 模型: {model_size}（首次运行需下载，约几分钟）")
    # 优先用本地缓存；网络不通时回退到 local_files_only
    try:
        model = WhisperModel(model_size, device=device, compute_type=compute_type)
    except Exception as e:
        if "Proxy" in str(e) or "huggingface" in str(e).lower() or \
           "Connection" in str(e) or "403" in str(e):
            print("   ⚠️  网络受限；尝试用本地缓存的模型...")
            os.environ["HF_HUB_OFFLINE"] = "1"
            model = WhisperModel(model_size, device=device,
                                 compute_type=compute_type)
        else:
            raise

    if initial_prompt:
        # 限制长度（Whisper 上下文 224 tokens，约 1000 字符）
        if len(initial_prompt) > 800:
            initial_prompt = initial_prompt[:800]
        print(f"      📝 加载了 {len(initial_prompt.split())} 个剧本专有名词作为提示词")
    print(f"[2/3] 转写音频: {audio_path}")
    segments_iter, info = model.transcribe(
        audio_path,
        language=language,
        beam_size=5,
        vad_filter=True,
        vad_parameters=dict(min_silence_duration_ms=500),
        word_timestamps=True,
        initial_prompt=initial_prompt,
    )

    total_duration = float(getattr(info, "duration", 0) or 0)
    if total_duration > 0:
        print(f"      音频总时长 {total_duration / 60:.1f} 分钟，"
              f"开始转写（进度每 60s 报告一次）...")

    segments: List[SpeechSegment] = []
    all_words: List[Word] = []
    next_progress_at = 60.0  # 下次报告进度的音频时间点
    for seg in segments_iter:
        words: List[Word] = []
        if seg.words:
            for w in seg.words:
                word_obj = Word(
                    start=float(w.start),
                    end=float(w.end),
                    text=w.word.strip(),
                )
                words.append(word_obj)
                all_words.append(word_obj)
        segments.append(SpeechSegment(
            start=float(seg.start),
            end=float(seg.end),
            text=seg.text.strip(),
            words=words,
        ))
        # 简易进度反馈：每跨越 60s 音频就打一行
        if total_duration > 0 and seg.end >= next_progress_at:
            pct = min(100, int(seg.end / total_duration * 100))
            print(f"      ⏳ 已处理 {seg.end / 60:.1f}/{total_duration / 60:.1f} 分钟 "
                  f"({pct}%) | 累计 {len(segments)} 句 / {len(all_words)} 词")
            next_progress_at += 60.0

    print(f"[3/3] 转写完成: {len(segments)} 句 / {len(all_words)} 词，"
          f"语言={info.language}（置信度 {info.language_probability:.2f}）")
    return segments, all_words


def _audio_fingerprint(audio_path: str, fstat) -> str:
    """读音频文件的「内容指纹」：size + 前 64KB md5。

    这个指纹只看文件内容，不看路径/文件名/mtime，所以同样的 WAV
    在服务器或本地副本拿到的指纹完全一致 → cache 可跨路径共享。
    """
    import hashlib
    head_md5 = hashlib.md5()
    try:
        with open(audio_path, "rb") as f:
            head_md5.update(f.read(64 * 1024))
    except Exception:
        head_md5.update(b"err")
    return f"{fstat.st_size}|{head_md5.hexdigest()[:12]}"


def transcribe_audio_cached(
    audio_path: str,
    model_size: str = DEFAULT_MODEL_SIZE,
    language: Optional[str] = None,
    device: str = DEFAULT_DEVICE,
    compute_type: str = DEFAULT_COMPUTE_TYPE,
    cache_dir: str = ".whisper_cache",
    initial_prompt: Optional[str] = None,
) -> Tuple[List[SpeechSegment], List[Word]]:
    """
    带缓存的转写。Cache key 由「音频内容指纹（不依赖路径）+ 模型 + 语言
    + prompt 哈希」组成。所以：

      ✅ 同一个 WAV 在 /Volumes/server/ 或 /Users/me/local/ 都命中同一缓存
      ✅ 文件名改了也命中（因为指纹只看 size + 前 64KB 内容）
      ❌ 模型/语言/prompt 变了 → 重新转写
    """
    import json, hashlib, os

    try:
        fstat = os.stat(audio_path)
    except FileNotFoundError:
        raise FileNotFoundError(f"音频文件不存在: {audio_path}")

    # 缓存 key：内容指纹 + 模型 + 语言 + prompt
    fingerprint = _audio_fingerprint(audio_path, fstat)
    prompt_tag = ""
    if initial_prompt:
        prompt_tag = "|p:" + hashlib.md5(
            initial_prompt[:200].encode()
        ).hexdigest()[:6]
    key_data = (
        f"{fingerprint}|{model_size}|{language or 'auto'}{prompt_tag}"
    )
    key = hashlib.md5(key_data.encode()).hexdigest()[:16]
    cache_path = os.path.join(cache_dir, f"whisper_{key}.json")

    # ===== 兼容旧 key（按 basename）→ 找到就迁移 =====
    legacy_keys = []
    basename = os.path.basename(audio_path)
    legacy_keys.append(
        f"{basename}|{fstat.st_size}|{model_size}|{language or 'auto'}{prompt_tag}"
    )
    legacy_keys.append(
        f"{audio_path}|{fstat.st_size}|{int(fstat.st_mtime)}|{model_size}|{language or 'auto'}"
    )
    if not os.path.exists(cache_path):
        for lk in legacy_keys:
            lp = os.path.join(
                cache_dir,
                f"whisper_{hashlib.md5(lk.encode()).hexdigest()[:16]}.json",
            )
            if os.path.exists(lp):
                print(f"[2/3] ♻️  迁移旧缓存 → {os.path.basename(cache_path)}")
                os.makedirs(cache_dir, exist_ok=True)
                os.rename(lp, cache_path)
                break

    # 还可能因为路径变动产生陈旧 key 的缓存；用音频真实时长匹配兜底
    # 但只在没有 prompt 时启用此兜底，否则会把无 prompt 的旧缓存误用为有 prompt 的结果
    if not os.path.exists(cache_path) and not initial_prompt and os.path.isdir(cache_dir):
        try:
            import wave as _wave
            with _wave.open(audio_path, "rb") as _wf:
                expected_dur = _wf.getnframes() / _wf.getframerate()
        except Exception:
            expected_dur = None

        if expected_dur:
            for fname in os.listdir(cache_dir):
                if not fname.startswith("whisper_") or not fname.endswith(".json"):
                    continue
                cand = os.path.join(cache_dir, fname)
                try:
                    with open(cand, "r", encoding="utf-8") as cf:
                        cand_data = json.load(cf)
                    last_end = max(
                        (w["end"] for s in cand_data.get("segments", [])
                         for w in s.get("words", [])), default=0,
                    )
                    # 转写覆盖时长应该 ≥ 音频时长的 90%（VAD 可能跳过末尾静音）
                    if last_end > 100 and abs(last_end - expected_dur) < 30:
                        print(f"[2/3] 🔎 时长匹配复用旧缓存: {fname} "
                              f"(覆盖 {last_end:.1f}s ≈ 音频 {expected_dur:.1f}s)")
                        os.rename(cand, cache_path)
                        break
                except Exception:
                    continue

    if os.path.exists(cache_path):
        print(f"[2/3] ⚡ 命中转写缓存: {cache_path}")
        with open(cache_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        segments: List[SpeechSegment] = []
        all_words: List[Word] = []
        for s in data["segments"]:
            words = [Word(**w) for w in s.get("words", [])]
            segments.append(SpeechSegment(
                start=s["start"], end=s["end"], text=s["text"], words=words,
            ))
            all_words.extend(words)
        print(f"      已加载 {len(segments)} 句 / {len(all_words)} 词")
        return segments, all_words

    segments, all_words = transcribe_audio(
        audio_path, model_size=model_size, language=language,
        device=device, compute_type=compute_type,
        initial_prompt=initial_prompt,
    )
    # 缓存写入用 try/except 包起来：哪怕只读盘也别让主流程崩，
    # 否则用户白等几分钟转写。
    try:
        os.makedirs(cache_dir, exist_ok=True)
        with open(cache_path, "w", encoding="utf-8") as f:
            json.dump({
                "segments": [
                    {
                        "start": s.start, "end": s.end, "text": s.text,
                        "words": [{"start": w.start, "end": w.end,
                                    "text": w.text} for w in s.words],
                    }
                    for s in segments
                ],
            }, f, ensure_ascii=False)
        print(f"      💾 转写已缓存: {cache_path}（下次自动复用）")
    except (OSError, PermissionError) as e:
        print(f"      ⚠️  缓存写入失败（不影响本次结果）: {e}")
        print(f"         路径: {cache_path}")
        print(f"         建议：在 GUI 调用时传 --cache-dir <可写目录>")
    return segments, all_words


# ===== 时间换算 =====

def srt_time_to_seconds(t) -> float:
    """pysrt 时间对象 → 浮点秒。"""
    return t.ordinal / 1000.0


def seconds_to_frames(seconds: float, fps: float) -> int:
    """秒数 → 帧数（四舍五入）。支持 23.976 这种小数帧率。"""
    return int(round(abs(seconds) * fps))


# ===== 词级对齐 =====

_WORD_RE = re.compile(r"[A-Za-z0-9\u4e00-\u9fff']+")


def _normalize_word(s: str) -> str:
    """统一去标点 + 小写，用于词与词之间的匹配。"""
    return re.sub(r"[^\w]", "", s).lower()


def _extract_sub_tokens(sub_text: str) -> List[str]:
    """从字幕文本里提取词序列（小写、去标点、去对话破折号）。"""
    cleaned = re.sub(r"^[-\s]+", "", sub_text, flags=re.MULTILINE)
    return [_normalize_word(w) for w in _WORD_RE.findall(cleaned)]


def find_speech_start(
    sub: pysrt.SubRipItem,
    all_words: List[Word],
    backward_sec: float = BACKWARD_SEARCH_SEC,
    forward_sec: float = FORWARD_SEARCH_SEC,
    score_threshold: float = MATCH_SCORE_THRESHOLD,
    debug: bool = False,
) -> Optional[Tuple[float, str]]:
    """
    词级对齐：找出该字幕"真正开始说话"的时间。

    策略：
        1. 取字幕的前 1-3 个词作为"指纹"
        2. 在不对称窗口 [srt_start - backward_sec, srt_end + forward_sec] 内找匹配
           （往后偏多，因为"出早"问题的本质是语音晚于字幕）
        3. 合格匹配中，取离 SRT 时间最近的
        4. 返回（开始秒数, 匹配到的词序列）；无匹配返回 None
    """
    srt_start = srt_time_to_seconds(sub.start)
    srt_end = srt_time_to_seconds(sub.end)

    target = _extract_sub_tokens(sub.text)
    if not target:
        if debug:
            print(f"\n[DEBUG SRT #{sub.index}] 无可用 token，跳过")
        return None

    n = min(3, len(target))
    target_seq = target[:n]

    win_start = srt_start - backward_sec
    win_end = srt_end + forward_sec
    candidates = [w for w in all_words if win_start <= w.start <= win_end]

    if debug:
        print(f"\n[DEBUG SRT #{sub.index}] {'=' * 50}")
        print(f"  文本     : {sub.text!r}")
        print(f"  SRT 时间 : [{srt_start:.3f}, {srt_end:.3f}]s")
        print(f"  目标指纹 : {target_seq}  (取前 {n} 词)")
        print(f"  搜索窗口 : [{win_start:.3f}, {win_end:.3f}]s "
              f"(往前{backward_sec}s / 往后{forward_sec}s)")
        print(f"  窗口内 Whisper 词数: {len(candidates)}")
        if candidates:
            preview = candidates[:15]
            print(f"  窗口词预览 (前 {len(preview)}):")
            for w in preview:
                print(f"    {w.start:7.3f}s  {w.text!r}")

    if len(candidates) < n:
        if debug:
            print(f"  → 候选词不足（<{n}），跳过")
        return None

    qualified: List[Tuple[float, float, int]] = []
    weights = [1.0, 0.7, 0.5][:n]
    weight_sum = sum(weights)
    for i in range(len(candidates) - n + 1):
        cand_seq = [_normalize_word(candidates[i + j].text) for j in range(n)]
        per_word_scores = [fuzz.ratio(a, b) for a, b in zip(target_seq, cand_seq)]

        # 首词必须高度相似（决定起始时间）
        if per_word_scores[0] < FIRST_WORD_THRESHOLD:
            continue
        # 其它词也必须达到最低分（防止 "a waitress" 误匹配 "a traitor"）
        if any(s < OTHER_WORD_THRESHOLD for s in per_word_scores[1:]):
            continue

        weighted_total = sum(s * w for s, w in zip(per_word_scores, weights))
        score = weighted_total / weight_sum
        if score < score_threshold:
            continue
        dist = abs(candidates[i].start - srt_start)
        qualified.append((dist, -score, i))

    if debug:
        if qualified:
            print(f"  合格匹配（前 5，按距离排序）:")
            for d, neg_s, i in sorted(qualified)[:5]:
                words = " ".join(candidates[i + j].text for j in range(n))
                print(f"    dist={d:6.3f}s  score={-neg_s:5.1f}  "
                      f"start={candidates[i].start:7.3f}s  '{words}'")
        else:
            print(f"  ✗ 无合格匹配（首词须 ≥{FIRST_WORD_THRESHOLD}, "
                  f"加权平均 ≥{score_threshold}）")

    if not qualified:
        return None

    qualified.sort()
    idx = qualified[0][2]
    matched_text = " ".join(candidates[idx + j].text for j in range(n)).strip()

    if debug:
        offset = candidates[idx].start - srt_start
        print(f"  → 选定语音起始: {candidates[idx].start:.3f}s  '{matched_text}'")
        print(f"  → 偏差: {offset:+.3f}s")

    return candidates[idx].start, matched_text


# ===== 自动检测音频偏移（跳过 slate / leader / EPISODE 卡） =====

def shift_words(words: List[Word], offset: float) -> List[Word]:
    """所有词的时间戳减去 offset；用于把音频坐标系对齐到 SRT 坐标系。"""
    if offset == 0:
        return words
    return [Word(start=w.start - offset, end=w.end - offset, text=w.text) for w in words]


def auto_detect_offset(
    subs,
    all_words: List[Word],
    sample_count: int = AUTO_OFFSET_SAMPLE_COUNT,
    early_search_sec: float = AUTO_OFFSET_SEARCH_SEC,
) -> Tuple[Optional[float], float, List[float]]:
    """
    自动检测"音频比 SRT 晚多少秒"（即音频前面有多少 slate/leader/EPISODE 卡）。

    算法：
        1. 从 SRT 前几条里挑选词数 ≥3 的字幕作为样本
        2. 对每条样本，在音频前 early_search_sec 秒里找文本最佳匹配
        3. 偏移 = 匹配位置 - SRT 标注时间
        4. 多个样本取中位数，并计算"一致度"作为可信度

    返回：(中位数偏移, 可信度 0-1, 所有检出偏移)
    无法检测时返回 (None, 0, [])
    """
    samples = []
    for sub in subs:
        target = _extract_sub_tokens(sub.text)
        if len(target) >= 3:
            samples.append((sub, target))
        if len(samples) >= sample_count:
            break
    if not samples:
        return None, 0.0, []

    early_words = [w for w in all_words if w.start < early_search_sec]
    if len(early_words) < 5:
        return None, 0.0, []

    detected: List[float] = []
    for sub, target in samples:
        srt_start = srt_time_to_seconds(sub.start)
        n = min(3, len(target))
        target_seq = target[:n]
        weights = [1.0, 0.7, 0.5][:n]
        weight_sum = sum(weights)

        best_offset: Optional[float] = None
        best_score = 0.0
        for i in range(len(early_words) - n + 1):
            cand_seq = [_normalize_word(early_words[i + j].text) for j in range(n)]
            first_score = fuzz.ratio(target_seq[0], cand_seq[0])
            if first_score < FIRST_WORD_THRESHOLD:
                continue
            weighted_total = sum(
                fuzz.ratio(a, b) * w for a, b, w in zip(target_seq, cand_seq, weights)
            )
            score = weighted_total / weight_sum
            if score < MATCH_SCORE_THRESHOLD:
                continue
            if score > best_score:
                best_score = score
                best_offset = early_words[i].start - srt_start
        if best_offset is not None:
            detected.append(best_offset)

    if not detected:
        return None, 0.0, []

    # 截尾中位数：先排序，丢弃头尾各 20% 的离群值，再取中位数
    sorted_off = sorted(detected)
    n = len(sorted_off)
    if n >= 5:
        drop = max(1, int(n * AUTO_OFFSET_TRIM_RATIO))
        trimmed = sorted_off[drop : n - drop] if n - 2 * drop >= 1 else sorted_off
    else:
        trimmed = sorted_off
    median = trimmed[len(trimmed) // 2]

    # 一致度：多少个原始样本落在 median ± 0.5s 内
    consistent = sum(1 for o in detected if abs(o - median) <= 0.5)
    confidence = consistent / len(detected)
    return median, confidence, detected


# ===== 偏差检测 =====

def check_early_subtitle(
    sub: pysrt.SubRipItem,
    all_words: List[Word],
    threshold: float = DEFAULT_THRESHOLD,
    fps: float = DEFAULT_FPS,
    debug: bool = False,
) -> Optional[Dict]:
    """
    单条字幕的"出早"检测：
        当字幕 IN 点比对齐到的语音首词 早超过 threshold 秒 → 报错。
    """
    result = find_speech_start(sub, all_words, debug=debug)
    if result is None:
        if debug:
            print(f"  [SRT #{sub.index}] 跳过（无可信匹配）")
        return None
    speech_start, matched_text = result

    srt_start = srt_time_to_seconds(sub.start)
    offset = speech_start - srt_start
    if offset <= threshold:
        return None

    frames = seconds_to_frames(offset, fps)
    return {
        "srt_index": sub.index,
        "srt_timecode": f"{sub.start} --> {sub.end}",
        "original": sub.text,
        "matched_speech": matched_text,
        "speech_start_sec": round(speech_start, 3),
        "offset_seconds": round(offset, 3),
        "suggestion": f"IN 点后移约 {frames} 帧（{offset:.2f}s @ {fps}fps）",
    }


def run_audio_qa(
    audio_path: str,
    srt_path: str,
    model_size: str = DEFAULT_MODEL_SIZE,
    language: Optional[str] = None,
    threshold: float = DEFAULT_THRESHOLD,
    fps: float = DEFAULT_FPS,
    debug_index: Optional[int] = None,
    audio_offset: Optional[float] = None,
) -> List[Dict]:
    """
    主入口：转写音频 + 自动检测/应用音频偏移 + 对每条字幕检测出早偏差。

    audio_offset:
        None  → 自动检测（推荐，处理 slate/leader 自动跳过）
        0     → 不应用偏移
        其它  → 手动指定的"音频前置非节目内容"秒数
    """
    _, all_words = transcribe_audio(audio_path, model_size=model_size, language=language)
    subs = load_srt(srt_path)

    # 解析音频偏移
    if audio_offset is None:
        detected, conf, samples = auto_detect_offset(subs, all_words)
        if detected is None:
            print("\n⚠️  自动检测音频偏移失败，假设无偏移。"
                  "若已知偏移可加 --audio-offset N 手动指定。\n")
            audio_offset = 0.0
        else:
            sign = "+" if detected >= 0 else ""
            samples_str = ", ".join(f"{o:+.2f}" for o in samples)
            print(
                f"\n🔍 自动检测音频偏移: {sign}{detected:.3f}s  "
                f"(可信度 {conf:.0%}, 样本 [{samples_str}])"
            )
            if conf < 0.6:
                print("   ⚠️  可信度偏低，结果仅供参考；如需手动覆盖请加 --audio-offset N")
            else:
                print(f"   说明：音频前 {detected:.2f}s 视为 slate/leader/EPISODE 卡，已自动对齐\n")
            audio_offset = detected
    elif audio_offset != 0:
        print(f"\n📌 使用手动指定的音频偏移: {audio_offset:+.3f}s\n")

    # 应用偏移：把 Whisper 时间向前平移，对齐到 SRT 坐标系
    aligned_words = shift_words(all_words, audio_offset)

    issues: List[Dict] = []
    for sub in subs:
        is_debug = (debug_index is not None and sub.index == debug_index)
        issue = check_early_subtitle(
            sub, aligned_words, threshold=threshold, fps=fps, debug=is_debug,
        )
        if issue:
            # 报告里同时给出"原始音频时间"（方便用户在播放器里跳过去验证）
            issue["audio_time_raw"] = round(issue["speech_start_sec"] + audio_offset, 3)
            issues.append(issue)
    return issues


# ===== 终端美化输出 =====

def _shorten(s: str, n: int = 40) -> str:
    """超过 n 字截断 + 省略号；换行替换为 ⏎。"""
    s = s.replace("\n", " ⏎ ")
    return s if len(s) <= n else s[: n - 1] + "…"


def _print_report(issues: List[Dict], fps: float, threshold: float) -> None:
    try:
        from rich.console import Console
        from rich.table import Table

        console = Console()
        console.print(
            f"\n[bold]共发现 {len(issues)} 条字幕出早[/bold]"
            f"  (阈值 {threshold}s, 帧率 {fps}fps)\n"
        )
        if not issues:
            console.print("[green]全部字幕时间轴均在容差范围内 ✓[/green]")
            return

        table = Table(show_lines=True, expand=True)
        table.add_column("#", style="cyan", no_wrap=True, width=4)
        table.add_column("SRT 时间", style="magenta", no_wrap=True, width=13)
        table.add_column("语音\n(对齐后)", style="magenta dim", no_wrap=True, width=9)
        table.add_column("WAV 原\n始时刻", style="yellow dim", no_wrap=True, width=9)
        table.add_column("字幕原文", overflow="fold", ratio=3)
        table.add_column("AI 首词", style="dim", overflow="fold", ratio=2)
        table.add_column("偏差", style="red", justify="right", no_wrap=True, width=7)
        table.add_column("建议", style="green", overflow="fold", ratio=2)
        for it in issues:
            srt_in = it["srt_timecode"].split(" --> ")[0]
            raw_audio = it.get("audio_time_raw", it["speech_start_sec"])
            table.add_row(
                str(it["srt_index"]),
                srt_in,
                f"{it['speech_start_sec']:.2f}s",
                f"{raw_audio:.2f}s",
                _shorten(it["original"], 60),
                it["matched_speech"],
                f"+{it['offset_seconds']}s",
                it["suggestion"],
            )
        console.print(table)
    except ImportError:
        from pprint import pprint
        pprint(issues)


# ===== CLI =====

def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="SRT 字幕与音频的时间轴对齐质检（词级精度）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("audio", help="音频文件路径 (WAV/MP3/M4A 均可)")
    p.add_argument("srt", help="SRT 字幕文件路径")
    p.add_argument("--model", default=DEFAULT_MODEL_SIZE,
                   help="Whisper 模型大小: tiny/base/small/medium/large-v3")
    p.add_argument("--language", default=None,
                   help="指定语言代码 (zh/en/ja...)，不填则自动检测")
    p.add_argument("--fps", type=float, default=DEFAULT_FPS,
                   help="视频帧率，支持小数（如 23.976、29.97）")
    p.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD,
                   help="偏差阈值（秒），超过该值才报警")
    p.add_argument("--debug-index", type=int, default=None,
                   help="对指定 SRT 序号打印详细对齐调试信息")
    p.add_argument("--audio-offset", type=float, default=None,
                   help="音频开头非节目内容的秒数 (slate+EPISODE卡)；"
                        "不填则自动检测；填 0 则关闭")
    return p.parse_args()


if __name__ == "__main__":
    args = _parse_args()
    found = run_audio_qa(
        audio_path=args.audio,
        srt_path=args.srt,
        model_size=args.model,
        language=args.language,
        threshold=args.threshold,
        fps=args.fps,
        debug_index=args.debug_index,
        audio_offset=args.audio_offset,
    )
    _print_report(found, fps=args.fps, threshold=args.threshold)

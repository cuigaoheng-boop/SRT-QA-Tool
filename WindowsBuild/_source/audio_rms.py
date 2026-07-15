"""
audio_rms.py
============

非 ASR 路线的音频时间轴分析：仅靠 RMS 能量包络判断 SRT 的入/出点是否对齐。

设计灵感来自 Claude QA 工作流，但修正了它的几个关键 bug：

  1. Claude 的 IN 检测用 ±1.0s 大窗口 + "找第一个超阈帧"
     → 导致前一句的尾音/换镜的开头音被误判
     → 本模块改为 ±0.3s 极小窗口（剪辑公差物理上限）

  2. Claude 的 OUT 检测用 before/after RMS 比值，命名和逻辑反向
     → 本模块改为"找 SRT 时段内最后一个有声帧"，
        delta = 实际语音结束时刻 - SRT.end
        delta > 0  → 字幕过早消失（演员还在说）= OUT 太早
        delta < -0.3 → 字幕拖延（人早说完了）= OUT 太晚

  3. Claude 没做平滑 + 没全局复用
     → 本模块一次性读全段、计算 50ms 平滑的全局 RMS 包络，
        所有逐条 SRT 的查询都基于这个全局数组（速度 + 一致性）

不依赖 ASR，可作为 Whisper 路线的独立交叉验证。
"""

from __future__ import annotations

import json
import os
import subprocess
import wave
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

import numpy as np


# ===== 配置常量 =====
RMS_FRAME_MS = 10.0             # 单帧时长（10ms）
RMS_SMOOTH_FRAMES = 5           # 滑动平均窗口（5×10ms = 50ms）
TARGET_SR = 16000               # 重采样目标采样率

# IN 点检测
ONSET_SEARCH_HALF_SEC = 0.30    # 在 SRT IN 点前后各 0.3s 内搜索
ONSET_BG_WIN = (-0.30, -0.05)   # 背景估计的时间窗（相对 SRT IN）
# 偏差 > 0.20s 才报警（约 5 帧 @ 23.976）；低于此值视为剪辑正常公差
ONSET_OFFSET_REPORT = 0.20

# OUT 点检测
OUT_EXTEND_SEC = 0.40           # 往后扩展 0.4s 看演员是否还在说
OUT_EARLY_THRESHOLD = 0.20      # 演员还在说 > 0.20s = OUT 太早
OUT_LATE_THRESHOLD = 0.40       # 字幕拖延 > 0.40s = OUT 太晚

# 间隙人声活动
GAP_MIN_DURATION = 0.5          # 间隙短于 0.5s 不分析
GAP_VOICED_RATIO_THRESHOLD = 0.30   # 30% 帧超阈才认为"间隙里有人声"


# ===== 数据结构 =====

@dataclass
class AudioInfo:
    """ffprobe 解出来的音频元信息。"""
    duration_sec: float
    sample_rate: int
    channels: int
    codec: str
    bit_depth: Optional[int]


# ===== 预检 =====

def _find_ffprobe() -> Optional[str]:
    """优先 imageio-ffmpeg 自带的 ffmpeg/ffprobe，避免依赖系统安装。"""
    try:
        import imageio_ffmpeg
        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        # imageio 只带 ffmpeg，没有 ffprobe；尝试同目录
        ffprobe = os.path.join(os.path.dirname(ffmpeg), "ffprobe")
        if os.path.exists(ffprobe):
            return ffprobe
    except Exception:
        pass
    # 系统 PATH 兜底
    for p in os.environ.get("PATH", "").split(os.pathsep):
        cand = os.path.join(p, "ffprobe")
        if os.path.exists(cand):
            return cand
    return None


def preflight_audio(wav_path: str) -> AudioInfo:
    """
    音频预检：
      - 文件存在且可读
      - 用 ffprobe 拿到 codec/sr/channels/duration
      - 失败时优雅降级到 wave 模块
    """
    if not os.path.exists(wav_path):
        raise FileNotFoundError(f"音频文件不存在: {wav_path}")
    size_mb = os.path.getsize(wav_path) / 1024 / 1024

    ffprobe = _find_ffprobe()
    if ffprobe:
        try:
            res = subprocess.run(
                [ffprobe, "-v", "error", "-print_format", "json",
                 "-show_format", "-show_streams", wav_path],
                capture_output=True, text=True, timeout=30,
            )
            if res.returncode == 0:
                meta = json.loads(res.stdout)
                stream = next(
                    (s for s in meta.get("streams", []) if s.get("codec_type") == "audio"),
                    None,
                )
                fmt = meta.get("format", {})
                if stream:
                    return AudioInfo(
                        duration_sec=float(fmt.get("duration", 0)),
                        sample_rate=int(stream.get("sample_rate", 0)),
                        channels=int(stream.get("channels", 0)),
                        codec=stream.get("codec_name", "?"),
                        bit_depth=stream.get("bits_per_sample") or None,
                    )
        except Exception:
            pass  # 降级到 wave

    # 降级：用 wave 模块（只支持 PCM WAV）
    try:
        with wave.open(wav_path, "rb") as f:
            sr = f.getframerate()
            ch = f.getnchannels()
            n = f.getnframes()
            sw = f.getsampwidth()
            return AudioInfo(
                duration_sec=n / sr,
                sample_rate=sr,
                channels=ch,
                codec=f"pcm_s{sw*8}le",
                bit_depth=sw * 8,
            )
    except wave.Error as e:
        raise RuntimeError(
            f"音频预检失败: {e}（请确认 {wav_path} 是 PCM WAV，或安装 ffmpeg/ffprobe）"
        )


# ===== 加载 + 降采样 =====

def _load_wav_downsampled(wav_path: str, target_sr: int = TARGET_SR) -> Tuple[np.ndarray, int]:
    """
    加载 WAV 并下采样到目标采样率（默认 16kHz）。
    立体声 → 单声道（双通道平均）。
    16/24/32-bit PCM 都支持。

    返回 (data: np.float32, sr: int)。
    """
    with wave.open(wav_path, "rb") as f:
        sr = f.getframerate()
        channels = f.getnchannels()
        sample_width = f.getsampwidth()
        n_frames = f.getnframes()
        raw = f.readframes(n_frames)

    if sample_width == 2:
        dtype = np.int16
        scale = 1.0
    elif sample_width == 1:
        dtype = np.uint8
        # uint8 偏移 128
        data = (np.frombuffer(raw, dtype=dtype).astype(np.float32) - 128.0) * 256.0
        return _finalize_data(data, channels, sr, target_sr)
    elif sample_width == 4:
        dtype = np.int32
        scale = 1.0 / 65536.0  # 缩小到 int16 数量级，让阈值常数复用
    else:
        raise ValueError(f"不支持的位深: {sample_width*8}-bit")

    data = np.frombuffer(raw, dtype=dtype).astype(np.float32) * scale
    return _finalize_data(data, channels, sr, target_sr)


def _finalize_data(data: np.ndarray, channels: int, sr: int,
                   target_sr: int) -> Tuple[np.ndarray, int]:
    if channels == 2:
        data = data.reshape(-1, 2).mean(axis=1)
    # 简单整数因子下采样（速度优先；anti-alias 对 RMS 影响小可忽略）
    if sr > target_sr and sr % target_sr == 0:
        factor = sr // target_sr
        data = data[::factor]
        sr = target_sr
    return data, sr


# ===== 分析器主类 =====

class AudioRMSAnalyzer:
    """
    一次性加载整段音频并构建全局 RMS 包络，
    对外提供"逐条 SRT 查询"的 IN/OUT/间隙分析方法。

    单次 init 大致开销：33 分钟 16kHz 单声道 → 60MB 内存 + 1-2s 计算。
    """

    def __init__(self, wav_path: str, verbose: bool = True):
        self.wav_path = wav_path
        self.info = preflight_audio(wav_path)
        if verbose:
            print(
                f"[音频预检] {os.path.basename(wav_path)} | "
                f"{self.info.codec} | "
                f"{self.info.sample_rate} Hz | "
                f"{self.info.channels} ch | "
                f"{self.info.duration_sec:.1f}s"
            )

        if verbose:
            print(f"[RMS] 加载并降采样到 {TARGET_SR} Hz 单声道…")
        self.data, self.sr = _load_wav_downsampled(wav_path)

        if verbose:
            print(f"[RMS] 计算全局能量包络（10ms 帧 + 50ms 平滑）…")
        self.rms = self._build_envelope()
        self.frames_per_sec = 1000.0 / RMS_FRAME_MS  # = 100

        # 全局背景/峰值（用百分位抗"持续说话/沉默"的污染）
        self.bg_rms_global = float(np.percentile(self.rms, 10))
        self.peak_rms_global = float(np.percentile(self.rms, 99))

        if verbose:
            print(
                f"[RMS] 共 {len(self.rms)} 帧 ≈ {len(self.rms)/100:.1f}s | "
                f"bg≈{self.bg_rms_global:.0f}  peak≈{self.peak_rms_global:.0f}"
            )

    # ---- 内部 ----

    def _build_envelope(self) -> np.ndarray:
        """向量化计算 10ms 帧 RMS + 50ms 滑动平均。"""
        frame_size = int(self.sr * RMS_FRAME_MS / 1000)
        n_frames = len(self.data) // frame_size
        if n_frames == 0:
            return np.array([], dtype=np.float32)
        trimmed = self.data[: n_frames * frame_size].reshape(n_frames, frame_size)
        # float64 求平方，避免 int16 平方时溢出
        rms = np.sqrt(np.mean(trimmed.astype(np.float64) ** 2, axis=1))
        # 50ms 滑动平均
        kernel = np.ones(RMS_SMOOTH_FRAMES) / RMS_SMOOTH_FRAMES
        return np.convolve(rms, kernel, mode="same").astype(np.float32)

    def _idx(self, t_sec: float) -> int:
        return int(round(t_sec * 100))

    def _slice(self, start_sec: float, end_sec: float) -> np.ndarray:
        i = max(0, self._idx(start_sec))
        j = min(len(self.rms), self._idx(end_sec))
        if j <= i:
            return np.array([], dtype=np.float32)
        return self.rms[i:j]

    # ---- IN 点偏差检测（基于"上升事件"，避免窗口边界假象） ----

    def detect_in_offset(self, sub_in_sec: float) -> Optional[Dict]:
        """
        找 SRT IN 点附近的"语音上升事件"（quiet → loud 转变）。

        关键设计（修正 Claude 的窗口边界 bug）：
          - 不报"窗口内第一个超阈帧"，而是要求"过去 100ms 是静的、当前 30ms 是响的"
          - 这样能跳过"持续说话"段的中间任何高能帧，只锁定真正的"开口瞬间"
          - 找不到清晰的上升事件 → 返回 "ambiguous"（连续说话/无声）

        offset > 0 = SRT 出早（onset 在字幕之后，字幕在前）
        offset < 0 = SRT 出晚（onset 在字幕之前，语音先来）
        """
        if sub_in_sec < 0.6 or sub_in_sec > self.info.duration_sec - 0.6:
            return None

        # 用 ±0.6s 上下文里最低的 50ms 估计真实背景
        context = self._slice(sub_in_sec - 0.6, sub_in_sec + 0.6)
        if len(context) < 50:
            return None
        bg = float(np.mean(np.sort(context)[:5]))
        bg = max(bg, 30.0)  # 防止 bg=0 导致阈值塌
        local_peak = float(np.max(context))
        threshold = max(bg * 3.0, local_peak * 0.10)

        # 整体能量太低 → 这个 SRT 时段根本没语音
        if local_peak < self.bg_rms_global * 1.5 and local_peak < 200.0:
            return {
                "offset_sec": None,
                "verdict": "silent_window",
                "bg": bg, "peak": local_peak, "threshold": threshold,
            }

        i0 = self._idx(sub_in_sec - ONSET_SEARCH_HALF_SEC)
        i1 = self._idx(sub_in_sec + ONSET_SEARCH_HALF_SEC)
        # 上升检测需要往前看 100ms (10 帧)
        if i0 < 15 or i1 > len(self.rms) - 5:
            return None

        onset_idx = None
        for i in range(i0, i1):
            cur30 = float(np.mean(self.rms[i:i + 3]))             # 当前 30ms 必须够响
            past100 = float(np.mean(self.rms[i - 15:i - 5]))       # 50-150ms 之前必须够静
            if cur30 < threshold:
                continue
            if past100 > threshold * 0.5:
                continue  # 不是干净的"由静转响"
            onset_idx = i
            break

        if onset_idx is None:
            # 没找到清晰上升 → 多半是连续说话或纯静音段
            return {
                "offset_sec": None,
                "verdict": "ambiguous",
                "bg": bg, "peak": local_peak, "threshold": threshold,
            }

        onset_time = onset_idx * 0.01
        offset = onset_time - sub_in_sec   # 正值 = SRT 出早

        if abs(offset) <= ONSET_OFFSET_REPORT:
            verdict = "ok"
        elif offset > 0:
            verdict = "srt_early"
        else:
            verdict = "srt_late"

        return {
            "offset_sec": float(offset),
            "verdict": verdict,
            "bg": bg, "peak": local_peak, "threshold": threshold,
            "onset_time": float(onset_time),
        }

    # ---- OUT 点异常检测（基于"下降事件"） ----

    def detect_out_anomaly(self, sub_in_sec: float,
                           sub_out_sec: float) -> Optional[Dict]:
        """
        找 OUT 点附近的"语音下降事件"（loud → quiet 转变）。

        逻辑：
          - 真实语音结束时刻 = "过去 30ms 还在响、未来 200ms 安静"的瞬间
          - delta = 真实结束 - sub_out
          - delta >  0.15s → OUT 太早（演员还在说，字幕过早消失）
          - delta < -0.30s → OUT 太晚（人早停了，字幕拖延）
        """
        if sub_out_sec > self.info.duration_sec - 0.6:
            return None
        if sub_out_sec <= sub_in_sec:
            return None

        # 用 SRT 时段内 + 后扩展 0.5s 的上下文估计 bg
        context = self._slice(max(0.0, sub_in_sec - 0.2),
                              sub_out_sec + 0.5)
        if len(context) < 30:
            return None
        bg = float(np.mean(np.sort(context)[:5]))
        bg = max(bg, 30.0)
        local_peak = float(np.max(context))
        threshold = max(bg * 3.0, local_peak * 0.10)

        if local_peak < self.bg_rms_global * 1.5 and local_peak < 200.0:
            return {"verdict": "silent_sub", "delta_sec": 0.0,
                    "bg": bg, "peak": local_peak, "threshold": threshold}

        # 在 [sub_out - 0.15, sub_out + 0.5] 范围找下降事件
        i0 = self._idx(sub_out_sec - 0.15)
        i1 = self._idx(sub_out_sec + 0.5)
        if i0 < 5 or i1 > len(self.rms) - 25:
            return None

        # 从后往前扫，找最后一次 loud→quiet 转变（确保它真的是"句末"）
        fall_idx = None
        for i in range(i1, i0, -1):
            past30 = float(np.mean(self.rms[i - 3:i]))            # 过去 30ms 必须 loud
            future200 = float(np.mean(self.rms[i:i + 20]))         # 之后 200ms 必须 quiet
            if past30 < threshold:
                continue
            if future200 > threshold * 0.6:
                continue
            fall_idx = i
            break

        if fall_idx is None:
            # 没找到清晰下降 → 可能在持续说话段中间（多 SRT 连读）
            return {"verdict": "ambiguous", "delta_sec": 0.0,
                    "bg": bg, "peak": local_peak, "threshold": threshold}

        actual_end = fall_idx * 0.01
        delta = actual_end - sub_out_sec

        if delta > OUT_EARLY_THRESHOLD:
            verdict = "out_early"
        elif delta < -OUT_LATE_THRESHOLD:
            verdict = "out_late"
        else:
            verdict = "ok"

        return {
            "verdict": verdict,
            "delta_sec": float(delta),
            "actual_end": float(actual_end),
            "bg": bg, "peak": local_peak, "threshold": threshold,
        }

    # ---- 间隙人声活动 ----

    def gap_voice_activity(self, gap_start_sec: float,
                           gap_end_sec: float) -> Dict:
        """
        判断一段 SRT 间隙里有没有人声。

        返回字典含：
          - has_voice: bool（>30% 帧超阈才视为真有人声）
          - voiced_ratio: float（超阈帧占比）
          - rms_mean: float
          - duration: float
        """
        duration = gap_end_sec - gap_start_sec
        if duration < GAP_MIN_DURATION:
            return {"has_voice": False, "voiced_ratio": 0.0,
                    "rms_mean": 0.0, "duration": duration, "reason": "too_short"}

        # 去掉间隙首尾 50ms（避免被相邻 SRT 的尾音/起音污染）
        seg = self._slice(gap_start_sec + 0.05, gap_end_sec - 0.05)
        if len(seg) == 0:
            return {"has_voice": False, "voiced_ratio": 0.0,
                    "rms_mean": 0.0, "duration": duration, "reason": "empty"}

        # 阈值：全局 bg × 2 + 间隙内峰值 × 5%
        # 注意：用全局 bg 而非局部 bg，因为间隙本身可能就是静音
        threshold = self.bg_rms_global * 2.0 + float(np.max(seg)) * 0.05
        voiced_count = int(np.sum(seg > threshold))
        voiced_ratio = voiced_count / len(seg)
        rms_mean = float(np.mean(seg))
        return {
            "has_voice": voiced_ratio > GAP_VOICED_RATIO_THRESHOLD,
            "voiced_ratio": voiced_ratio,
            "rms_mean": rms_mean,
            "duration": duration,
            "threshold": float(threshold),
        }


# ===== 测试入口 =====

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="独立测试 audio_rms 模块")
    parser.add_argument("wav", help="音频文件")
    parser.add_argument("--probe-only", action="store_true",
                        help="只跑 ffprobe 预检")
    args = parser.parse_args()

    if args.probe_only:
        info = preflight_audio(args.wav)
        print(f"  codec={info.codec}  sr={info.sample_rate}  "
              f"ch={info.channels}  duration={info.duration_sec:.1f}s")
        raise SystemExit(0)

    analyzer = AudioRMSAnalyzer(args.wav)
    # 几个时间点的健全检查
    for t in [5.0, 30.0, 100.0, 500.0]:
        if t < analyzer.info.duration_sec:
            r = analyzer.detect_in_offset(t)
            print(f"t={t:.1f}s: {r}")

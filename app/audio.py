"""16 位单声道 PCM WAV 的读取、切片与写出（仅用标准库 wave）。"""
from __future__ import annotations

import io
import wave
from dataclasses import dataclass

BYTES_PER_SAMPLE = 2  # 16bit


class WavFormatError(ValueError):
    """WAV 文件不符合要求（无法解析 / 非单声道 / 非 16 位 PCM）。"""


@dataclass
class WavData:
    sample_rate: int
    n_frames: int
    pcm: bytes  # 原始 16bit 小端 PCM 字节流

    def slice(self, start: int, end: int) -> bytes:
        """按采样点下标切片 [start, end)。"""
        return self.pcm[start * BYTES_PER_SAMPLE : end * BYTES_PER_SAMPLE]


def parse_wav(raw: bytes, label: str) -> WavData:
    """解析并校验 WAV：未压缩 PCM、单声道、16 位。"""
    try:
        with wave.open(io.BytesIO(raw), "rb") as w:
            channels = w.getnchannels()
            width = w.getsampwidth()
            rate = w.getframerate()
            comptype = w.getcomptype()
            n_frames = w.getnframes()
            pcm = w.readframes(n_frames)
    except (wave.Error, EOFError) as exc:
        raise WavFormatError(f"{label}: 无法解析为 WAV 文件（{exc}）") from exc
    if comptype != "NONE":
        raise WavFormatError(f"{label}: 仅支持未压缩 PCM，实际压缩类型 {comptype!r}")
    if channels != 1:
        raise WavFormatError(f"{label}: 仅支持单声道，实际 {channels} 声道")
    if width != BYTES_PER_SAMPLE:
        raise WavFormatError(f"{label}: 仅支持 16 位 PCM，实际位深 {width * 8} 位")
    return WavData(sample_rate=rate, n_frames=n_frames, pcm=pcm)


def write_wav(pcm: bytes, sample_rate: int) -> bytes:
    """把 16 位单声道 PCM 字节流封装成 WAV。"""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(BYTES_PER_SAMPLE)
        w.setframerate(sample_rate)
        w.writeframes(pcm)
    return buf.getvalue()

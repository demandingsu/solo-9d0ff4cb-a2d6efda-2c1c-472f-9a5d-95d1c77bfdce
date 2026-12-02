"""WAV（16 位 PCM）解析与按采样帧切片。

成品整批只存一份原始 WAV（audio_blobs.data），每句成品仅记录
``[sample_start, sample_end)`` 采样帧区间；下载时用 SQLite ``substr``
只取出该区间的样点字节，再拼一个规范的 WAV 头返回。因此：

- 采样率、声道数、位宽与原录音一致；
- 样点字节原样保留（不做重采样、不做量化）；
- 存储中不会为每句复制整份录音。
"""

from __future__ import annotations

import struct
from dataclasses import dataclass


class WavError(ValueError):
    """WAV 不合法（非 16 位 PCM、格式损坏等）。"""


@dataclass(frozen=True)
class ParsedWav:
    nchannels: int
    sampwidth: int  # 固定为 2（16 位）
    framerate: int
    block_align: int
    nframes: int
    data: bytes  # 仅 data chunk 内实际可读的完整采样帧

    @property
    def duration_seconds(self) -> float:
        return self.nframes / self.framerate


_RIFF = b"RIFF"
_WAVE = b"WAVE"
_FMT = b"fmt "
_DATA = b"data"
_PCM = 1
_EXTENSIBLE = 0xFFFE


def _read_fmt(raw: bytes, pos: int, size: int) -> tuple[int, int, int, int, int, int]:
    """解析 fmt chunk，返回 (format, channels, rate, block_align, bits, valid_bits)。"""
    if size < 16 or pos + 16 > len(raw):
        raise WavError("fmt chunk 不完整")
    audio_format, channels, rate, _byte_rate, block_align, bits = struct.unpack_from(
        "<HHIIHH", raw, pos
    )
    valid_bits = bits
    if audio_format == _EXTENSIBLE:
        if size < 40 or pos + 40 > len(raw):
            raise WavError("WAVE_FORMAT_EXTENSIBLE 的 fmt chunk 不完整")
        # cbSize(2) + validBits(2) + channelMask(4) 之后是 16 字节 SubFormat GUID
        (valid_bits,) = struct.unpack_from("<H", raw, pos + 18)
        (subformat_tag,) = struct.unpack_from("<H", raw, pos + 24)
        if subformat_tag != _PCM:
            raise WavError("仅支持 16 位 PCM WAV（Extensible 子格式须为 PCM）")
        audio_format = _PCM
    return audio_format, channels, rate, block_align, bits, valid_bits


def parse_wav(raw: bytes) -> ParsedWav:
    """严格解析 16 位 PCM WAV；只认 data chunk 中实际可读的完整帧。"""
    if len(raw) < 12 or raw[0:4] != _RIFF or raw[8:12] != _WAVE:
        raise WavError("不是 RIFF/WAVE 文件")

    fmt: tuple[int, int, int, int, int, int] | None = None
    data_pos: int | None = None
    data_declared = 0

    pos = 12
    while pos + 8 <= len(raw):
        chunk_id = raw[pos:pos + 4]
        (chunk_size,) = struct.unpack_from("<I", raw, pos + 4)
        body = pos + 8
        if chunk_id == _FMT:
            fmt = _read_fmt(raw, body, chunk_size)
        elif chunk_id == _DATA and data_pos is None:
            data_pos = body
            data_declared = chunk_size
        # chunk 按偶数字节对齐
        pos = body + chunk_size + (chunk_size & 1)
        if chunk_size > len(raw) - body and chunk_id != _DATA:
            break

    if fmt is None:
        raise WavError("缺少 fmt chunk")
    if data_pos is None:
        raise WavError("缺少 data chunk")

    audio_format, channels, rate, block_align, bits, valid_bits = fmt
    if audio_format != _PCM:
        raise WavError("仅支持未压缩 PCM WAV")
    if bits != 16 or valid_bits != 16:
        raise WavError("仅支持 16 位 PCM WAV")
    if channels < 1:
        raise WavError("声道数必须大于 0")
    if rate <= 0:
        raise WavError("采样率必须大于 0")
    if block_align != channels * 2:
        raise WavError("block_align 与声道数/位宽不一致")

    # “实际可读帧”：以文件真实剩余字节为准，截断 data chunk 声明值
    available = len(raw) - data_pos
    if available <= 0:
        raise WavError("data chunk 没有可读样点")
    readable = min(data_declared, available)
    nframes = readable // block_align
    if nframes <= 0:
        raise WavError("WAV 不含完整的采样帧")
    data = raw[data_pos:data_pos + nframes * block_align]
    return ParsedWav(
        nchannels=channels,
        sampwidth=2,
        framerate=rate,
        block_align=block_align,
        nframes=nframes,
        data=data,
    )


def wav_header(data_length: int, nchannels: int, framerate: int) -> bytes:
    """规范 44 字节 PCM WAV 头。"""
    block_align = nchannels * 2
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        _RIFF,
        36 + data_length,
        _WAVE,
        _FMT,
        16,
        _PCM,
        nchannels,
        framerate,
        framerate * block_align,
        block_align,
        16,
        _DATA,
        data_length,
    )


def wav_with_samples(
    samples: bytes, nchannels: int, framerate: int
) -> bytes:
    """给一段原始样点字节套上 WAV 头。"""
    return wav_header(len(samples), nchannels, framerate) + samples

"""WAV 解析 / 截帧的纯单元实测（无服务依赖）。

覆盖：
- 16 位 PCM 合法解析；
- 立体声、非默认采样率；
- 非法格式（8 位、浮点、非 RIFF、缺 chunk）被拒；
- data chunk 声明长度大于实际可读字节时按实际帧截断；
- 切片样点字节原样保留。
"""

from __future__ import annotations

import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.audio import (  # noqa: E402
    WavError,
    parse_wav,
    wav_header,
    wav_with_samples,
)

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail="") -> None:
    global PASS, FAIL
    PASS += int(cond)
    FAIL += int(not cond)
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}"
          + (f" :: {detail}" if detail and not cond else ""))


def build(samples: bytes, rate=8000, channels=1, bits=16,
          audio_format=1, declared=None) -> bytes:
    block = channels * bits // 8
    fmt = struct.pack("<HHIIHH", audio_format, channels, rate,
                      rate * block, block, bits)
    data_len = len(samples) if declared is None else declared
    body = (b"WAVE" + b"fmt " + struct.pack("<I", len(fmt)) + fmt
            + b"data" + struct.pack("<I", data_len) + samples)
    return b"RIFF" + struct.pack("<I", len(body)) + body


def main() -> int:
    print("== 1. 合法 16 位单声道 ==")
    raw = build(struct.pack("<4h", 10, -10, 20, -20))
    w = parse_wav(raw)
    check("声道", w.nchannels == 1)
    check("位宽", w.sampwidth == 2)
    check("采样率", w.framerate == 8000)
    check("帧数", w.nframes == 4)
    check("样点原样", w.data == struct.pack("<4h", 10, -10, 20, -20))

    print("== 2. 立体声 / 22050Hz ==")
    inter = struct.pack("<8h", 1, 2, 3, 4, 5, 6, 7, 8)
    w = parse_wav(build(inter, rate=22050, channels=2))
    check("双声道帧数=4", w.nframes == 4)
    check("block_align=4", w.block_align == 4)
    check("采样率 22050", w.framerate == 22050)

    print("== 3. 声明长度大于实际可读字节 → 按实际帧 ==")
    raw = build(struct.pack("<4h", 1, 2, 3, 4), declared=400)
    w = parse_wav(raw)
    check("实际可读 4 帧", w.nframes == 4)
    check("只保留实际样点", w.data == struct.pack("<4h", 1, 2, 3, 4))

    print("== 4. 奇数尾字节只算完整帧 ==")
    raw = build(struct.pack("<3h", 1, 2, 3) + b"\x7f")
    w = parse_wav(raw)
    check("3 个完整帧", w.nframes == 3)
    check("丢弃半个样点", w.data == struct.pack("<3h", 1, 2, 3))

    print("== 5. 非法格式被拒 ==")
    cases = [
        ("8 位 PCM", build(b"\x00" * 4, bits=8)),
        ("32 位浮点", build(b"\x00" * 16, bits=32, audio_format=3)),
        ("不是 RIFF", b"nope" + b"\x00" * 40),
        ("空数据", build(b"")),
    ]
    for name, raw in cases:
        try:
            parse_wav(raw)
            check(name + " 被拒", False)
        except WavError:
            check(name + " 被拒", True)

    print("== 6. 缺 fmt / data ==")
    no_fmt = b"RIFF" + struct.pack("<I", 4 + 8 + 4) + b"WAVE" + b"data" + struct.pack("<I", 0)
    for name, raw in [("缺 fmt", no_fmt), ("缺 data", b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00" + struct.pack("<HHIIHH", 1, 1, 8000, 16000, 2, 16))]:
        try:
            parse_wav(raw)
            check(name + " 被拒", False)
        except WavError:
            check(name + " 被拒", True)

    print("== 7. 切片后仍是规范 WAV ==")
    samples = struct.pack("<6h", 100, 200, 300, 400, 500, 600)
    clip = wav_with_samples(samples[4:8], 1, 8000)  # 取第 3、4 个样点
    w = parse_wav(clip)
    check("切片帧数为 2", w.nframes == 2)
    check("切片样点一致", w.data == struct.pack("<2h", 300, 400))
    check("头长 44 字节", len(clip) - len(samples[4:8]) == 44)
    check("头部与 wav_header 一致",
          clip[:44] == wav_header(4, 1, 8000))

    print(f"\n结果：{PASS} 通过, {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())

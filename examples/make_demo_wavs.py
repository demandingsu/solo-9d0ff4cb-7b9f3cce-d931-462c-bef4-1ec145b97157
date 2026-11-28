#!/usr/bin/env python3
"""生成演示用的原录/补录 WAV 与对应 spec.json。

每句是一段不同频率的正弦音（补录句长略短），句界采样点写入 spec.json，
可直接在 /docs 或用 curl 提交给剪接服务。

用法：
    python3 examples/make_demo_wavs.py -o demo-output
"""
import argparse
import json
import math
import struct
import wave
from pathlib import Path

RATE = 16000  # 16 kHz / 16bit / 单声道


def tone(freq: float, n_samples: int, amp: float = 0.3) -> list[int]:
    return [
        int(amp * 32767 * math.sin(2 * math.pi * freq * t / RATE))
        for t in range(n_samples)
    ]


def write_wav(path: Path, samples: list[int]) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(struct.pack(f"<{len(samples)}h", *samples))


def build_version(sentences: list[tuple[float, int]]):
    """sentences: [(频率, 采样数), ...] -> (采样序列, 句界列表)"""
    samples: list[int] = []
    bounds = [0]
    for freq, n in sentences:
        samples.extend(tone(freq, n))
        bounds.append(bounds[-1] + n)
    return samples, bounds


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("-o", "--out", default="demo-output", help="输出目录")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    # 原录：6 句，每句 0.50s，频率逐句递增
    orig_samples, orig_bounds = build_version(
        [(220 + 40 * i, RATE // 2) for i in range(6)]
    )
    write_wav(out / "original.wav", orig_samples)

    # 补录 1：重录第 2..3 句，每句 0.45s
    p1_samples, p1_bounds = build_version(
        [(220 + 40 * i, int(RATE * 0.45)) for i in (2, 3)]
    )
    write_wav(out / "pickup_1.wav", p1_samples)

    # 补录 2：重录第 4 句，0.48s
    p2_samples, p2_bounds = build_version([(220 + 40 * 4, int(RATE * 0.48))])
    write_wav(out / "pickup_2.wav", p2_samples)

    spec = {
        "max_output_samples": RATE * 3,  # 成片不超过 3 秒
        "switchable_boundaries": [2, 4, 5],
        "sentence_constraints": [
            {"sentence": 3, "version": "any_pickup"},
        ],
        "versions": {
            "original": {"first_sentence": 0, "boundaries": orig_bounds},
            "pickup_1": {"first_sentence": 2, "boundaries": p1_bounds},
            "pickup_2": {"first_sentence": 4, "boundaries": p2_bounds},
        },
    }
    (out / "spec.json").write_text(
        json.dumps(spec, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # 第二种剪法：第 3 句强制用原录（其余不变）。两份 spec 各出一个任务后，
    # 可在 /abx/sessions 用 sentence_index=3 开场，比较两种剪法的第 3 句。
    spec_alt = dict(spec, sentence_constraints=[{"sentence": 3, "version": "original"}])
    (out / "spec_alt.json").write_text(
        json.dumps(spec_alt, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"已生成 {out}/ ：original.wav, pickup_1.wav, pickup_2.wav, spec.json, spec_alt.json")


if __name__ == "__main__":
    main()

"""测试辅助：构造「每句一个恒定采样值」的 WAV，便于精确核对成片取材。"""
import io
import json
import os
import struct
import tempfile
import wave

import pytest

# 必须在导入 app 之前指定任务目录，避免污染仓库
os.environ.setdefault("JOB_DIR", tempfile.mkdtemp(prefix="splicer-test-jobs-"))
os.environ.setdefault("ABX_DIR", tempfile.mkdtemp(prefix="splicer-test-abx-"))

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

RATE = 8000
ORIG_LENS = [100, 120, 110, 130]  # 原录 4 句 -> 句界 [0,100,220,330,460]
P1_LENS = [90, 95]                # 补录 1 覆盖第 1..2 句
P2_LENS = [105, 125]              # 补录 2 覆盖第 2..3 句


def make_wav_bytes(samples, rate=RATE, channels=1, width=2):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(width)
        w.setframerate(rate)
        if width == 2:
            frames = struct.pack(f"<{len(samples)}h", *samples)
        else:
            frames = bytes(samples)
        w.writeframes(frames)
    return buf.getvalue()


def sentence_wav(lens, tag_base, first_sentence=0, rate=RATE, **kw):
    """每句填充恒定值 tag_base+全片句号；返回 (wav 字节, 句界列表)。"""
    samples = []
    bounds = [0]
    for j, n in enumerate(lens):
        samples.extend([tag_base + first_sentence + j] * n)
        bounds.append(bounds[-1] + n)
    return make_wav_bytes(samples, rate=rate, **kw), bounds


def read_wav_samples(data: bytes):
    with wave.open(io.BytesIO(data), "rb") as w:
        n = w.getnframes()
        raw = w.readframes(n)
        return w.getframerate(), list(struct.unpack(f"<{n}h", raw))


def post_job(client, spec, wav_bytes: dict):
    files = [
        (name, (f"{name}.wav", data, "audio/wav")) for name, data in wav_bytes.items()
    ]
    return client.post("/jobs", data={"spec": json.dumps(spec)}, files=files)


def all_wav_bytes(wavs):
    return {k: v[0] for k, v in wavs.items()}


@pytest.fixture()
def client():
    return TestClient(app)


@pytest.fixture()
def wavs():
    original, orig_bounds = sentence_wav(ORIG_LENS, 1000)
    p1, p1_bounds = sentence_wav(P1_LENS, 2000, first_sentence=1)
    p2, p2_bounds = sentence_wav(P2_LENS, 3000, first_sentence=2)
    return {
        "original": (original, orig_bounds),
        "pickup_1": (p1, p1_bounds),
        "pickup_2": (p2, p2_bounds),
    }


@pytest.fixture()
def base_spec(wavs):
    return {
        "max_output_samples": 1000,
        "switchable_boundaries": [1, 3],
        "sentence_constraints": [],
        "versions": {
            "original": {"first_sentence": 0, "boundaries": wavs["original"][1]},
            "pickup_1": {"first_sentence": 1, "boundaries": wavs["pickup_1"][1]},
            "pickup_2": {"first_sentence": 2, "boundaries": wavs["pickup_2"][1]},
        },
    }

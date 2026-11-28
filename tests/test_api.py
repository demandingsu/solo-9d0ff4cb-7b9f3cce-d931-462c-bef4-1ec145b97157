"""关键流程自测：可行求解、约束、上限、无解原因、输入校验、任务取回。"""
import copy

import pytest

from conftest import (
    ORIG_LENS,
    P1_LENS,
    RATE,
    all_wav_bytes,
    post_job,
    read_wav_samples,
    sentence_wav,
)


# ---------- 可行场景 ----------

def test_feasible_with_constraint_exact_audio(client, wavs, base_spec):
    """第 2 句必须用 pickup_1；句界 2 不可换版 -> 第 1、2 句同版；
    第 3 句换版次数相同取更短 -> pickup_2。"""
    base_spec["sentence_constraints"] = [{"sentence": 2, "version": "pickup_1"}]
    r = post_job(client, base_spec, all_wav_bytes(wavs))
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "done"

    m = body["manifest"]
    assert m["switch_count"] == 2
    assert m["total_output_samples"] == 410
    assert m["max_output_samples"] == 1000
    assert m["sample_rate"] == RATE

    segs = m["segments"]
    assert [(s["sentence_index"], s["source_version"]) for s in segs] == [
        (0, "original"), (1, "pickup_1"), (2, "pickup_1"), (3, "pickup_2"),
    ]
    assert [(s["source_start_sample"], s["source_end_sample"]) for s in segs] == [
        (0, 100), (0, 90), (90, 185), (105, 230),
    ]
    assert [(s["output_start_sample"], s["output_end_sample"]) for s in segs] == [
        (0, 100), (100, 190), (190, 285), (285, 410),
    ]

    # 取回成片，逐采样点核对取材
    audio = client.get(f"/jobs/{body['job_id']}/audio")
    assert audio.status_code == 200
    assert audio.headers["content-type"] == "audio/wav"
    rate, samples = read_wav_samples(audio.content)
    assert rate == RATE
    assert samples == [1000] * 100 + [2001] * 90 + [2002] * 95 + [3003] * 125


def test_zero_switches_preferred(client, wavs, base_spec):
    """上限宽松时，全用原录（0 次换版）优于任何更短的补录组合。"""
    r = post_job(client, base_spec, all_wav_bytes(wavs))
    assert r.status_code == 201
    m = r.json()["manifest"]
    assert m["switch_count"] == 0
    assert m["total_output_samples"] == 460
    assert {s["source_version"] for s in m["segments"]} == {"original"}


def test_cap_forces_min_switch_pickup(client, wavs, base_spec):
    """上限 455 < 全原录 460：唯一 1 次换版的可行方案是末句换 pickup_2。"""
    base_spec["max_output_samples"] = 455
    r = post_job(client, base_spec, all_wav_bytes(wavs))
    assert r.status_code == 201
    m = r.json()["manifest"]
    assert m["switch_count"] == 1
    assert m["total_output_samples"] == 455
    assert [s["source_version"] for s in m["segments"]] == [
        "original", "original", "original", "pickup_2",
    ]


def test_any_pickup_and_pickup_to_pickup_switch(client, wavs, base_spec):
    """any_pickup 约束 + 补录之间直接换版；同换版次数取更短。"""
    base_spec["switchable_boundaries"] = [1, 2, 3]
    base_spec["sentence_constraints"] = [{"sentence": 1, "version": "any_pickup"}]
    r = post_job(client, base_spec, all_wav_bytes(wavs))
    assert r.status_code == 201
    m = r.json()["manifest"]
    assert m["switch_count"] == 2
    assert m["total_output_samples"] == 410
    assert [s["source_version"] for s in m["segments"]] == [
        "original", "pickup_1", "pickup_1", "pickup_2",
    ]


def test_original_only_job(client, wavs):
    """只传原录：约束字段可省略，直接整段输出。"""
    spec = {
        "max_output_samples": 500,
        "versions": {"original": {"first_sentence": 0, "boundaries": [0, 100, 220, 330, 460]}},
    }
    r = post_job(client, spec, {"original": wavs["original"][0]})
    assert r.status_code == 201
    m = r.json()["manifest"]
    assert m["switch_count"] == 0
    assert m["total_output_samples"] == 460


def test_manifest_internal_consistency(client, wavs, base_spec):
    """清单逐段源区间与成片区间等长、成片区间首尾相接、总长不超上限。"""
    base_spec["sentence_constraints"] = [{"sentence": 2, "version": "pickup_1"}]
    r = post_job(client, base_spec, all_wav_bytes(wavs))
    m = r.json()["manifest"]
    offset = 0
    for s in m["segments"]:
        src_len = s["source_end_sample"] - s["source_start_sample"]
        out_len = s["output_end_sample"] - s["output_start_sample"]
        assert src_len == out_len > 0
        assert s["output_start_sample"] == offset
        offset += out_len
    assert offset == m["total_output_samples"] <= m["max_output_samples"]


# ---------- 无解场景（说明原因、不生成成片） ----------

def test_exceeds_cap_reports_reason(client, wavs, base_spec):
    """最短可行成片 410 > 上限 400。"""
    base_spec["max_output_samples"] = 400
    r = post_job(client, base_spec, all_wav_bytes(wavs))
    assert r.status_code == 201
    body = r.json()
    assert body["status"] == "failed"
    err = body["error"]
    assert err["code"] == "exceeds_cap"
    assert err["details"]["min_possible_samples"] == 410
    assert err["details"]["max_output_samples"] == 400
    assert "audio" not in body["links"]

    job_id = body["job_id"]
    assert client.get(f"/jobs/{job_id}/audio").status_code == 409
    got = client.get(f"/jobs/{job_id}")
    assert got.status_code == 200
    assert got.json()["error"]["code"] == "exceeds_cap"
    assert got.json()["manifest"] is None


def test_uncovered_sentence(client, wavs, base_spec):
    """第 3 句被约束到 pickup_1，但 pickup_1 只覆盖第 1..2 句。"""
    base_spec["sentence_constraints"] = [{"sentence": 3, "version": "pickup_1"}]
    r = post_job(client, base_spec, all_wav_bytes(wavs))
    body = r.json()
    assert body["status"] == "failed"
    assert body["error"]["code"] == "uncovered_sentence"
    assert body["error"]["details"]["sentence"] == 3


def test_locked_run_no_common_version(client, wavs, base_spec):
    """句界 2 不可换版，第 1、2 句必须同版，但约束互相冲突。"""
    base_spec["sentence_constraints"] = [
        {"sentence": 1, "version": "pickup_1"},
        {"sentence": 2, "version": "pickup_2"},
    ]
    r = post_job(client, base_spec, all_wav_bytes(wavs))
    body = r.json()
    assert body["status"] == "failed"
    assert body["error"]["code"] == "locked_run_no_common_version"
    assert body["error"]["details"]["run"] == [1, 2]


# ---------- 输入校验（422，不建任务） ----------

def test_stereo_wav_rejected(client, wavs, base_spec):
    stereo, _ = sentence_wav(ORIG_LENS, 1000, channels=2)
    files = {
        "original": stereo,
        "pickup_1": wavs["pickup_1"][0],
        "pickup_2": wavs["pickup_2"][0],
    }
    r = post_job(client, base_spec, files)
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "invalid_wav"


def test_8bit_wav_rejected(client, wavs, base_spec):
    pcm8, _ = sentence_wav(ORIG_LENS, 5, width=1)
    files = {
        "original": pcm8,
        "pickup_1": wavs["pickup_1"][0],
        "pickup_2": wavs["pickup_2"][0],
    }
    r = post_job(client, base_spec, files)
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "invalid_wav"


def test_sample_rate_mismatch(client, wavs, base_spec):
    p1_16k, _ = sentence_wav(P1_LENS, 2000, first_sentence=1, rate=16000)
    files = {
        "original": wavs["original"][0],
        "pickup_1": p1_16k,
        "pickup_2": wavs["pickup_2"][0],
    }
    r = post_job(client, base_spec, files)
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "sample_rate_mismatch"


def test_boundary_beyond_audio(client, wavs, base_spec):
    base_spec["versions"]["original"]["boundaries"][-1] = 99999
    r = post_job(client, base_spec, all_wav_bytes(wavs))
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "invalid_plan"


def test_missing_pickup_file(client, wavs, base_spec):
    files = {"original": wavs["original"][0], "pickup_2": wavs["pickup_2"][0]}
    r = post_job(client, base_spec, files)
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "version_file_mismatch"


def test_extra_file_rejected(client, wavs, base_spec):
    del base_spec["versions"]["pickup_2"]
    r = post_job(client, base_spec, all_wav_bytes(wavs))  # 仍上传 pickup_2
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "version_file_mismatch"


@pytest.mark.parametrize("boundary", [0, 4, 9])
def test_switchable_boundary_out_of_range(client, wavs, base_spec, boundary):
    base_spec["switchable_boundaries"] = [boundary]
    r = post_job(client, base_spec, all_wav_bytes(wavs))
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "invalid_plan"


def test_constraint_validation(client, wavs, base_spec):
    # 句号越界
    spec = copy.deepcopy(base_spec)
    spec["sentence_constraints"] = [{"sentence": 9, "version": "original"}]
    assert post_job(client, spec, all_wav_bytes(wavs)).status_code == 422
    # 引用未提供的版本
    spec = copy.deepcopy(base_spec)
    spec["sentence_constraints"] = [{"sentence": 1, "version": "pickup_3"}]
    assert post_job(client, spec, all_wav_bytes(wavs)).status_code == 422
    # 同一句重复约束
    spec = copy.deepcopy(base_spec)
    spec["sentence_constraints"] = [
        {"sentence": 1, "version": "original"},
        {"sentence": 1, "version": "pickup_1"},
    ]
    assert post_job(client, spec, all_wav_bytes(wavs)).status_code == 422


def test_malformed_spec_json(client, wavs):
    files = [
        (n, (f"{n}.wav", d, "audio/wav")) for n, d in all_wav_bytes(wavs).items()
    ]
    r = client.post("/jobs", data={"spec": "{not json"}, files=files)
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "invalid_spec_json"


def test_non_increasing_boundaries(client, wavs, base_spec):
    base_spec["versions"]["original"]["boundaries"] = [0, 100, 100, 330, 460]
    r = post_job(client, base_spec, all_wav_bytes(wavs))
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "invalid_spec"


def test_original_must_start_at_sentence_0(client, wavs, base_spec):
    base_spec["versions"]["original"]["first_sentence"] = 1
    r = post_job(client, base_spec, all_wav_bytes(wavs))
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "invalid_plan"


# ---------- 任务查询与取回 ----------

def test_job_retrieval_and_listing(client, wavs, base_spec):
    r = post_job(client, base_spec, all_wav_bytes(wavs))
    job_id = r.json()["job_id"]

    got = client.get(f"/jobs/{job_id}")
    assert got.status_code == 200
    assert got.json()["manifest"]["sentence_count"] == 4

    audio = client.get(f"/jobs/{job_id}/audio")
    assert audio.status_code == 200
    rate, samples = read_wav_samples(audio.content)
    assert rate == RATE
    assert len(samples) == 460

    listing = client.get("/jobs")
    assert listing.status_code == 200
    assert any(j["job_id"] == job_id for j in listing.json()["jobs"])

    assert client.get("/jobs/000000000000").status_code == 404
    assert client.get("/jobs/000000000000/audio").status_code == 404
    assert client.get("/jobs/not-a-valid-id!!").status_code == 404

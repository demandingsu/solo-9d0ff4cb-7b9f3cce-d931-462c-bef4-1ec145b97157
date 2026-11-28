"""ABX 辨听自测：开场、领题（幂等 / 均衡 / 并发）、试听匿名、作答、统计、重启。"""
import copy
from concurrent.futures import ThreadPoolExecutor

import pytest

from conftest import all_wav_bytes, post_job, read_wav_samples

from app.abx import AbxStore

SENTENCE = 2  # 两个任务在第 2 句剪法不同（pickup_1 vs original）


def _submit(client, spec, wavs):
    r = post_job(client, spec, all_wav_bytes(wavs))
    assert r.status_code == 201, r.text
    return r.json()


@pytest.fixture()
def two_jobs(client, wavs, base_spec):
    """两个已完成任务：job1 第 2 句用 pickup_1，job2 第 2 句用 original。"""
    spec1 = copy.deepcopy(base_spec)
    spec1["sentence_constraints"] = [{"sentence": SENTENCE, "version": "pickup_1"}]
    job1 = _submit(client, spec1, wavs)["job_id"]
    spec2 = copy.deepcopy(base_spec)
    spec2["sentence_constraints"] = [{"sentence": SENTENCE, "version": "original"}]
    job2 = _submit(client, spec2, wavs)["job_id"]
    return job1, job2


def _open_session(client, job_a, job_b, sentence=SENTENCE):
    return client.post(
        "/abx/sessions",
        json={"job_a": job_a, "job_b": job_b, "sentence_index": sentence},
    )


def _claim(client, session_id, listener_id):
    return client.post(
        f"/abx/sessions/{session_id}/trials", json={"listener_id": listener_id}
    )


# ---------- 开场 ----------

def test_open_session_happy(client, two_jobs):
    job1, job2 = two_jobs
    r = _open_session(client, job1, job2)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["job_a"] == job1 and body["job_b"] == job2
    assert body["sentence_index"] == SENTENCE
    # 第 2 句：pickup_1 95 采样点 vs original 110 采样点，同采样率
    assert body["segments"]["a"] == {"sample_rate": 8000, "n_samples": 95}
    assert body["segments"]["b"] == {"sample_rate": 8000, "n_samples": 110}
    assert body["stats"] == {
        "trials_issued": 0, "x_from_a": 0, "x_from_b": 0, "answered": 0, "correct": 0,
    }

    got = client.get(f"/abx/sessions/{body['session_id']}")
    assert got.status_code == 200
    assert got.json()["session_id"] == body["session_id"]
    listing = client.get("/abx/sessions")
    assert any(s["session_id"] == body["session_id"] for s in listing.json()["sessions"])


def test_open_session_unknown_job(client, two_jobs):
    job1, _ = two_jobs
    r = _open_session(client, job1, "000000000000")
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == "job_not_found"


def test_open_session_job_not_done(client, wavs, base_spec, two_jobs):
    base_spec["max_output_samples"] = 400  # 最短可行 410 -> failed
    failed = _submit(client, base_spec, wavs)
    assert failed["status"] == "failed"
    job1, _ = two_jobs
    r = _open_session(client, job1, failed["job_id"])
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "job_not_done"


def test_open_session_sentence_missing(client, two_jobs):
    job1, job2 = two_jobs
    r = _open_session(client, job1, job2, sentence=9)
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["code"] == "sentence_not_in_job"
    assert detail["details"]["available_sentences"] == [0, 1, 2, 3]


def test_open_session_identical_segments_rejected(client, wavs, base_spec):
    """两个任务该句的采样率与采样内容都相同 -> 不发题。"""
    spec = copy.deepcopy(base_spec)
    spec["sentence_constraints"] = [{"sentence": SENTENCE, "version": "original"}]
    job1 = _submit(client, spec, wavs)["job_id"]
    job2 = _submit(client, spec, wavs)["job_id"]
    r = _open_session(client, job1, job2)
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "identical_segments"
    # 同一个任务对自己开场，同样不发题
    assert _open_session(client, job1, job1).status_code == 409


def test_open_session_invalid_sentence_index(client, two_jobs):
    job1, job2 = two_jobs
    assert _open_session(client, job1, job2, sentence=-1).status_code == 422


# ---------- 领题与试听 ----------

def test_claim_and_listen_flow(client, two_jobs):
    job1, job2 = two_jobs
    sid = _open_session(client, job1, job2).json()["session_id"]

    r = _claim(client, sid, "listener-01")
    assert r.status_code == 201, r.text
    trial = r.json()
    assert trial["answered"] is False
    assert "x_source" not in trial  # 作答前不透露 X 来源
    assert "answer" not in trial

    tid = trial["trial_id"]
    links = trial["links"]
    assert links["audio_a"] == f"/abx/trials/{tid}/audio/a"
    assert links["audio_x"] == f"/abx/trials/{tid}/audio/x"

    a = client.get(links["audio_a"])
    b = client.get(links["audio_b"])
    x = client.get(links["audio_x"])
    for resp in (a, b, x):
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "audio/wav"
        # 文件名只含槽位名，不透露 X 来源；无 ETag / Last-Modified 可比对
        assert "etag" not in resp.headers
        assert "last-modified" not in resp.headers
    assert 'filename="x-' in x.headers["content-disposition"]
    assert "a.wav" not in x.headers["content-disposition"]
    assert "b.wav" not in x.headers["content-disposition"]

    # X 的音频与 A 或 B 完全相同（恰好其一）
    assert x.content != a.content or x.content != b.content  # A、B 本身不同
    assert x.content == a.content or x.content == b.content
    assert a.content != b.content
    # 采样率与成片一致
    assert read_wav_samples(a.content)[0] == 8000
    assert read_wav_samples(x.content)[0] == 8000


def test_claim_idempotent_same_listener(client, two_jobs):
    job1, job2 = two_jobs
    sid = _open_session(client, job1, job2).json()["session_id"]
    first = _claim(client, sid, "listener-02")
    assert first.status_code == 201
    again = _claim(client, sid, "listener-02")
    assert again.status_code == 200  # 重领：原题
    assert again.json()["trial_id"] == first.json()["trial_id"]
    # 重领后 X 音频不变
    tid = first.json()["trial_id"]
    assert client.get(f"/abx/trials/{tid}/audio/x").content == client.get(
        f"/abx/trials/{tid}/audio/x"
    ).content
    # 不同听众领的是不同的题
    other = _claim(client, sid, "listener-03")
    assert other.status_code == 201
    assert other.json()["trial_id"] != tid
    # 空白编号 -> 422
    assert _claim(client, sid, "   ").status_code == 422


def test_claim_unknown_session(client):
    r = _claim(client, "000000000000", "listener-x")
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == "session_not_found"


def test_x_source_balanced_over_many_trials(client, two_jobs):
    job1, job2 = two_jobs
    sid = _open_session(client, job1, job2).json()["session_id"]
    trial_ids = set()
    for i in range(11):
        r = _claim(client, sid, f"bulk-{i}")
        assert r.status_code == 201
        trial_ids.add(r.json()["trial_id"])
    assert len(trial_ids) == 11
    stats = client.get(f"/abx/sessions/{sid}").json()["stats"]
    assert stats["trials_issued"] == 11
    assert abs(stats["x_from_a"] - stats["x_from_b"]) <= 1
    # 每份题的 X 音频与其真实来源（作答后可见）一致
    for tid in trial_ids:
        ans = client.post(f"/abx/trials/{tid}/answer", json={"choice": "a"}).json()
        src = ans["x_source"]
        x = client.get(f"/abx/trials/{tid}/audio/x").content
        ref = client.get(f"/abx/trials/{tid}/audio/{src}").content
        assert x == ref


# ---------- 作答 ----------

def test_answer_first_recorded_and_repeat_returns_first(client, two_jobs):
    job1, job2 = two_jobs
    sid = _open_session(client, job1, job2).json()["session_id"]
    tid = _claim(client, sid, "answerer").json()["trial_id"]

    first = client.post(f"/abx/trials/{tid}/answer", json={"choice": "a"})
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["answer"] == "a"
    assert body["already_answered"] is False
    assert body["correct"] == (body["x_source"] == "a")

    # 重交（不同选择）：不改库，返回首答判定
    again = client.post(f"/abx/trials/{tid}/answer", json={"choice": "b"})
    assert again.status_code == 200
    body2 = again.json()
    assert body2["already_answered"] is True
    assert body2["answer"] == "a"           # 仍是首答
    assert body2["correct"] == body["correct"]
    assert body2["x_source"] == body["x_source"]

    # 查询题目：回显首答与判定
    got = client.get(f"/abx/trials/{tid}").json()
    assert got["answered"] is True
    assert got["answer"] == "a"
    assert got["x_source"] == body["x_source"]
    assert got["correct"] == body["correct"]

    # 统计只计一次
    stats = client.get(f"/abx/sessions/{sid}").json()["stats"]
    assert stats["answered"] == 1
    assert stats["correct"] == (1 if body["correct"] else 0)


def test_answer_invalid_choice_not_recorded(client, two_jobs):
    job1, job2 = two_jobs
    sid = _open_session(client, job1, job2).json()["session_id"]
    tid = _claim(client, sid, "careful").json()["trial_id"]
    assert client.post(f"/abx/trials/{tid}/answer", json={"choice": "c"}).status_code == 422
    # 无效作答不计入：之后的首次有效作答仍算首答
    r = client.post(f"/abx/trials/{tid}/answer", json={"choice": "b"})
    assert r.status_code == 200
    assert r.json()["already_answered"] is False
    assert r.json()["answer"] == "b"


def test_answer_unknown_trial(client):
    r = client.post("/abx/trials/000000000000/answer", json={"choice": "a"})
    assert r.status_code == 404
    assert client.get("/abx/trials/000000000000").status_code == 404
    assert client.get("/abx/trials/000000000000/audio/x").status_code == 404


def test_audio_invalid_slot(client, two_jobs):
    job1, job2 = two_jobs
    sid = _open_session(client, job1, job2).json()["session_id"]
    tid = _claim(client, sid, "slotty").json()["trial_id"]
    r = client.get(f"/abx/trials/{tid}/audio/q")
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == "invalid_slot"


def test_stats_counts(client, two_jobs):
    job1, job2 = two_jobs
    sid = _open_session(client, job1, job2).json()["session_id"]
    expected_answered = expected_correct = 0
    for i in range(4):
        tid = _claim(client, sid, f"stat-{i}").json()["trial_id"]
        if i < 3:  # 第 4 人领了不答
            body = client.post(
                f"/abx/trials/{tid}/answer", json={"choice": "a"}
            ).json()
            expected_answered += 1
            expected_correct += 1 if body["correct"] else 0
    stats = client.get(f"/abx/sessions/{sid}").json()["stats"]
    assert stats["trials_issued"] == 4
    assert stats["answered"] == expected_answered == 3
    assert stats["correct"] == expected_correct
    assert abs(stats["x_from_a"] - stats["x_from_b"]) <= 1


# ---------- 存储层：并发领题与重启（直接打 AbxStore，绕开 TestClient 单线程限制） ----------

def _store_session(store: AbxStore) -> str:
    return store.create_session(
        job_a="j1", job_b="j2", sentence_index=0,
        wav_a=b"wav-a-bytes", wav_b=b"wav-b-bytes",
        sample_rate_a=8000, sample_rate_b=8000, n_samples_a=10, n_samples_b=12,
    )["session_id"]


def test_concurrent_claims_stay_balanced(tmp_path):
    """20 个听众同时领题：每人一份、X 取 A/B 之差 <= 1。"""
    store = AbxStore(tmp_path / "abx")
    sid = _store_session(store)
    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(lambda i: store.claim_trial(sid, f"l-{i}"), range(20)))
    assert all(is_new for _, is_new in results)
    assert len({t["trial_id"] for t, _ in results}) == 20
    stats = store.session_stats(sid)
    assert stats["trials_issued"] == 20
    assert stats["x_from_a"] + stats["x_from_b"] == 20
    assert abs(stats["x_from_a"] - stats["x_from_b"]) <= 1


def test_concurrent_same_listener_gets_one_trial(tmp_path):
    """同一听众并发重领：只建一份题，其余拿到原题。"""
    store = AbxStore(tmp_path / "abx")
    sid = _store_session(store)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: store.claim_trial(sid, "same"), range(8)))
    assert len({t["trial_id"] for t, _ in results}) == 1
    assert sum(1 for _, is_new in results if is_new) == 1
    assert store.session_stats(sid)["trials_issued"] == 1


def test_restart_persistence(tmp_path):
    """重启（新建 AbxStore 指向同一目录）后：重领拿原题、首答与统计都在。"""
    root = tmp_path / "abx"
    store1 = AbxStore(root)
    sid = _store_session(store1)
    trial, is_new = store1.claim_trial(sid, "listener-r")
    assert is_new
    answered, is_first = store1.record_answer(trial["trial_id"], "a")
    assert is_first and answered["answer"] == "a"

    store2 = AbxStore(root)  # 模拟服务重启
    again, is_new = store2.claim_trial(sid, "listener-r")
    assert not is_new
    assert again["trial_id"] == trial["trial_id"]
    assert again["x_source"] == trial["x_source"]
    assert again["answer"] == "a"  # 首答仍在
    # 重交仍返回首答判定
    repeat, is_first = store2.record_answer(trial["trial_id"], "b")
    assert not is_first and repeat["answer"] == "a"
    # 统计与音频文件都在
    stats = store2.session_stats(sid)
    assert stats["trials_issued"] == 1 and stats["answered"] == 1
    assert stats["correct"] == (1 if trial["x_source"] == "a" else 0)
    assert store2.segment_path(sid, "a").read_bytes() == b"wav-a-bytes"
    assert store2.get_session(sid)["job_a"] == "j1"

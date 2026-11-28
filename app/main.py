"""电台口播补录剪接服务。

把同一段口播的原录与最多 3 版补录按句拼回完整成片：
在成片采样点上限内，选择换版次数最少的剪法。

附带 ABX 辨听：制作人从两个已完成任务的成片中截出同一句作为 A、B 开场，
听众领题后反复试听 A / B / X（X 与 A 或 B 完全相同），回答 X 与哪段相同，
用于判断两种剪法能否被听出差别。
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone

from fastapi import FastAPI, File, Form, HTTPException, Response, UploadFile
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import ValidationError

from .abx import (
    AbxStore,
    AnswerRequest,
    ClaimTrialRequest,
    CreateSessionRequest,
)
from .audio import WavData, WavFormatError, parse_wav, write_wav
from .models import ORIGINAL, PlanSpec
from .solver import PlanInputError, build_context, solve
from .storage import JobStore

JOB_DIR = os.environ.get("JOB_DIR", "./data/jobs")
ABX_DIR = os.environ.get("ABX_DIR", "./data/abx")
store = JobStore(JOB_DIR)
abx_store = AbxStore(ABX_DIR)

app = FastAPI(
    title="电台口播补录剪接服务",
    version="1.1.0",
    description=(
        "接收同一段口播的原录与最多 3 版补录（同采样率的 16 位单声道 PCM WAV），"
        "按句界采样点与约束把全片按原句序拼回：在成片采样点上限内选换版次数最少的剪法。"
        "返回成片 WAV 与逐段清单；无解时说明原因、不生成成片。"
        "另提供 ABX 辨听：从两个已完成任务的成片截出同一句作 A、B 开场，"
        "听众领题试听 A/B/X 并回答 X 与哪段相同，制作人查看已答数与答对数。"
    ),
)


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _unprocessable(code: str, message: str, details: dict | list | None = None) -> HTTPException:
    return HTTPException(
        status_code=422,
        detail={"code": code, "message": message, "details": details or {}},
    )


def _job_payload(meta: dict, manifest: dict | None) -> dict:
    job_id = meta["job_id"]
    links = {"self": f"/jobs/{job_id}"}
    if meta["status"] == "done":
        links["audio"] = f"/jobs/{job_id}/audio"
    return {
        "job_id": job_id,
        "status": meta["status"],
        "created_at": meta["created_at"],
        "error": meta["error"],
        "manifest": manifest,
        "links": links,
    }


@app.get("/", include_in_schema=False)
async def root() -> RedirectResponse:
    return RedirectResponse("/docs")


@app.get("/healthz")
async def healthz() -> dict:
    return {"status": "ok"}


@app.post("/jobs", status_code=201, summary="提交剪接任务")
async def create_job(
    spec: str = Form(..., description="剪接规格 JSON，见 README / 示例"),
    original: UploadFile = File(..., description="原录 WAV（覆盖全部句子）"),
    pickup_1: UploadFile | None = File(None, description="补录第 1 版（可选）"),
    pickup_2: UploadFile | None = File(None, description="补录第 2 版（可选）"),
    pickup_3: UploadFile | None = File(None, description="补录第 3 版（可选）"),
) -> dict:
    """提交规格与各版 WAV，同步求解并生成成片（若无解则只记录原因）。"""
    # 1) 解析 spec JSON
    try:
        raw_spec = json.loads(spec)
    except json.JSONDecodeError as exc:
        raise _unprocessable("invalid_spec_json", f"spec 不是合法 JSON：{exc}")
    try:
        plan = PlanSpec.model_validate(raw_spec)
    except ValidationError as exc:
        raise _unprocessable("invalid_spec", "spec 校验失败", json.loads(exc.json()))

    # 2) 读取并校验各版 WAV
    uploads = {
        ORIGINAL: original,
        "pickup_1": pickup_1,
        "pickup_2": pickup_2,
        "pickup_3": pickup_3,
    }
    wavs: dict[str, WavData] = {}
    filenames: dict[str, str | None] = {}
    for vid, up in uploads.items():
        if up is None:
            continue
        data = await up.read()
        try:
            wavs[vid] = parse_wav(data, label=up.filename or vid)
        except WavFormatError as exc:
            raise _unprocessable("invalid_wav", str(exc))
        filenames[vid] = up.filename

    # 3) spec 中的版本必须与上传的文件一一对应
    spec_versions = set(plan.versions)
    file_versions = set(wavs)
    if spec_versions != file_versions:
        raise _unprocessable(
            "version_file_mismatch",
            "spec.versions 与实际上传的 WAV 文件不一致",
            {
                "spec_only": sorted(spec_versions - file_versions),
                "file_only": sorted(file_versions - spec_versions),
            },
        )

    # 4) 采样率必须一致
    rates = {vid: w.sample_rate for vid, w in wavs.items()}
    if len(set(rates.values())) != 1:
        raise _unprocessable("sample_rate_mismatch", "各版本采样率不一致", rates)

    # 5) 句界 / 约束与音频对齐
    try:
        ctx = build_context(plan, {vid: w.n_frames for vid, w in wavs.items()})
    except PlanInputError as exc:
        raise _unprocessable("invalid_plan", str(exc), exc.details)

    # 6) 求解
    outcome = solve(ctx)

    job_id = store.new_job_id()
    meta = {
        "job_id": job_id,
        "created_at": _utcnow(),
        "status": "done" if outcome.solution else "failed",
        "filenames": filenames,
        "spec": json.loads(plan.model_dump_json()),
        "error": None,
    }

    manifest = None
    if outcome.solution is not None:
        sol = outcome.solution
        segments = []
        parts = []
        offset = 0
        for i, vid in enumerate(sol.assignment):
            vs = plan.versions[vid]
            j = i - vs.first_sentence
            start, end = vs.boundaries[j], vs.boundaries[j + 1]
            parts.append(wavs[vid].slice(start, end))
            segments.append({
                "segment_index": i,
                "sentence_index": i,
                "source_version": vid,
                "source_start_sample": start,
                "source_end_sample": end,
                "output_start_sample": offset,
                "output_end_sample": offset + (end - start),
            })
            offset += end - start
        sample_rate = wavs[ORIGINAL].sample_rate
        store.write_audio(job_id, write_wav(b"".join(parts), sample_rate))
        manifest = {
            "job_id": job_id,
            "sample_rate": sample_rate,
            "channels": 1,
            "sample_width_bytes": 2,
            "sentence_count": ctx.sentence_count,
            "switch_count": sol.switch_count,
            "total_output_samples": sol.total_samples,
            "max_output_samples": plan.max_output_samples,
            "segments": segments,
        }
        store.write_json(job_id, "manifest.json", manifest)
    else:
        failure = outcome.failure
        meta["error"] = {
            "code": failure.code,
            "message": failure.message,
            "details": failure.details,
        }

    store.write_json(job_id, "meta.json", meta)
    return _job_payload(meta, manifest)


@app.get("/jobs", summary="列出全部任务")
async def list_jobs() -> dict:
    return {"jobs": store.list_jobs()}


def _load_meta_or_404(job_id: str) -> dict:
    if not store.valid_id(job_id):
        raise HTTPException(404, detail={"code": "job_not_found", "message": "任务不存在"})
    meta = store.read_json(job_id, "meta.json")
    if meta is None:
        raise HTTPException(404, detail={"code": "job_not_found", "message": "任务不存在"})
    return meta


@app.get("/jobs/{job_id}", summary="查询任务状态与清单")
async def get_job(job_id: str) -> dict:
    meta = _load_meta_or_404(job_id)
    manifest = store.read_json(job_id, "manifest.json")
    return _job_payload(meta, manifest)


@app.get(
    "/jobs/{job_id}/audio",
    summary="取回成片 WAV",
    responses={200: {"content": {"audio/wav": {}}}},
)
async def get_audio(job_id: str) -> FileResponse:
    meta = _load_meta_or_404(job_id)
    if meta["status"] != "done":
        raise HTTPException(
            status_code=409,
            detail={
                "code": "job_failed",
                "message": "该任务无解，未生成成片",
                "details": meta.get("error"),
            },
        )
    path = store.audio_path(job_id)
    if path is None:
        raise HTTPException(
            404, detail={"code": "audio_missing", "message": "成片文件不存在"}
        )
    return FileResponse(path, media_type="audio/wav", filename=f"cut-{job_id}.wav")


# ---------- ABX 辨听 ----------
#
# 流程：制作人开场（选两个已完成任务 + 句号）-> 听众凭编号领题 ->
# 反复试听 A / B / X -> 交答（X 与哪段相同）-> 制作人查统计。
# 规则：
# - 两段取不齐（任务未完成 / 该句不在清单 / 成片缺失）或采样率与采样内容
#   都相同 -> 不开场（409）；
# - X 的音频与 A 或 B 完全相同；作答前试听链接与文件名不透露 X 来源
#   （三段统一响应头，无 ETag / Last-Modified，文件名只有槽位名）；
# - 同一场已发的题，X 取 A、B 的次数相差最多 1（含并发领题）；
# - 同一听众重复领题（含重启后）拿到原题；只记录首次有效作答，
#   重交返回首答判定。


@dataclass
class _Segment:
    """从成片截出的一句。"""

    wav: bytes        # 完整 WAV 字节（落盘 / 试听用）
    pcm: bytes        # 16bit PCM 裸数据（相同性判定用）
    sample_rate: int
    n_samples: int


def _extract_sentence(job_id: str, sentence_index: int) -> _Segment:
    """从已完成任务的成片里截出指定句；取不齐时抛 409，任务不存在抛 404。"""
    meta = _load_meta_or_404(job_id)
    if meta["status"] != "done":
        raise HTTPException(
            status_code=409,
            detail={
                "code": "job_not_done",
                "message": f"任务 {job_id} 未完成（status={meta['status']}），无法取材",
                "details": {"job_id": job_id, "status": meta["status"]},
            },
        )
    manifest = store.read_json(job_id, "manifest.json")
    if manifest is None:
        raise HTTPException(
            status_code=409,
            detail={"code": "manifest_missing", "message": f"任务 {job_id} 缺少清单文件"},
        )
    seg = next(
        (s for s in manifest["segments"] if s["sentence_index"] == sentence_index), None
    )
    if seg is None:
        available = sorted(s["sentence_index"] for s in manifest["segments"])
        raise HTTPException(
            status_code=409,
            detail={
                "code": "sentence_not_in_job",
                "message": f"任务 {job_id} 的成片清单中没有第 {sentence_index} 句",
                "details": {"job_id": job_id, "available_sentences": available},
            },
        )
    path = store.audio_path(job_id)
    if path is None:
        raise HTTPException(
            status_code=409,
            detail={"code": "audio_missing", "message": f"任务 {job_id} 的成片文件不存在"},
        )
    wav = parse_wav(path.read_bytes(), label=f"job {job_id} 成片")  # 本服务写出，必可解析
    start, end = seg["output_start_sample"], seg["output_end_sample"]
    pcm = wav.slice(start, end)
    return _Segment(
        wav=write_wav(pcm, wav.sample_rate),
        pcm=pcm,
        sample_rate=wav.sample_rate,
        n_samples=end - start,
    )


def _load_session_or_404(session_id: str) -> dict:
    session = abx_store.get_session(session_id)
    if session is None:
        raise HTTPException(
            404, detail={"code": "session_not_found", "message": "辨听场次不存在"}
        )
    return session


def _load_trial_or_404(trial_id: str) -> dict:
    trial = abx_store.get_trial(trial_id)
    if trial is None:
        raise HTTPException(
            404, detail={"code": "trial_not_found", "message": "辨听题不存在"}
        )
    return trial


def _session_payload(session: dict) -> dict:
    sid = session["session_id"]
    return {
        "session_id": sid,
        "job_a": session["job_a"],
        "job_b": session["job_b"],
        "sentence_index": session["sentence_index"],
        "segments": {
            "a": {
                "sample_rate": session["sample_rate_a"],
                "n_samples": session["n_samples_a"],
            },
            "b": {
                "sample_rate": session["sample_rate_b"],
                "n_samples": session["n_samples_b"],
            },
        },
        "created_at": session["created_at"],
        "stats": abx_store.session_stats(sid),
        "links": {
            "self": f"/abx/sessions/{sid}",
            "claim_trial": f"/abx/sessions/{sid}/trials",
        },
    }


def _trial_payload(trial: dict) -> dict:
    """听众视图：作答前绝不出现 x_source；作答后回显首答与判定。"""
    tid = trial["trial_id"]
    payload = {
        "trial_id": tid,
        "session_id": trial["session_id"],
        "listener_id": trial["listener_id"],
        "created_at": trial["created_at"],
        "answered": trial["answer"] is not None,
        "links": {
            "self": f"/abx/trials/{tid}",
            "audio_a": f"/abx/trials/{tid}/audio/a",
            "audio_b": f"/abx/trials/{tid}/audio/b",
            "audio_x": f"/abx/trials/{tid}/audio/x",
            "answer": f"/abx/trials/{tid}/answer",
        },
    }
    if trial["answer"] is not None:
        payload["answer"] = trial["answer"]
        payload["x_source"] = trial["x_source"]
        payload["correct"] = trial["answer"] == trial["x_source"]
        payload["answered_at"] = trial["answered_at"]
    return payload


@app.post("/abx/sessions", status_code=201, summary="开场：用两个已完成任务的同一句建辨听场次")
def create_abx_session(req: CreateSessionRequest) -> dict:
    """按各自清单从两个任务的成片截出该句作 A、B；取不齐或两段完全相同则不开场。"""
    seg_a = _extract_sentence(req.job_a, req.sentence_index)
    seg_b = _extract_sentence(req.job_b, req.sentence_index)
    if seg_a.sample_rate == seg_b.sample_rate and seg_a.pcm == seg_b.pcm:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "identical_segments",
                "message": "两段成片中该句的采样率与采样内容完全相同，听不出差别，不发题",
                "details": {
                    "job_a": req.job_a,
                    "job_b": req.job_b,
                    "sentence_index": req.sentence_index,
                },
            },
        )
    session = abx_store.create_session(
        job_a=req.job_a,
        job_b=req.job_b,
        sentence_index=req.sentence_index,
        wav_a=seg_a.wav,
        wav_b=seg_b.wav,
        sample_rate_a=seg_a.sample_rate,
        sample_rate_b=seg_b.sample_rate,
        n_samples_a=seg_a.n_samples,
        n_samples_b=seg_b.n_samples,
    )
    return _session_payload(session)


@app.get("/abx/sessions", summary="列出全部辨听场次（含统计）")
def list_abx_sessions() -> dict:
    return {"sessions": [_session_payload(s) for s in abx_store.list_sessions()]}


@app.get("/abx/sessions/{session_id}", summary="查询场次：已发题数、已答数、答对数")
def get_abx_session(session_id: str) -> dict:
    return _session_payload(_load_session_or_404(session_id))


@app.post("/abx/sessions/{session_id}/trials", status_code=201, summary="领题：听众凭编号领一份题")
def claim_abx_trial(session_id: str, req: ClaimTrialRequest, response: Response) -> dict:
    """同一听众重复领题（含重启后）返回原题（200）；新题 201。X 取 A/B 均衡分配。"""
    _load_session_or_404(session_id)
    trial, is_new = abx_store.claim_trial(session_id, req.listener_id)
    if not is_new:
        response.status_code = 200
    return _trial_payload(trial)


@app.get("/abx/trials/{trial_id}", summary="查询自己的题（作答后回显首答与判定）")
def get_abx_trial(trial_id: str) -> dict:
    return _trial_payload(_load_trial_or_404(trial_id))


@app.get(
    "/abx/trials/{trial_id}/audio/{slot}",
    summary="试听：A / B / X（X 来源不透露）",
    responses={200: {"content": {"audio/wav": {}}}},
)
def abx_trial_audio(trial_id: str, slot: str) -> Response:
    trial = _load_trial_or_404(trial_id)
    if slot not in ("a", "b", "x"):
        raise HTTPException(
            status_code=404,
            detail={"code": "invalid_slot", "message": "slot 只能是 a / b / x"},
        )
    source = trial["x_source"] if slot == "x" else slot
    path = abx_store.segment_path(trial["session_id"], source)
    if path is None:
        raise HTTPException(
            404, detail={"code": "audio_missing", "message": "场次音频文件不存在"}
        )
    # 三段统一响应：无 ETag / Last-Modified，文件名只含槽位名，不透露 X 来源
    return Response(
        content=path.read_bytes(),
        media_type="audio/wav",
        headers={
            "Content-Disposition": f'attachment; filename="{slot}-{trial_id}.wav"',
            "Cache-Control": "no-store",
        },
    )


@app.post("/abx/trials/{trial_id}/answer", summary="交答：X 与哪段相同（只记首次有效作答）")
def answer_abx_trial(trial_id: str, req: AnswerRequest) -> dict:
    if not abx_store.valid_id(trial_id):
        raise HTTPException(
            404, detail={"code": "trial_not_found", "message": "辨听题不存在"}
        )
    trial, is_first = abx_store.record_answer(trial_id, req.choice)
    if trial is None:
        raise HTTPException(
            404, detail={"code": "trial_not_found", "message": "辨听题不存在"}
        )
    return {
        "trial_id": trial["trial_id"],
        "session_id": trial["session_id"],
        "listener_id": trial["listener_id"],
        "answer": trial["answer"],
        "x_source": trial["x_source"],
        "correct": trial["answer"] == trial["x_source"],
        "already_answered": not is_first,
        "answered_at": trial["answered_at"],
        "links": {
            "self": f"/abx/trials/{trial['trial_id']}",
            "session": f"/abx/sessions/{trial['session_id']}",
        },
    }

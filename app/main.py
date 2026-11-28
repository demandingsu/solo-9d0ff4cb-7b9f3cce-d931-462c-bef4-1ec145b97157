"""电台口播补录剪接服务。

把同一段口播的原录与最多 3 版补录按句拼回完整成片：
在成片采样点上限内，选择换版次数最少的剪法。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import ValidationError

from .audio import WavData, WavFormatError, parse_wav, write_wav
from .models import ORIGINAL, PlanSpec
from .solver import PlanInputError, build_context, solve
from .storage import JobStore

JOB_DIR = os.environ.get("JOB_DIR", "./data/jobs")
store = JobStore(JOB_DIR)

app = FastAPI(
    title="电台口播补录剪接服务",
    version="1.0.0",
    description=(
        "接收同一段口播的原录与最多 3 版补录（同采样率的 16 位单声道 PCM WAV），"
        "按句界采样点与约束把全片按原句序拼回：在成片采样点上限内选换版次数最少的剪法。"
        "返回成片 WAV 与逐段清单；无解时说明原因、不生成成片。"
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

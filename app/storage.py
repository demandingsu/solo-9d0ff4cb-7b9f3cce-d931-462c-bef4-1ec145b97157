"""任务产物落盘存储：meta.json / manifest.json / output.wav。"""
from __future__ import annotations

import json
import re
import uuid
from pathlib import Path

_JOB_ID_RE = re.compile(r"^[0-9a-f]{12}$")


class JobStore:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def new_job_id() -> str:
        return uuid.uuid4().hex[:12]

    @staticmethod
    def valid_id(job_id: str) -> bool:
        return bool(_JOB_ID_RE.match(job_id))

    def _dir(self, job_id: str) -> Path:
        return self.root / job_id

    def write_json(self, job_id: str, name: str, payload: dict) -> None:
        d = self._dir(job_id)
        d.mkdir(parents=True, exist_ok=True)
        (d / name).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def read_json(self, job_id: str, name: str) -> dict | None:
        p = self._dir(job_id) / name
        if not p.is_file():
            return None
        return json.loads(p.read_text(encoding="utf-8"))

    def write_audio(self, job_id: str, data: bytes) -> None:
        d = self._dir(job_id)
        d.mkdir(parents=True, exist_ok=True)
        (d / "output.wav").write_bytes(data)

    def audio_path(self, job_id: str) -> Path | None:
        p = self._dir(job_id) / "output.wav"
        return p if p.is_file() else None

    def list_jobs(self) -> list[dict]:
        jobs = []
        for d in self.root.iterdir():
            if not d.is_dir() or not self.valid_id(d.name):
                continue
            meta = self.read_json(d.name, "meta.json")
            if meta:
                jobs.append({
                    "job_id": d.name,
                    "status": meta["status"],
                    "created_at": meta["created_at"],
                })
        jobs.sort(key=lambda j: j["created_at"], reverse=True)
        return jobs

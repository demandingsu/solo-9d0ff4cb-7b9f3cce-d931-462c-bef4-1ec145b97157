"""ABX 辨听测试的持久化存储与请求模型（SQLite + 场次目录）。

磁盘布局：
    <root>/abx.db                 场次与答题记录
    <root>/<session_id>/a.wav     A 段（任务 A 成片中截出的指定句）
    <root>/<session_id>/b.wav     B 段（任务 B 成片中截出的指定句）

一致性约定：
- 领题、作答都在 BEGIN IMMEDIATE 事务内完成「读-改-写」，SQLite 写锁保证
  多线程 / 多进程并发下原子执行；
- trials 上 (session_id, listener_id) 唯一索引兜底：同一听众重复领题
  （包括服务重启之后再来）永远拿到同一份题；
- 同一场已发的题中，X 取 A 与取 B 的次数之差始终 <= 1：新题分配给当前
  较少的一侧，持平则随机；
- 只记录首次有效作答，重交不改库，由路由层返回首答判定。
"""
from __future__ import annotations

import random
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

from pydantic import BaseModel, Field, field_validator

_ID_RE = re.compile(r"^[0-9a-f]{12}$")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id     TEXT PRIMARY KEY,
    job_a          TEXT NOT NULL,
    job_b          TEXT NOT NULL,
    sentence_index INTEGER NOT NULL,
    sample_rate_a  INTEGER NOT NULL,
    sample_rate_b  INTEGER NOT NULL,
    n_samples_a    INTEGER NOT NULL,
    n_samples_b    INTEGER NOT NULL,
    created_at     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS trials (
    trial_id    TEXT PRIMARY KEY,
    session_id  TEXT NOT NULL REFERENCES sessions(session_id),
    listener_id TEXT NOT NULL,
    x_source    TEXT NOT NULL CHECK (x_source IN ('a', 'b')),
    created_at  TEXT NOT NULL,
    answer      TEXT CHECK (answer IN ('a', 'b')),
    answered_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_trials_session_listener
    ON trials(session_id, listener_id);
CREATE INDEX IF NOT EXISTS idx_trials_session ON trials(session_id);
"""


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


class CreateSessionRequest(BaseModel):
    """开场：选两个已完成的剪接任务和同一句的编号。"""

    job_a: str = Field(min_length=1, description="任务 A 的 job_id")
    job_b: str = Field(min_length=1, description="任务 B 的 job_id")
    sentence_index: int = Field(ge=0, description="要辨听的句子编号（全片句序）")


class ClaimTrialRequest(BaseModel):
    """领题：听众报自己的编号。"""

    listener_id: str = Field(min_length=1, max_length=128, description="听众编号")

    @field_validator("listener_id")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("listener_id 不能为空或全为空白")
        return v


class AnswerRequest(BaseModel):
    """交答：X 与哪一段相同。"""

    choice: str = Field(description="X 与哪段相同：'a' 或 'b'")

    @field_validator("choice")
    @classmethod
    def _normalize(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in ("a", "b"):
            raise ValueError("choice 只能是 'a' 或 'b'")
        return v


class AbxStore:
    """场次与答题记录的 SQLite 存储；音频段以 WAV 文件落在场次目录。"""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / "abx.db"
        with self._connect() as conn:
            conn.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        # isolation_level=None：手动管理 BEGIN IMMEDIATE / COMMIT；
        # timeout=30：并发写时等待对方事务提交而不是立刻报 database is locked。
        conn = sqlite3.connect(self.db_path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    @staticmethod
    def new_id() -> str:
        return uuid.uuid4().hex[:12]

    @staticmethod
    def valid_id(tid: str) -> bool:
        return bool(_ID_RE.match(tid))

    # ---------- 场次 ----------

    def create_session(
        self,
        *,
        job_a: str,
        job_b: str,
        sentence_index: int,
        wav_a: bytes,
        wav_b: bytes,
        sample_rate_a: int,
        sample_rate_b: int,
        n_samples_a: int,
        n_samples_b: int,
    ) -> dict:
        session_id = self.new_id()
        session_dir = self.root / session_id
        session_dir.mkdir(parents=True, exist_ok=False)  # id 新生成，目录必不存在
        (session_dir / "a.wav").write_bytes(wav_a)
        (session_dir / "b.wav").write_bytes(wav_b)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO sessions (
                    session_id, job_a, job_b, sentence_index,
                    sample_rate_a, sample_rate_b, n_samples_a, n_samples_b, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id, job_a, job_b, sentence_index,
                    sample_rate_a, sample_rate_b, n_samples_a, n_samples_b, _utcnow(),
                ),
            )
        session = self.get_session(session_id)
        assert session is not None  # 刚插入，必然存在
        return session

    def get_session(self, session_id: str) -> dict | None:
        if not self.valid_id(session_id):
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
        return dict(row) if row else None

    def list_sessions(self) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM sessions ORDER BY created_at DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    def session_stats(self, session_id: str) -> dict:
        """已发题数、X 取自 A/B 的次数、已答数、答对数。"""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS issued,
                    COALESCE(SUM(x_source = 'a'), 0) AS x_from_a,
                    COALESCE(SUM(x_source = 'b'), 0) AS x_from_b,
                    COALESCE(SUM(answer IS NOT NULL), 0) AS answered,
                    COALESCE(SUM(answer IS NOT NULL AND answer = x_source), 0) AS correct
                FROM trials WHERE session_id = ?
                """,
                (session_id,),
            ).fetchone()
        return {
            "trials_issued": row["issued"],
            "x_from_a": row["x_from_a"],
            "x_from_b": row["x_from_b"],
            "answered": row["answered"],
            "correct": row["correct"],
        }

    def segment_path(self, session_id: str, slot: str) -> Path | None:
        """A/B 段音频文件路径（slot 为 'a' 或 'b'；X 由路由映射到 a/b 后调用）。"""
        if slot not in ("a", "b") or not self.valid_id(session_id):
            return None
        p = self.root / session_id / f"{slot}.wav"
        return p if p.is_file() else None

    # ---------- 领题 ----------

    def claim_trial(self, session_id: str, listener_id: str) -> tuple[dict, bool]:
        """领取一份题，返回 (trial, is_new)。

        同一听众重复领题返回首次的题（is_new=False）。新题的 X 来源在
        同一事务内按「较少一侧优先、持平随机」分配，保证并发领题下
        该场 X 取 A/B 的次数之差始终 <= 1。
        """
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM trials WHERE session_id = ? AND listener_id = ?",
                (session_id, listener_id),
            ).fetchone()
            if row is not None:
                conn.commit()
                return dict(row), False

            counts = {"a": 0, "b": 0}
            for r in conn.execute(
                "SELECT x_source, COUNT(*) AS c FROM trials "
                "WHERE session_id = ? GROUP BY x_source",
                (session_id,),
            ):
                counts[r["x_source"]] = r["c"]
            if counts["a"] == counts["b"]:
                x_source = random.choice(("a", "b"))
            else:
                x_source = "a" if counts["a"] < counts["b"] else "b"

            trial_id = self.new_id()
            conn.execute(
                "INSERT INTO trials (trial_id, session_id, listener_id, x_source, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (trial_id, session_id, listener_id, x_source, _utcnow()),
            )
            conn.commit()
            trial = conn.execute(
                "SELECT * FROM trials WHERE trial_id = ?", (trial_id,)
            ).fetchone()
            return dict(trial), True
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def get_trial(self, trial_id: str) -> dict | None:
        if not self.valid_id(trial_id):
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM trials WHERE trial_id = ?", (trial_id,)
            ).fetchone()
        return dict(row) if row else None

    # ---------- 作答 ----------

    def record_answer(self, trial_id: str, choice: str) -> tuple[dict | None, bool]:
        """记录作答，返回 (trial, is_first)。

        只记录首次有效作答：已答过的题不改库，返回 (原题, False)，
        由路由层把首答判定返回给重交者。题目不存在返回 (None, False)。
        """
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM trials WHERE trial_id = ?", (trial_id,)
            ).fetchone()
            if row is None:
                conn.rollback()
                return None, False
            if row["answer"] is not None:
                conn.commit()
                return dict(row), False
            conn.execute(
                "UPDATE trials SET answer = ?, answered_at = ? WHERE trial_id = ?",
                (choice, _utcnow(), trial_id),
            )
            conn.commit()
            trial = conn.execute(
                "SELECT * FROM trials WHERE trial_id = ?", (trial_id,)
            ).fetchone()
            return dict(trial), True
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

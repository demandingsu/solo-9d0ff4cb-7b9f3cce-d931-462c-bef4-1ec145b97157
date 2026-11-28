"""剪接规格（spec）的数据模型。

规格以 JSON 字符串通过 multipart 表单的 `spec` 字段提交。
"""
from __future__ import annotations

from pydantic import BaseModel, Field, model_validator

ORIGINAL = "original"
ANY_PICKUP = "any_pickup"
KNOWN_VERSION_IDS = {ORIGINAL, "pickup_1", "pickup_2", "pickup_3"}


class VersionSpec(BaseModel):
    """单个录音版本的句界采样点。

    boundaries 有「句数 + 1」个采样点，严格递增；
    第 j 段 [boundaries[j], boundaries[j+1]) 对应全片第 first_sentence + j 句。
    """

    first_sentence: int = Field(default=0, ge=0)
    boundaries: list[int] = Field(min_length=2)

    @model_validator(mode="after")
    def _check_increasing(self) -> "VersionSpec":
        b = self.boundaries
        if b[0] < 0:
            raise ValueError("boundaries 不能包含负数")
        if any(x >= y for x, y in zip(b, b[1:])):
            raise ValueError("boundaries 必须严格递增")
        return self

    @property
    def sentence_count(self) -> int:
        return len(self.boundaries) - 1


class SentenceConstraint(BaseModel):
    """某一句必须使用的版本。

    version 填 original / pickup_1 / pickup_2 / pickup_3，
    或 any_pickup 表示「任意一版补录（不要原录）」。
    """

    sentence: int = Field(ge=0)
    version: str = Field(min_length=1)


class PlanSpec(BaseModel):
    """一次剪接任务的完整规格。"""

    max_output_samples: int = Field(gt=0, description="成片采样点总数上限")
    switchable_boundaries: list[int] = Field(
        default_factory=list,
        description="允许换版的句界：整数 i 表示第 i-1 句与第 i 句之间（1 <= i <= 句数-1）",
    )
    sentence_constraints: list[SentenceConstraint] = Field(
        default_factory=list,
        description="必须用原录或某版补录的句子",
    )
    versions: dict[str, VersionSpec] = Field(
        description="各版本句界；必须含 original，补录为 pickup_1..pickup_3"
    )

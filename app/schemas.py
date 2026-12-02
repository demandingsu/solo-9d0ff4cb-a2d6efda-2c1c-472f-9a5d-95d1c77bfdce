"""Pydantic 请求/响应模型。"""

from __future__ import annotations

from pydantic import BaseModel, Field, field_validator


class SegmentIn(BaseModel):
    seq_no: int = Field(..., description="片段录制序号")
    low_no: int = Field(..., description="候选发言编号范围下界")
    high_no: int = Field(..., description="候选发言编号范围上界")

    @field_validator("seq_no")
    @classmethod
    def _seq_positive(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("seq_no 必须为正整数")
        return v

    @field_validator("high_no")
    @classmethod
    def _range_ok(cls, v: int, info) -> int:  # noqa: ANN001
        low = info.data.get("low_no")
        if low is not None and v < low:
            raise ValueError("high_no 不能小于 low_no")
        return v


class MeetingIn(BaseModel):
    name: str = Field(..., min_length=1, description="会议名称")
    statement_nos: list[int] = Field(..., min_length=1, description="本场会议的发言编号")

    @field_validator("statement_nos")
    @classmethod
    def _unique_positive(cls, v: list[int]) -> list[int]:
        if any(x <= 0 for x in v):
            raise ValueError("发言编号必须为正整数")
        if len(set(v)) != len(v):
            raise ValueError("发言编号不能重复")
        return v


class SegmentsIn(BaseModel):
    segments: list[SegmentIn] = Field(..., min_length=1)


class SegmentView(BaseModel):
    seq_no: int
    low_no: int
    high_no: int
    is_supplement: bool
    earliest_statement: int | None
    latest_statement: int | None
    candidates_available: int


class ListView(BaseModel):
    list_id: int
    version: int
    feasible: bool
    effective: bool
    segment_count: int
    items: list[int]
    excluded_statements: list[int]
    created_at: str


class MeetingView(BaseModel):
    meeting_id: int
    name: str
    statement_nos: list[int]
    created_at: str


class AnalysisView(BaseModel):
    meeting_id: int
    feasible: bool
    segments: list[SegmentView]
    used_statements: list[int]
    re_record_list: list[int]
    excluded_statements: list[int]
    feasible_pairings: list[list[int]]
    pairings_truncated: bool


class ClaimIn(BaseModel):
    statement_no: int = Field(..., description="要领补录的发言编号")


class ClaimView(BaseModel):
    claim_id: int
    meeting_id: int
    statement_no: int
    list_version: int
    created_at: str


class RecomputeResult(BaseModel):
    accepted: bool
    reason: str | None
    current_version: int
    effective: ListView
    analysis: AnalysisView

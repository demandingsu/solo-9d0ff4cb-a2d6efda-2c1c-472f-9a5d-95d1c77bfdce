"""Pydantic 请求/响应模型。"""

from __future__ import annotations

from pydantic import BaseModel, Field, field_validator


def _check_range(start: int, end: int) -> None:
    if start < 0:
        raise ValueError("start_frame 不能为负数")
    if end <= start:
        raise ValueError("end_frame 必须大于 start_frame（区间含起点、不含终点）")


class DeliverableIn(BaseModel):
    statement_no: int = Field(..., description="该段音频对应的发言编号（须为本场已领发言）")
    start_frame: int = Field(..., description="起始采样帧（含）")
    end_frame: int = Field(..., description="结束采样帧（不含）")

    @field_validator("statement_no")
    @classmethod
    def _stmt_positive(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("发言编号必须为正整数")
        return v

    @field_validator("start_frame")
    @classmethod
    def _start_non_negative(cls, v: int) -> int:
        if v < 0:
            raise ValueError("start_frame 不能为负数")
        return v

    @field_validator("end_frame")
    @classmethod
    def _range_ok(cls, v: int, info) -> int:  # noqa: ANN001
        start = info.data.get("start_frame")
        if start is not None:
            _check_range(start, v)
        return v


class DeliverablesIn(BaseModel):
    """成品提交：一份 16 位 PCM WAV + 每句的采样帧区间。"""

    segments: list[DeliverableIn] = Field(..., min_length=1)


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


class DeliverableView(BaseModel):
    statement_no: int
    start_frame: int
    end_frame: int
    duration_frames: int
    submitted_at: str
    download_path: str


class ClaimListView(ClaimView):
    """认领列表条目：标出该发言是否已有成品、可按发言号下载。"""

    has_deliverable: bool = False
    deliverable: DeliverableView | None = None


class AudioInfoView(BaseModel):
    audio_blob_id: int
    nchannels: int
    sampwidth: int
    framerate: int
    nframes: int


class DeliverablesResult(BaseModel):
    meeting_id: int
    statements: list[int]
    replaced_statements: list[int]
    audio: AudioInfoView
    deliverables: list[DeliverableView]
    claims: list[ClaimListView]


class DeliverablesListView(BaseModel):
    meeting_id: int
    deliverables: list[DeliverableView]


class RecomputeResult(BaseModel):
    accepted: bool
    reason: str | None
    current_version: int
    effective: ListView
    analysis: AnalysisView

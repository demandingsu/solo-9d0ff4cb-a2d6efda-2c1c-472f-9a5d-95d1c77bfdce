"""补录 API（FastAPI + SQLite）。

业务要点：
1. 每个译音片段必须配一句发言、每句最多一段、两边顺序一致，候选须落在区间内；
2. 补录单 = 没有出现在任何可行配对里的发言；
3. 已领发言留给补录，重算时先从可领池排除；排除后配不齐则退回补交、沿用原单；
4. 补交流程按片段原序号并入后整体重算，只接受能配齐的补交；
5. 重算在一个事务内切换生效版本，期间读到的仍是上一份完整生效单。
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from contextlib import asynccontextmanager, contextmanager
from typing import Any

from fastapi import Depends, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.responses import RedirectResponse, Response
from pydantic import ValidationError

from . import db as dbmod
from .audio import WavError, parse_wav, wav_with_samples
from .matching import Analysis, Segment, analyze
from .schemas import (
    AnalysisView,
    ClaimIn,
    ClaimListView,
    ClaimView,
    DeliverableView,
    DeliverablesIn,
    DeliverablesListView,
    DeliverablesResult,
    AudioInfoView,
    ListView,
    MeetingIn,
    MeetingView,
    RecomputeResult,
    SegmentIn,
    SegmentView,
    SegmentsIn,
)
from .storage import AudioStore

MAX_WAV_BYTES = 256 * 1024 * 1024  # 单次成品 WAV 上限


@asynccontextmanager
async def lifespan(_app: FastAPI):
    dbmod.init_db()
    app.state._meeting_locks = {}
    app.state._locks_guard = threading.Lock()
    # 测试缝：重算事务提交前回调（生产环境为 None）。
    # 回调签名：hook(meeting_id, old_version, analysis)
    app.state.recompute_hook: Callable[..., None] | None = None
    # 测试缝：成品上传完成校验、写库之前回调，用于验证"接收时旧成品仍可下载"。
    # 回调签名：hook(meeting_id, phase)
    app.state.upload_hook: Callable[..., None] | None = None
    # 测试缝：下载已读取起始版本、释放读计数之前回调，用于验证在途下载语义。
    # 回调签名：hook(meeting_id, statement_no, audio_blob_id)
    app.state.download_hook: Callable[..., None] | None = None
    app.state.audio_store = AudioStore()
    # 重启后清理无成品引用的旧音频；仍被成品引用的音频原样保留。
    app.state.audio_store.sweep_orphans()
    yield


app = FastAPI(
    title="双语座谈补录 API",
    description=(
        "录入会议发言编号与译音片段（录制序号 + 候选发言编号范围），"
        "按顺序一致的可行配对生成补录单；支持现场补交、按原序号并入、"
        "补录认领与版本化生效单。译员可按句认领补录后整批交回 16 位 PCM WAV，"
        "编辑按发言号下载单句（只取该采样帧区间，存储不按句复制录音）。"
    ),
    version="1.1.0",
    lifespan=lifespan,
    # 成品 WAV 上限之外再给 multipart 头留余量；超限在解析阶段即返回 413。
    max_body_size=MAX_WAV_BYTES + 16 * 1024 * 1024,
)


def get_conn() -> Any:
    conn = dbmod.connect()
    try:
        yield conn
    finally:
        conn.close()


def meeting_lock(meeting_id: int) -> threading.RLock:
    with app.state._locks_guard:
        lock = app.state._meeting_locks.get(meeting_id)
        if lock is None:
            lock = threading.RLock()
            app.state._meeting_locks[meeting_id] = lock
        return lock


@contextmanager
def locked_meeting(meeting_id: int):
    lock = meeting_lock(meeting_id)
    lock.acquire()
    try:
        yield
    finally:
        lock.release()


# --------------------------------------------------------------------------- #
# 读取辅助
# --------------------------------------------------------------------------- #

def _require_meeting(conn, meeting_id: int) -> Any:
    row = conn.execute(
        "SELECT * FROM meetings WHERE id=?", (meeting_id,)
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="会议不存在")
    return row


def _statement_nos(conn, meeting_id: int) -> list[int]:
    rows = conn.execute(
        "SELECT statement_no FROM statements WHERE meeting_id=? ORDER BY statement_no",
        (meeting_id,),
    ).fetchall()
    return [r["statement_no"] for r in rows]


def _segment_rows(conn, meeting_id: int) -> list[Any]:
    return conn.execute(
        "SELECT * FROM segments WHERE meeting_id=? ORDER BY seq_no",
        (meeting_id,),
    ).fetchall()


def _claims(conn, meeting_id: int) -> set[int]:
    rows = conn.execute(
        "SELECT statement_no FROM claims WHERE meeting_id=?", (meeting_id,)
    ).fetchall()
    return {r["statement_no"] for r in rows}


def _effective_list_row(conn, meeting_id: int) -> Any | None:
    return conn.execute(
        "SELECT * FROM lists WHERE meeting_id=? AND effective=1", (meeting_id,)
    ).fetchone()


def _list_view(conn, list_row: Any) -> ListView:
    items = [
        r["statement_no"]
        for r in conn.execute(
            "SELECT statement_no FROM list_items WHERE list_id=? ORDER BY statement_no",
            (list_row["id"],),
        ).fetchall()
    ]
    # 该版本发布时已被认领的发言：版本之后的新认领不计入此快照语义，
    # 这里仅用于展示当前已领发言集合（排除项以当前分析视图为准）。
    excluded = [
        r["statement_no"]
        for r in conn.execute(
            "SELECT DISTINCT statement_no FROM claims WHERE meeting_id=? ORDER BY statement_no",
            (list_row["meeting_id"],),
        ).fetchall()
    ]
    return ListView(
        list_id=list_row["id"],
        version=list_row["version"],
        feasible=bool(list_row["feasible"]),
        effective=bool(list_row["effective"]),
        segment_count=list_row["segment_count"],
        items=items,
        excluded_statements=excluded,
        created_at=list_row["created_at"],
    )


def _build_analysis(
    meeting_id: int,
    statements: list[int],
    seg_rows: list[Any],
    excluded: set[int],
) -> Analysis:
    segs = [Segment(r["seq_no"], r["low_no"], r["high_no"]) for r in seg_rows]
    return analyze(statements, segs, excluded=excluded)


def _analysis_view(
    meeting_id: int, result: Analysis, seg_rows: list[Any]
) -> AnalysisView:
    supp_map = {r["seq_no"]: bool(r["is_supplement"]) for r in seg_rows}
    return AnalysisView(
        meeting_id=meeting_id,
        feasible=result.feasible,
        segments=[
            SegmentView(
                seq_no=s.seq_no,
                low_no=s.low,
                high_no=s.high,
                is_supplement=supp_map.get(s.seq_no, False),
                earliest_statement=s.earliest,
                latest_statement=s.latest,
                candidates_available=s.candidates_available,
            )
            for s in result.segments
        ],
        used_statements=result.used_statements,
        re_record_list=result.re_record_list,
        excluded_statements=result.excluded_statements,
        feasible_pairings=result.pairings,
        pairings_truncated=result.pairings_truncated,
    )


def _publish_list(
    conn, meeting_id: int, result: Analysis, segment_count: int
) -> Any:
    """在当前事务内发布新版本：旧单失效、新单生效（原子切换）。"""
    row = _effective_list_row(conn, meeting_id)
    next_version = 1 if row is None else row["version"] + 1
    conn.execute(
        "UPDATE lists SET effective=0 WHERE meeting_id=?", (meeting_id,)
    )
    cur = conn.execute(
        "INSERT INTO lists(meeting_id, version, feasible, segment_count, effective) "
        "VALUES(?,?,?,?,1)",
        (meeting_id, next_version, int(result.feasible), segment_count),
    )
    list_id = cur.lastrowid
    conn.executemany(
        "INSERT INTO list_items(list_id, statement_no) VALUES(?,?)",
        [(list_id, x) for x in result.re_record_list],
    )
    return conn.execute("SELECT * FROM lists WHERE id=?", (list_id,)).fetchone()


# --------------------------------------------------------------------------- #
# 成品（交付音频）读取辅助
# --------------------------------------------------------------------------- #

def _deliverable_view(row: Any, meeting_id: int) -> DeliverableView:
    return DeliverableView(
        statement_no=row["statement_no"],
        start_frame=row["sample_start"],
        end_frame=row["sample_end"],
        duration_frames=row["sample_end"] - row["sample_start"],
        submitted_at=row["created_at"],
        download_path=(
            f"/api/meetings/{meeting_id}/claims/"
            f"{row['statement_no']}/audio"
        ),
    )


def _deliverable_rows(conn, meeting_id: int) -> dict[int, Any]:
    rows = conn.execute(
        "SELECT * FROM deliverables WHERE meeting_id=?", (meeting_id,)
    ).fetchall()
    return {r["statement_no"]: r for r in rows}


def _claims_with_deliverables(conn, meeting_id: int) -> list[ClaimListView]:
    """认领列表：按发言号标出是否已有成品。"""
    rows = conn.execute(
        "SELECT * FROM claims WHERE meeting_id=? ORDER BY id", (meeting_id,)
    ).fetchall()
    delivered = _deliverable_rows(conn, meeting_id)
    out: list[ClaimListView] = []
    for r in rows:
        d = delivered.get(r["statement_no"])
        out.append(
            ClaimListView(
                claim_id=r["id"],
                meeting_id=meeting_id,
                statement_no=r["statement_no"],
                list_version=r["list_version"],
                created_at=r["created_at"],
                has_deliverable=d is not None,
                deliverable=_deliverable_view(d, meeting_id) if d is not None else None,
            )
        )
    return out


def _audio_info_view(row: Any) -> AudioInfoView:
    return AudioInfoView(
        audio_blob_id=row["id"],
        nchannels=row["nchannels"],
        sampwidth=row["sampwidth"],
        framerate=row["framerate"],
        nframes=row["nframes"],
    )


# --------------------------------------------------------------------------- #
# 会议
# --------------------------------------------------------------------------- #

@app.post("/api/meetings", response_model=MeetingView, status_code=201,
          tags=["会议"])
def create_meeting(payload: MeetingIn, conn=Depends(get_conn)) -> MeetingView:
    with dbmod.transaction(conn):
        cur = conn.execute(
            "INSERT INTO meetings(name) VALUES(?)", (payload.name,)
        )
        meeting_id = cur.lastrowid
        conn.executemany(
            "INSERT INTO statements(meeting_id, statement_no) VALUES(?,?)",
            [(meeting_id, x) for x in payload.statement_nos],
        )
        row = conn.execute("SELECT * FROM meetings WHERE id=?", (meeting_id,)).fetchone()
    return MeetingView(
        meeting_id=meeting_id,
        name=row["name"],
        statement_nos=payload.statement_nos,
        created_at=row["created_at"],
    )


@app.get("/api/meetings", response_model=list[MeetingView], tags=["会议"])
def list_meetings(conn=Depends(get_conn)) -> list[MeetingView]:
    rows = conn.execute("SELECT * FROM meetings ORDER BY id").fetchall()
    return [
        MeetingView(
            meeting_id=r["id"],
            name=r["name"],
            statement_nos=_statement_nos(conn, r["id"]),
            created_at=r["created_at"],
        )
        for r in rows
    ]


@app.get("/api/meetings/{meeting_id}", response_model=MeetingView, tags=["会议"])
def get_meeting(meeting_id: int, conn=Depends(get_conn)) -> MeetingView:
    row = _require_meeting(conn, meeting_id)
    return MeetingView(
        meeting_id=row["id"],
        name=row["name"],
        statement_nos=_statement_nos(conn, meeting_id),
        created_at=row["created_at"],
    )


# --------------------------------------------------------------------------- #
# 片段：初次录入（触发首版补录单）
# --------------------------------------------------------------------------- #

@app.post(
    "/api/meetings/{meeting_id}/segments",
    response_model=RecomputeResult,
    status_code=201,
    tags=["译音片段"],
)
def upload_segments(
    meeting_id: int, payload: SegmentsIn, conn=Depends(get_conn)
) -> RecomputeResult:
    with locked_meeting(meeting_id):
        _require_meeting(conn, meeting_id)
        if _segment_rows(conn, meeting_id):
            raise HTTPException(
                status_code=409,
                detail="该会议已存在译音片段，补交请使用 /supplements 接口",
            )
        seq_nos = [s.seq_no for s in payload.segments]
        if len(set(seq_nos)) != len(seq_nos):
            raise HTTPException(status_code=422, detail="片段录制序号不能重复")

        with dbmod.transaction(conn):
            conn.executemany(
                "INSERT INTO segments(meeting_id, seq_no, low_no, high_no, is_supplement) "
                "VALUES(?,?,?,?,0)",
                [(meeting_id, s.seq_no, s.low_no, s.high_no) for s in payload.segments],
            )
            seg_rows = _segment_rows(conn, meeting_id)
            statements = _statement_nos(conn, meeting_id)
            result = _build_analysis(
                meeting_id, statements, seg_rows, _claims(conn, meeting_id)
            )
            if app.state.recompute_hook is not None:
                app.state.recompute_hook(meeting_id, None, result)
            list_row = _publish_list(conn, meeting_id, result, len(seg_rows))
            view = _list_view(conn, list_row)
            analysis = _analysis_view(meeting_id, result, seg_rows)
        return RecomputeResult(
            accepted=True,
            reason=None,
            current_version=view.version,
            effective=view,
            analysis=analysis,
        )


@app.get(
    "/api/meetings/{meeting_id}/segments",
    response_model=list[SegmentView],
    tags=["译音片段"],
)
def list_segments(meeting_id: int, conn=Depends(get_conn)) -> list[SegmentView]:
    _require_meeting(conn, meeting_id)
    rows = _segment_rows(conn, meeting_id)
    statements = _statement_nos(conn, meeting_id)
    result = _build_analysis(
        meeting_id, statements, rows, _claims(conn, meeting_id)
    )
    return _analysis_view(meeting_id, result, rows).segments


# --------------------------------------------------------------------------- #
# 现场补交：按原序号并入，排除已领后整体重算；配不齐则退回、沿用原单
# --------------------------------------------------------------------------- #

@app.post(
    "/api/meetings/{meeting_id}/supplements",
    response_model=RecomputeResult,
    tags=["译音片段"],
)
def submit_supplements(
    meeting_id: int, payload: SegmentsIn, conn=Depends(get_conn)
) -> RecomputeResult:
    with locked_meeting(meeting_id):
        _require_meeting(conn, meeting_id)
        old_list = _effective_list_row(conn, meeting_id)
        if old_list is None:
            raise HTTPException(
                status_code=409,
                detail="尚未录入初始译音片段，请先调用 /segments 生成首版补录单",
            )

        new_segs: list[SegmentIn] = payload.segments
        new_seq = [s.seq_no for s in new_segs]
        if len(set(new_seq)) != len(new_seq):
            raise HTTPException(status_code=422, detail="补交片段录制序号不能重复")
        existing_seq = {r["seq_no"] for r in _segment_rows(conn, meeting_id)}
        clash = sorted(existing_seq.intersection(new_seq))
        if clash:
            raise HTTPException(
                status_code=422,
                detail=f"录制序号已存在，补交须使用未占用的原序号: {clash}",
            )

        existing = _segment_rows(conn, meeting_id)
        statements = _statement_nos(conn, meeting_id)
        candidate_rows = existing + [
            dict(  # 临时行，复用同一分析路径
                seq_no=s.seq_no,
                low_no=s.low_no,
                high_no=s.high_no,
                is_supplement=1,
            )
            for s in new_segs
        ]
        result = _build_analysis(
            meeting_id, statements, candidate_rows, _claims(conn, meeting_id)
        )

        # 重算期间（写事务提交前）外部仍能查到旧的生效完整单
        if app.state.recompute_hook is not None:
            app.state.recompute_hook(
                meeting_id, old_list["version"], result
            )

        if not result.feasible:
            # 配不齐：不写入片段、不发布新版本，直接沿用原单
            kept = _list_view(conn, old_list)
            seg_rows = _segment_rows(conn, meeting_id)
            live = _build_analysis(
                meeting_id, statements, seg_rows, _claims(conn, meeting_id)
            )
            return RecomputeResult(
                accepted=False,
                reason=(
                    "排除已领发言后无法为全部片段配齐顺序一致的发言，"
                    "已退回本次补交，沿用原补录单"
                ),
                current_version=kept.version,
                effective=kept,
                analysis=_analysis_view(meeting_id, live, seg_rows),
            )

        with dbmod.transaction(conn):
            conn.executemany(
                "INSERT INTO segments(meeting_id, seq_no, low_no, high_no, is_supplement) "
                "VALUES(?,?,?,?,1)",
                [(meeting_id, s.seq_no, s.low_no, s.high_no) for s in new_segs],
            )
            seg_rows = _segment_rows(conn, meeting_id)
            list_row = _publish_list(conn, meeting_id, result, len(seg_rows))
            view = _list_view(conn, list_row)
            analysis = _analysis_view(meeting_id, result, seg_rows)
        return RecomputeResult(
            accepted=True,
            reason=None,
            current_version=view.version,
            effective=view,
            analysis=analysis,
        )


# --------------------------------------------------------------------------- #
# 补录单：当前生效单、历史版本、实时分析
# --------------------------------------------------------------------------- #

@app.get(
    "/api/meetings/{meeting_id}/list",
    response_model=ListView,
    tags=["补录单"],
)
def get_effective_list(meeting_id: int, conn=Depends(get_conn)) -> ListView:
    _require_meeting(conn, meeting_id)
    row = _effective_list_row(conn, meeting_id)
    if row is None:
        raise HTTPException(status_code=404, detail="尚无生效补录单，请先录入译音片段")
    return _list_view(conn, row)


@app.get(
    "/api/meetings/{meeting_id}/lists",
    response_model=list[ListView],
    tags=["补录单"],
)
def list_versions(meeting_id: int, conn=Depends(get_conn)) -> list[ListView]:
    _require_meeting(conn, meeting_id)
    rows = conn.execute(
        "SELECT * FROM lists WHERE meeting_id=? ORDER BY version", (meeting_id,)
    ).fetchall()
    return [_list_view(conn, r) for r in rows]


@app.get(
    "/api/meetings/{meeting_id}/lists/{version}",
    response_model=ListView,
    tags=["补录单"],
)
def get_version(meeting_id: int, version: int, conn=Depends(get_conn)) -> ListView:
    _require_meeting(conn, meeting_id)
    row = conn.execute(
        "SELECT * FROM lists WHERE meeting_id=? AND version=?",
        (meeting_id, version),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="该版本补录单不存在")
    return _list_view(conn, row)


@app.get(
    "/api/meetings/{meeting_id}/analysis",
    response_model=AnalysisView,
    tags=["补录单"],
)
def get_analysis(meeting_id: int, conn=Depends(get_conn)) -> AnalysisView:
    _require_meeting(conn, meeting_id)
    seg_rows = _segment_rows(conn, meeting_id)
    if not seg_rows:
        raise HTTPException(status_code=404, detail="尚无译音片段，无法分析")
    result = _build_analysis(
        meeting_id,
        _statement_nos(conn, meeting_id),
        seg_rows,
        _claims(conn, meeting_id),
    )
    return _analysis_view(meeting_id, result, seg_rows)


# --------------------------------------------------------------------------- #
# 补录认领：每句限领一次，只能领现行生效单上的发言
# --------------------------------------------------------------------------- #

@app.post(
    "/api/meetings/{meeting_id}/claims",
    response_model=ClaimView,
    status_code=201,
    tags=["补录认领"],
)
def claim_statement(
    meeting_id: int, payload: ClaimIn, conn=Depends(get_conn)
) -> ClaimView:
    with locked_meeting(meeting_id):
        _require_meeting(conn, meeting_id)
        statements = set(_statement_nos(conn, meeting_id))
        if payload.statement_no not in statements:
            raise HTTPException(status_code=422, detail="该发言编号不属于本场会议")

        already = conn.execute(
            "SELECT 1 FROM claims WHERE meeting_id=? AND statement_no=?",
            (meeting_id, payload.statement_no),
        ).fetchone()
        if already is not None:
            raise HTTPException(status_code=409, detail="该发言已被认领，每句限领一次")

        effective = _effective_list_row(conn, meeting_id)
        if effective is None:
            raise HTTPException(status_code=409, detail="尚无生效补录单")
        on_list = conn.execute(
            "SELECT 1 FROM list_items WHERE list_id=? AND statement_no=?",
            (effective["id"], payload.statement_no),
        ).fetchone()
        # 按旧单来领也以现行单为准：不在现行单上一律拒绝
        if on_list is None:
            raise HTTPException(
                status_code=409,
                detail=(
                    "该发言不在当前生效补录单上（现行单版本 "
                    f"v{effective['version']}），不能认领"
                ),
            )

        with dbmod.transaction(conn):
            cur = conn.execute(
                "INSERT INTO claims(meeting_id, statement_no, list_version) "
                "VALUES(?,?,?)",
                (meeting_id, payload.statement_no, effective["version"]),
            )
            row = conn.execute(
                "SELECT * FROM claims WHERE id=?", (cur.lastrowid,)
            ).fetchone()
        return ClaimView(
            claim_id=row["id"],
            meeting_id=meeting_id,
            statement_no=row["statement_no"],
            list_version=row["list_version"],
            created_at=row["created_at"],
        )


@app.get(
    "/api/meetings/{meeting_id}/claims",
    response_model=list[ClaimListView],
    tags=["补录认领"],
)
def list_claims(meeting_id: int, conn=Depends(get_conn)) -> list[ClaimListView]:
    _require_meeting(conn, meeting_id)
    return _claims_with_deliverables(conn, meeting_id)


# --------------------------------------------------------------------------- #
# 成品提交与按发言号下载
# --------------------------------------------------------------------------- #

@app.post(
    "/api/meetings/{meeting_id}/claims/deliverables",
    response_model=DeliverablesResult,
    status_code=201,
    tags=["成品交付"],
)
def submit_deliverables(
    meeting_id: int,
    audio: UploadFile = File(..., description="16 位 PCM WAV，整批录在一份里"),
    segments: str = Form(
        ...,
        description=(
            "JSON 数组：[{\"statement_no\":4,\"start_frame\":0,"
            "\"end_frame\":48000}, ...]；区间含起点不含终点"
        ),
        examples=[
            '[{"statement_no":4,"start_frame":0,"end_frame":48000},'
            '{"statement_no":8,"start_frame":48000,"end_frame":96000}]'
        ],
    ),
    conn=Depends(get_conn),
) -> DeliverablesResult:
    """整批提交成品：校验 → 全部通过才原子写入；任一句失败沿用原状态。

    同步路由：FastAPI 会放到线程池执行，避免读 WAV/写库这类阻塞操作
    占住事件循环；会议锁也只在线程池内竞争。
    """
    try:
        raw_meta = json.loads(segments)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=422, detail=f"segments 不是合法 JSON: {exc}") from exc
    try:
        payload = DeliverablesIn.model_validate({"segments": raw_meta})
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=jsonable_encoder(exc.errors())) from exc

    raw = audio.file.read(MAX_WAV_BYTES + 1)
    audio.file.close()
    if len(raw) > MAX_WAV_BYTES:
        raise HTTPException(status_code=413, detail="WAV 文件过大")
    try:
        wav = parse_wav(raw)
    except WavError as exc:
        raise HTTPException(status_code=422, detail=f"WAV 校验失败: {exc}") from exc
    with locked_meeting(meeting_id):
        _require_meeting(conn, meeting_id)

        # 只收本场已领发言；每句标一次
        claimed = {
            r["statement_no"]
            for r in conn.execute(
                "SELECT statement_no FROM claims WHERE meeting_id=?",
                (meeting_id,),
            ).fetchall()
        }
        seen: set[int] = set()
        errors: list[str] = []
        for seg in payload.segments:
            if seg.statement_no not in claimed:
                errors.append(f"发言 {seg.statement_no} 尚未被认领，不能提交成品")
            if seg.statement_no in seen:
                errors.append(f"发言 {seg.statement_no} 在本次提交中重复出现")
            seen.add(seg.statement_no)
            # 区间须落在实际可读帧内（含起点、不含终点）
            if seg.end_frame > wav.nframes:
                errors.append(
                    f"发言 {seg.statement_no} 的区间 [{seg.start_frame}, "
                    f"{seg.end_frame}) 超出可读帧数 {wav.nframes}"
                )
        ordered = sorted(payload.segments, key=lambda s: s.statement_no)
        # 区间互不重叠：按起点排序后逐对检查（任意两句都不得重叠）
        by_start = sorted(ordered, key=lambda s: (s.start_frame, s.end_frame))
        for prev, nxt in zip(by_start, by_start[1:]):
            if nxt.start_frame < prev.end_frame:
                errors.append(
                    f"发言 {prev.statement_no} 与 {nxt.statement_no} 的区间重叠"
                )
        if errors:
            raise HTTPException(status_code=422, detail=errors)

        # 测试缝：接收后、写库前——此刻旧成品必须仍可下载
        if app.state.upload_hook is not None:
            app.state.upload_hook(meeting_id, "validated")

        existing = _deliverable_rows(conn, meeting_id)
        replaced = sorted(
            s.statement_no for s in ordered if s.statement_no in existing
        )
        old_blob_ids = {
            existing[s.statement_no]["audio_blob_id"]
            for s in ordered
            if s.statement_no in existing
        }

        with dbmod.transaction(conn):
            cur = conn.execute(
                "INSERT INTO audio_blobs(meeting_id, nchannels, sampwidth, "
                "framerate, nframes, data) VALUES(?,?,?,?,?,?)",
                (
                    meeting_id,
                    wav.nchannels,
                    wav.sampwidth,
                    wav.framerate,
                    wav.nframes,
                    wav.data,
                ),
            )
            blob_id = cur.lastrowid
            # 本次提交的几句一起替换；未提交的旧成品保持不动。
            # 任一句失败整个事务回滚：新 WAV 不落库、原成品状态不变。
            conn.executemany(
                "INSERT INTO deliverables(meeting_id, statement_no, "
                "audio_blob_id, sample_start, sample_end) VALUES(?,?,?,?,?) "
                "ON CONFLICT(meeting_id, statement_no) DO UPDATE SET "
                "audio_blob_id=excluded.audio_blob_id, "
                "sample_start=excluded.sample_start, "
                "sample_end=excluded.sample_end, "
                "created_at=datetime('now')",
                [
                    (meeting_id, s.statement_no, blob_id,
                     s.start_frame, s.end_frame)
                    for s in ordered
                ],
            )
            delivered = _deliverable_rows(conn, meeting_id)
            claims = _claims_with_deliverables(conn, meeting_id)
            blob_row = conn.execute(
                "SELECT * FROM audio_blobs WHERE id=?", (blob_id,)
            ).fetchone()

        # 提交成功后才释放旧音频；有下载在途则推迟到下载结束
        app.state.audio_store.free_when_unreferenced(old_blob_ids)

    return DeliverablesResult(
        meeting_id=meeting_id,
        statements=sorted(seen),
        replaced_statements=replaced,
        audio=_audio_info_view(blob_row),
        deliverables=[_deliverable_view(delivered[s], meeting_id) for s in sorted(seen)],
        claims=claims,
    )


@app.get(
    "/api/meetings/{meeting_id}/claims/{statement_no}/audio",
    tags=["成品交付"],
    response_class=Response,
    responses={200: {"content": {"audio/wav": {}}}},
)
def download_deliverable(
    meeting_id: int, statement_no: int, conn=Depends(get_conn)
) -> Response:
    """按发言号下载单句 WAV：只取该段区间样点，存储中不复制整份录音。"""
    _require_meeting(conn, meeting_id)
    store: AudioStore = app.state.audio_store
    row = store.open_snapshot(conn, meeting_id, statement_no)
    if row is None:
        conn.rollback()
        raise HTTPException(status_code=404, detail="该发言尚无成品")
    blob_id = row["audio_blob_id"]
    try:
        block_align = row["nchannels"] * row["sampwidth"]
        start_byte = row["sample_start"] * block_align
        length = (row["sample_end"] - row["sample_start"]) * block_align
        # 测试缝：已读到起始版本，但样点尚未取出——此时允许提交重录，
        # 用来验证在途下载读到的仍是开始时的版本。
        if app.state.download_hook is not None:
            app.state.download_hook(meeting_id, statement_no, blob_id)
        # 在同一个读事务里按帧区间只取该段样点字节。
        # 若读区间为空（数据不完整），不使用下标取 None。
        got = conn.execute(
            "SELECT substr(data, ?, ?) AS chunk FROM audio_blobs WHERE id=?",
            (start_byte + 1, length, blob_id),
        ).fetchone()
        samples = got["chunk"] if got is not None else None
        if samples is None or len(samples) != length:
            raise HTTPException(status_code=500, detail="成品音频数据不完整")
        body = wav_with_samples(samples, row["nchannels"], row["framerate"])
    finally:
        conn.rollback()  # 结束读事务（不写库）
        store.release(blob_id)

    filename = f"statement-{statement_no}.wav"
    return Response(
        content=body,
        media_type="audio/wav",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@app.get(
    "/api/meetings/{meeting_id}/deliverables",
    response_model=DeliverablesListView,
    tags=["成品交付"],
)
def list_deliverables(
    meeting_id: int, conn=Depends(get_conn)
) -> DeliverablesListView:
    """本场成品清单（含音频元数据）。"""
    _require_meeting(conn, meeting_id)
    delivered = _deliverable_rows(conn, meeting_id)
    return DeliverablesListView(
        meeting_id=meeting_id,
        deliverables=[
            _deliverable_view(delivered[s], meeting_id) for s in sorted(delivered)
        ],
    )



# --------------------------------------------------------------------------- #
# 杂项
# --------------------------------------------------------------------------- #

@app.get("/health", tags=["系统"])
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse(url="/docs")

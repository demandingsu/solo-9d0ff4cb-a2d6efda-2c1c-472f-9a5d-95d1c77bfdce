"""补录 API（FastAPI + SQLite）。

业务要点：
1. 每个译音片段必须配一句发言、每句最多一段、两边顺序一致，候选须落在区间内；
2. 补录单 = 没有出现在任何可行配对里的发言；
3. 已领发言留给补录，重算时先从可领池排除；排除后配不齐则退回补交、沿用原单；
4. 补交流程按片段原序号并入后整体重算，只接受能配齐的补交；
5. 重算在一个事务内切换生效版本，期间读到的仍是上一份完整生效单。
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from contextlib import asynccontextmanager, contextmanager
from typing import Any

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import RedirectResponse

from . import db as dbmod
from .matching import Analysis, Segment, analyze
from .schemas import (
    AnalysisView,
    ClaimIn,
    ClaimView,
    ListView,
    MeetingIn,
    MeetingView,
    RecomputeResult,
    SegmentIn,
    SegmentView,
    SegmentsIn,
)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    dbmod.init_db()
    app.state._meeting_locks = {}
    app.state._locks_guard = threading.Lock()
    # 测试缝：重算事务提交前回调（生产环境为 None）。
    # 回调签名：hook(meeting_id, old_version, analysis)
    app.state.recompute_hook: Callable[..., None] | None = None
    yield


app = FastAPI(
    title="双语座谈补录 API",
    description=(
        "录入会议发言编号与译音片段（录制序号 + 候选发言编号范围），"
        "按顺序一致的可行配对生成补录单；支持现场补交、按原序号并入、"
        "补录认领与版本化生效单。"
    ),
    version="1.0.0",
    lifespan=lifespan,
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
    response_model=list[ClaimView],
    tags=["补录认领"],
)
def list_claims(meeting_id: int, conn=Depends(get_conn)) -> list[ClaimView]:
    _require_meeting(conn, meeting_id)
    rows = conn.execute(
        "SELECT * FROM claims WHERE meeting_id=? ORDER BY id", (meeting_id,)
    ).fetchall()
    return [
        ClaimView(
            claim_id=r["id"],
            meeting_id=meeting_id,
            statement_no=r["statement_no"],
            list_version=r["list_version"],
            created_at=r["created_at"],
        )
        for r in rows
    ]


# --------------------------------------------------------------------------- #
# 杂项
# --------------------------------------------------------------------------- #

@app.get("/health", tags=["系统"])
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse(url="/docs")

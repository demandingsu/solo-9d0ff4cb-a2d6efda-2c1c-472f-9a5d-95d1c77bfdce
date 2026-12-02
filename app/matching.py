"""顺序一致的译音片段-发言配对算法。

规则：
- 每个译音片段必须配一句发言；
- 每句发言最多被一个片段使用；
- 片段按录制序号排序后，所配发言编号严格递增（两边顺序一致）；
- 每个片段只能在候选发言编号区间 [low, high] 内选择。

补录单 = 该会议全部发言中，没有出现在 *任何一个* 可行配对里的发言。
已领（补录认领）的发言从可领池中排除后再做判定。
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass


@dataclass(frozen=True)
class Segment:
    seq_no: int
    low: int
    high: int


@dataclass
class SegmentAnalysis:
    seq_no: int
    low: int
    high: int
    # 该片段在任意可行配对中能取到的最早 / 最迟发言（不可行时为 None）
    earliest: int | None
    latest: int | None
    candidates_available: int


@dataclass
class Analysis:
    feasible: bool
    segments: list[SegmentAnalysis]
    used_statements: list[int]
    re_record_list: list[int]
    pairings: list[list[int]]
    pairings_truncated: bool
    excluded_statements: list[int]


def analyze(
    statements: list[int],
    segments: list[Segment],
    excluded: set[int] | None = None,
    enumerate_limit: int = 100,
) -> Analysis:
    """计算可行性、被使用发言集合、补录单与可行配对枚举。

    statements       会议录入的发言编号（允许乱序，内部按升序处理）
    segments         全部译音片段（补交片段按原序号参与排序）
    excluded         已领发言：留给补录，不参与配对
    enumerate_limit  枚举可行配对的上限，防止指数膨胀
    """
    excluded = excluded or set()
    ordered = list(dict.fromkeys(sorted(statements)))
    available = [x for x in ordered if x not in excluded]
    excluded_ordered = [x for x in ordered if x in excluded]
    segs = sorted(segments, key=lambda s: s.seq_no)
    n = len(segs)

    # 把每个片段的候选编号区间映射成 available 上的秩区间 [left, right]
    bounds: list[tuple[int, int]] = []
    feasible = True
    for seg in segs:
        left = bisect_left(available, seg.low)
        right = bisect_right(available, seg.high) - 1
        if left > right:
            feasible = False
        bounds.append((left, right))

    earliest_rank: list[int | None] = [None] * n
    latest_rank: list[int | None] = [None] * n

    # 从左向右贪心：每个片段取允许的最小秩，得到最早可行位置
    prev = -1
    for i, (left, right) in enumerate(bounds):
        pick = max(left, prev + 1)
        if pick > right:
            feasible = False
        else:
            earliest_rank[i] = pick
            prev = pick

    # 从右向左贪心：每个片段取允许的最大秩，得到最迟可行位置
    nxt = len(available)  # 哨兵：最后一个片段的秩必须 < len(available)
    for i in range(n - 1, -1, -1):
        left, right = bounds[i]
        pick = min(right, nxt - 1)
        if pick < left:
            feasible = False
        else:
            latest_rank[i] = pick
            nxt = pick

    seg_views: list[SegmentAnalysis] = []
    used_ranks: set[int] = set()
    if feasible and n:
        for i, seg in enumerate(segs):
            e, l = earliest_rank[i], latest_rank[i]
            assert e is not None and l is not None
            # 关键性质：秩 e..l 之间的每个值都能在某个可行配对中赋给该片段
            for rank in range(e, l + 1):
                used_ranks.add(rank)
            seg_views.append(
                SegmentAnalysis(
                    seq_no=seg.seq_no,
                    low=seg.low,
                    high=seg.high,
                    earliest=available[e],
                    latest=available[l],
                    candidates_available=bounds[i][1] - bounds[i][0] + 1
                    if bounds[i][1] >= bounds[i][0]
                    else 0,
                )
            )
    else:
        for i, seg in enumerate(segs):
            left, right = bounds[i]
            seg_views.append(
                SegmentAnalysis(
                    seq_no=seg.seq_no,
                    low=seg.low,
                    high=seg.high,
                    earliest=None,
                    latest=None,
                    candidates_available=max(0, right - left + 1),
                )
            )

    used_set = {available[r] for r in used_ranks}
    re_record = [x for x in ordered if x not in used_set]
    used_statements = sorted(used_set)

    pairings: list[list[int]] = []
    truncated = False
    if feasible and n:
        chosen: list[int] = []

        def dfs(i: int, prev_rank: int) -> None:
            nonlocal truncated
            if len(pairings) >= enumerate_limit:
                truncated = True
                return
            if i == n:
                pairings.append([available[r] for r in chosen])
                return
            left, right = bounds[i]
            start = max(left, prev_rank + 1)
            for rank in range(start, right + 1):
                # 后面还剩 n-i-1 个片段，秩 rank 之后必须留够位置
                if len(available) - 1 - rank < n - i - 1:
                    break
                chosen.append(rank)
                dfs(i + 1, rank)
                chosen.pop()
                if truncated:
                    return

        dfs(0, -1)

    return Analysis(
        feasible=feasible,
        segments=seg_views,
        used_statements=used_statements,
        re_record_list=re_record,
        pairings=pairings,
        pairings_truncated=truncated,
        excluded_statements=excluded_ordered,
    )

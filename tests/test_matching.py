"""matching.analyze 的纯算法实测（无服务依赖）。

覆盖：
- 可行/不可行判定与贪心边界；
- 配对有歧义时"所有可行配对并集"的补录单；
- 排除已领发言后的重算；
- 枚举上限与顺序一致性。
"""

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.matching import Segment, analyze  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, got, want) -> None:
    global PASS, FAIL
    ok = got == want
    PASS += int(ok)
    FAIL += int(not ok)
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}: got={got!r} want={want!r}")


def main() -> int:
    print("== 1. 配对有歧义 ==")
    # 两个片段，候选区间重叠；可行配对不止一种
    segs = [Segment(1, 1, 2), Segment(2, 2, 3)]
    r = analyze([1, 2, 3, 4], segs)
    check("feasible", r.feasible, True)
    check("可行配对枚举", r.pairings, [[1, 2], [1, 3], [2, 3]])
    check("被使用发言并集", r.used_statements, [1, 2, 3])
    check("补录单（4 号没被任何配对用到）", r.re_record_list, [4])
    check("片段1最早/最迟", (r.segments[0].earliest, r.segments[0].latest), (1, 2))
    check("片段2最早/最迟", (r.segments[1].earliest, r.segments[1].latest), (2, 3))

    print("== 2. 无歧义的唯一配对 ==")
    r = analyze([1, 2, 3], [Segment(1, 1, 1), Segment(2, 3, 3)])
    check("feasible", r.feasible, True)
    check("唯一配对", r.pairings, [[1, 3]])
    check("补录单", r.re_record_list, [2])

    print("== 3. 顺序约束导致不可行 ==")
    # 两个片段都只能选 1 号，无法一一配对
    r = analyze([1, 2], [Segment(1, 1, 1), Segment(2, 1, 1)])
    check("feasible", r.feasible, False)
    check("不可行时不枚举", r.pairings, [])
    check("不可行时全部进补录单", r.re_record_list, [1, 2])

    print("== 4. 候选落在不存在的发言上 ==")
    r = analyze([1, 2], [Segment(1, 5, 9)])
    check("feasible", r.feasible, False)

    print("== 5. 排除已领发言后重算 ==")
    # 片段1 只能选 1 号；领走 1 号后片段1 无候选 => 不可行
    r = analyze([1, 2, 3], [Segment(1, 1, 1), Segment(2, 2, 3)], excluded={1})
    check("排除1后feasible", r.feasible, False)
    check("排除项回显", r.excluded_statements, [1])
    # 领走 3 号后仍可行，配对只剩 [1,2]
    r2 = analyze([1, 2, 3], [Segment(1, 1, 2), Segment(2, 2, 3)], excluded={3})
    check("排除3后feasible", r2.feasible, True)
    check("排除3后配对", r2.pairings, [[1, 2]])
    check("排除3后补录单（含已领3号）", r2.re_record_list, [3])

    print("== 6. 枚举上限保护 ==")
    # 三个片段区间均较宽，配对数可能超上限
    r = analyze(list(range(1, 20)), [Segment(1, 1, 18), Segment(2, 1, 18),
                                     Segment(3, 1, 18)], enumerate_limit=5)
    check("截断标记", r.pairings_truncated, True)
    check("最多枚举5个", len(r.pairings), 5)
    check("枚举均严格递增", all(p[0] < p[1] < p[2] for p in r.pairings), True)

    print("== 7. 补交按原序号并入（乱序输入、按序号分析）=")
    r = analyze([1, 2, 3, 4, 5],
                [Segment(5, 4, 5), Segment(2, 2, 2)],  # 输入乱序
                enumerate_limit=100)
    check("分析按序号排序", [s.seq_no for s in r.segments], [2, 5])
    check("feasible", r.feasible, True)

    print(f"\n结果：{PASS} 通过, {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    # 仅为统一临时目录约定，算法本身不落盘
    with tempfile.TemporaryDirectory():
        sys.exit(main())

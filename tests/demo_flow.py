"""端到端实测：真实 uvicorn 进程 + HTTP 调用。

覆盖题目要求的关键场景：
A. 配对有歧义时补录单取所有可行配对的并集；
B. 每句限领一次、只能领现行单（按旧单领也以现行单为准）；
C. 补交先改变可领范围：排除已领后配不齐则退回并沿用原单；
D. 补交成功后按原序号并入、发布新版本，旧版本仍可查；
E. 重算期间仍能直接查到上一份生效的完整单（并发读）；
F. 序号冲突、乱序补交、重复片段等错误处理。

用法：python tests/demo_flow.py
"""

from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import uvicorn  # noqa: E402

from app.main import app  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail="") -> None:
    global PASS, FAIL
    PASS += int(cond)
    FAIL += int(not cond)
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" :: {detail}" if detail and not cond else ""))


def call(method: str, path: str, body=None):
    url = f"http://127.0.0.1:{PORT}{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


# --------------------------------------------------------------------------- #
# 重算测试缝：在"提交补交→发布新单"的窗口内并发读旧单
# --------------------------------------------------------------------------- #

def install_recompute_hook(target_meeting: int, gate: threading.Event,
                           captured: dict) -> None:
    def hook(meeting_id: int, old_version, _analysis) -> None:
        if meeting_id != target_meeting or old_version is None:
            return
        # 在另一个线程里走完整 HTTP 栈读生效单，主线程（请求线程）被 gate 挡住
        def reader() -> None:
            status, payload = call("GET", f"/api/meetings/{meeting_id}/list")
            captured["status"] = status
            captured["version"] = payload.get("version")
            captured["items"] = payload.get("items")
            gate.set()

        t = threading.Thread(target=reader)
        t.start()
        t.join(timeout=10)
        # 等读请求真正返回后再放行重算事务
        gate.wait(timeout=10)

    app.state.recompute_hook = hook


def main() -> int:
    global PORT
    PORT = free_port()
    tmp = tempfile.mkdtemp(prefix="rerec-demo-")
    db_path = os.path.join(tmp, "demo.db")
    os.environ["DB_PATH"] = db_path
    # db 模块在进程启动时已读默认值，这里显式覆盖
    from app import db as dbmod
    dbmod.DB_PATH = db_path

    config = uvicorn.Config(app, host="127.0.0.1", port=PORT, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        try:
            status, _ = call("GET", "/health")
            if status == 200:
                break
        except Exception:
            pass
        time.sleep(0.1)

    try:
        # ------------------------------------------------------------------ #
        print("== 场景 A：建会 + 歧义配对的首版补录单 ==")
        status, meeting = call("POST", "/api/meetings", {
            "name": "双语座谈 2026-12-02 上午场",
            "statement_nos": [1, 2, 3, 4, 5, 6, 7, 8],
        })
        check("创建会议 201", status == 201, str(meeting))
        mid = meeting["meeting_id"]

        # 片段1∈[1,2]，片段2∈[2,3]：三个可行配对 [1,2][1,3][2,3]
        # 片段3 固定 5，片段4∈[6,7]
        status, res = call("POST", f"/api/meetings/{mid}/segments", {
            "segments": [
                {"seq_no": 1, "low_no": 1, "high_no": 2},
                {"seq_no": 2, "low_no": 2, "high_no": 3},
                {"seq_no": 3, "low_no": 5, "high_no": 5},
                {"seq_no": 4, "low_no": 6, "high_no": 7},
            ]
        })
        check("录入片段 201", status == 201, str(res))
        check("可行", res["analysis"]["feasible"] is True)
        expected_pairings = [
            [1, 2, 5, 6], [1, 2, 5, 7], [1, 3, 5, 6], [1, 3, 5, 7],
            [2, 3, 5, 6], [2, 3, 5, 7],
        ]
        check("六个可行配对",
              res["analysis"]["feasible_pairings"] == expected_pairings,
              str(res["analysis"]["feasible_pairings"]))
        # 并集用到 {1,2,3,5,6,7}，补录单 = {4,8}
        check("补录单为并集外发言 {4,8}",
              res["effective"]["items"] == [4, 8],
              str(res["effective"]["items"]))
        check("首版版本号 v1", res["effective"]["version"] == 1)

        status, analysis = call("GET", f"/api/meetings/{mid}/analysis")
        check("analysis 端点一致", analysis["re_record_list"] == [4, 8])

        # ------------------------------------------------------------------ #
        print("== 场景 B：认领规则（限领一次、以现行单为准）==")
        status, claim = call("POST", f"/api/meetings/{mid}/claims",
                             {"statement_no": 4})
        check("认领 4 号成功 201", status == 201, str(claim))
        check("认领记录版本 v1", claim["list_version"] == 1)

        status, _ = call("POST", f"/api/meetings/{mid}/claims",
                         {"statement_no": 4})
        check("重复认领 409", status == 409)

        status, _ = call("POST", f"/api/meetings/{mid}/claims",
                         {"statement_no": 1})
        check("非补录单上的发言不能认领 409", status == 409)

        status, _ = call("POST", f"/api/meetings/{mid}/claims",
                         {"statement_no": 99})
        check("非本场发言 422", status == 422)

        # ------------------------------------------------------------------ #
        print("== 场景 C：补交撞上领单——排除已领后配不齐，退回沿用原单 ==")
        # 新片段只能落在 [4,4]，但 4 号已领（留给补录），无候选 => 不可行
        status, rej = call("POST", f"/api/meetings/{mid}/supplements", {
            "segments": [{"seq_no": 5, "low_no": 4, "high_no": 4}]
        })
        check("补交被退回 accepted=false", rej["accepted"] is False, str(rej))
        check("HTTP 200（业务退回而非 5xx）", status == 200)
        check("沿用原版本 v1", rej["current_version"] == 1)
        check("原单内容不变 {4,8}", rej["effective"]["items"] == [4, 8])

        status, segs = call("GET", f"/api/meetings/{mid}/segments")
        check("退回后片段数仍为 4", len(segs) == 4, str(len(segs)))
        status, versions = call("GET", f"/api/meetings/{mid}/lists")
        check("没有产生新版本", len(versions) == 1 and versions[0]["version"] == 1)

        # 序号冲突
        status, clash = call("POST", f"/api/meetings/{mid}/supplements", {
            "segments": [{"seq_no": 1, "low_no": 1, "high_no": 1}]
        })
        check("原序号冲突 422", status == 422, str(clash))

        # ------------------------------------------------------------------ #
        print("== 场景 D+E：成功补交（含并发读旧单）+ 现行单为准 ==")
        gate = threading.Event()
        captured: dict = {}
        install_recompute_hook(mid, gate, captured)

        # 新片段只能选 8：可行，发布 v2，补录单变为 {4}（4 已领、8 被用）
        status, ok = call("POST", f"/api/meetings/{mid}/supplements", {
            "segments": [{"seq_no": 5, "low_no": 8, "high_no": 8}]
        })
        app.state.recompute_hook = None
        check("补交成功 200/accepted", status == 200 and ok["accepted"] is True,
              str(ok))
        check("发布 v2", ok["current_version"] == 2)
        check("新补录单 {4}", ok["effective"]["items"] == [4],
              str(ok["effective"]["items"]))

        print("  -- 重算窗口内的并发读 --")
        check("重算期间读到 HTTP 200", captured.get("status") == 200,
              str(captured))
        check("重算期间仍是旧版 v1", captured.get("version") == 1, str(captured))
        check("重算期间旧单完整 {4,8}", captured.get("items") == [4, 8],
              str(captured))

        # 旧版本仍可直接查
        status, v1 = call("GET", f"/api/meetings/{mid}/lists/1")
        check("历史 v1 可查", status == 200 and v1["items"] == [4, 8])
        status, v2 = call("GET", f"/api/meetings/{mid}/list")
        check("现行单为 v2", status == 200 and v2["version"] == 2
              and v2["items"] == [4])

        # 按旧单来领 8 号：v1 上有 8，但现行 v2 上没有 => 拒绝
        status, stale = call("POST", f"/api/meetings/{mid}/claims",
                             {"statement_no": 8})
        check("按旧单领已下榜发言 409", status == 409, str(stale))
        # 4 号仍在现行单上但已领过
        status, _ = call("POST", f"/api/meetings/{mid}/claims",
                         {"statement_no": 4})
        check("4 号重复认领仍 409", status == 409)
        status, claims = call("GET", f"/api/meetings/{mid}/claims")
        check("认领记录只有 1 条", len(claims) == 1 and claims[0]["statement_no"] == 4)

        # ------------------------------------------------------------------ #
        print("== 场景 F：第二场会——乱序补交按原序号并入、不可行不残留 ==")
        _, m2 = call("POST", "/api/meetings", {
            "name": "下午场", "statement_nos": [1, 2, 3, 4]
        })
        mid2 = m2["meeting_id"]
        status, r2 = call("POST", f"/api/meetings/{mid2}/segments", {
            "segments": [{"seq_no": 1, "low_no": 1, "high_no": 2}]
        })
        check("下午场首版可行", r2["analysis"]["feasible"] is True)
        check("下午场首版补录单 {3,4}", r2["effective"]["items"] == [3, 4])

        # 乱序补交：先给 seq 3 再给 seq 2，分析时必须按序号 2、3 排序
        status, r3 = call("POST", f"/api/meetings/{mid2}/supplements", {
            "segments": [
                {"seq_no": 3, "low_no": 4, "high_no": 4},
                {"seq_no": 2, "low_no": 2, "high_no": 3},
            ]
        })
        check("乱序补交成功", r3["accepted"] is True, str(r3))
        check("片段按原序号排序展示",
              [s["seq_no"] for s in r3["analysis"]["segments"]] == [1, 2, 3])
        check("补交片段被标记 is_supplement",
              all(s["is_supplement"] for s in r3["analysis"]["segments"]
                  if s["seq_no"] in (2, 3)))
        check("全部发言被配对，补录单为空", r3["effective"]["items"] == [])

        # 不可行补交：新片段与片段1 抢同一发言
        status, r4 = call("POST", f"/api/meetings/{mid2}/supplements", {
            "segments": [{"seq_no": 4, "low_no": 1, "high_no": 1}]
        })
        check("不可行补交退回", r4["accepted"] is False)
        status, segs2 = call("GET", f"/api/meetings/{mid2}/segments")
        check("退回无残留，仍为 3 段", len(segs2) == 3)

        # 空补录单上不能认领
        status, _ = call("POST", f"/api/meetings/{mid2}/claims",
                         {"statement_no": 1})
        check("空补录单拒绝认领 409", status == 409)

        # ------------------------------------------------------------------ #
        print("== 其它错误处理 ==")
        status, _ = call("GET", "/api/meetings/9999/list")
        check("未知会议 404", status == 404)
        status, _ = call("POST", "/api/meetings", {
            "name": "坏数据", "statement_nos": [1, 1]
        })
        check("重复发言编号 422", status == 422)
        status, _ = call("POST", f"/api/meetings/{mid}/segments", {
            "segments": [{"seq_no": 1, "low_no": 3, "high_no": 2}]
        })
        check("区间倒置 422", status == 422)
        status, _ = call("POST", f"/api/meetings/{mid}/segments", {
            "segments": [{"seq_no": 1, "low_no": 1, "high_no": 1}]
        })
        check("重复录入片段 409", status == 409)

        # 落盘核验
        from app import db as dbmod2
        conn = dbmod2.connect(db_path)
        try:
            n_lists = conn.execute(
                "SELECT COUNT(*) c FROM lists WHERE meeting_id=?", (mid,)
            ).fetchone()["c"]
            n_eff = conn.execute(
                "SELECT COUNT(*) c FROM lists WHERE meeting_id=? AND effective=1",
                (mid,),
            ).fetchone()["c"]
        finally:
            conn.close()
        check("SQLite 中保留 2 个版本", n_lists == 2)
        check("每场会议仅 1 份生效单", n_eff == 1)

    finally:
        server.should_exit = True
        thread.join(timeout=10)

    print(f"\n结果：{PASS} 通过, {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())

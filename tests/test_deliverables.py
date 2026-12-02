"""成品交付端到端实测：真实 uvicorn 进程 + HTTP。

覆盖题目要求：
A. 只收本场已领发言、每句标一次、区间落在可读帧内且互不重叠；
B. 任一句校验/保存失败，整批不生效，沿用本批原成品状态；
C. 按发言号下载单句，采样率/声道/样点与原录音一致，且只取该段；
D. 存储中每批成品只存一份 WAV，不按句复制整份录音；
E. 重录可只交其中几句，本次一起替换，其他句照常下载；
F. 接收与切分时旧成品可下载；在途下载读的是开始时的版本；
G. 无成品再引用的旧音频在相关下载结束后释放；
H. 重启后现有成品仍可取，孤儿音频被清理。

用法：python -I tests/test_deliverables.py
"""

from __future__ import annotations

import io
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import uvicorn  # noqa: E402

from app.main import app  # noqa: E402

PASS = 0
FAIL = 0
PORT = 0


def check(name: str, cond: bool, detail="") -> None:
    global PASS, FAIL
    PASS += int(cond)
    FAIL += int(not cond)
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}"
          + (f" :: {detail}" if detail and not cond else ""))


# --------------------------------------------------------------------------- #
# HTTP / multipart
# --------------------------------------------------------------------------- #

def request(method: str, path: str, body=None, raw: bytes | None = None,
            content_type: str | None = None):
    url = f"http://127.0.0.1:{PORT}{path}"
    data = raw if raw is not None else (
        json.dumps(body).encode() if body is not None else None
    )
    headers = {}
    if content_type:
        headers["Content-Type"] = content_type
    elif data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = resp.read()
            ctype = resp.headers.get("Content-Type", "")
            if "application/json" in ctype:
                return resp.status, json.loads(payload.decode())
            return resp.status, payload
    except urllib.error.HTTPError as e:
        payload = e.read()
        try:
            return e.code, json.loads(payload.decode())
        except Exception:
            return e.code, payload


def multipart(audio_bytes: bytes, segments, filename="batch.wav"):
    boundary = "----rerec" + os.urandom(8).hex()
    parts: list[bytes] = []
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"segments\"\r\n"
        f"\r\n{json.dumps(segments)}\r\n".encode()
    )
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"audio\"; "
        f"filename=\"{filename}\"\r\nContent-Type: audio/wav\r\n\r\n".encode()
    )
    parts.append(audio_bytes)
    parts.append(f"\r\n--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def upload(mid: int, audio_bytes: bytes, segments):
    raw, ctype = multipart(audio_bytes, segments)
    return request("POST", f"/api/meetings/{mid}/claims/deliverables",
                   raw=raw, content_type=ctype)


# --------------------------------------------------------------------------- #
# WAV 工具
# --------------------------------------------------------------------------- #

def make_wav(samples: list[int], rate: int = 8000, channels: int = 1,
             sampwidth: int = 2) -> bytes:
    if sampwidth == 2:
        data = struct.pack(f"<{len(samples)}h", *samples)
    elif sampwidth == 1:
        data = bytes(samples)
    else:
        raise ValueError
    block_align = channels * sampwidth
    fmt = struct.pack(
        "<HHIIHH", 1, channels, rate, rate * block_align, block_align,
        sampwidth * 8,
    )
    body = (b"WAVE" + b"fmt " + struct.pack("<I", len(fmt)) + fmt
            + b"data" + struct.pack("<I", len(data)) + data)
    return b"RIFF" + struct.pack("<I", len(body)) + body


def parse_download(payload: bytes) -> tuple[wave._wave_params, list[int]]:
    with wave.open(io.BytesIO(payload), "rb") as w:
        params = w.getparams()
        frames = w.readframes(w.getnframes())
    return params, list(struct.unpack(f"<{len(frames) // 2}h", frames))


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def start_server(db_path: str) -> tuple[uvicorn.Server, threading.Thread, int]:
    global PORT
    PORT = free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=PORT, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(150):
        try:
            status, _ = request("GET", "/health")
            if status == 200:
                break
        except Exception:
            pass
        time.sleep(0.05)
    return server, thread, PORT


def stop_server(server: uvicorn.Server, thread: threading.Thread) -> None:
    server.should_exit = True
    thread.join(timeout=15)


def blob_rows(db_path: str, mid: int) -> list[dict]:
    from app import db as dbmod
    conn = dbmod.connect(db_path)
    try:
        return [
            dict(r)
            for r in conn.execute(
                "SELECT id, length(data) AS n, nframes FROM audio_blobs "
                "WHERE meeting_id=? ORDER BY id", (mid,)
            ).fetchall()
        ]
    finally:
        conn.close()


def deliverable_rows(db_path: str, mid: int) -> dict[int, dict]:
    from app import db as dbmod
    conn = dbmod.connect(db_path)
    try:
        return {
            r["statement_no"]: dict(r)
            for r in conn.execute(
                "SELECT * FROM deliverables WHERE meeting_id=?", (mid,)
            ).fetchall()
        }
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 场景
# --------------------------------------------------------------------------- #

def main() -> int:
    tmp = tempfile.mkdtemp(prefix="deliverables-demo-")
    db_path = os.path.join(tmp, "demo.db")
    os.environ["DB_PATH"] = db_path
    from app import db as dbmod
    dbmod.DB_PATH = db_path

    server, thread, _ = start_server(db_path)
    try:
        # ------------------------------------------------------------------ #
        print("== A. 建会、认领、整批提交成品 ==")
        _, meeting = request("POST", "/api/meetings", {
            "name": "成品交付演示", "statement_nos": [1, 2, 3, 4, 5, 6, 7, 8],
        })
        mid = meeting["meeting_id"]
        request("POST", f"/api/meetings/{mid}/segments", {"segments": [
            {"seq_no": 1, "low_no": 1, "high_no": 2},
            {"seq_no": 2, "low_no": 2, "high_no": 3},
            {"seq_no": 3, "low_no": 5, "high_no": 5},
            {"seq_no": 4, "low_no": 6, "high_no": 7},
        ]})
        for s in (4, 8):
            status, _ = request("POST", f"/api/meetings/{mid}/claims",
                                {"statement_no": s})
            check(f"认领 {s} 号 201", status == 201)

        original = [i for i in range(1, 401)]
        wav1 = make_wav(original)
        status, res = upload(mid, wav1, [
            {"statement_no": 4, "start_frame": 0, "end_frame": 100},
            {"statement_no": 8, "start_frame": 100, "end_frame": 250},
        ])
        check("整批提交 201", status == 201, str(res))
        check("返回本批两句", res.get("statements") == [4, 8], str(res))
        check("音频元数据：8000Hz/单声道/16bit/400 帧",
              (res["audio"]["framerate"], res["audio"]["nchannels"],
               res["audio"]["sampwidth"], res["audio"]["nframes"])
              == (8000, 1, 2, 400), str(res.get("audio")))

        status, claims = request("GET", f"/api/meetings/{mid}/claims")
        by_no = {c["statement_no"]: c for c in claims}
        check("认领列表标出已交成品", by_no[4]["has_deliverable"]
              and by_no[8]["has_deliverable"])
        check("成品含区间与下载路径",
              by_no[4]["deliverable"]["start_frame"] == 0
              and by_no[4]["deliverable"]["end_frame"] == 100
              and by_no[4]["deliverable"]["download_path"].endswith(
                  "/claims/4/audio"))

        print("  -- 存储：每批只存一份 WAV --")
        blobs = blob_rows(db_path, mid)
        check("只有 1 份原始 WAV", len(blobs) == 1, str(blobs))
        check("存的是完整 400 帧（800 字节）", blobs[0]["n"] == 800, str(blobs))
        drows = deliverable_rows(db_path, mid)
        check("两句成品共用同一 blob",
              drows[4]["audio_blob_id"] == drows[8]["audio_blob_id"])
        check("每句只记录区间",
              (drows[4]["sample_start"], drows[4]["sample_end"]) == (0, 100)
              and (drows[8]["sample_start"], drows[8]["sample_end"]) == (100, 250))
        total_blob_bytes = sum(b["n"] for b in blobs)
        check("存储未按句复制整份录音（总字节=一份）", total_blob_bytes == 800)

        # ------------------------------------------------------------------ #
        print("== B. 按发言号下载单句，只取该段 ==")
        status, wav4 = request("GET", f"/api/meetings/{mid}/claims/4/audio")
        check("下载 4 号 200", status == 200, str(wav4)[:200])
        p4, s4 = parse_download(wav4)
        check("采样率与原录音一致", p4.framerate == 8000, str(p4))
        check("声道数与原录音一致", p4.nchannels == 1, str(p4))
        check("16 位 PCM", p4.sampwidth == 2, str(p4))
        check("只含该段 100 帧", p4.nframes == 100, str(p4))
        check("区间内样点逐点一致", s4 == original[0:100])
        check("不含 8 号的样点", s4 == original[0:100]
              and original[100] not in s4)

        status, wav8 = request("GET", f"/api/meetings/{mid}/claims/8/audio")
        _, s8 = parse_download(wav8)
        check("8 号区间样点一致", s8 == original[100:250])
        status, _ = request("GET", f"/api/meetings/{mid}/claims/5/audio")
        check("无成品发言下载 404", status == 404)

        # ------------------------------------------------------------------ #
        print("== C. 整批拒收：任一句不合法则整批不生效 ==")

        def assert_unchanged(tag: str) -> None:
            status, got = request("GET", f"/api/meetings/{mid}/claims/4/audio")
            _, samples = parse_download(got)
            check(f"{tag}：4 号仍是原成品", status == 200 and samples == original[:100])
            check(f"{tag}：8 号仍是原成品",
                  parse_download(request(
                      "GET", f"/api/meetings/{mid}/claims/8/audio")[1])[1]
                  == original[100:250])
            check(f"{tag}：存储仍 1 份 WAV", len(blob_rows(db_path, mid)) == 1)

        bad_batches = [
            ("未认领发言 1", [
                {"statement_no": 4, "start_frame": 0, "end_frame": 10},
                {"statement_no": 1, "start_frame": 10, "end_frame": 20},
            ]),
            ("重复标同一句", [
                {"statement_no": 4, "start_frame": 0, "end_frame": 10},
                {"statement_no": 4, "start_frame": 10, "end_frame": 20},
            ]),
            ("区间超可读帧", [
                {"statement_no": 4, "start_frame": 0, "end_frame": 401},
            ]),
            ("区间倒置", [
                {"statement_no": 4, "start_frame": 20, "end_frame": 20},
            ]),
            ("区间重叠", [
                {"statement_no": 4, "start_frame": 0, "end_frame": 100},
                {"statement_no": 8, "start_frame": 99, "end_frame": 150},
            ]),
        ]
        for tag, segs in bad_batches:
            status, res = upload(mid, make_wav(original), segs)
            check(f"{tag} → 422", status == 422, f"{status} {res}")
            assert_unchanged(tag)

        status, res = upload(mid, make_wav(list(range(0, 100)), sampwidth=1), [
            {"statement_no": 4, "start_frame": 0, "end_frame": 10},
        ])
        check("非 16 位 PCM → 422", status == 422, f"{status} {res}")
        assert_unchanged("非 16 位")

        status, res = request(
            "POST", f"/api/meetings/{mid}/claims/deliverables",
            raw=b"not a wav", content_type="multipart/form-data; boundary=x",
        )
        check("损坏的 multipart → 422/400", status in (400, 422), str(status))

        # 保存失败：用触发器模拟写 deliverables 时失败，验证整批回滚
        conn = dbmod.connect(db_path)
        conn.execute(
            "CREATE TRIGGER fail_deliv BEFORE INSERT ON deliverables "
            "BEGIN SELECT RAISE(ABORT, 'boom'); END"
        )
        conn.commit()
        conn.close()
        status, res = upload(mid, make_wav(original), [
            {"statement_no": 4, "start_frame": 0, "end_frame": 100},
        ])
        check("保存失败 → 5xx", status >= 500, f"{status} {res}")
        check("保存失败：新 WAV 已随事务回滚", len(blob_rows(db_path, mid)) == 1,
              str(blob_rows(db_path, mid)))
        assert_unchanged("保存失败")
        conn = dbmod.connect(db_path)
        conn.execute("DROP TRIGGER fail_deliv")
        conn.commit()
        conn.close()

        # ------------------------------------------------------------------ #
        print("== D. 接收新成品时，旧成品照常可下载 ==")
        captured: dict = {}

        def upload_hook(meeting_id, phase):
            if meeting_id != mid:
                return

            def reader():
                captured["status"], payload = request(
                    "GET", f"/api/meetings/{mid}/claims/4/audio")
                captured["samples"] = parse_download(payload)[1]

            t = threading.Thread(target=reader)
            t.start()
            t.join(timeout=15)

        app.state.upload_hook = upload_hook
        new4 = list(range(5000, 5100))
        status, res = upload(mid, make_wav(new4), [
            {"statement_no": 4, "start_frame": 0, "end_frame": 100},
        ])
        app.state.upload_hook = None
        check("接收期间旧成品仍可下载 200", captured.get("status") == 200, str(captured))
        check("接收期间下载到的是旧成品", captured.get("samples") == original[:100])
        check("接收后新成品生效", status == 201
              and parse_download(request(
                  "GET", f"/api/meetings/{mid}/claims/4/audio")[1])[1] == new4)
        check("只替换本次提交的 4 号", res.get("replaced_statements") == [4], str(res))
        check("未提交的 8 号仍可下载",
              parse_download(request(
                  "GET", f"/api/meetings/{mid}/claims/8/audio")[1])[1]
              == original[100:250])
        check("旧 WAV 仍被 8 号引用，不释放", len(blob_rows(db_path, mid)) == 2,
              str(blob_rows(db_path, mid)))

        # ------------------------------------------------------------------ #
        print("== E. 在途下载读开始时版本；旧音频等下载结束再释放 ==")
        old_blob = deliverable_rows(db_path, mid)[8]["audio_blob_id"]
        entered = threading.Event()
        release = threading.Event()
        result: dict = {}

        def download_hook(meeting_id, statement_no, blob_id):
            if meeting_id == mid and statement_no == 8 and blob_id == old_blob:
                entered.set()
                release.wait(timeout=20)

        app.state.download_hook = download_hook

        def slow_download():
            status, payload = request(
                "GET", f"/api/meetings/{mid}/claims/8/audio")
            result["status"] = status
            result["samples"] = parse_download(payload)[1]

        t = threading.Thread(target=slow_download)
        t.start()
        check("在途下载已开始读取", entered.wait(timeout=10))

        new8 = list(range(-5000, -4850))
        status, res = upload(mid, make_wav(new8), [
            {"statement_no": 8, "start_frame": 0, "end_frame": 150},
        ])
        check("下载在途时仍能提交重录 201", status == 201, str(res))
        check("旧 blob 因下载在途被推迟释放",
              app.state.audio_store.is_free_deferred(old_blob),
              str(app.state.audio_store.pending_free_ids()))
        check("旧 blob 仍在库中", any(b["id"] == old_blob
                                      for b in blob_rows(db_path, mid)),
              str(blob_rows(db_path, mid)))

        release.set()
        t.join(timeout=20)
        app.state.download_hook = None
        check("在途下载完成 200", result.get("status") == 200, str(result))
        check("在途下载读到开始时的旧样点", result.get("samples")
              == original[100:250])
        deadline = time.time() + 5
        while time.time() < deadline and any(
                b["id"] == old_blob for b in blob_rows(db_path, mid)):
            time.sleep(0.05)
        check("下载结束后旧音频被释放",
              not any(b["id"] == old_blob for b in blob_rows(db_path, mid)),
              str(blob_rows(db_path, mid)))
        check("新成品下载为新样点",
              parse_download(request(
                  "GET", f"/api/meetings/{mid}/claims/8/audio")[1])[1] == new8)
        check("4 号成品不受影响",
              parse_download(request(
                  "GET", f"/api/meetings/{mid}/claims/4/audio")[1])[1] == new4)
        blobs = blob_rows(db_path, mid)
        check("存储为两份当前批次 WAV", len(blobs) == 2, str(blobs))

        print("  -- 另一句在途下载时，其他成品照常可下载 --")
        in_flight = threading.Event()
        let_go = threading.Event()
        other: dict = {}

        def hold_hook(meeting_id, statement_no, blob_id):
            if meeting_id == mid and statement_no == 8:
                in_flight.set()
                let_go.wait(timeout=20)

        app.state.download_hook = hold_hook

        def slow8():
            other["slow"] = parse_download(request(
                "GET", f"/api/meetings/{mid}/claims/8/audio")[1])[1]

        t = threading.Thread(target=slow8)
        t.start()
        check("8 号下载进入切分段", in_flight.wait(timeout=10))
        check("切分期间 4 号仍可下载",
              parse_download(request(
                  "GET", f"/api/meetings/{mid}/claims/4/audio")[1])[1] == new4)
        let_go.set()
        t.join(timeout=20)
        app.state.download_hook = None
        check("在途的 8 号下载完成", other.get("slow") == new8)

        # ------------------------------------------------------------------ #
        print("== G. 立体声 / 非默认采样率：元数据与样点原样保留 ==")
        _, meeting2 = request("POST", "/api/meetings", {
            "name": "立体声场", "statement_nos": [1, 2],
        })
        mid2 = meeting2["meeting_id"]
        request("POST", f"/api/meetings/{mid2}/segments", {
            "segments": [{"seq_no": 1, "low_no": 1, "high_no": 1}],
        })
        status, _ = request("POST", f"/api/meetings/{mid2}/claims",
                            {"statement_no": 2})
        check("立体声场认领 2 号", status == 201)
        left = list(range(100, 900))
        right = list(range(-900, -100))
        inter = [x for pair in zip(left, right) for x in pair]
        stereo = make_wav(inter, rate=22050, channels=2)
        status, res = upload(mid2, stereo, [
            {"statement_no": 2, "start_frame": 50, "end_frame": 350},
        ])
        check("立体声批次提交 201", status == 201, str(res))
        check("元数据 22050Hz/立体声",
              (res["audio"]["framerate"], res["audio"]["nchannels"],
               res["audio"]["sampwidth"]) == (22050, 2, 2), str(res.get("audio")))
        _, clip = request("GET", f"/api/meetings/{mid2}/claims/2/audio")
        p, s = parse_download(clip)
        check("下载保持 22050Hz/立体声", p.framerate == 22050
              and p.nchannels == 2 and p.nframes == 300, str(p))
        check("立体声样点逐点一致", s == inter[50 * 2:350 * 2])
        check("立体声存储仍只有一份",
              len(blob_rows(db_path, mid2)) == 1)

        # ------------------------------------------------------------------ #
        print("== H. 重启：成品仍可取，孤儿音频被清理 ==")
        # 制造一份无引用的孤儿音频
        conn = dbmod.connect(db_path)
        conn.execute(
            "INSERT INTO audio_blobs(meeting_id, nchannels, sampwidth, "
            "framerate, nframes, data) VALUES(?,1,2,8000,10,?)",
            (mid, b"\x00" * 20),
        )
        conn.commit()
        orphan_id = conn.execute(
            "SELECT MAX(id) m FROM audio_blobs WHERE meeting_id=?", (mid,)
        ).fetchone()["m"]
        conn.close()
        check("重启前存在孤儿音频",
              any(b["id"] == orphan_id for b in blob_rows(db_path, mid)))

        stop_server(server, thread)
        server, thread, _ = start_server(db_path)
        check("重启后 4 号仍可取",
              parse_download(request(
                  "GET", f"/api/meetings/{mid}/claims/4/audio")[1])[1] == new4)
        check("重启后 8 号仍可取",
              parse_download(request(
                  "GET", f"/api/meetings/{mid}/claims/8/audio")[1])[1] == new8)
        check("重启后孤儿音频被清理",
              not any(b["id"] == orphan_id for b in blob_rows(db_path, mid)),
              str(blob_rows(db_path, mid)))
        status, claims = request("GET", f"/api/meetings/{mid}/claims")
        check("重启后认领列表仍标出成品",
              all(c["has_deliverable"] for c in claims if c["statement_no"] in (4, 8)))

        # ------------------------------------------------------------------ #
        print("== G. 其他：/docs、清单、范围 ==")
        status, _ = request("GET", "/docs")
        check("/docs 可访问", status == 200)
        status, listing = request("GET", f"/api/meetings/{mid}/deliverables")
        check("成品清单含 4、8 号",
              [d["statement_no"] for d in listing["deliverables"]] == [4, 8],
              str(listing))
        status, _ = request("GET", "/api/meetings/9999/claims/4/audio")
        check("未知会议下载 404", status == 404)
    finally:
        app.state.upload_hook = None
        app.state.download_hook = None
        stop_server(server, thread)

    print(f"\n结果：{PASS} 通过, {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())

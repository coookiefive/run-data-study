"""一键演示：本地 mock 蓝方 + 完整流水线。

    python demo_run.py

依次跑：抽 session → probe → gen → dry-run → send → 读回执。
不联网、不碰任何真实账号，用来验证「拿到 token 之后」的那一段是否通。
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")  # noqa: SLF001
    except Exception:  # noqa: BLE001
        pass

import lp_client as C  # noqa: E402
import session_extract as SE  # noqa: E402
import submit as S  # noqa: E402
from mock_selftest import CAPTURED, Handler  # noqa: E402

WORK = HERE / "runs" / "_demo"


def step(n: int, title: str) -> None:
    print(f"\n{'=' * 62}\n[{n}] {title}\n{'=' * 62}", flush=True)


def main() -> int:
    WORK.mkdir(parents=True, exist_ok=True)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    os.environ["LP_API"] = f"http://127.0.0.1:{port}"
    os.environ["LP_OSS"] = f"http://127.0.0.1:{port}/oss"
    print(f"mock 蓝方: 127.0.0.1:{port}")

    session_path = WORK / "session.json"
    probe_path = WORK / "probe.json"
    prefab_path = WORK / "prefab.json"

    # ---------- 1. 抽 session ----------
    step(1, "从一段密文里抽会话")
    payload = {
        "token": "demo_tok_5f1c9e2a7b",
        "uid": "10086",
        "student_num": "20210001",
        "card_id": "20210001",
        "school_id": 12,
        "term_id": 2026,
        "course_id": 3,
        "class_id": 4,
    }
    blob = C.aes_encrypt(json.dumps(payload, ensure_ascii=False))
    rc = SE.main(["blob", "--b64", blob, "--out", str(session_path)])
    if rc != 0:
        print("抽取失败，终止")
        return rc

    # ---------- 2. probe ----------
    step(2, "只读探测")
    rc = S.main(["probe", "--session", str(session_path), "--out", str(probe_path)])
    if rc != 0:
        print("probe 失败，终止")
        return rc

    # ---------- 3. 生成 ----------
    step(3, "生成预制记录（按蓝方下发的跑区约束）")
    end_ts = int(time.time()) - 120
    rc = S.main(
        [
            "gen",
            "--constraints", str(probe_path),
            "--distance", "2.0",
            "--speed", "8",
            "--start", str(end_ts),
            "--out", str(prefab_path),
        ]
    )
    if rc != 0:
        print("生成失败，终止")
        return rc

    # ---------- 4. dry-run ----------
    step(4, "预演提交（不上传不发送）")
    S.main(["send", "--session", str(session_path), "--prefab", str(prefab_path), "--dry-run"])
    body_preview = {}
    lb = HERE / "last_body.json"
    if lb.exists():
        body_preview = json.loads(lb.read_text(encoding="utf-8"))
        print("\n提交体字段:")
        for k in sorted(body_preview):
            v = body_preview[k]
            if isinstance(v, str) and len(v) > 60:
                v = v[:57] + "…"
            print(f"   {k:22s} {v}")

    # ---------- 5. 真发 ----------
    step(5, "提交（四步链路）")
    rc = S.main(
        ["send", "--session", str(session_path), "--prefab", str(prefab_path), "--session-start"]
    )

    # ---------- 6. 回执 ----------
    step(6, "回执")
    receipt = WORK / "receipt.json"
    if receipt.exists():
        r = json.loads(receipt.read_text(encoding="utf-8"))
        print(f"   ok        = {r['ok']}")
        print(f"   record_id = {r['record_id']}")
        print(f"   response  = {json.dumps(r['response'], ensure_ascii=False)}")
        rep = r.get("report") or {}
        if rep:
            print(
                f"   自检      = {rep['distance_km']}km / {rep['used_time_s']}s / "
                f"{rep['step_num']}步 / 步频{rep['cadence_avg']} / 步幅{rep['stride_m']}m"
            )

    calls = [c["path"] for c in CAPTURED if str(c.get("path", "")).startswith("/v3")]
    signs = [c.get("sign_ok") for c in CAPTURED if c.get("sign_ok") is not None]
    print(f"\n   调用序列  = {[p.rsplit('/', 1)[-1] for p in calls]}")
    print(f"   签名校验  = {'全部通过' if all(signs) and signs else '有失败'}")
    srv.shutdown()
    print("\n结论:", "PASS" if rc == 0 and all(signs) else "FAIL")
    return 0 if rc == 0 and all(signs) else 1


if __name__ == "__main__":
    raise SystemExit(main())

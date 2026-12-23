"""本地 mock 蓝方：验证签名/加密/上传/提交链路，不触网。

    python mock_selftest.py

它做三件事：
  1. 生成一份 prefab
  2. 起一个本地 HTTPServer 扮演 api3.lptiyu.com 与 OSS
  3. 跑 `submit.py send`，校验服务端侧解出的签名与关键字段
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import lp_client as C  # noqa: E402  (常量与加解密)

CAPTURED: list[dict] = []


def _enc_obj(obj) -> str:
    return C.aes_encrypt(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):  # 静音
        pass

    def do_POST(self):  # noqa: N802
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n)
        if self.path.startswith("/oss"):
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"OK")
            CAPTURED.append({"path": "/oss", "bytes": len(raw)})
            return

        form = urllib.parse.parse_qs(raw.decode())
        ct = form.get("data", [""])[0]
        try:
            params = json.loads(C.aes_decrypt(ct))
        except Exception as exc:  # noqa: BLE001
            self._send(400, f"decrypt fail {exc}")
            return

        sign = params.pop("sign", None)
        want = C.sign_md5(params)
        ok_sign = sign == want
        CAPTURED.append(
            {
                "path": self.path,
                "sign_ok": ok_sign,
                "sign": sign,
                "keys": sorted(params.keys()),
                "sample": {
                    k: params.get(k)
                    for k in ("distance", "step_num", "used_time", "record_file", "record_id", "start_time", "end_time")
                    if k in params
                },
            }
        )
        if not ok_sign:
            self._send(200, json.dumps({"status": 0, "info": f"签名错误 期望 {want}"}, ensure_ascii=False))
            return

        name = self.path.rsplit("/", 1)[-1]
        if name == "getTimestampV278":
            payload = {"timestamp": int(time.time())}
        elif name == "beforeRunV260":
            payload = {
                "config": {
                    "run_zone_id": 7,
                    "run_zone_name": "东区跑道",
                    "run_zone_latlng": "113.4000,23.0450;113.4060,23.0450;113.4060,23.0490;113.4000,23.0490",
                    "run_line_info": {
                        "point_list": [
                            {"id": 101, "jingwei": "113.4020,23.0460", "address": "起点"},
                            {"id": 102, "jingwei": "113.4050,23.0480", "address": "折返点"},
                            {"id": 103, "jingwei": "113.4010,23.0470", "address": "终点"},
                        ],
                        "log_max_distance": 600,
                        "point_num": 3,
                    },
                    "point_max_distance1": 30,
                    "point_max_distance2": 50,
                    "repeat_num": 1,
                    "time_rule_arr": [
                        {"min_distance": 1.5, "min_log_num": 3, "pace_str": "4.0~8.0"}
                    ],
                }
            }
        elif name == "getOssSts":
            payload = {
                "AccessKeyId": "STS.mock",
                "AccessKeySecret": "mocksecret",
                "SecurityToken": "mocktoken",
                "Expiration": "2099-01-01T00:00:00Z",
                "bucket": "mock-bucket",
                "callback": "",
            }
        elif name == "UserInfo":
            payload = {"student_num": "20210001", "nickname": "mock"}
        elif name in ("stopRunV278", "stopFreeRunV220"):
            payload = {"record_id": 987654}
        elif name == "gyroscope":
            payload = {"ok": 1}
        else:
            payload = {"ok": 1}
        self._send(200, json.dumps({"status": 1, "data": _enc_obj(payload)}, ensure_ascii=False))

    def _send(self, code: int, text: str):
        body = text.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main() -> int:
    import lp_gen

    out_dir = HERE / "runs" / "_mock"
    out_dir.mkdir(parents=True, exist_ok=True)

    prefab = lp_gen.build(
        lp_gen.default_track((23.0470, 113.4030), 220, 120, 15),
        distance_km=2.0,
        speed_kmh=8.0,
        start_epoch=int(time.time()),
        seed=7,
    )
    (out_dir / "prefab.json").write_text(json.dumps(prefab, ensure_ascii=False, indent=2), encoding="utf-8")

    session = {
        "token": "mock-token",
        "uid": "10086",
        "student_num": "20210001",
        "card_id": "20210001",
        "school_id": 1,
        "term_id": 2026,
        "course_id": 1,
        "class_id": 1,
        "run_zone_id": 1,
        "run_zone_name": "mock 跑道",
    }
    (out_dir / "session.json").write_text(json.dumps(session, ensure_ascii=False, indent=2), encoding="utf-8")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    os.environ["LP_API"] = f"http://127.0.0.1:{port}"
    os.environ["LP_OSS"] = f"http://127.0.0.1:{port}/oss"
    print(f"mock 蓝方已启动 127.0.0.1:{port}")

    import importlib

    import lp_client as lc

    importlib.reload(lc)
    import submit as S

    importlib.reload(S)

    rc = S.main(
        [
            "send",
            "--session",
            str(out_dir / "session.json"),
            "--prefab",
            str(out_dir / "prefab.json"),
            "--session-start",
        ]
    )

    print("\n== 服务端侧捕获 ==")
    for c in CAPTURED:
        print(json.dumps(c, ensure_ascii=False))

    bad = [c for c in CAPTURED if c.get("sign_ok") is False]
    paths = [c["path"].rsplit("/", 1)[-1] for c in CAPTURED if c["path"].startswith("/v3")]
    print()
    print(f"签名校验: {'全部通过' if not bad else '有失败 %d 条' % len(bad)}")
    print(f"调用序列: {paths}")
    srv.shutdown()
    expect = ["beforeRunV260", "getOssSts", "stopRunV278", "gyroscope"]
    ok = rc == 0 and not bad and all(e in paths for e in expect)
    print("结论:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

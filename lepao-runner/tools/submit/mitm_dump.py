"""mitmproxy 插件：把 lptiyu 的请求/应答解密后落盘，用于测绘真实客户端行为。

    mitmdump -q -s mitm_dump.py --listen-port 8888 --set confdir=D:\\temp\\mitm
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import lp_client as C  # noqa: E402
import lp_session as LS  # noqa: E402

OUT = Path(os.environ.get("LP_DUMP", str(HERE / "runs" / "mitm_dump.log")))


def _dec(body: str) -> str:
    for part in body.split("&"):
        if part.startswith("data="):
            try:
                return C.aes_decrypt(part[5:].replace("%2B", "+").replace("%2F", "/").replace("%3D", "="))
            except Exception as exc:  # noqa: BLE001
                return f"<decrypt fail {exc}>"
    return body[:400]


def _write(tag: str, text: str) -> None:
    OUT.parent.mkdir(parents=True, exist_ok=True)
    with OUT.open("a", encoding="utf-8") as fh:
        fh.write(text + "\n")


def request(flow) -> None:  # noqa: ANN001
    host = flow.request.pretty_host or ""
    if "oss" in host:
        try:
            raw = flow.request.get_content(strict=False) or b""
            if len(raw) > 10_000:
                OUT.parent.mkdir(parents=True, exist_ok=True)
                fp = OUT.parent / f"oss_{int(time.time()*1000)}.bin"
                fp.write_bytes(raw)
                _write("OSS", f"{host} {flow.request.path} -> {fp.name} ({len(raw)}B)")
        except Exception:  # noqa: BLE001
            pass
    if "lptiyu" not in host:
        return
    body = flow.request.get_text(strict=False) or ""
    plain = _dec(body)
    path = flow.request.path
    _write("REQ", f"{path}\n  {plain[:1200]}")


def response(flow) -> None:  # noqa: ANN001
    host = flow.request.pretty_host or ""
    if "lptiyu" not in host:
        return
    text = flow.response.get_text(strict=False) or ""
    plain = text
    try:
        obj = json.loads(text)
        if isinstance(obj, dict) and isinstance(obj.get("data"), str) and obj["data"]:
            plain = C.aes_decrypt(obj["data"])
    except Exception:  # noqa: BLE001
        pass
    _write("RESP", f"{flow.request.path}\n  {plain[:1200]}")


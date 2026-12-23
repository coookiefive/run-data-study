"""mitmproxy 插件：抓步道乐跑的请求，自动解出 token 写 session.json。

用法：
    mitmdump -q -s mitm_lp.py --listen-port 8888
    # 或 mitmproxy -s mitm_lp.py

命中 api3.lptiyu.com 的任意请求，就把 data= 密文解开，把
token/uid/student_num/... 归并进 --out 指定的 session.json（默认 ./session.json）。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import lp_session as LS  # noqa: E402

OUT = os.environ.get("LP_SESSION_OUT", str(HERE / "session.json"))
HOST_HINT = ("lptiyu", "bdlp")


def _target(host: str) -> bool:
    return any(h in (host or "") for h in HOST_HINT)


def request(flow) -> None:  # noqa: ANN001
    try:
        if not _target(flow.request.pretty_host):
            return
        body = flow.request.get_text(strict=False) or ""
        cands = LS.from_blob(body)
        merged = LS.merge(cands)
        if not merged.get("token"):
            print(f"[lp] {flow.request.path} 未取到 token（{len(body)}B）", flush=True)
            return
        sess = LS.write_session(merged, OUT)
        print(
            f"[lp] 命中 {flow.request.path}\n"
            f"     token={str(sess.get('token'))[:8]}…  "
            f"字段 {LS.score(merged)}/{len(LS.FIELDS)}  → {OUT}",
            flush=True,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[lp] err {exc}", flush=True)


def response(flow) -> None:  # noqa: ANN001
    """应答里也常带 user 信息，一并捞。"""
    try:
        if not _target(flow.request.pretty_host):
            return
        text = flow.response.get_text(strict=False) or ""
        cands = LS.walk(LS._loads(text))  # noqa: SLF001
        if not cands:
            try:
                cands = LS.walk(json.loads(LS.aes_decrypt(text)))
            except Exception:  # noqa: BLE001
                cands = []
        merged = LS.merge(cands)
        if merged.get("token"):
            LS.write_session(merged, OUT)
    except Exception:  # noqa: BLE001
        pass

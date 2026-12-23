"""从微信小程序的 MMKV 存储里挖出待上传记录。

MMKV 是 key-length-value 的二进制格式，值可能是明文 JSON 或加密串。
这里不解析格式，直接按可打印串切分，找 JSON 片段并统计关键词。
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

KEYWORDS = ("point_id", "log_data", "step_info", "record_file", "distance", "run_zone")


def printable_chunks(raw: bytes, minlen: int = 24):
    cur = bytearray()
    for b in raw:
        if 32 <= b < 127 or b in (9, 10, 13):
            cur.append(b)
        else:
            if len(cur) >= minlen:
                yield cur.decode("latin-1")
            cur = bytearray()
    if len(cur) >= minlen:
        yield cur.decode("latin-1")


def find_json(text: str):
    """在文本里找配对完整的 {..} / [..] 片段。"""
    out = []
    for open_ch, close_ch in (("{", "}"), ("[", "]")):
        depth = 0
        start = -1
        for i, ch in enumerate(text):
            if ch == open_ch:
                if depth == 0:
                    start = i
                depth += 1
            elif ch == close_ch and depth:
                depth -= 1
                if depth == 0 and start >= 0:
                    blob = text[start : i + 1]
                    if len(blob) > 40:
                        out.append(blob)
                    start = -1
    return out


def main(argv: list[str]) -> int:
    for path in argv:
        p = Path(path)
        raw = p.read_bytes()
        print(f"\n===== {p.name}  {len(raw)} B =====")
        hits = []
        for chunk in printable_chunks(raw):
            low = chunk
            if any(k in low for k in KEYWORDS):
                hits.append(chunk)
        print(f"命中片段 {len(hits)} 个")
        for chunk in hits[:6]:
            print(f"  · {chunk[:260]}")
        jsons = []
        for chunk in hits:
            jsons.extend(find_json(chunk))
        print(f"完整 JSON {len(jsons)} 个")
        for blob in jsons[:5]:
            try:
                obj = json.loads(blob)
                preview = json.dumps(obj, ensure_ascii=False)[:400]
                print(f"  JSON({len(blob)}B): {preview}")
                out = p.with_suffix(f".{len(jsons)}.json")
                out.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
            except json.JSONDecodeError:
                continue
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

"""从 MMKV 裸数据里抽出小程序存储的 JSON 对象，专找带 point_list 的记录。"""
from __future__ import annotations

import json
import sys
from pathlib import Path


def scan_objects(text: str):
    """扫描所有平衡的 {…} 片段。"""
    stack = []
    start = None
    for i, ch in enumerate(text):
        if ch == "{":
            if not stack:
                start = i
            stack.append(ch)
        elif ch == "}" and stack:
            stack.pop()
            if not stack and start is not None:
                yield text[start : i + 1]
                start = None


def main(paths):
    for p in map(Path, paths):
        raw = p.read_bytes().decode("latin-1")
        print(f"\n===== {p.name} =====")
        hits = 0
        for blob in scan_objects(raw):
            if '"point_list"' not in blob or len(blob) < 500:
                continue
            try:
                obj = json.loads(blob)
            except json.JSONDecodeError:
                continue
            keys = sorted(obj)
            print(f"  JSON {len(blob)}B keys={keys[:14]}")
            out = p.with_name(p.stem + f".rec{hits}.json")
            out.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
            hits += 1
            if hits >= 8:
                break
        print(f"  抽取 {hits} 个")


if __name__ == "__main__":
    main(sys.argv[1:])

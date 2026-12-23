"""跑完后立刻取最新记录的轨迹文件并解密，用于和我们的格式比对。

    python fetch_record_file.py                 # 取本学期最新一条
    python fetch_record_file.py --record 160123 # 指定 record_id
    python fetch_record_file.py --all --limit 3 # 连取最近几条

输出：runs/rec_<id>.txt（解密后的明文）
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import lp_client as C  # noqa: E402
from lp_client import LpClient, UserSession, UA  # noqa: E402

OUT = HERE / "runs"


def newest_records(cli: LpClient, limit: int) -> list[dict]:
    ok, d = cli.call("/v3/api.php/WpRun/getTermRunRecord", {})
    if not ok or not isinstance(d, dict):
        print("取记录列表失败:", d)
        return []
    return (d.get("list") or [])[:limit]


def fetch_file(cli: LpClient, record_id) -> Path | None:
    ok, d = cli.call("/v3/api.php/Run/recordDetailV270", {"record_id": record_id})
    if not ok or not isinstance(d, dict):
        print(f"  {record_id} 详情失败: {d}")
        return None
    url = d.get("file") or ""
    print(f"  status={d.get('record_status')} distance={d.get('distance')} "
          f"time={d.get('time')} log_num={d.get('log_num')} step_num={d.get('step_num')}")
    print(f"  file={url[:110]}")
    if not url:
        return None
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        raw = urllib.request.urlopen(req, timeout=30).read()
    except Exception as exc:  # noqa: BLE001
        print(f"  下载失败: {exc}")
        return None
    text = raw.decode("utf-8", "replace")
    try:
        plain = C.aes_decrypt(text)
    except Exception as exc:  # noqa: BLE001
        plain = ""
        print(f"  解密失败: {exc}")
    p = OUT / f"rec_{record_id}.txt"
    p.write_text(plain or text, encoding="utf-8")
    print(f"  已保存 {p}（{len(plain or text)} 字符）")
    if plain:
        try:
            arr = json.loads(plain)
            print(f"  结构: {type(arr).__name__} 长度 {len(arr)}")
            print(f"  首元素: {json.dumps(arr[0], ensure_ascii=False)[:220]}")
        except json.JSONDecodeError:
            print(f"  明文前 200 字: {plain[:200]}")
    return p


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--session", default="session.json")
    ap.add_argument("--record", default="")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--limit", type=int, default=3)
    args = ap.parse_args(argv)

    cli = LpClient(UserSession.load(args.session), verbose=False)
    OUT.mkdir(exist_ok=True)

    ids = [args.record] if args.record else []
    if not ids:
        recs = newest_records(cli, args.limit if args.all else 1)
        ids = [r.get("id") for r in recs]
        for r in recs:
            print(f"记录 {r.get('id')} {r.get('distance')}km status={r.get('record_status')}")

    if not ids:
        print("没有可处理的记录")
        return 2
    okc = 0
    for rid in ids:
        print(f"== {rid} ==")
        if fetch_file(cli, rid):
            okc += 1
    return 0 if okc else 1


if __name__ == "__main__":
    raise SystemExit(main())

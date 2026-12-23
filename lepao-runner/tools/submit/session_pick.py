"""从手机 MMKV 里按 uid 抽取所有候选 token，逐个验证，写回最新有效的那一个。

用法：
    python session_pick.py --out session.json --uid <你的uid>
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import lp_client as L  # noqa: E402

ADB = (os.environ.get("ADB") or shutil.which("adb")
       or next((c for c in (
           r"C:\android-sdk\platform-tools\adb.exe",
           r"D:\MuMuPlayer\nx_main\adb.exe",
           r"C:\Program Files\Netease\MuMuPlayer-12.0\shell\adb.exe",
           r"C:\LDPlayer\LDPlayer9\adb.exe",
       ) if Path(c).exists()), r"C:\android-sdk\platform-tools\adb.exe"))
SERIAL = os.environ.get("LP_SERIAL") or ""
MMKV_DIR = "/data/data/com.tencent.mm/files/mmkv"
TOKEN_RE = re.compile(r'"(?:access_)?token"\s*:\s*"([0-9A-Fa-f]{24,40})"')


def sh(cmd):
    p = subprocess.run(cmd, capture_output=True, text=True, errors="replace")
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def _adb_base() -> list:
    return [ADB] + (["-s", SERIAL] if SERIAL else [])


def collect(uid: str) -> dict:
    base = _adb_base()
    _, out = sh(base + ["shell", f"su -c 'ls {MMKV_DIR}'"])
    names = [x.strip() for x in out.splitlines() if "AppBrandMMKVStorage" in x]
    tmp = Path(tempfile.mkdtemp(prefix="lp_pick_"))
    cands: dict[str, dict] = {}
    for n in names:
        sh(base + ["shell", f"su -c 'cp {MMKV_DIR}/{n} /sdcard/{n}.bin'"])
        sh(base + ["pull", f"/sdcard/{n}.bin", str(tmp / n)])
        f = tmp / n
        if not f.exists() or f.stat().st_size < 100:
            continue
        text = f.read_bytes().decode("latin-1")
        for m in TOKEN_RE.finditer(text):
            w = text[max(0, m.start() - 700): m.end() + 700]
            mm = re.search(r'"uid"\s*:\s*"?(\d{3,12})"?', w)
            if not mm or mm.group(1) != uid:
                continue
            rec = cands.setdefault(m.group(1), {})
            for k, pat in (("student_num", r'"student_num"\s*:\s*"?(\w{4,24})"?'),
                           ("school_id", r'"school_id"\s*:\s*"?(\d{1,6})"?'),
                           ("class_id", r'"class_id"\s*:\s*"?(\d{1,8})"?'),
                           ("name", r'"name"\s*:\s*"([^"]{1,30})"')):
                x = re.search(pat, w)
                if x and k not in rec:
                    rec[k] = x.group(1)
    return cands


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="session.json")
    ap.add_argument("--uid", default="")
    ap.add_argument("--serial", default=SERIAL)
    args = ap.parse_args()
    out_path = Path(args.out)
    base = json.loads(out_path.read_text(encoding="utf-8")) if out_path.exists() else {}
    uid = args.uid or str(base.get("uid") or "")
    if not uid:
        print("[FAIL] 需要 --uid（或先有一个带 uid 的 session.json）")
        return 2
    cands = collect(uid)
    print(f"uid={uid} 候选 {len(cands)} 个")
    for tok, meta in cands.items():
        probe = dict(base)
        probe["token"] = tok
        s = L.UserSession(**{k: v for k, v in probe.items() if k in L.UserSession.__dataclass_fields__})
        ok, d = L.LpClient(s, verbose=False).user_info()
        print(("OK  " if ok else "FAIL"), tok[:8], "" if ok else str(d)[:40])
        if ok:
            base.update({k: v for k, v in probe.items() if k not in ("extra",)})
            base["token"] = tok
            for k, v in meta.items():
                if v:
                    base[k] = v
            base["card_id"] = base.get("student_num", "")
            out_path.write_text(json.dumps(base, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"[OK] 写回 {args.out}，token {tok[:8]}")
            return 0
    print("[FAIL] 没有有效 token，需要在小程序里重新登录一次")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

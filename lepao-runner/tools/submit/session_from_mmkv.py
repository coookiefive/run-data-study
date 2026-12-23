"""从微信小程序的 MMKV 存储里直接抠 token（不需要抓包、不需要证书）。

    python session_from_mmkv.py                 # 自动找设备
    python session_from_mmkv.py --serial xxx

原理：小程序把用户态（token/uid/学号）存在
/data/data/com.tencent.mm/files/mmkv/AppBrandMMKVStorage* 里，
明文可读（微信只对 DB 加密，MMKV 不加密）。需要 root。
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import lp_session as LS  # noqa: E402

TOKEN_RE = re.compile(r'"(?:access_)?token"\s*:\s*"([0-9A-Fa-f]{24,40})"')
MMKV_DIR = "/data/data/com.tencent.mm/files/mmkv"


def adb_path() -> str:
    cand = shutil.which("adb") or r"C:\android-sdk\platform-tools\adb.exe"
    if not Path(cand).exists() and not shutil.which(cand):
        raise SystemExit("找不到 adb")
    return cand


def run(cmd, timeout=60):
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, errors="replace")
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def pick_serial(adb: str) -> str:
    _, out = run([adb, "devices"])
    for line in out.splitlines():
        line = line.strip()
        if line and not line.startswith("List of") and line.endswith("device"):
            return line.split("\t")[0].strip()
    raise SystemExit("没有在线设备（插好数据线 / 打开 USB 调试）")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--serial", default="")
    ap.add_argument("--out", default="session.json")
    ap.add_argument("--uid", default="", help="只接受该 uid 的 token（默认读 --out 里的 uid）")
    args = ap.parse_args(argv)

    adb = adb_path()
    serial = args.serial or pick_serial(adb)
    print(f"设备 {serial}")

    # root
    run([adb, "-s", serial, "root"])
    _, who = run([adb, "-s", serial, "shell", "id"])
    rooted = "uid=0" in who
    wrapper = (lambda c: c) if rooted else (lambda c: f"su -c '{c}'")
    print("root:", "是" if rooted else "尝试 su")

    tmp = Path(tempfile.mkdtemp(prefix="lp_mmkv_"))
    pulls = []
    # 扫目录里所有 AppBrandMMKVStorage*（每个小程序 / 每个登录账号一个文件，不能只认固定名）
    _, out = run([adb, "-s", serial, "shell", wrapper(f"ls {MMKV_DIR}")])
    names = [x.strip() for x in out.splitlines()
             if x.strip().startswith("AppBrandMMKVStorage") and not x.strip().endswith(".crc")]
    for name in names:
        remote = f"{MMKV_DIR}/{name}"
        run([adb, "-s", serial, "shell", wrapper(f"cp {remote} /sdcard/{name}.bin")])
        run([adb, "-s", serial, "pull", f"/sdcard/{name}.bin", str(tmp / f"{name}.bin")])
        f = tmp / f"{name}.bin"
        if f.exists() and f.stat().st_size > 1024:
            pulls.append(f)

    print(f"拉到 {len(pulls)} 个 MMKV 文件")
    best = []
    for f in pulls:
        text = f.read_bytes().decode("latin-1")
        for m in TOKEN_RE.finditer(text):
            rec = {"token": m.group(1)}
            window = text[max(0, m.start() - 600) : m.end() + 600]
            for k, pat in (
                ("uid", r'"uid"\s*:\s*"?(\d{3,12})"?'),
                ("student_num", r'"student_num"\s*:\s*"?(\w{4,24})"?'),
                ("school_id", r'"school_id"\s*:\s*"?(\d{1,6})"?'),
            ):
                mm = re.search(pat, window)
                if mm:
                    rec[k] = mm.group(1)
            best.append(rec)
            print(f"  {f.name}: token {rec['token'][:8]}… {rec}")

    if not best:
        print("没找到 token")
        return 2
    want_uid = str(args.uid or "")
    if not want_uid:
        try:
            want_uid = str(json.loads(Path(args.out).read_text(encoding="utf-8")).get("uid") or "")
        except Exception:  # noqa: BLE001
            want_uid = ""
    if want_uid:
        picked = [b for b in best if str(b.get("uid")) == want_uid]
        print(f"按 uid={want_uid} 过滤：{len(picked)}/{len(best)} 条")
        if not picked:
            print("[FAIL] 没有该 uid 的 token（小程序需要重新登录一次）")
            return 2
        picked_sorted = sorted(picked, key=lambda x: -len(x))
        best = [picked_sorted[0]] if picked_sorted else picked

    merged = LS.merge(best)
    LS.write_session(merged, args.out)
    print(f"[OK] 已写入 {args.out}：token {str(merged.get('token'))[:8]}…")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

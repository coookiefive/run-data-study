"""MMKV 里同一账号会有多个历史 token，逐个试，挑出当前有效的那个。"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from lp_client import LpClient, UserSession  # noqa: E402

ADB = r"C:\android-sdk\platform-tools\adb.exe"
SERIAL = os.environ.get("LP_SERIAL") or ""
UID = os.environ.get("LP_UID") or ""
TOKEN_RE = re.compile(r'"(?:access_)?token"\s*:\s*"([0-9A-Fa-f]{24,40})"')


def pull() -> str:
    tmp = HERE / "runs" / "mmkv_try"
    tmp.mkdir(parents=True, exist_ok=True)
    names = subprocess.run(
        [ADB, "-s", SERIAL, "shell", "su -c \"ls /data/data/com.tencent.mm/files/mmkv | grep AppBrandMMKVStorage\""],
        capture_output=True, text=True, errors="replace",
    ).stdout.split()
    text = ""
    for n in names:
        subprocess.run([ADB, "-s", SERIAL, "shell", f"su -c 'cp /data/data/com.tencent.mm/files/mmkv/{n} /sdcard/{n}.bin'"],
                       capture_output=True)
        subprocess.run([ADB, "-s", SERIAL, "pull", f"/sdcard/{n}.bin", str(tmp / f"{n}.bin")],
                       capture_output=True)
        f = tmp / f"{n}.bin"
        if f.exists():
            text += f.read_bytes().decode("latin-1")
    return text


def main() -> int:
    text = pull()
    cands = []
    for m in TOKEN_RE.finditer(text):
        window = text[max(0, m.start() - 400) : m.end() + 400]
        um = re.search(r'"uid"\s*:\s*"?(\d+)"?', window)
        if um and um.group(1) == UID:
            cands.append(m.group(1))
    seen, uniq = set(), []
    for c in cands:
        if c not in seen:
            seen.add(c)
            uniq.append(c)
    print(f"候选 {len(uniq)} 个：{[c[:8] for c in uniq]}")

    base = UserSession.load(str(HERE / "session.json"))
    for tok in reversed(uniq):          # 后写入的优先
        probe = UserSession(**{**base.__dict__, "token": tok})
        ok, data = LpClient(probe, verbose=False).call("/v3/api.php/WpLogin/UserInfo", {})
        if ok:
            print(f"[OK] 可用 token {tok[:8]}…")
            base.token = tok
            payload = base.__dict__.copy()
            payload.pop("extra", None)
            (HERE / "session.json").write_text(
                json.dumps({**json.loads((HERE / "session.json").read_text(encoding="utf-8")), "token": tok},
                           ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            return 0
        print(f"     {tok[:8]}… 无效")
    print("[FAIL] 没有可用 token")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

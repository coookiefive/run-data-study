"""会话抽取 CLI：把 token 落地成 session.json。

    python session_extract.py blob  --b64 "<密文>"                  # 一段请求体
    python session_extract.py har   --file capture.har                # 代理导出
    python session_extract.py local --path dump/ storage.xml          # adb pull 下来的东西
    python session_extract.py scan  --serial 127.0.0.1:16384          # 直接抓设备（需 root）
    python session_extract.py hook  --pull                            # 拉 Frida 落盘的结果
    python session_extract.py selftest                                # 本地夹具自测

除 selftest 外，通用参数：--out session.json（默认 ./session.json）、--merge 保留已有字段。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")  # noqa: SLF001
    except Exception:  # noqa: BLE001
        pass

import lp_session as LS  # noqa: E402

HOOK_JS = HERE / "hooks" / "session_hook.js"
HOOK_OUT = "/data/local/tmp/lp_session.jsonl"


# --------------------------------------------------------------------------- #
def _adb(serial: str = "") -> str:
    cand = os.environ.get("ADB") or shutil.which("adb")
    if cand:
        return cand
    # 常见 MuMu / 官方 SDK 位置
    for p in (
        r"C:\Program Files\Netease\MuMuPlayer-12.0\shell\adb.exe",
        r"C:\Program Files\Netease\MuMuPlayer-15.0\shell\adb.exe",
        r"C:\android-sdk\platform-tools\adb.exe",
    ):
        if Path(p).exists():
            return p
    raise SystemExit("找不到 adb：设环境变量 ADB 或把它放进 PATH")


def _run(cmd: list[str], timeout: int = 60) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, errors="replace")
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except FileNotFoundError:
        return 127, "command not found"
    except subprocess.TimeoutExpired:
        return 124, "timeout"


def _is_root(adb: str, serial: str) -> bool:
    rc, out = _run([adb] + (["-s", serial] if serial else []) + ["shell", "id"])
    return rc == 0 and "uid=0" in out


def _shell(adb: str, serial: str, cmd: str, su: bool = True) -> tuple[int, str]:
    base = [adb] + (["-s", serial] if serial else [])
    if su and not _is_root(adb, serial):
        rc, out = _run(base + ["shell", "su", "-c", cmd])
        if rc == 0 and "inaccessible" not in out and "not found" not in out:
            return rc, out
    return _run(base + ["shell", cmd])


def _pull(adb: str, serial: str, remote: str, local: Path) -> bool:
    base = [adb] + (["-s", serial] if serial else [])
    local.parent.mkdir(parents=True, exist_ok=True)
    rc, out = _run(base + ["pull", remote, str(local)], timeout=120)
    return rc == 0 and local.exists()


# --------------------------------------------------------------------------- #
SEARCH_DIRS = {
    "com.tencent.mm": [
        "/data/data/com.tencent.mm/MicroMsg/*/appbrand",
        "/data/data/com.tencent.mm/shared_prefs",
        "/data/data/com.tencent.mm/files/mmkv",
        "/data/data/com.tencent.mm/MicroMsg/*/mmkv",
    ],
    "com.lptiyu.tanke": [
        "/data/data/com.lptiyu.tanke/shared_prefs",
        "/data/data/com.lptiyu.tanke/files",
        "/data/data/com.lptiyu.tanke/databases",
        "/data/data/com.lptiyu.tanke/cache",
    ],
}


def cmd_blob(args) -> int:
    text = args.b64 or Path(args.file).read_text(encoding="utf-8", errors="replace")
    cands = LS.from_blob(text)
    return _finish(cands, args, "blob")


def cmd_har(args) -> int:
    cands = LS.from_har(args.file)
    return _finish(cands, args, "har")


def cmd_local(args) -> int:
    cands = LS.from_paths(args.path)
    return _finish(cands, args, "local")


def cmd_hook(args) -> int:
    adb = _adb(args.serial)
    if not args.pull:
        print("Frida 脚本:", HOOK_JS)
        print("跑起来（二选一）：")
        print(f"  frida -U -f com.tencent.mm -l {HOOK_JS} --no-pause")
        print(f"  frida -U -n com.tencent.mm -l {HOOK_JS}")
        print("在小程序里点一次『我的』或任意需要登录的页面，然后：")
        print("  python session_extract.py hook --pull")
        return 0

    work = Path(tempfile.mkdtemp(prefix="lp_session_"))
    local = work / "lp_session.jsonl"
    if not _pull(adb, args.serial, HOOK_OUT, local):
        print(f"[FAIL] 拉不到 {HOOK_OUT}（hook 没产出，或 su 不可用）", file=sys.stderr)
        return 2
    print(f"[OK]   已拉回 {local}")
    cands = []
    for line in local.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        cands.append({LS._norm_key(rec.get("k", "")): rec.get("v")})  # noqa: SLF001
        cands.append(LS.scan_text(line))
    flat = []
    for c in cands:
        if isinstance(c, list):
            flat.extend(c)
        elif c:
            flat.append(LS.pick(c))
    return _finish(flat, args, "hook")


def cmd_scan(args) -> int:
    adb = _adb(args.serial)
    work = Path(tempfile.mkdtemp(prefix="lp_dump_"))
    pkgs = args.pkg or list(SEARCH_DIRS)
    pulled: list[Path] = []
    for pkg in pkgs:
        dirs = " ".join(SEARCH_DIRS.get(pkg, []))
        if not dirs:
            continue
        print(f"== {pkg} ==")
        # 1) 找出含 token 的可读文件（root）
        find_cmd = (
            f"for d in {dirs}; do "
            f"[ -d \"$d\" ] && grep -rla -m1 -E 'token|student_num' \"$d\" 2>/dev/null; "
            f"done | head -{args.limit}"
        )
        rc, out = _shell(adb, args.serial, find_cmd, su=True)
        files = [l.strip() for l in out.splitlines() if l.strip().startswith("/")]
        if not files:
            print("   root 下没找到命中文件（可能未 root / 目录不同）")
            # 2) 退而求其次：目录清单，给人工判断
            rc, out2 = _shell(adb, args.serial, f"ls -d {dirs} 2>/dev/null", su=True)
            for line in out2.splitlines()[:10]:
                print("   目录:", line.strip())
        for i, remote in enumerate(files):
            local = work / f"{pkg}_{i}{Path(remote).suffix or '.bin'}"
            if _pull(adb, args.serial, remote, local):
                pulled.append(local)
        print(f"   命中 {len(files)} 个文件，拉回 {len([p for p in pulled if pkg in p.name])} 个")

    if not pulled:
        print("[FAIL] 没有可解析的文件", file=sys.stderr)
        return 2
    cands = LS.from_paths([str(p) for p in pulled])
    return _finish(cands, args, "scan")


def _finish(cands: list[dict], args, src: str) -> int:
    cands = [c for c in cands if isinstance(c, dict) and c.get("token")]
    if not cands:
        print(f"[FAIL] {src}: 没解析出 token", file=sys.stderr)
        return 2
    best = LS.merge(cands)
    print(f"== {src} 候选 {len(cands)} 条，最佳命中 {LS.score(best)}/{len(LS.FIELDS)} 字段 ==")
    for k in LS.FIELDS:
        v = best.get(k)
        if v:
            show = str(v)
            if k == "token":
                show = show[:8] + "…" + show[-4:]
            print(f"   {k:12s} {show}")
    miss = [k for k in LS.FIELDS if not best.get(k)]
    if miss:
        print(f"   缺失: {', '.join(miss)}")
    session = LS.write_session(best, args.out)
    print(f"[OK]   已写入 {args.out}")
    if not session.get("school_id") or not session.get("student_num"):
        print("[WARN] school_id / student_num 缺失，probe 前补一下（可从 UserInfo 应答里取）")
    return 0


# --------------------------------------------------------------------------- #
def cmd_selftest(args) -> int:
    import tempfile

    tmp = Path(tempfile.mkdtemp(prefix="lp_sel_"))
    ok = True

    def check(name: str, cond: bool, detail: str = "") -> None:
        nonlocal ok
        ok = ok and cond
        print(f"[{'OK' if cond else 'FAIL'}]  {name}{('  ' + detail) if detail else ''}")

    truth = {
        "token": "abc123DEF456ghi789JKL",
        "uid": "10086",
        "student_num": "20210001",
        "card_id": "20210001",
        "school_id": 12,
        "term_id": 2026,
        "course_id": 3,
        "class_id": 4,
    }

    # 1) 明文 JSON
    plain = json.dumps({"code": 1, "data": {"user": truth}})
    c = LS.walk(json.loads(plain))
    check("明文 JSON", LS.merge(c).get("token") == truth["token"])

    # 2) 加密 blob（模拟 send 的请求体）
    import lp_client as C

    blob = C.aes_encrypt(json.dumps(truth, ensure_ascii=False))
    c = LS.from_blob("data=" + blob)
    check("加密 blob", LS.merge(c).get("student_num") == truth["student_num"])

    # 3) 键值对文本（SharedPreferences XML 风格）
    xml = '<string name="token">%s</string><string name="school_id">12</string>' % truth["token"]
    c = LS.scan_text(xml)
    check("键值文本", LS.merge(c).get("token") == truth["token"])

    # 4) HAR
    har = {
        "log": {
            "entries": [
                {
                    "request": {
                        "url": "https://api3.lptiyu.com/v3/api.php/WpLogin/UserInfo",
                        "postData": {"text": "ostype=5&data=" + blob},
                    },
                    "response": {"content": {"text": json.dumps({"status": 1})}},
                }
            ]
        }
    }
    hp = tmp / "c.har"
    hp.write_text(json.dumps(har), encoding="utf-8")
    c = LS.from_har(str(hp))
    check("HAR 请求体", LS.merge(c).get("uid") == truth["uid"])

    # 5) 目录扫描（含二进制 MMKV 形态）
    d = tmp / "dump"
    d.mkdir()
    (d / "sp.xml").write_text(xml, encoding="utf-8")
    (d / "mmkv.bin").write_bytes(b"\x00\x01" + b'{"token":"%s","uid":"%s"}' % (truth["token"].encode(), b"10086") + b"\xff")
    c = LS.from_paths([str(d)])
    merged = LS.merge(c)
    check("目录扫描", merged.get("token") == truth["token"], f"{LS.score(merged)} 字段")

    # 6) 落盘 + merge 保留原字段
    sp = tmp / "session.json"
    sp.write_text(json.dumps({"run_zone_id": 7}), encoding="utf-8")
    out = LS.write_session(merged, str(sp))
    check("session.json 合并", out.get("run_zone_id") == 7 and out.get("token") == truth["token"])

    # 7) 无效输入不误报
    check("空输入不误报", not LS.from_blob("hello world"))
    print()
    print("结论:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="步道乐跑 会话抽取")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p):
        p.add_argument("--out", default="session.json")
        p.add_argument("--merge", action="store_true", help="保留已有 session.json 的字段")

    p = sub.add_parser("blob")
    p.add_argument("--b64", default="")
    p.add_argument("--file", default="")
    common(p)
    p.set_defaults(func=cmd_blob)

    p = sub.add_parser("har")
    p.add_argument("--file", required=True)
    common(p)
    p.set_defaults(func=cmd_har)

    p = sub.add_parser("local")
    p.add_argument("--path", nargs="+", required=True)
    common(p)
    p.set_defaults(func=cmd_local)

    p = sub.add_parser("scan")
    p.add_argument("--serial", default="")
    p.add_argument("--pkg", nargs="*", default=None)
    p.add_argument("--limit", type=int, default=40)
    common(p)
    p.set_defaults(func=cmd_scan)

    p = sub.add_parser("hook")
    p.add_argument("--serial", default="")
    p.add_argument("--pull", action="store_true")
    common(p)
    p.set_defaults(func=cmd_hook)

    p = sub.add_parser("selftest")
    p.set_defaults(func=cmd_selftest)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())

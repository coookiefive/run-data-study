"""从 Android 模拟器（或真机）里自动获取步道乐跑 token，生成自己的 session.json。

主路线（MMKV 直读，推荐）：
    在模拟器里登录你自己的微信 → 打开一次「步道乐跑」小程序 →
    本脚本用 adb 拉取微信的 AppBrandMMKVStorage*，按 uid 过滤候选 token，
    逐个调 user_info 验活，把有效那个连同字段写回 session.json。

用法：
    python get_token.py                       # 自动找 adb/设备，MMKV 路线
    python get_token.py --uid 123456 --out session.json
    python get_token.py --list-devices        # 只看有哪些设备
    python get_token.py --adb D:\\MuMuPlayer\\nx_main\\adb.exe
    python get_token.py --serial 127.0.0.1:16384
    python get_token.py --method frida        # 备选：hook 写入落盘
    python get_token.py --method mitm         # 兜底：mitmproxy 抓包

依赖：标准库 + cryptography（验活用）。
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
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")  # noqa: SLF001
    except Exception:  # noqa: BLE001
        pass

import lp_client as L  # noqa: E402

MMKV_DIR = "/data/data/com.tencent.mm/files/mmkv"
TOKEN_RE = re.compile(r'"(?:access_)?token"\s*:\s*"([0-9A-Fa-f]{24,40})"')
EMU_PORTS = (16384, 7555, 5555, 62001, 5554)

# 常见 adb 位置（MuMu / LDPlayer / 夜神 / 官方 SDK），可用环境变量 ADB 覆盖
ADB_CANDIDATES = (
    r"C:\android-sdk\platform-tools\adb.exe",
    r"D:\MuMuPlayer\nx_main\adb.exe",
    r"D:\MuMuPlayer\nx_device\15.0\shell\adb.exe",
    r"C:\Program Files\Netease\MuMuPlayer-12.0\shell\adb.exe",
    r"C:\Program Files\Netease\MuMuPlayer-15.0\shell\adb.exe",
    r"C:\Program Files\Netease\MuMuPlayer-12.0\nx_main\adb.exe",
    r"C:\LDPlayer\LDPlayer9\adb.exe",
    r"D:\LDPlayer\LDPlayer9\adb.exe",
    r"C:\Program Files\Nox\bin\nox_adb.exe",
)

FIELDS = (
    ("uid", r'"uid"\s*:\s*"?(\d{3,12})"?'),
    ("student_num", r'"student_num"\s*:\s*"?(\w{4,24})"?'),
    ("card_id", r'"card_id"\s*:\s*"?(\w{4,24})"?'),
    ("school_id", r'"school_id"\s*:\s*"?(\d{1,6})"?'),
    ("term_id", r'"term_id"\s*:\s*"?(\d{1,8})"?'),
    ("course_id", r'"course_id"\s*:\s*"?(\d{1,8})"?'),
    ("class_id", r'"class_id"\s*:\s*"?(\d{1,8})"?'),
    ("run_zone_id", r'"run_zone_id"\s*:\s*"?(\d{1,8})"?'),
    ("run_zone_name", r'"run_zone_name"\s*:\s*"([^"]{1,40})"'),
)


def out(msg: str = "") -> None:
    print(msg, flush=True)


# --------------------------------------------------------------------------- #
# adb 发现
# --------------------------------------------------------------------------- #
def find_adb(explicit: str = "") -> str:
    if explicit:
        return explicit
    for cand in (os.environ.get("ADB"), shutil.which("adb")):
        if cand and (Path(cand).exists() or shutil.which(cand)):
            return cand
    for cand in ADB_CANDIDATES:
        if Path(cand).exists():
            return cand
    raise SystemExit(
        "找不到 adb：请安装 Android platform-tools 或模拟器自带 adb，"
        "然后用 --adb 或环境变量 ADB 指定"
    )


def run(cmd: list[str], timeout: int = 30) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, errors="replace")
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except FileNotFoundError:
        return 127, "not found"
    except subprocess.TimeoutExpired:
        return 124, "timeout"


def list_devices(adb: str) -> list[str]:
    _, out_text = run([adb, "devices"])
    serials = []
    for line in out_text.splitlines():
        line = line.strip()
        if not line or line.startswith("List of"):
            continue
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            serials.append(parts[0])
    return serials


def ensure_device(adb: str, serial: str = "", log=out) -> str:
    """返回一个在线设备 serial；没有则尝试连接常见模拟器端口。"""
    if serial:
        return serial
    env = os.environ.get("LP_SERIAL", "").strip()
    if env:
        return env
    devs = list_devices(adb)
    if devs:
        return devs[0]
    # 没有在线设备：尝试常见模拟器 adb 端口
    for port in EMU_PORTS:
        target = f"127.0.0.1:{port}"
        rc, _ = run([adb, "connect", target], timeout=10)
        if rc == 0:
            time.sleep(0.3)
            devs = list_devices(adb)
            if target in devs:
                log(f"[adb] 已连接模拟器 {target}")
                return target
    raise SystemExit(
        "没有在线设备：请先启动模拟器并开启 USB 调试/adb，"
        "或用 --serial 指定（MuMu 常见 127.0.0.1:16384）"
    )


# --------------------------------------------------------------------------- #
# MMKV 读取与解析
# --------------------------------------------------------------------------- #
def parse_mmkv_text(text: str) -> dict[str, dict]:
    """返回 {token: {uid, student_num, ...}}，同一 token 只留字段最全的一份。"""
    cands: dict[str, dict] = {}
    for m in TOKEN_RE.finditer(text):
        w = text[max(0, m.start() - 700): m.end() + 700]
        rec = {"token": m.group(1)}
        for k, pat in FIELDS:
            mm = re.search(pat, w)
            if mm:
                rec[k] = mm.group(1)
        old = cands.get(rec["token"])
        if old is None or len(rec) > len(old):
            cands[rec["token"]] = rec
    return cands


def read_mmkv_via_adb(adb: str, serial: str, log=out) -> str:
    """adb root → 拉取全部 AppBrandMMKVStorage*，返回拼接后的 latin-1 文本。"""
    base = [adb, "-s", serial]
    run(base + ["root"])
    time.sleep(0.5)
    _, who = run(base + ["shell", "id"])
    rooted = "uid=0" in who
    if rooted:
        wrapper = lambda c: c  # noqa: E731
        log("[adb] 已是 root")
    else:
        wrapper = lambda c: f"su -c '{c}'"  # noqa: E731
        log("[adb] 非 root，尝试 su")

    rc, listing = run(base + ["shell", wrapper(f"ls {MMKV_DIR}")])
    names = [
        x.strip() for x in listing.splitlines()
        if x.strip().startswith("AppBrandMMKVStorage") and not x.strip().endswith(".crc")
    ]
    if not names:
        raise SystemExit(
            f"设备 {serial} 上没找到 AppBrandMMKVStorage*（目录 {MMKV_DIR}）。\n"
            "  · 请确认已在该模拟器的微信里登录「步道乐跑」小程序并打开一次乐跑页\n"
            "  · 若提示 Permission denied：模拟器需开启 root（MuMu 设置 → 其他 → 开启 root）"
        )
    log(f"[adb] 找到 {len(names)} 个 MMKV 文件")

    tmp = Path(tempfile.mkdtemp(prefix="lp_token_"))
    chunks: list[str] = []
    for n in names:
        remote = f"{MMKV_DIR}/{n}"
        dst = tmp / f"{n}.bin"
        run(base + ["shell", wrapper(f"cp {remote} /sdcard/{n}.bin")])
        rc, _ = run(base + ["pull", f"/sdcard/{n}.bin", str(dst)], timeout=60)
        if rc == 0 and dst.exists() and dst.stat().st_size >= 100:
            chunks.append(dst.read_bytes().decode("latin-1"))
    if not chunks:
        raise SystemExit("[FAIL] 没拉到有效的 MMKV 内容（root 权限不足或文件为空）")
    return "\n".join(chunks)


def mmkv_collect(adb: str, serial: str, uid: str, log=out) -> list[dict]:
    text = read_mmkv_via_adb(adb, serial, log)
    cands = list(parse_mmkv_text(text).values())
    log(f"[mmkv] 候选 token {len(cands)} 个")
    if uid:
        cands = [c for c in cands if str(c.get("uid")) == str(uid)]
        log(f"[mmkv] 按 uid={uid} 过滤后 {len(cands)} 个")
    if not cands:
        raise SystemExit(
            "[FAIL] 没有匹配的 token。请确认：\n"
            "  · 小程序已登录，且打开过乐跑页；\n"
            "  · --uid 是该账号的 uid（多账号时必填）；\n"
            "  · 或 token 已过期，重新在小程序里点开一次。"
        )
    return cands


# --------------------------------------------------------------------------- #
# 验活
# --------------------------------------------------------------------------- #
def verify_candidates(cands: list[dict], base: dict | None = None, log=out) -> tuple[str, dict] | None:
    """逐个候选调 user_info 验活；返回第一个有效的 (token, 字段)。"""
    base = dict(base or {})
    seen: set[str] = set()
    for rec in sorted(cands, key=lambda r: -len(r)):
        tok = rec["token"]
        if tok in seen:
            continue
        seen.add(tok)
        probe = dict(base)
        probe.update({k: v for k, v in rec.items() if v not in (None, "")})
        probe["token"] = tok
        try:
            s = L.UserSession(**{k: v for k, v in probe.items() if k in L.UserSession.__dataclass_fields__})
        except TypeError:
            continue
        ok, d = L.LpClient(s, verbose=False).user_info()
        if ok:
            log(f"[verify] OK   {tok[:8]}…  uid={probe.get('uid', '')}")
            return tok, rec
        log(f"[verify] FAIL {tok[:8]}…  {str(d)[:60]}")
    return None


# --------------------------------------------------------------------------- #
# 其他路线
# --------------------------------------------------------------------------- #
def frida_collect(adb: str, serial: str, log=out) -> list[dict]:
    """备选：依赖 hooks/session_hook.js 落盘到 /data/local/tmp/lp_session.jsonl。"""
    remote = "/data/local/tmp/lp_session.jsonl"
    tmp = Path(tempfile.mkdtemp(prefix="lp_frida_"))
    dst = tmp / "lp_session.jsonl"
    rc, raw = run([adb, "-s", serial, "exec-out", f"cat {remote}"], timeout=30)
    if rc != 0 or not raw:
        raise SystemExit(
            "[FAIL] 没找到 frida 落盘文件。请先：\n"
            "  1) 把 frida-server 推到模拟器并启动；\n"
            "  2) frida -U -f com.tencent.mm -l hooks/session_hook.js；\n"
            "  3) 在微信里打开一次乐跑小程序，再重跑本命令。"
        )
    dst.write_text(raw, encoding="utf-8", errors="ignore")
    cands: dict[str, dict] = {}
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        tok = obj.get("token")
        if tok and TOKEN_RE.fullmatch(f'"{tok}"'):
            rec = {k: v for k, v in obj.items() if k in dict(FIELDS) or k == "token"}
            if len(rec) > len(cands.get(tok, {})):
                cands[tok] = rec
    log(f"[frida] 候选 token {len(cands)} 个")
    if not cands:
        raise SystemExit("[FAIL] 落盘文件里没有 token")
    return list(cands.values())


def mitm_collect(session_path: str, log=out) -> bool:
    """兜底：复用 lp_refresh（需要 mitmproxy + 系统证书 + 代理）。"""
    try:
        import lp_refresh
    except Exception as exc:  # noqa: BLE001
        raise SystemExit(f"[FAIL] 无法加载 lp_refresh：{exc}") from exc
    log("[mitm] 将启动 mitmproxy 并在模拟器里设置代理，请在小程序里点开一次乐跑页 …")
    ok = lp_refresh.refresh(session_path, log=log)
    if not ok:
        raise SystemExit("[FAIL] mitm 未抓到新 token（代理/证书/小程序校验问题）")
    return True


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="从模拟器/真机自动获取步道乐跑 token")
    ap.add_argument("--adb", default="", help="adb 可执行文件路径（默认自动找）")
    ap.add_argument("--serial", default="", help="设备 serial（默认自动选第一个在线设备）")
    ap.add_argument("--uid", default="", help="只接受该 uid 的 token（默认读 --out 里已有的 uid）")
    ap.add_argument("--out", default="session.json", help="输出 session 文件")
    ap.add_argument("--method", default="mmkv", choices=("mmkv", "frida", "mitm"))
    ap.add_argument("--list-devices", action="store_true")
    ap.add_argument("--verify", action="store_true", default=True, help="逐个调 user_info 验活（默认开）")
    ap.add_argument("--no-verify", dest="verify", action="store_false")
    args = ap.parse_args(argv)

    out_path = Path(args.out)
    base: dict = {}
    if out_path.exists():
        try:
            base = json.loads(out_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            base = {}

    uid = args.uid or str(base.get("uid") or "")
    adb = find_adb(args.adb)

    if args.list_devices:
        devs = list_devices(adb)
        out(f"adb: {adb}")
        if devs:
            for d in devs:
                out(f"  {d}")
        else:
            out("  (没有在线设备；常见模拟器端口：" + ", ".join(f"127.0.0.1:{p}" for p in EMU_PORTS) + ")")
        return 0

    if args.method == "mitm":
        ok = mitm_collect(str(out_path))
        if not ok:
            return 2
        # refresh 已写 session；做一次验活
        try:
            s = L.UserSession.load(str(out_path))
        except SystemExit as exc:
            out(f"[FAIL] {exc}")
            return 2
        ok, d = L.LpClient(s, verbose=False).user_info()
        out(f"[verify] {'OK' if ok else 'FAIL'}  {str(d)[:80]}")
        return 0 if ok else 2

    serial = ensure_device(adb, args.serial)
    out(f"设备 {serial}")

    if args.method == "mmkv":
        cands = mmkv_collect(adb, serial, uid)
    else:
        cands = frida_collect(adb, serial)

    if not args.verify:
        tok = cands[0]["token"]
        rec = cands[0]
    else:
        res = verify_candidates(cands, base)
        if not res:
            out("[FAIL] 所有候选 token 都验活失败：请在小程序里重新登录一次，再重跑本脚本")
            return 2
        tok, rec = res

    merged = dict(base)
    merged.update({k: v for k, v in rec.items() if v not in (None, "")})
    merged["token"] = tok
    if merged.get("student_num"):
        merged.setdefault("card_id", merged["student_num"])
    out_path.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
    out(f"[OK] 已写入 {out_path}：token {tok[:8]}…  uid={merged.get('uid', '')}  学号={merged.get('student_num', '')}")
    out("下一步：python submit.py probe --session " + str(out_path))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

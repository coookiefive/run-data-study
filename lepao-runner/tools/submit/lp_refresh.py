"""token 自动重抓：把「模拟器开着小程序 → 抓包 → 写 session.json」串成一段可调用的流程。

    python lp_refresh.py --session session.json

做四件事：
  1. adb root + 确认设备在线
  2. 确保 mitmproxy CA 已装进系统证书（bind mount 到 /system/etc/security/cacerts）
  3. 起 mitmdump + 给设备设代理
  4. 等 session.json 被更新（你在小程序里点一下），然后撤代理、收工
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

PKG_DEVICE_HINT = ("MuMu", "127.0.0.1", "emulator")
CONF_DIR = Path(os.environ.get("LP_MITM_CONFDIR") or (Path.home() / ".lepao" / "mitm"))
CA_PEM = CONF_DIR / "mitmproxy-ca-cert.pem"
PROXY_PORT = int(os.environ.get("LP_PROXY_PORT", "8888"))
HOST_GW = os.environ.get("LP_HOST_GW", "10.0.2.2")


def adb_path() -> str:
    cand = os.environ.get("ADB") or shutil.which("adb")
    if cand:
        return cand
    for p in (
        r"C:\android-sdk\platform-tools\adb.exe",
        r"D:\MuMuPlayer\nx_main\adb.exe",
        r"D:\MuMuPlayer\nx_device\15.0\shell\adb.exe",
        r"C:\Program Files\Netease\MuMuPlayer-12.0\shell\adb.exe",
        r"C:\LDPlayer\LDPlayer9\adb.exe",
    ):
        if Path(p).exists():
            return p
    raise SystemExit("找不到 adb：设环境变量 ADB")


def run(cmd: list[str], timeout: int = 60) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, errors="replace")
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except FileNotFoundError:
        return 127, "not found"
    except subprocess.TimeoutExpired:
        return 124, "timeout"


def pick_serial(adb: str) -> str:
    if os.environ.get("LP_SERIAL"):
        return os.environ["LP_SERIAL"]
    _, out = run([adb, "devices"])
    for line in out.splitlines():
        line = line.strip()
        if not line or line.startswith("List of"):
            continue
        name, _, state = line.partition("\t")
        if state.strip() == "device":
            return name.strip()
    raise SystemExit("没有在线设备")


def sh(adb: str, serial: str, cmd: str, timeout: int = 60) -> tuple[int, str]:
    return run([adb, "-s", serial, "shell", cmd], timeout=timeout)


def ensure_ca(adb: str, serial: str, log=print) -> None:
    """把 mitm CA 塞进系统证书目录（/system 只读，用 bind mount）。"""
    if not CA_PEM.exists():
        log("[refresh] 生成 CA …")
        CONF_DIR.mkdir(parents=True, exist_ok=True)
        subprocess.Popen(
            [sys.executable, "-m", "mitmproxy.tools.dump", "-q",
             "--listen-port", str(PROXY_PORT + 1), "--set", f"confdir={CONF_DIR}"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        for _ in range(30):
            time.sleep(0.5)
            if CA_PEM.exists():
                break
        subprocess.run(["taskkill", "/F", "/IM", "python.exe", "/FI", "WINDOWTITLE eq *mitm*"],
                       capture_output=True)

    from cryptography import x509
    import hashlib

    cert = x509.load_pem_x509_certificate(CA_PEM.read_bytes())
    h = "%08x" % int.from_bytes(hashlib.md5(cert.subject.public_bytes()).digest()[:4], "little")

    _, out = sh(adb, serial, "ls /system/etc/security/cacerts | grep -c . ")
    _, mounted = sh(adb, serial, f"ls /system/etc/security/cacerts/{h}.0 2>/dev/null")
    if h in mounted:
        log(f"[refresh] CA 已在（{h}.0，共 {out.strip()} 张）")
        return

    run([adb, "-s", serial, "push", str(CA_PEM), "/data/local/tmp/lpca.cer"])
    cmd = (
        "mkdir -p /data/local/tmp/cacerts; "
        "cp /system/etc/security/cacerts/* /data/local/tmp/cacerts/ 2>/dev/null; "
        f"cp /data/local/tmp/lpca.cer /data/local/tmp/cacerts/{h}.0; "
        f"chmod 644 /data/local/tmp/cacerts/{h}.0; "
        "mount -o bind /data/local/tmp/cacerts /system/etc/security/cacerts"
    )
    sh(adb, serial, cmd)
    _, chk = sh(adb, serial, "ls /system/etc/security/cacerts | wc -l")
    log(f"[refresh] CA 已挂载（{h}.0），证书数 {chk.strip()}")


def refresh(session: str, serial: str | None = None, timeout: int = 180, log=print) -> bool:
    adb = adb_path()
    serial = serial or pick_serial(adb)
    log(f"[refresh] 设备 {serial}")

    run([adb, "-s", serial, "root"])
    time.sleep(2)
    rc, out = sh(adb, serial, "id")
    if "uid=0" not in out:
        log("[refresh] adb 不是 root，抓包仍可继续（只是装不了 CA）")

    try:
        ensure_ca(adb, serial, log)
    except Exception as exc:  # noqa: BLE001
        log(f"[refresh] CA 安装失败：{exc}")

    script = str(HERE / "mitm_lp.py")
    proc = subprocess.Popen(
        [sys.executable, "-m", "mitmproxy.tools.dump", "-q", "-s", script,
         "--listen-port", str(PROXY_PORT), "--set", f"confdir={CONF_DIR}"],
        env={**os.environ, "LP_SESSION_OUT": str(Path(session).resolve())},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    time.sleep(3)
    sh(adb, serial, f"settings put global http_proxy {HOST_GW}:{PROXY_PORT}")
    log(f"[refresh] 代理已设 {HOST_GW}:{PROXY_PORT}，请在小程序里点开一次「乐跑」页")

    p = Path(session)
    before = p.stat().st_mtime if p.exists() else 0
    ok = False
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(2)
        if p.exists() and p.stat().st_mtime > before:
            ok = True
            break

    sh(adb, serial, "settings put global http_proxy :0")
    proc.terminate()
    log("[refresh] 代理已撤销，抓包进程已停")
    log("[refresh] 拿到新 token" if ok else f"[refresh] {timeout}s 内没抓到，token 未更新")
    return ok


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description="重抓 token")
    ap.add_argument("--session", default="session.json")
    ap.add_argument("--serial", default="")
    ap.add_argument("--timeout", type=int, default=180)
    args = ap.parse_args(argv)
    return 0 if refresh(args.session, args.serial or None, args.timeout) else 2


if __name__ == "__main__":
    raise SystemExit(main())

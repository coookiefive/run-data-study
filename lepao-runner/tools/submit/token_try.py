"""从手机 MMKV 的所有候选 token 里逐个验证，挑出仍有效的那一个。"""
import json, os, re, subprocess, sys, tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import lp_client
import lp_session as LS

ADB = r"C:\android-sdk\platform-tools\adb.exe"
SERIAL = os.environ.get("LP_SERIAL") or ""
UID = os.environ.get("LP_UID") or ""
TOKEN_RE = re.compile(r'"(?:access_)?token"\s*:\s*"([0-9A-Fa-f]{24,40})"')
DIR = "/data/data/com.tencent.mm/files/mmkv"

def sh(cmd):
    p = subprocess.run(cmd, capture_output=True, text=True, errors="replace")
    return p.returncode, (p.stdout or "") + (p.stderr or "")

_, out = sh([ADB, "-s", SERIAL, "shell", f"su -c 'ls {DIR}'"])
names = [x.strip() for x in out.splitlines() if "AppBrandMMKVStorage" in x]
tmp = Path(tempfile.mkdtemp(prefix="lp_mmkv2_"))
cands = []
for n in names:
    sh([ADB, "-s", SERIAL, "shell", f"su -c 'cp {DIR}/{n} /sdcard/{n}.bin'"])
    sh([ADB, "-s", SERIAL, "pull", f"/sdcard/{n}.bin", str(tmp / n)])
    f = tmp / n
    if not f.exists() or f.stat().st_size < 100:
        continue
    text = f.read_bytes().decode("latin-1")
    for m in TOKEN_RE.finditer(text):
        w = text[max(0, m.start() - 600): m.end() + 600]
        rec = {"token": m.group(1)}
        for k, pat in (("uid", r'"uid"\s*:\s*"?(\d{3,12})"?'),
                       ("student_num", r'"student_num"\s*:\s*"?(\w{4,24})"?'),
                       ("school_id", r'"school_id"\s*:\s*"?(\d{1,6})"?'),
                       ("term_id", r'"term_id"\s*:\s*"?(\d{1,6})"?'),
                       ("run_zone_id", r'"run_zone_id"\s*:\s*"?(\d{1,6})"?')):
            mm = re.search(pat, w)
            if mm:
                rec[k] = mm.group(1)
        if rec.get("uid") == UID:
            cands.append(rec)

# 去重
seen = {}
for c in cands:
    seen.setdefault(c["token"], c)
print("候选:", len(seen))
cur = json.loads(Path("session.json").read_text(encoding="utf-8"))
for tok, c in seen.items():
    s = lp_client.UserSession.load("session.json")
    s.token = tok
    ok, data = lp_client.LpClient(s, verbose=False).user_info()
    print(("OK  " if ok else "FAIL"), tok[:8], str(data)[:60])
    if ok:
        cur.update({k: v for k, v in c.items() if k in cur and v not in (None, "")})
        cur["token"] = tok
        Path("session.json").write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
        print("已写回有效 token", tok[:8])
        break

"""预制成绩提交器 CLI。

    python submit.py selftest                     # 本地自检（加密/签名/结构）
    python submit.py probe     --session s.json   # V0：只读探测（不写任何数据）
    python submit.py gen       --distance 2 ...   # 生成 prefab.json（也可直接跑 lp_gen.py）
    python submit.py send      --session s.json --prefab runs/prefab.json [--dry-run]

send 的四步：getOssSts → OSS 上传轨迹 → stopRunV278 → gyroscope。
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")  # noqa: SLF001
    except Exception:  # noqa: BLE001
        pass

from lp_client import (  # noqa: E402
    AES_IV,
    AES_KEY,
    SALT,
    LpClient,
    OssUploader,
    UserSession,
    aes_decrypt,
    aes_encrypt,
    js_number,
    js_value,
    sign_md5,
)


# --------------------------------------------------------------------------- #
def _ok(msg: str) -> None:
    print(f"[OK]   {msg}", flush=True)


def _warn(msg: str) -> None:
    print(f"[WARN] {msg}", flush=True)


def _fail(msg: str) -> None:
    print(f"[FAIL] {msg}", flush=True)


def precheck(prefab: dict) -> list[str]:
    """提交前的自洽检查：任何一条不过就不应该出网。"""
    problems: list[str] = []
    b = prefab.get("body") or {}
    r = prefab.get("report") or {}
    interval = 60
    try:
        step_info = json.loads(b.get("step_info") or "{}")
        interval = int(step_info.get("interval", 60))
        bins = step_info.get("list") or []
    except json.JSONDecodeError:
        problems.append("step_info 不是合法 JSON")
        bins = []
    used = int(b.get("used_time") or 0)
    if used <= 0:
        problems.append("used_time <= 0")
    span = int(b.get("end_time") or 0) - int(b.get("start_time") or 0)
    if used and abs(span - used) > 30:
        problems.append(f"end_time-start_time 与 used_time 相差 {abs(span - used)}s")
    if interval > 0 and used:
        expect = math.ceil(used / interval)
        if len(bins) != expect:
            problems.append(f"步数桶 {len(bins)} 个，期望 {expect} 个")
    if sum(bins) != int(b.get("step_num") or 0):
        problems.append("step_num != sum(step_info.list)")
    if float(b.get("distance") or 0) <= 0.2:
        problems.append("distance <= 0.2 km（会被判距离过短）")
    if not prefab.get("file_points"):
        problems.append("file_points 为空")
    if not prefab.get("gyr"):
        _warn("gyr 为空（不带陀螺文件提交）")
    if float(b.get("distance") or 0) <= 0.2:
        _warn("distance 过小，服务端会判距离过短、不保存")
    if r:
        stride = float(r.get("stride_m") or 0)
        cad = float(r.get("cadence_avg") or 0)
        if cad < 140:
            problems.append(f"步频 {cad} 偏低（真人 150~180）")
        if not (0.55 <= stride <= 1.35):
            problems.append(f"步幅 {stride} m 越界（0.55~1.35）")
    return problems


def cmd_selftest(args) -> int:
    print("== crypto ==")
    src = '{"hello":"步道乐跑","n":[1,2.5]}'
    back = aes_decrypt(aes_encrypt(src))
    (_ok if back == src else _fail)(f"AES 往返 {back[:40]}…")
    (_ok if len(aes_encrypt(src)) % 4 == 0 else _fail)("AES 输出 base64")

    print("== sign ==")
    params = {"b": 2, "a": 1, "s": "x", "arr": [1, 2], "obj": {"k": 1}, "t": 1.5}
    expect_core = "a1arr1,2b2obj[object Object]sx" + "t1.5"
    got_core = "".join(f"{k}{js_value(params[k])}" for k in sorted(params))
    (_ok if got_core == expect_core else _fail)(f"JS 序列化 {got_core}")
    sig = sign_md5(params)
    import hashlib

    want = hashlib.md5((expect_core + SALT).encode()).hexdigest()
    (_ok if sig == want and sig == sig.lower() else _fail)(f"sign {sig}")
    (_ok if js_number(1765000000.0) == "1765000000" and js_number(1.20) == "1.2" else _fail)("JS 数字格式化")

    print("== 常量 ==")
    (_ok if (len(AES_KEY), len(AES_IV), len(SALT)) == (16, 16, 12) else _fail)(
        f"key/iv/salt 长度 {len(AES_KEY)}/{len(AES_IV)}/{len(SALT)}"
    )

    print("== 生成器 ==")
    sys.path.insert(0, str(HERE))
    import lp_gen

    prefab = lp_gen.build(
        lp_gen.default_track((23.047, 113.403), 220, 120, 15),
        distance_km=2.0,
        speed_kmh=8.0,
        start_epoch=1765000000,
    )
    probs = precheck(prefab)
    if probs:
        for p in probs:
            _fail(p)
    else:
        _ok("prefab 自洽检查通过")
    r = prefab["report"]
    print(
        f"       {r['distance_km']}km / {r['used_time_s']}s / {r['step_num']}步 / "
        f"步频{r['cadence_avg']} / 步幅{r['stride_m']}m / 桶{len(r['bins'])} / 配速{r['avg_pace']}"
    )
    return 0


def cmd_probe(args) -> int:
    sess = UserSession.load(args.session)
    cli = LpClient(sess)
    out = {}

    ok, data = cli.server_time()
    print(f"服务器时间: {'OK' if ok else 'ERR'} {json.dumps(data, ensure_ascii=False)[:200]}")
    out["timestamp"] = data
    if ok and isinstance(data, dict):
        skew = abs(float(data.get("timestamp") or 0) - time.time())
        (_ok if skew < 60 else _warn)(f"本机与服务器偏差 {skew:.0f}s")

    ok, data = cli.user_info()
    print(f"UserInfo:   {'OK' if ok else 'ERR'} {json.dumps(data, ensure_ascii=False)[:300]}")
    out["user"] = data

    ok, data = cli.before_run()
    print(f"beforeRun:  {'OK' if ok else 'ERR'} {json.dumps(data, ensure_ascii=False)[:600]}")
    out["before_run"] = data

    ok, data = cli.oss_sts()
    print(f"ossSts:     {'OK' if ok else 'ERR'} {json.dumps(data, ensure_ascii=False)[:300]}")
    out["sts"] = data

    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"已写入 {args.out}")
    return 0


def cmd_send(args) -> int:
    sess = UserSession.load(args.session)
    prefab = json.loads(Path(args.prefab).read_text(encoding="utf-8"))
    body = dict(prefab["body"])

    problems = precheck(prefab)
    for p in problems:
        _warn("预检: " + p)
    if problems and not args.force:
        _fail("预检未通过，已中止（--force 可强行提交）")
        return 2

    end_time = int(body.get("end_time") or 0)
    delay = time.time() - end_time
    if delay < 30:
        _warn(f"end_time 距今仅 {delay:.0f}s，建议 ≥30s（看起来像刚跑完）")
    if delay > 6 * 3600:
        _warn(f"end_time 距今 {delay/3600:.1f}h，延迟过长引人注意")

    cli = LpClient(sess)
    if args.session_start and not args.dry_run:
        ok, data = cli.before_run()
        _ok(f"beforeRunV260（伪会话开始）{'OK' if ok else 'ERR'}")

    if args.dry_run:
        sts = {"bucket": "dryrun-bucket", "AccessKeyId": "x", "AccessKeySecret": "y", "SecurityToken": "z"}
        _ok("[dry-run] 跳过 getOssSts，使用占位凭证")
    else:
        ok, sts = cli.oss_sts()
        if not ok:
            _fail(f"getOssSts 失败: {sts}")
            return 3
        _ok(f"OSS STS 就绪 bucket={sts.get('bucket')}")

    payload = aes_encrypt(json.dumps(prefab["file_points"], ensure_ascii=False, separators=(",", ":")))
    up = OssUploader(sts)
    if args.dry_run:
        _ok(f"[dry-run] 轨迹文件 {len(payload)} B，将上传至 Public/Upload/file/run_record/…")
        key = "Public/Upload/file/run_record/000/0000-00-00/0-0.txt"
    else:
        key = up.put(payload.encode(), "Public/Upload/file/run_record", "txt")
        _ok(f"轨迹已上传 {key}")

    body["record_file"] = key.split("Public/Upload/file/")[1]
    _ok(f"record_file = {body['record_file']}")

    if args.dry_run:
        dump = HERE / "last_body.json"
        dump.write_text(json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8")
        _ok(f"[dry-run] 提交体已写入 {dump}，未发送")
        return 0

    ok, data = cli.stop_run(body) if int(body.get("type") or 1) == 1 else cli.stop_free_run(body)
    print(f"stopRun 应答: {'OK' if ok else 'ERR'} {json.dumps(data, ensure_ascii=False)[:400] if not isinstance(data, str) else data}")

    record_id = None
    if ok and isinstance(data, dict):
        record_id = data.get("record_id") or data.get("id")
    elif isinstance(data, str) and data == "has":
        _warn("服务端判定记录已存在")

    if record_id and not args.no_gyro:
        gkey = up.put(prefab["gyr"].encode(), "Public/Upload/file/run_gyroscope", "txt")
        ok2, data2 = cli.gyroscope(record_id, gkey)
        _ok(f"gyroscope 补传 {'OK' if ok2 else 'ERR'} record_id={record_id}")
    elif not record_id:
        _warn("未拿到 record_id，跳过陀螺补传")

    receipt = {
        "at": int(time.time()),
        "ok": bool(ok),
        "record_id": record_id,
        "response": data,
        "body": body,
        "report": prefab.get("report"),
    }
    out = Path(args.prefab).with_name("receipt.json")
    out.write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")
    _ok(f"回执已写入 {out}")
    return 0 if ok else 4


def cmd_gen(args) -> int:
    import lp_gen

    argv = []
    for k in ("vertices", "center", "size", "bearing", "distance", "speed", "start", "seed",
              "constraints", "model", "device_id", "out", "gyr_hz"):
        v = getattr(args, k, None)
        if v not in (None, ""):
            flag = "--" + k.replace("_", "-")
            argv += [flag, str(v)]
    return lp_gen.main(argv)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="步道乐跑 预制成绩提交器")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("selftest", help="本地自检")
    p.set_defaults(func=cmd_selftest)

    p = sub.add_parser("probe", help="只读探测（V0）")
    p.add_argument("--session", required=True)
    p.add_argument("--out", default="")
    p.set_defaults(func=cmd_probe)

    p = sub.add_parser("gen", help="生成 prefab.json")
    p.add_argument("--vertices", default="")
    p.add_argument("--center", default="23.0470,113.4030")
    p.add_argument("--size", default="220x120")
    p.add_argument("--bearing", type=float, default=15.0)
    p.add_argument("--distance", type=float, default=2.0)
    p.add_argument("--speed", type=float, default=8.0)
    p.add_argument("--start", default="")
    p.add_argument("--seed", type=int, default=20261205)
    p.add_argument("--constraints", default="")
    p.add_argument("--model", default="Pixel 7")
    p.add_argument("--device_id", default="1")
    p.add_argument("--out", default="runs/prefab.json")
    p.add_argument("--gyr_hz", type=int, default=50)
    p.set_defaults(func=cmd_gen)

    p = sub.add_parser("send", help="提交 prefab")
    p.add_argument("--session", required=True)
    p.add_argument("--prefab", required=True)
    p.add_argument("--dry-run", action="store_true", help="不上传不提交，只生成提交体")
    p.add_argument("--force", action="store_true", help="预检不过也提交")
    p.add_argument("--session-start", action="store_true", help="提交前先调 beforeRunV260")
    p.add_argument("--no-gyro", action="store_true", help="跳过陀螺补传")
    p.set_defaults(func=cmd_send)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())

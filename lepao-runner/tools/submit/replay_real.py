"""用真机跑出来的轨迹数据做对照重放。

数据来源：手机 MMKV 里的小程序运行态（points 元组 + clocks.query_data）。
只把时间整体平移到今天，轨迹形状、采样、时间戳格式全部保持真机原样，
用来判断“打卡点异常”到底是我们生成的数据问题，还是服务端的别的判定。
"""
from __future__ import annotations

import json
import math
import sys
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import submit as S  # noqa: E402
from lp_client import LpClient, UserSession  # noqa: E402

SRC_CANDIDATES = ["runs/wxmmkv/AppBrandMMKVStorage3809334488.rec7.json"]
INTERVAL = 60


def pick_source() -> Path:
    best = None
    for pat in SRC_CANDIDATES:
        p = HERE / pat
        if not p.exists():
            continue
        d = json.loads(p.read_text(encoding="utf-8"))
        pts = d.get("points") or []
        if len(pts) > 100:
            best = p
    if not best:
        raise SystemExit("找不到真机轨迹数据（runs/wxmmkv/*.rec*.json）")
    return best


def tuple_to_obj(t: list) -> dict:
    """真机 9 元组 → 上传用的对象（与 fullPoints 的映射一致，过滤空值）"""
    a, o, s, p, b, c, d, e, l = (list(t) + [None] * 9)[:9]
    item = {"a": a, "o": o, "s": s, "b": b, "c": c, "d": d}
    if p:
        item["p"] = p
    if l:
        item["l"] = l
    return {k: v for k, v in item.items() if v not in (None, "", 0)}


def main() -> int:
    src = pick_source()
    raw = json.loads(src.read_text(encoding="utf-8"))
    pts = raw["points"]
    clocks = raw.get("clocks") or []

    ts = [int(str(p[6]).split(" ")[0]) for p in pts]
    used = int(round((ts[-1] - ts[0]) / 1000))
    dist_km = round(float(raw.get("distance") or 0) / 1000.0, 2)
    print(f"源数据 {src.name}: {len(pts)} 点 / {used}s / {dist_km} km / clocks {len(clocks)}")

    sess = UserSession.load("session.json")
    cli = LpClient(sess, verbose=False)
    ok, _ = cli.before_run()
    if not ok:
        print("[FAIL] beforeRunV260 失败，token 可能过期")
        return 2
    t0 = int(time.time())
    shift_ms = t0 * 1000 - ts[0]
    shift_s = t0 - ts[0] // 1000
    print(f"开跑：{datetime.fromtimestamp(t0):%H:%M:%S}，{used//60} 分 {used%60} 秒后提交")

    file_points = []
    for i, p in enumerate(pts):
        o = tuple_to_obj(p)
        if "d" in o:
            ms = int(str(o["d"]).split(" ")[0]) + shift_ms
            tail = str(o["d"]).split(" ", 1)[1] if " " in str(o["d"]) else "0_0"
            o["d"] = f"{ms} {tail}"
        file_points.append(o)

    point_list = []
    for c in clocks:
        q = c.get("query_data") or {}
        if not q.get("point_id"):
            continue
        point_list.append(
            {
                "point_id": q.get("point_id"),
                "latitude": q.get("latitude"),
                "longitude": q.get("longitude"),
                "longtitude": q.get("longitude"),
                "time": int(q.get("time") or 0) + shift_s,
            }
        )
    point_list.sort(key=lambda x: x["time"])
    print(f"打卡点 {len(point_list)} 个：" + json.dumps(point_list, ensure_ascii=False)[:160])

    bins = [0] * max(1, math.ceil(used / INTERVAL))
    body = {
        "game_id": "7",
        "start_time": t0,
        "end_time": t0 + used,
        "distance": f"{dist_km:.2f}",
        "record_img": "",
        "log_data": json.dumps(point_list, ensure_ascii=False, separators=(",", ":")),
        "file_img": "",
        "is_running_area_valid": 1,
        "mobileDeviceId": 1,
        "mobileModel": sess.mobile_model,
        "mobileOsVersion": 1,
        "step_info": json.dumps({"interval": INTERVAL, "list": bins}, separators=(",", ":")),
        "step_num": 0,
        "used_time": used,
        "record_file": 1,
    }

    stamp = time.strftime("%Y%m%d-%H%M%S")
    out_dir = HERE / "runs" / f"replay-{stamp}"
    out_dir.mkdir(parents=True, exist_ok=True)
    prefab = {"body": body, "file_points": file_points, "gyr": "", "report": {}}
    prefab_path = out_dir / "prefab.json"
    prefab_path.write_text(json.dumps(prefab, ensure_ascii=False), encoding="utf-8")

    left = t0 + used - int(time.time())
    while left > 0:
        time.sleep(min(300, left))
        left = t0 + used - int(time.time())
        if left > 0:
            print(f"  … 还剩 {left//60} 分 {left%60} 秒", flush=True)

    print("到点，提交")
    return S.main(["send", "--session", "session.json", "--prefab", str(prefab_path), "--no-gyro"])


if __name__ == "__main__":
    raise SystemExit(main())

"""把虚拟轨迹按 1 Hz 喂给 MuMu 里的客户端（路线 A）。

    python feed_track.py --distance 3.5 --speed 12          # 沿跑道实时喂
    python feed_track.py --static                          # 只把位置摆到起点

坐标链路：蓝方配置是 GCJ-02 → 转 WGS-84 → 再转 BD-09 交给 MuMu 网关
（MuMu 内部固定做 BD09→GCJ02→WGS84，所以要预补偿）。
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
for _p in (str(HERE), str(ROOT / "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import daily  # noqa: E402
import lp_gen  # noqa: E402
from lepao.geo import gcj02_to_wgs84, wgs84_to_bd09  # noqa: E402
from lepao.mumu import MuMuGateway  # noqa: E402
from lepao.track import Track  # noqa: E402


def to_bd(lat: float, lng: float) -> tuple[float, float]:
    """GCJ-02 → WGS-84 → BD-09（MuMu 再转回去，落点才对）"""
    wlng, wlat = gcj02_to_wgs84(lng, lat)
    blng, blat = wgs84_to_bd09(wlng, wlat)
    return blat, blng


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="MuMu 轨迹喂点")
    ap.add_argument("--constraints", default="runs/probe.json")
    ap.add_argument("--distance", type=float, default=3.5)
    ap.add_argument("--speed", type=float, default=12.0, help="km/h")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--static", action="store_true", help="只在起点摆一次")
    ap.add_argument("--hz", type=float, default=1.0)
    args = ap.parse_args(argv)

    cons = lp_gen.load_constraints(args.constraints) or {}
    seed = args.seed or int(datetime.now().strftime("%Y%m%d"))
    verts, note = daily.derive_track(cons, seed=seed)
    track = Track([(p[0], p[1]) for p in verts])
    print(f"跑道 {note} | 一圈 {track.length:.0f} m")

    gw = MuMuGateway(vm_index=0)
    total_m = args.distance * 1000.0
    v = args.speed / 3.6

    lat, lng = track.position_at(0.0)
    blat, blng = to_bd(lat, lng)
    gw.set_location_bd(blat, blng)
    print(f"起点已摆好：GCJ {lat:.6f},{lng:.6f} → BD {blat:.6f},{blng:.6f}")
    if args.static:
        return 0

    print(f"开始喂点：{args.distance} km @ {args.speed} km/h，约 {total_m/v/60:.0f} 分钟")
    t0 = time.time()
    interval = 1.0 / args.hz
    nxt = time.time()
    sent = 0
    travelled = 0.0
    try:
        while travelled < total_m:
            now = time.time()
            elapsed = now - t0
            travelled = v * elapsed
            lat, lng = track.position_at(travelled)
            blat, blng = to_bd(lat, lng)
            try:
                gw.set_location_bd(blat, blng)
                sent += 1
            except Exception as exc:  # noqa: BLE001
                if sent % 30 == 0:
                    print(f"  下发失败（继续）: {exc}")
            if sent % 60 == 0:
                print(
                    f"  {elapsed/60:5.1f} min | {travelled/1000:5.2f} km | "
                    f"{lat:.6f},{lng:.6f}",
                    flush=True,
                )
            nxt += interval
            sleep_s = nxt - time.time()
            if sleep_s > 0:
                time.sleep(sleep_s)
            else:
                nxt = time.time()
    except KeyboardInterrupt:
        print("手动中断")
    print(f"喂点结束：{sent} 个点，{travelled/1000:.2f} km，用时 {(time.time()-t0)/60:.1f} 分钟")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

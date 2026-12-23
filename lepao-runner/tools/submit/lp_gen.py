"""预制成绩记录生成器。

输入：跑道顶点 + 目标里程 + 配速（可选：蓝方 beforeRunV260 快照）
输出：prefab.json —— 含
    body        提交体（除 record_file 外的全部字段）
    file_points 轨迹文件明文（groupPoints 结构，发送时再 AES 加密上传）
    gyr         陀螺仪文本（发送时单独上传）
    report      自检指标（步频/步幅/桶/闭合/配速窗口）

所有量出自同一个时钟与同一条弧长曲线，保证 里程/步数/时间/轨迹 四方自洽。
"""
from __future__ import annotations

import json
import math
import random
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_ROOT / "src"))

from lepao.geo import haversine, meters_per_degree, offset_meters  # noqa: E402
from lepao.track import Track  # noqa: E402

STEP_INTERVAL_MIN = 0.250  # 被测 App 判步门限


# --------------------------------------------------------------------------- #
# 配速模型：起步加速 / 收尾减速 / 偶发减速 / 一阶惯性 + 抖动
# --------------------------------------------------------------------------- #
class Pace:
    def __init__(self, speed_kmh: float, rnd: random.Random, warmup_s: float = 20.0):
        self.base = speed_kmh / 3.6
        self.rnd = rnd
        self.warmup = warmup_s
        self.state = self.base * 0.5
        self.traffic_until = -1.0
        self.next_traffic = rnd.uniform(240.0, 480.0)

    def target(self, t: float, remaining_m: float) -> float:
        f = 1.0
        if t < self.warmup:
            f *= 0.55 + 0.45 * (t / self.warmup)
        if remaining_m < self.base * 15:  # 收尾 15 秒
            f *= 0.70 + 0.30 * max(0.0, remaining_m / (self.base * 15))
        if t > self.next_traffic and t > self.traffic_until:
            self.traffic_until = t + self.rnd.uniform(5.0, 12.0)
            self.next_traffic = t + self.rnd.uniform(240.0, 600.0)
            f *= 0.55
        if t < self.traffic_until:
            f *= 0.75
        return max(0.5, self.base * f)

    def step(self, dt: float, t: float, remaining_m: float) -> float:
        tgt = self.target(t, remaining_m)
        self.state += (tgt - self.state) * min(1.0, dt / 6.0)
        return max(0.4, self.state * (1.0 + self.rnd.uniform(-0.03, 0.03)))


def cadence_for(speed_kmh: float) -> int:
    return int(max(110, min(200, round(118.0 + speed_kmh * 4.4))))


def pace_str(seconds_per_km: float) -> str:
    s = max(0.0, seconds_per_km)
    m = int(s // 60)
    sec = int(round(s - m * 60))
    if sec == 60:
        m, sec = m + 1, 0
    return f"{m:02d}′{sec:02d}″"


# --------------------------------------------------------------------------- #
def default_track(center: tuple[float, float], length_m: float, width_m: float, bearing: float) -> list:
    """以中心点为基准生成一个跑道形（圆角矩形）顶点。"""
    lat, lng = center
    pts = [
        (-length_m / 2, -width_m / 2),
        (length_m / 2, -width_m / 2),
        (length_m / 2, width_m / 2),
        (-length_m / 2, width_m / 2),
    ]
    out = []
    rad = math.radians(bearing)
    for n, e in pts:
        nn = n * math.cos(rad) - e * math.sin(rad)
        ee = n * math.sin(rad) + e * math.cos(rad)
        out.append(offset_meters(lat, lng, nn, ee))
    return out


def build(
    vertices: list,
    distance_km: float = 2.0,
    speed_kmh: float = 8.0,
    start_epoch: int | None = None,
    seed: int = 20261205,
    constraints: dict | None = None,
    mobile_model: str = "Pixel 7",
    mobile_device_id=1,
    step_interval_s: int = 60,
    gyr_hz: int = 50,
    term_id: int = 1,
    cp_time_epoch: bool = False,
) -> dict:
    rnd = random.Random(seed)
    _pts = [(float(p[0]), float(p[1])) for p in vertices]
    track = Track(_pts, corner_radius_m=(6.0 if len(_pts) <= 12 else 0.0))  # 道路折线不做拐角圆滑
    pace = Pace(speed_kmh, rnd)

    total_m = distance_km * 1000.0
    s_start = rnd.uniform(40.0, max(41.0, track.length - 40.0))  # 起点不固定在顶点上
    dt = 1.0
    used = 0.0
    s = 0.0
    points = []          # 9 元组
    steps_total = 0.0
    step_events = []     # 秒
    step_carry = 0.0
    dist_acc = 0.0
    seg_dist, seg_t0 = 0.0, 0.0
    pace100 = pace_str(1000.0 / max(0.1, speed_kmh))
    t = 0.0
    prev_speed = pace.state
    first = True
    drift_n = 0.0
    drift_e = 0.0
    cad_drift = 0.0

    emit_meta = []
    next_emit = 0.0
    emit_idx = 0
    last_emit_s = 0.0

    while s < total_m and used < 4 * 3600:
        v = pace.step(dt, t, total_m - s)
        s = min(total_m, s + v * dt)
        used += dt
        t += dt

        lat, lng = track.position_at(s_start + s)
        # 相关随机游走（OU）+ 白噪声：让轨迹不再是一条几何椭圆
        drift_n = drift_n * 0.995 + rnd.gauss(0.0, 0.32)
        drift_e = drift_e * 0.995 + rnd.gauss(0.0, 0.32)
        bump = rnd.gauss(0.0, 1.5)
        lat, lng = offset_meters(lat, lng,
                                 drift_n + rnd.gauss(0.0, 1.2),
                                 drift_e + bump)

        dist_acc += v * dt
        seg_dist += v * dt
        if seg_dist >= 100.0:
            pace100 = pace_str((used - seg_t0) / (seg_dist / 1000.0))
            seg_dist, seg_t0 = 0.0, used

        # 真实客户端不是 1 Hz 采样：平均 4.4 秒一个点，且第 7 项是
        # "<epoch_ms> <距上点距离>_<序号>"，服务端靠它把轨迹点与打卡时刻对齐
        if used >= next_emit:
            delta_m = dist_acc - last_emit_s
            emit_meta.append((used, delta_m, emit_idx))
            desc = None
            points.append(
                [
                    round(lat, 6),
                    round(lng, 6),
                    round(v, 2),
                    None,
                    int(dist_acc),
                    pace100,
                    desc,
                    None,
                    None,
                ]
            )
            emit_idx += 1
            last_emit_s = dist_acc
            next_emit = used + rnd.uniform(2.0, 6.0)
            first = False

        cad = cadence_for(v * 3.6) + cad_drift + rnd.gauss(0.0, 0.9)
        cad_drift = cad_drift * 0.995 + rnd.gauss(0.0, 0.55)
        cad = max(95.0, min(205.0, cad))
        step_carry += cad / 60.0 * dt
        while step_carry >= 1.0:
            step_carry -= 1.0
            steps_total += 1
            step_events.append(round(used - step_carry / max(1e-6, cad / 60.0), 3))

    used_int = int(round(used))
    start_abs = int(start_epoch) - used_int
    for _pt, _meta in zip(points, emit_meta):
        _elapsed, _delta, _idx = _meta
        _pt[6] = "%d %.1f_%d" % (int((start_abs + _elapsed) * 1000), _delta, _idx)
    distance_km_real = round(s / 1000.0, 2)

    # ---- 60 秒步数桶 ----
    n_bins = max(1, math.ceil(used_int / step_interval_s))
    bins = [0] * n_bins
    for ts in step_events:
        idx = min(n_bins - 1, int(ts // step_interval_s))
        bins[idx] += 1
    step_num = sum(bins)

    # ---- 打卡点 ----
    point_list = _build_point_list(track, total_m, used_int, constraints, rnd, points,
                                   epoch_base=((int(start_epoch) - used_int) if cp_time_epoch else 0),
                                   start_abs=int(start_epoch) - used_int)
    cp_dists = _cp_min_distances(track, constraints)

    # ---- 陀螺 ----
    gyr_text, gyr_stats = _build_gyro(track, used_int, step_events, speed_kmh, gyr_hz, rnd)

    # ---- 身体化字段 ----
    end_epoch = int(start_epoch if start_epoch else time.time())
    start_epoch = end_epoch - used_int
    body = {
        "game_id": (constraints or {}).get("run_zone_id", 1),
        "start_time": start_epoch,
        "end_time": end_epoch,
        "distance": f"{distance_km_real:.2f}",
        "record_img": "",
        "log_data": json.dumps(point_list, ensure_ascii=False, separators=(",", ":")),
        "file_img": "",
        "is_running_area_valid": 1,
        "mobileDeviceId": mobile_device_id,
        "mobileModel": mobile_model,
        "mobileOsVersion": 1,
        "step_info": json.dumps({"interval": step_interval_s, "list": bins}, separators=(",", ":")),
        "step_num": step_num,
        "used_time": used_int,
        "record_file": 1,
    }

    file_points = _file_points(points)

    report = {
        "distance_km": distance_km_real,
        "used_time_s": used_int,
        "avg_speed_kmh": round(distance_km_real / (used_int / 3600.0), 2) if used_int else 0,
        "avg_pace": pace_str(used_int / max(1e-6, distance_km_real)),
        "step_num": step_num,
        "cadence_avg": round(step_num / max(1e-6, used_int / 60.0), 1),
        "stride_m": round(distance_km_real * 1000.0 / max(1, step_num), 3),
        "bins": bins,
        "bins_expected": n_bins,
        "bin_cv": round(_cv(bins), 3),
        "track_length_m": round(track.length, 1),
        "closure_m": round(haversine(points[0][0], points[0][1], points[-1][0], points[-1][1]), 1),
        "point_num": len(point_list),
        "cp_min_dist": cp_dists,
        "cp_radius": cp_radius(constraints),
        "points": len(points),
        "gyro": gyr_stats,
    }
    return {"body": body, "file_points": file_points, "gyr": gyr_text, "report": report}


def _cv(vals: list) -> float:
    if not vals:
        return 0.0
    m = sum(vals) / len(vals)
    if m == 0:
        return 0.0
    var = sum((x - m) ** 2 for x in vals) / len(vals)
    return math.sqrt(var) / m


def _group_points(points: list) -> list:
    """复刻客户端 groupPoints：按 pause 标记切段。"""
    groups: list[list] = []
    for i, p in enumerate(points):
        cur_pause = bool(p[3])
        prev = points[i - 1] if i > 0 else None
        prev_pause = bool(prev[3]) if prev else None
        if prev is None or cur_pause != bool(prev_pause):
            groups.append([p])
        else:
            groups[-1].append(p)
    return groups


def cp_radius(constraints: dict | None) -> float:
    """打卡点判定半径：取蓝方给的 point_max_distance1/2 里较小的那个。"""
    c = constraints or {}
    vals = []
    for k in ("point_max_distance1", "point_max_distance2"):
        try:
            v = float(c.get(k) or 0)
        except (TypeError, ValueError):
            v = 0.0
        if v > 0:
            vals.append(v)
    return min(vals) if vals else 30.0


def _file_points(points: list) -> list:
    """按真实客户端格式生成轨迹文件内容：扁平的对象数组 {a,o,s,b,c,d,...}。

    反编译来源：fullPoints 把 9 元组映射成 {a,o,s,p,b,c,d,e,l} 并过滤空值，
    随后 groupPoints(...).reduce([].concat) 压平成一维数组，最后整体 AES 加密。
    """
    out = []
    for p in points:
        item = {"a": p[0], "o": p[1], "s": p[2], "b": p[4], "c": p[5], "d": p[6]}
        if p[3]:
            item["p"] = p[3]
        if p[8]:
            item["l"] = p[8]
        out.append({k: v for k, v in item.items() if v not in (None, "")})
    return out


def _cp_min_distances(track: Track, constraints: dict | None) -> list:
    """每个打卡点离跑道的最近距离（米）。>半径就说明这条轨迹根本打不上。"""
    out = []
    for p in (constraints or {}).get("point_list") or []:
        jw = str(p.get("jingwei") or "").split(",")
        if len(jw) != 2:
            continue
        lat, lng = float(jw[0]), float(jw[1])
        best = 1e18
        probe = 0.0
        while probe <= track.length:
            plat, plng = track.position_at(probe)
            d = haversine(lat, lng, plat, plng)
            if d < best:
                best = d
            probe += 2.0
        out.append(round(best, 1))
    return out


def _build_point_list(track: Track, total_m: float, used_s: int, constraints: dict | None, rnd,
                      points: list | None = None, epoch_base: int = 0, start_abs: int = 0) -> list:
    """打卡点：优先用蓝方下发的 point_list（jingwei），否则沿跑道均分。"""
    cfg_points = (constraints or {}).get("point_list") or []
    out = []
    if cfg_points:
        for item in cfg_points:
            jw = str(item.get("jingwei") or "").split(",")
            if len(jw) != 2:
                continue
            # 蓝方 jingwei 是 "纬度,经度"（见 app-service.js:8360-8398 的取值顺序）
            lat, lng = float(jw[0]), float(jw[1])
            best_s, best_d = 0.0, 1e18
            probe = 0.0
            while probe <= track.length:
                plat, plng = track.position_at(probe)
                d = haversine(lat, lng, plat, plng)
                if d < best_d:
                    best_s, best_d = probe, d
                probe += 2.0
            frac = (best_s % track.length) / track.length
            out.append((item.get("id", len(out)), lat, lng, frac, best_d))
        out.sort(key=lambda x: x[3])
    else:
        n = max(2, int(total_m // 400))
        for i in range(n):
            frac = i / n
            lat, lng = track.position_at(frac * track.length)
            out.append((i, lat, lng, frac, 0.0))

    # 打卡时刻：优先用 1 Hz 采样里"第一次进入半径"的时刻，物理上才对得上
    res = []
    for pid, lat, lng, frac, _ in out:
        t_hit = None
        if points:
            for idx, p in enumerate(points):
                if haversine(lat, lng, p[0], p[1]) <= cp_radius(constraints) * 0.7:
                    t_hit = idx
                    break
        t_val = None
        if t_hit is None:
            meters = frac * track.length
            t_sec = int(used_s * (meters / max(1.0, total_m)))
            t_val = int(min(used_s - 1, max(1, t_sec))) + epoch_base
        else:
            # 真机记录的是跑者当时的实际位置（= 轨迹点），不是打卡点的靶心坐标。
            # 服务端会拿它和轨迹在对应时刻的位置比对，必须同源。
            lat, lng = points[t_hit][0], points[t_hit][1]
            # 时刻必须用该轨迹点自己的时间戳（此前误用了点序号，导致打卡间隔与配速矛盾）
            d = str(points[t_hit][6] or "").split()
            if d and d[0].isdigit():
                ep_s = int(d[0]) // 1000
                t_val = ep_s if epoch_base else max(0, ep_s - start_abs)
            else:
                t_val = int(min(used_s - 1, max(1, t_hit))) + epoch_base
        res.append(
            {
                "point_id": pid,
                "latitude": round(lat, 6),
                "longitude": round(lng, 6),
                "longtitude": round(lng, 6),
                "time": int(t_val),
            }
        )
    res.sort(key=lambda x: x["time"])
    return res


def _build_gyro(track: Track, used_s: int, step_events: list, speed_kmh: float, hz: int, rnd) -> tuple[str, dict]:
    f_step = max(1.2, (len(step_events) / max(1.0, used_s)) if step_events else 2.5)  # 步/秒
    amp = 0.6 + 0.25 * speed_kmh
    ph1, ph2 = rnd.uniform(0, 6.28), rnd.uniform(0, 6.28)
    noise = [0.0, 0.0, 0.0]
    lf = [0.0, 0.0, 0.0]          # 低频漂移（手臂姿态缓慢变化）
    am_mod = rnd.uniform(0, 6.28)
    lines = []
    n = int(used_s * hz)
    for i in range(n):
        t = i / hz
        s = (i / hz) * (speed_kmh / 3.6)
        b1 = track.bearing_at(s)
        b2 = track.bearing_at(s + 6.0)
        db = (b2 - b1 + 180.0) % 360.0 - 180.0
        yaw = math.radians(db) / 6.0 * (speed_kmh / 3.6)  # deg->rad, 角速度
        for k in range(3):
            noise[k] = noise[k] * 0.92 + rnd.gauss(0.0, 0.05)
            lf[k] = lf[k] * 0.9995 + rnd.gauss(0.0, 0.004)
        amp_t = amp * (1.0 + 0.06 * math.sin(0.11 * t + am_mod))
        wx = amp_t * math.sin(2 * math.pi * f_step * t + ph1) + noise[0] + lf[0] + rnd.gauss(0.0, 0.02)
        wy = 0.8 * amp_t * math.sin(math.pi * f_step * t + ph2) + noise[1] + lf[1] + rnd.gauss(0.0, 0.02)
        wz = yaw + 0.3 * noise[2] + 0.5 * lf[2] + rnd.gauss(0.0, 0.006)
        lines.append(f"{t:.3f},{wx:.4f},{wy:.4f},{wz:.4f}")
    stats = {
        "hz": hz,
        "samples": len(lines),
        "f_step_hz": round(f_step, 3),
        "amp_rad_s": round(amp, 3),
        "yaw_peak_rad_s": round(max((abs(float(x.split(',')[3])) for x in lines), default=0.0), 3),
    }
    return "\n".join(lines), stats


def normalize_constraints(raw: dict | None) -> dict | None:
    """把 beforeRunV260 的应答（或 probe.json 里的 before_run 段）摊平成一张表。"""
    if not isinstance(raw, dict):
        return None
    for key in ("before_run", "beforeRunV260", "data"):
        v = raw.get(key)
        if isinstance(v, dict):
            raw = v
            break
    cfg = raw.get("config") if isinstance(raw.get("config"), dict) else raw
    line = cfg.get("run_line_info") or raw.get("run_line_info") or {}
    out = dict(cfg)
    out["point_list"] = cfg.get("point_list") or line.get("point_list") or []
    for k in ("run_zone_id", "run_zone_name", "term_id", "run_zone_latlng",
              "point_max_distance1", "point_max_distance2", "log_max_distance",
              "repeat_num", "is_limit_range", "time_rule_arr"):
        if out.get(k) in (None, "", []) and raw.get(k) not in (None, "", []):
            out[k] = raw[k]
    return out


def load_constraints(path: str | None) -> dict | None:
    if not path:
        return None
    raw_bytes = Path(path).read_bytes()
    for enc in ("utf-8", "utf-8-sig", "gbk", "latin-1"):
        try:
            return normalize_constraints(json.loads(raw_bytes.decode(enc)))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
    raise SystemExit(f"{path} 不是合法的 JSON（编码或结构有问题）")


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description="生成一份预制成绩记录")
    ap.add_argument("--vertices", help='"lat,lng;lat,lng;..." 顺时针或逆时针')
    ap.add_argument("--center", default="23.0470,113.4030", help="中心点 lat,lng（无顶点时用）")
    ap.add_argument("--size", default="220x120", help="跑道长x宽（米）")
    ap.add_argument("--bearing", type=float, default=15.0)
    ap.add_argument("--distance", type=float, default=2.0, help="目标里程 km")
    ap.add_argument("--speed", type=float, default=8.0, help="目标速度 km/h")
    ap.add_argument("--start", default="", help="结束时刻 epoch 秒（默认 now）")
    ap.add_argument("--seed", type=int, default=20261205)
    ap.add_argument("--constraints", help="beforeRunV260 快照 json")
    ap.add_argument("--model", default="Pixel 7")
    ap.add_argument("--device-id", default="1")
    ap.add_argument("--out", default="runs/prefab.json")
    ap.add_argument("--gyr-hz", type=int, default=50)
    args = ap.parse_args(argv)

    if args.vertices:
        verts = []
        for seg in args.vertices.split(";"):
            seg = seg.strip()
            if not seg:
                continue
            lat, lng = seg.split(",")
            verts.append((float(lat), float(lng)))
    else:
        lat, lng = [float(x) for x in args.center.split(",")]
        lw = args.size.lower().split("x")
        verts = default_track((lat, lng), float(lw[0]), float(lw[1]), args.bearing)

    cons = load_constraints(args.constraints)
    start_epoch = int(args.start) if args.start else int(time.time())
    out = build(
        verts,
        distance_km=args.distance,
        speed_kmh=args.speed,
        start_epoch=start_epoch,
        seed=args.seed,
        constraints=cons,
        mobile_model=args.model,
        mobile_device_id=args.device_id,
        gyr_hz=args.gyr_hz,
    )

    path = Path(args.out)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")

    r = out["report"]
    print(f"已生成 {path}")
    print(
        f"  里程 {r['distance_km']} km / 用时 {r['used_time_s']} s / 均速 {r['avg_speed_kmh']} km/h "
        f"/ 配速 {r['avg_pace']}"
    )
    print(
        f"  步数 {r['step_num']} / 步频 {r['cadence_avg']} 步·分⁻¹ / 步幅 {r['stride_m']} m "
        f"/ 桶 {len(r['bins'])}（期望 {r['bins_expected']}，CV {r['bin_cv']}）"
    )
    print(
        f"  采样点 {r['points']} / 打卡点 {r['point_num']} / 闭合误差 {r['closure_m']} m "
        f"/ 陀螺 {r['gyro']['samples']} 条 @{r['gyro']['hz']}Hz"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())





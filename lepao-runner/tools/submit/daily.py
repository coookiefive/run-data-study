"""一键乐跑：读会话 → 拉约束 → 自动排跑道 → 生成 → 预检 → 提交 → 归档。

    python daily.py --distance 20              # 跑一条 20 km
    python daily.py --distance 20 --dry-run    # 只看要发什么

跑道不用手填顶点：优先用蓝方下发的打卡点（jingwei）推出椭圆形田径场，
推不出来就退到跑区多边形里内切一个矩形。速度自动落在 pace_str 允许窗口的
偏慢端（步幅更自然），并保证整段落在 run_start_time~run_end_time 之内。
"""
from __future__ import annotations

import argparse
import json
import math
import random
import shutil
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
for _p in (str(HERE), str(ROOT / "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")  # noqa: SLF001
    except Exception:  # noqa: BLE001
        pass

import lp_gen  # noqa: E402
import submit as S  # noqa: E402
from lepao.geo import haversine, meters_per_degree, offset_meters  # noqa: E402
from lp_client import LpClient, UserSession  # noqa: E402


# --------------------------------------------------------------------------- #
def parse_pace_window(constraints: dict) -> tuple[float, float]:
    """返回 (最快配速, 最慢配速) 秒/公里。兼容 "3`0``~5`30``" 与 "4.0~8.0"。"""
    rules = constraints.get("time_rule_arr") or []
    rule = rules[0] if rules else {}
    ps = str(rule.get("pace_str") or "")
    lo = hi = 0.0
    if "`" in ps:
        parts = ps.replace("``", '"').replace("`", "′").split("~")
        vals = []
        for p in parts:
            p = p.strip().rstrip('"')
            m = 0.0
            sec = 0.0
            if "′" in p:
                a, b = p.split("′", 1)
                m = float(a or 0)
                sec = float(b or 0)
            else:
                m = float(p or 0)
            vals.append(m * 60 + sec)
        if len(vals) == 2:
            lo, hi = vals
    elif "~" in ps:
        a, b = ps.split("~")
        lo, hi = float(a) * 60, float(b) * 60
    if not lo or not hi:
        lo, hi = float(rule.get("max_pace") or 300), float(rule.get("min_pace") or 330)
    if lo > hi:
        lo, hi = hi, lo
    return lo, hi


def point_in_poly(lng: float, lat: float, poly: list[tuple[float, float]]) -> bool:
    inside = False
    n = len(poly)
    for i in range(n):
        lng1, lat1 = poly[i]
        lng2, lat2 = poly[(i + 1) % n]
        if (lat1 > lat) != (lat2 > lat):
            x = (lng2 - lng1) * (lat - lat1) / (lat2 - lat1 + 1e-12) + lng1
            if lng < x:
                inside = not inside
    return inside


def stadium(
    center: tuple[float, float],
    half_major: float,
    half_minor: float,
    north_axis: bool = True,
    rot_deg: float = 0.0,
    drift: tuple[float, float] = (0.0, 0.0),
) -> list:
    """椭圆跑道四个顶点。rot_deg 旋转跑道朝向，drift 整体平移（米）。"""
    lat, lng = center
    rad = math.radians(rot_deg)
    pts = []
    for sn, se in ((1, 1), (1, -1), (-1, -1), (-1, 1)):
        if north_axis:
            dn, de = sn * half_major, se * half_minor
        else:
            dn, de = sn * half_minor, se * half_major
        # 绕中心旋转
        rn = dn * math.cos(rad) - de * math.sin(rad)
        re = dn * math.sin(rad) + de * math.cos(rad)
        pts.append(offset_meters(lat, lng, rn + drift[0], re + drift[1]))
    return pts


def _conform(builder, poly, constraints) -> tuple[list, float] | None:
    """逐步降低抖动系数，直到打卡点落在轨迹 0.6×半径内。"""
    from lepao.track import Track

    radius = lp_gen.cp_radius(constraints)
    has_cp = bool(constraints.get("point_list"))
    for k in (1.0, 0.6, 0.3, 0.0):
        verts = builder(k)
        if poly and not all(point_in_poly(p[1], p[0], poly) for p in verts):
            continue
        if not has_cp:
            return verts, k
        tr = Track([(p[0], p[1]) for p in verts])
        dists = lp_gen._cp_min_distances(tr, constraints)
        if dists and all(d <= radius * 0.6 for d in dists):
            return verts, k
    return None


def pretrim_points(cons: dict) -> dict:
    """先挑出 N 个彼此最靠近的打卡点（N=min_log_num），再排跑道。

    新配置一次下发十几个点、散布整个校区，直接拿全体推跑道会撑爆跑区；
    也避免 _conform 里“所有点都要贴近跑道”永远过不了。
    """
    pl = list(cons.get("point_list") or [])
    rule = (cons.get("time_rule_arr") or [{}])[0]
    n = int(rule.get("min_log_num") or 2)
    if len(pl) <= n or n <= 0:
        return cons
    from itertools import combinations

    def ll(p):
        jw = str(p.get("jingwei") or "").split(",")
        return (float(jw[0]), float(jw[1])) if len(jw) == 2 else None

    pts = [(i, ll(p)) for i, p in enumerate(pl)]
    pts = [(i, xy) for i, xy in pts if xy]
    best = None
    for combo in combinations(pts, n):
        d = 0.0
        for a in range(n):
            for b in range(a + 1, n):
                d = max(d, haversine(combo[a][1][0], combo[a][1][1],
                                     combo[b][1][0], combo[b][1][1]))
        if best is None or d < best[0]:
            best = (d, combo)
    c2 = dict(cons)
    c2["point_list"] = [pl[i] for i, _ in best[1]]
    return c2


def trim_points(cons: dict, verts: list) -> dict:
    """定向打卡模式下服务端只要求 N 个打卡点（N = min_log_num），
    而 new 配置下 point_list 可能下发十几个。按轨迹就近取 N 个。"""
    pl = list(cons.get("point_list") or [])
    rule = (cons.get("time_rule_arr") or [{}])[0]
    n = int(rule.get("min_log_num") or 2)
    if len(pl) <= n:
        return cons
    from lepao.track import Track

    tr = Track([(p[0], p[1]) for p in verts])
    dists = lp_gen._cp_min_distances(tr, cons)
    pairs = sorted(zip(dists, pl), key=lambda x: x[0])[:n]
    c2 = dict(cons)
    c2["point_list"] = [p for _, p in pairs]
    return c2



def derive_road_track(constraints: dict, key: str | None, radius: float,
                      seed: int | None = None, mode: str = "bicycling"):
    """用腾讯路线规划（默认骑行：沿道路）拉一条真实道路环路，并把打卡点接进来。"""
    import road_track as rt

    rnd = random.Random(seed if seed is not None else int(time.time() // 86400))
    pts = []
    for p in constraints.get("point_list") or []:
        jw = str(p.get("jingwei") or "").split(",")
        if len(jw) == 2:
            pts.append((float(jw[0]), float(jw[1])))
    if len(pts) < 2:
        return derive_track(constraints, seed=seed)
    a, b = pts[0], pts[1]
    poly = []
    for item in constraints.get("run_zone_latlng") or []:
        xy = str(item).split(",")
        if len(xy) == 2:
            poly.append((float(xy[0]), float(xy[1])))

    fixed = rt.campus_waypoints(a, b)
    for r in (radius, radius * 0.7, radius * 0.5):
        used_mode = mode
        try:
            wps = fixed or rt.pick_waypoints(a, b, r, rnd, key)
            loop = rt.build_loop(wps, key, mode=mode)
        except Exception as exc:  # noqa: BLE001
            print(f"      道路环路失败（r={r:.0f}）：{exc}")
            if mode != "driving":
                try:
                    loop = rt.build_loop(wps, key, mode="driving")
                    used_mode = "driving"
                except Exception as exc2:  # noqa: BLE001
                    print(f"      改驾车也失败：{exc2}")
                    continue
            else:
                continue
        lane_note = ""
        if fixed:
            loop, lane_note = rt.add_campus_lane(loop)
        loop, spur_note = rt.attach_checkpoints(loop, [a, b], radius_m=25.0)
        if lane_note:
            spur_note = "；".join(x for x in (lane_note, spur_note) if x)
        if poly and not all(rt.inside_poly(q, poly) for q in loop):
            print(f"      道路环路超出跑区（r={r:.0f}），缩小重试")
            continue
        note = (f"腾讯{ {'bicycling': '骑行', 'driving': '驾车'}.get(used_mode, '步行')}道路环路（{rt.length_m(loop):.0f} m，r={r:.0f}m"
                f"{('，' + spur_note) if spur_note else ''}）")
        return loop, note
    return derive_track(constraints, seed=seed)


def derive_track(constraints: dict, seed: int | None = None) -> tuple[list, str]:
    """从打卡点推跑道；推不出来就用跑区多边形内切。

    每天换一条"不完全一样"的线：整条跑道内缩 3~8 m、随机转 ±15°、
    整体漂 15 m 内，seed 用日期，保证同一天可复现、跨天不同。
    """
    rnd = random.Random(seed if seed is not None else int(time.time() // 86400))
    inset = rnd.uniform(3.0, 8.0)
    rot = rnd.uniform(-25.0, 25.0)
    drift = (rnd.uniform(-18.0, 18.0), rnd.uniform(-18.0, 18.0))
    minor_ratio = rnd.uniform(0.21, 0.33)   # 跑道胖瘦也每天不同

    pts = []
    for p in constraints.get("point_list") or []:
        jw = str(p.get("jingwei") or "").split(",")
        if len(jw) == 2:
            pts.append((float(jw[0]), float(jw[1])))  # lat, lng
    poly_raw = constraints.get("run_zone_latlng") or []
    poly = []
    for item in poly_raw:
        xy = str(item).split(",")
        if len(xy) == 2:
            poly.append((float(xy[0]), float(xy[1])))  # lng, lat

    if len(pts) >= 2:
        # 校园里打卡点可能有十几个、散布整个校区；只取最近的一对来定跑道，
        # 否则用全体包围盒会排出几百米的"跑道"，必然超出跑区。
        mlat0, mlon0 = meters_per_degree(pts[0][0])
        best = None
        for i in range(len(pts)):
            for j in range(i + 1, len(pts)):
                d = math.hypot((pts[i][0] - pts[j][0]) * mlat0,
                               (pts[i][1] - pts[j][1]) * mlon0)
                if best is None or d < best[0]:
                    best = (d, pts[i], pts[j])
        _d, p1, p2 = best
        clat = (p1[0] + p2[0]) / 2
        clng = (p1[1] + p2[1]) / 2
        mlat, mlon = meters_per_degree(clat)
        dh = abs(p1[0] - p2[0]) * mlat
        dw = abs(p1[1] - p2[1]) * mlon
        north = dh >= dw
        major = max(dh, dw)
        half_major = max(40.0, major / 2 + 5.0 - inset)
        half_minor = max(22.0, min(60.0, major * minor_ratio) - inset)
        for shrink in (1.0, 0.9, 0.8, 0.7, 0.6):
            def build(k, s=shrink):
                hm = max(40.0, major / 2 + 5.0 - inset * k) * s
                hn = max(22.0, min(60.0, major * minor_ratio) - inset * k) * s
                return stadium((clat, clng), hm, hn, north, rot * k,
                               (drift[0] * k, drift[1] * k))

            vers = _conform(build, poly, constraints)
            if vers is None:
                continue
            cand, scale = vers
            note = (
                f"打卡点推出 {'南北' if north else '东西'}向椭圆"
                f"（{half_major*2*shrink:.0f}×{half_minor*2*shrink:.0f} m，"
                f"内缩{inset:.1f}m，转{rot:+.1f}°，漂{drift[0]:+.0f}/{drift[1]:+.0f}m"
                f"，抖动系数{scale}）"
            )
            return cand, note
        # 所有收缩都没过校验：退回一个最小椭圆，别让 cand 未定义
        cand = stadium((clat, clng), 120.0, 55.0, north, 0.0, (0.0, 0.0))
        return cand, "打卡点推出椭圆（未过校验，已退回最小基准椭圆）"

    if poly:
        lats = [p[1] for p in poly]
        lngs = [p[0] for p in poly]
        clat = sum(lats) / len(lats)
        clng = sum(lngs) / len(lngs)
        mlat, mlon = meters_per_degree(clat)
        dh = (max(lats) - min(lats)) * mlat
        dw = (max(lngs) - min(lngs)) * mlon
        for shrink in (0.55, 0.45, 0.35, 0.25):
            def build(k, s=shrink):
                hm = max(40.0, max(dh, dw) * s / 2 - inset * k)
                hn = max(22.0, hm * 0.55 - inset * k)
                return stadium((clat, clng), hm, hn, dh >= dw, rot * k,
                               (drift[0] * k, drift[1] * k))

            vers = _conform(build, poly, constraints)
            if vers is None:
                continue
            cand, scale = vers
            return cand, (
                f"跑区内切矩形（{max(dh, dw)*shrink:.0f}×{max(22.0, max(dh, dw)*shrink/2*0.55):.0f} m，"
                f"转{rot*scale:+.1f}°，漂{drift[0]*scale:+.0f}/{drift[1]*scale:+.0f}m，抖动系数{scale}）"
            )
    raise SystemExit("推不出跑道：请在 probe.json 里确认 point_list / run_zone_latlng 有数据")


def verify_checkpoints(prefab: dict, constraints: dict) -> list[tuple[str, float]]:
    """把 log_data 里的打卡时刻回放到 1 Hz 轨迹上，核对是否真在半径内。"""
    try:
        pl = json.loads(prefab["body"]["log_data"])
    except (KeyError, json.JSONDecodeError):
        return []
    raw = prefab.get("file_points") or []
    if raw and isinstance(raw[0], dict):
        flat = [(p.get("a"), p.get("o")) for p in raw]        # 真实客户端格式
    else:
        flat = [(p[0], p[1]) for g in raw for p in g]        # 兼容旧的嵌套结构
    if not flat:
        return []
    radius = lp_gen.cp_radius(constraints)
    bad = []
    start = int(prefab["body"].get("start_time") or 0)
    # 轨迹点带自己的时间戳（d 字段首段 epoch_ms），按时间对齐而不是按下标
    ts = []
    for i, raw in enumerate(raw if isinstance(raw[0], dict) else []):
        d = str(raw.get("d") or "").split()
        if d and d[0].isdigit():
            ts.append((int(d[0]) // 1000, i))
    for e in pl:
        raw_t = int(e.get("time") or 0)
        target = raw_t if (start and raw_t >= start) else start + raw_t
        if ts:
            # 最近时间点
            best_i = min(ts, key=lambda x: abs(x[0] - target))[1]
        else:
            best_i = max(0, min(len(flat) - 1, raw_t - start if raw_t >= start else raw_t))
        p = flat[best_i]
        d = haversine(float(e["latitude"]), float(e["longitude"]), p[0], p[1])
        if d > radius * 0.7:
            bad.append((str(e.get("point_id")), round(d, 1)))
    return bad


def pick_speed(constraints: dict) -> float:
    """取配速窗口偏慢端，避免高速段步幅过大。"""
    lo, hi = parse_pace_window(constraints)
    target_sec = hi * 0.95 if hi > lo else hi  # 略快于最慢限制
    target_sec = max(lo * 1.02, target_sec)
    return round(3600.0 / target_sec, 2)


def clamp_window(constraints: dict, used_s: int) -> int:
    """把结束时刻压进 run_start_time~run_end_time，并留在"今天"。"""
    now = int(time.time()) - 150
    start_limit = int(constraints.get("run_start_time") or 0)
    end_limit = int(constraints.get("run_end_time") or 86400)
    today0 = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    run_start = int(today0) + start_limit
    run_end = int(today0) + end_limit
    end = min(now, run_end - 30)
    if end - used_s < run_start:
        end = run_start + used_s + 120
        if end > now:
            raise SystemExit(
                f"时间窗不够：{used_s/60:.0f} 分钟的记录放不进 "
                f"{start_limit//3600}:00~{end_limit//3600}:00"
            )
    return end


# --------------------------------------------------------------------------- #
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="一键乐跑")
    ap.add_argument("--session", default="session.json")
    ap.add_argument("--distance", type=float, default=20.0, help="目标里程 km")
    ap.add_argument("--speed", type=float, default=0.0, help="km/h，0=按配速窗口自动")
    ap.add_argument("--vertices", default="", help="手动指定跑道顶点 lat,lng;...")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--gyr-hz", type=int, default=25, help="陀螺采样率，长距离建议 10~25")
    ap.add_argument("--auto-refresh", action="store_true", default=True, help="token 失效时自动重抓（默认开）")
    ap.add_argument("--no-refresh", dest="auto_refresh", action="store_false")
    ap.add_argument("--real", action="store_true", help="按真实时长等待到点再提交（默认不等待，生成完直接提交）")
    ap.add_argument("--end-now", action="store_true",
                    help="立即提交：结束时刻设为 60 秒前（不等真实时长，时间仍自洽）")
    ap.add_argument("--end-at", default="",
                    help="指定结束时刻（epoch 秒 或 'YYYY-MM-DD HH:MM'），立即提交不等待")
    ap.add_argument("--cp-epoch", action="store_true", help="打卡点 time 用 epoch 秒（而非相对秒）")
    ap.add_argument("--no-jitter", action="store_true", help="关闭每日配速/朝向随机（可复现）")
    ap.add_argument("--road", action="store_true", help="用腾讯位置服务路线规划生成真实道路环路")
    ap.add_argument("--road-radius", type=float, default=80.0, help="道路环垂直展开半径（米）")
    ap.add_argument("--road-key", default="", help="腾讯位置服务 key（默认内置/环境变量）")
    ap.add_argument("--road-mode", default="bicycling", choices=("bicycling", "driving", "walking"),
                    help="腾讯路线规划方式：bicycling 沿道路（默认）/ walking 步行")
    ap.add_argument("--out-dir", default="")
    args = ap.parse_args(argv)

    sess = UserSession.load(args.session)
    cli = LpClient(sess)
    print("[1/5] 拉约束 …", flush=True)
    ok, data = cli.before_run()
    if not ok:
        print(f"[WARN] beforeRunV260 失败：{data}")
        if not args.auto_refresh:
            return 2
        print("[1/5] token 失效，尝试自动重抓 …")
        import lp_refresh

        if not lp_refresh.refresh(args.session):
            print("[FAIL] 重抓失败（设备不在线 / 微信没登录）")
            return 2
        sess = UserSession.load(args.session)
        cli = LpClient(sess)
        ok, data = cli.before_run()
        if not ok:
            print(f"[FAIL] 重抓后仍然失败：{data}")
            return 2
        print("[OK]  新 token 可用")

    cons = lp_gen.normalize_constraints(data) or {}
    rule = (cons.get("time_rule_arr") or [{}])[0]
    min_d = float(rule.get("min_distance") or 3.0)
    max_d = float(rule.get("max_distance") or 20.0)
    print(
        f"      跑区={cons.get('run_zone_name')} 打卡点={len(cons.get('point_list') or [])} "
        f"里程窗={min_d}~{max_d}km 配速窗={rule.get('pace_str')}"
    )

    distance = min(args.distance, max_d * 0.995)
    if distance < min_d:
        print(f"[FAIL] 目标 {args.distance} km 低于下限 {min_d} km")
        return 2
    speed = args.speed or pick_speed(cons)
    if not args.no_jitter:
        _sr = random.Random(int(datetime.now().strftime("%Y%m%d")) * 7 + 3)
        speed = round(speed * _sr.uniform(0.94, 1.06), 2)
    used_s = int(distance / speed * 3600)

    print(f"[2/5] 排跑道（{distance:.2f} km @ {speed} km/h，约 {used_s//60} 分钟）…", flush=True)
    if args.vertices:
        verts = [[float(a), float(b)] for a, b in (s.split(",") for s in args.vertices.split(";") if s)]
        track_note = "手动顶点"
    elif args.road:
        cons = pretrim_points(cons)
        verts, track_note = derive_road_track(cons, args.road_key or None, args.road_radius,
                                              seed=int(datetime.now().strftime("%Y%m%d")),
                                              mode=args.road_mode)
    else:
        cons = pretrim_points(cons)
        verts, track_note = derive_track(cons, seed=int(datetime.now().strftime("%Y%m%d")))
    cons = trim_points(cons, verts)
    print(f"      {track_note}")

    ok2, _ = cli.before_run()
    t0 = int(time.time())
    if args.end_at:
        _v = args.end_at.strip()
        end_ts = int(_v) if _v.isdigit() else int(datetime.strptime(_v, "%Y-%m-%d %H:%M").timestamp())
        args.real = False
        print(f"[2.5] 立即提交：结束时刻设为 {datetime.fromtimestamp(end_ts):%m-%d %H:%M}", flush=True)
    elif args.end_now:
        end_ts = int(time.time()) - 60
        args.real = False
        print("[2.5] 立即提交：结束时刻设为 60 秒前，生成完直接提交", flush=True)
    else:
        end_ts = t0 + used_s
        if args.real:
            print(f"[2.5] 真实节奏：已开跑，将在 {used_s//60} 分 {used_s%60} 秒后提交", flush=True)
        else:
            print("[2.5] 已开跑（默认不等真实时长，生成完立即提交；--real 可恢复等待）", flush=True)
    print(f"[3/5] 生成 …（结束时刻 {datetime.fromtimestamp(end_ts):%m-%d %H:%M}）", flush=True)
    prefab = lp_gen.build(
        verts,
        distance_km=distance,
        speed_kmh=speed,
        start_epoch=end_ts,
        constraints=cons,
        mobile_model=sess.mobile_model,
        mobile_device_id=sess.mobile_device_id,
        gyr_hz=args.gyr_hz,
        cp_time_epoch=args.cp_epoch,
    )
    stamp = time.strftime("%Y%m%d-%H%M%S")
    out_dir = Path(args.out_dir) if args.out_dir else HERE / "runs" / f"daily-{stamp}"
    out_dir.mkdir(parents=True, exist_ok=True)
    prefab_path = out_dir / "prefab.json"
    prefab_path.write_text(json.dumps(prefab, ensure_ascii=False, indent=2), encoding="utf-8")
    r = prefab["report"]
    print(
        f"      {r['distance_km']}km / {r['used_time_s']}s / 配速{r['avg_pace']} / "
        f"{r['step_num']}步 / 步频{r['cadence_avg']} / 步幅{r['stride_m']}m / 打卡{r['point_num']}"
    )

    # 打卡时刻必须真的落在打卡点半径内（服务端会按轨迹核对，错了就是"打卡点异常"）
    bad = verify_checkpoints(prefab, cons)
    if bad:
        msg = "、".join(f"点{p} 偏差{d}m" for p, d in bad)
        print(f"      [FAIL] 打卡点轨迹核对不通过：{msg}")
        if not args.force:
            return 2
    else:
        print(f"      打卡点轨迹核对通过（半径 {lp_gen.cp_radius(cons):.0f} m）")

    print("[4/5] 预检 …", flush=True)
    problems = S.precheck(prefab)
    for p in problems:
        print(f"      [WARN] {p}")
    if problems and not args.force and not args.dry_run:
        print("[FAIL] 预检未过，中止（--force 可强行提交）")
        return 2

    if args.real:
        left = end_ts - int(time.time())
        while left > 0:
            time.sleep(min(300, left))
            left = end_ts - int(time.time())
            if left > 0:
                print(f"      … 还剩 {left//60} 分 {left%60} 秒", flush=True)
        print("      到点，提交", flush=True)

    # 提交前刷一次 token：微信那边随时可能续期把旧 token 顶掉，
    # 长距离跑动（18~90 分钟）很容易跑到一半就失效
    try:
        import subprocess as _sp

        try:
            from get_token import find_adb, ensure_device
            _adb = find_adb()
            _serial = ensure_device(_adb)
        except SystemExit:
            _adb, _serial = (shutil.which("adb") or r"C:\android-sdk\platform-tools\adb.exe"), ""
        _devs = _sp.run([_adb, "devices"], capture_output=True, text=True, timeout=10).stdout
        _online = [l.split("\t")[0] for l in _devs.splitlines() if l.endswith("device")]
        if _online or _serial:
            _dev = _online[0] if _online else _serial
            print(f"      提交前刷新 token（{_dev}）…")
            # 用 session_pick：候选逐个验证，只有有效才写回；避免把过期的旧 token 盖掉有效 token
            _r = _sp.run([sys.executable, str(HERE / "session_pick.py"),
                          "--serial", _dev, "--out", args.session,
                          "--uid", str(sess.uid)], capture_output=True, text=True, errors="replace", timeout=240)
            if _r.returncode == 0:
                sess = UserSession.load(args.session)
                print("      token 已更新")
        else:
            print("      没有设备在线，跳过 token 刷新")
    except Exception as _exc:  # noqa: BLE001
        print(f"      token 刷新跳过：{_exc}")

    print("[5/5] 提交 …", flush=True)
    argv2 = ["send", "--session", args.session, "--prefab", str(prefab_path)]
    # beforeRunV260 已在开场调用过，这里不再 --session-start（避免重复开跑）
    if args.dry_run:
        argv2.append("--dry-run")
    rc = S.main(argv2)

    receipt = out_dir / "receipt.json"
    if receipt.exists():
        rec = json.loads(receipt.read_text(encoding="utf-8"))
        resp = rec.get("response") or {}
        reason = resp.get("record_failed_reason") or ""
        rid = rec.get("record_id")
        if resp.get("record_status") == 1:
            print(f"\n结论：有效成绩 record_id={rid}，{resp.get('distance')} km / "
                  f"{resp.get('log_num')} 次打卡 —— {reason}")
        elif reason:
            print(f"\n结论：记录已入库 record_id={rid}，但不关联成绩 —— {reason}")
        elif rid:
            print(f"\n结论：有效记录 record_id={rid}，{resp.get('distance')} km / {resp.get('log_num')} 次打卡")
        else:
            print(f"\n结论：未拿到 record_id，回执见 {receipt}")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())





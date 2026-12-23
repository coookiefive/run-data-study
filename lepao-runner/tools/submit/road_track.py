"""用腾讯位置服务（路线规划）把"椭圆跑道"换成真实道路路径。

用法：daily.py --road            # 默认用内置 key
      daily.py --road --road-radius 80
环境变量 LP_TENCENT_KEY 可覆盖内置 key。
"""
from __future__ import annotations

import json
import math
import random
import sys
import urllib.parse
import urllib.request
from pathlib import Path

_HERE = Path(__file__).resolve().parent
for _p in (str(_HERE), str(_HERE.parents[1] / "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from lepao.geo import haversine, meters_per_degree, offset_meters

DEFAULT_KEY = "J7BBZ-XBVLJ-FOYFI-XIL6E-3HXR5-KWBYH"
WALK_URL = "https://apis.map.qq.com/ws/direction/v1/walking/"
BICYCLE_URL = "https://apis.map.qq.com/ws/direction/v1/bicycling/"
DRIVE_URL = "https://apis.map.qq.com/ws/direction/v1/driving/"


def _key(key: str | None = None) -> str:
    import os

    return key or os.environ.get("LP_TENCENT_KEY") or DEFAULT_KEY


def decode_polyline(coors: list) -> list[tuple[float, float]]:
    """腾讯 polyline 压缩格式：[lat0, lng0, dlat1*1e6, dlng1*1e6, ...]"""
    if not coors or len(coors) < 2:
        return []
    out = [(float(coors[0]), float(coors[1]))]
    lat, lng = out[0]
    i = 2
    while i + 1 < len(coors):
        lat += float(coors[i]) / 1_000_000.0
        lng += float(coors[i + 1]) / 1_000_000.0
        out.append((lat, lng))
        i += 2
    return out


def _route(url: str, from_ll: tuple[float, float], to_ll: tuple[float, float],
           key: str | None = None, timeout: float = 15.0) -> tuple[list[tuple[float, float]], float]:
    q = urllib.parse.urlencode({
        "from": f"{from_ll[0]:.6f},{from_ll[1]:.6f}",
        "to": f"{to_ll[0]:.6f},{to_ll[1]:.6f}",
        "key": _key(key),
    })
    req = urllib.request.Request(url + "?" + q, headers={"User-Agent": "lepao/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read().decode("utf-8"))
    if int(data.get("status", -1)) != 0:
        raise RuntimeError(f"腾讯路线规划失败: {data.get('status')} {data.get('message')}")
    routes = (data.get("result") or {}).get("routes") or []
    if not routes:
        raise RuntimeError("腾讯路线规划无结果")
    rt = routes[0]
    pts = decode_polyline(rt.get("polyline") or [])
    dist = float(rt.get("distance") or 0.0)
    return pts, dist


def walking(from_ll: tuple[float, float], to_ll: tuple[float, float],
            key: str | None = None, timeout: float = 15.0) -> tuple[list[tuple[float, float]], float]:
    """一次步行路线规划，返回 (折线点列, 距离米)。"""
    return _route(WALK_URL, from_ll, to_ll, key, timeout)


def bicycling(from_ll: tuple[float, float], to_ll: tuple[float, float],
              key: str | None = None, timeout: float = 15.0) -> tuple[list[tuple[float, float]], float]:
    """一次骑行路线规划：沿道路走，不会像步行那样斜穿校内地块。"""
    return _route(BICYCLE_URL, from_ll, to_ll, key, timeout)


def driving(from_ll: tuple[float, float], to_ll: tuple[float, float],
            key: str | None = None, timeout: float = 15.0) -> tuple[list[tuple[float, float]], float]:
    """一次驾车路线规划：严格走车行道。"""
    return _route(DRIVE_URL, from_ll, to_ll, key, timeout)


def build_loop(waypoints: list[tuple[float, float]], key: str | None = None,
               inset_ratio: float = 0.35, mode: str = "bicycling") -> list[tuple[float, float]]:
    """waypoints 依次连成环（最后一段回到起点），沿真实道路路径。

    mode: "bicycling"（默认，沿道路）| "walking"（步行，可能斜穿地块）
    """
    if len(waypoints) < 2:
        raise ValueError("至少 2 个航点")
    route = {"bicycling": bicycling, "driving": driving}.get(mode, walking)
    pts: list[tuple[float, float]] = []
    total = 0.0
    n = len(waypoints)
    for i in range(n):
        a = waypoints[i]
        b = waypoints[(i + 1) % n]
        seg, dist = route(a, b, key)
        if not seg:
            raise RuntimeError(f"航点 {i}->{(i+1)%n} 无路径")
        # 腾讯会把航点吸附到最近道路，上一腿的终点和这一腿的起点可能不重合，
        # 缺口用一段真实路线补上，避免出现斜穿地块的直线。
        if pts:
            prev = pts[-1]
            if haversine(prev[0], prev[1], seg[0][0], seg[0][1]) > 0.5:
                bridge, _ = route(prev, seg[0], key)
                if bridge and len(bridge) > 1:
                    pts.extend(bridge[1:])
                    seg = seg[1:]
                else:
                    seg = seg[1:]
            else:
                seg = seg[1:]  # 去掉衔接点重复
        total += dist
        pts.extend(seg)
    # 闭合
    if pts and haversine(*pts[0], *pts[-1]) > 0.5:
        first, _ = route(pts[-1], pts[0], key)
        if first:
            pts.extend(first[1:] or first)
    return _dedupe(pts)


def _dedupe(pts: list[tuple[float, float]], eps: float = 1e-6) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for p in pts:
        if not out or abs(p[0] - out[-1][0]) > eps or abs(p[1] - out[-1][1]) > eps:
            out.append(p)
    return out


def pick_waypoints(a: tuple[float, float], b: tuple[float, float],
                   radius_m: float = 80.0, rnd: random.Random | None = None,
                   key: str | None = None) -> list[tuple[float, float]]:
    """以 a,b 中点为圆心，取 NE→NW→SW→SE 四个街角，再回到 a。

    这样生成的环是绕街区一圈的真实道路，而不是在一条街上往返。
    """
    rnd = rnd or random.Random()
    mlat = (a[0] + b[0]) / 2
    mlng = (a[1] + b[1]) / 2
    rn = max(radius_m, 60.0)
    corners = [
        offset_meters(mlat, mlng, rn, rn),
        offset_meters(mlat, mlng, rn, -rn),
        offset_meters(mlat, mlng, -rn, -rn),
        offset_meters(mlat, mlng, -rn, rn),
    ]
    corners = [offset_meters(c[0], c[1], rnd.uniform(-12, 12), rnd.uniform(-12, 12)) for c in corners]
    return corners


def length_m(pts: list[tuple[float, float]], closed: bool = True) -> float:
    if len(pts) < 2:
        return 0.0
    total = 0.0
    for i in range(1, len(pts)):
        total += haversine(pts[i - 1][0], pts[i - 1][1], pts[i][0], pts[i][1])
    if closed:
        total += haversine(pts[-1][0], pts[-1][1], pts[0][0], pts[0][1])
    return total


def inside_poly(pt: tuple[float, float], poly: list[tuple[float, float]]) -> bool:
    """poly 为 [(lng, lat)]。"""
    lng, lat = pt[1], pt[0]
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


def _nearest_on_path(pts: list[tuple[float, float]], cp: tuple[float, float]):
    """返回 (距离, 段序号, 段内投影点)。"""
    best = (1e18, 0, pts[0])
    for i in range(len(pts) - 1):
        a, b = pts[i], pts[i + 1]
        m_lat, m_lon = meters_per_degree(a[0])
        bx, by = (b[1] - a[1]) * m_lon, (b[0] - a[0]) * m_lat
        px, py = (cp[1] - a[1]) * m_lon, (cp[0] - a[0]) * m_lat
        den = bx * bx + by * by
        t = 0.0 if den <= 1e-12 else max(0.0, min(1.0, (px * bx + py * by) / den))
        q = (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)
        d = haversine(q[0], q[1], cp[0], cp[1])
        if d < best[0]:
            best = (d, i, q)
    return best


def attach_checkpoints(loop: list[tuple[float, float]],
                       checkpoints: list[tuple[float, float]],
                       radius_m: float = 25.0):
    """把够不到的打卡点用一段短支路接进环路（出发并折返），返回 (新环, 说明)。

    腾讯路线会吸附到最近道路，离打卡点可能 30-40 m，超过服务端 30 m 判定半径，
    所以对够不到的点，在最近的路段点上补一段直连折返。
    """
    pts = list(loop)
    notes = []
    for cp in checkpoints:
        best_d, i, q = _nearest_on_path(pts, cp)
        if best_d <= radius_m:
            continue
        spur = [q, cp, q]
        pts = pts[:i + 1] + spur + pts[i + 1:]
        notes.append(f"接头({best_d:.0f}m)")
    return _dedupe(pts), ("；".join(notes) if notes else "")


def nearest(pts: list[tuple[float, float]], cp: tuple[float, float]) -> float:
    return min(haversine(q[0], q[1], cp[0], cp[1]) for q in pts) if pts else 1e18


# 公大团河校区：绕南田径场街区的四个路口（实测在车行道上）
CAMPUS_CENTER = (39.7662, 116.3688)
CAMPUS_ROAD_LOOP = [
    (39.76703, 116.36716),   # 创新道 × 西侧路
    (39.76698, 116.36992),   # 创新道东端（明德路北口）
    (39.76506, 116.36987),   # 勤奋道东端
    (39.76506, 116.36717),   # 勤奋道西端
]


def campus_waypoints(a: tuple[float, float], b: tuple[float, float]):
    """如果打卡点在公大团河南田径场附近，返回实测的路口航点；否则 None。"""
    mlat = (a[0] + b[0]) / 2
    mlng = (a[1] + b[1]) / 2
    if haversine(mlat, mlng, *CAMPUS_CENTER) <= 300:
        return list(CAMPUS_ROAD_LOOP)
    return None


# 公大团河：田径场西侧那条小路（腾讯路网里没有，实地有）。
# 从勤奋道北侧沿小路向北走到田径场西北角，再向东 40 m 到 36 号打卡点。
CAMPUS_LANE = [
    (39.76506, 116.36787),
    (39.76560, 116.36795),
    (39.76620, 116.36797),
    (39.76664, 116.36797),
    (39.766665, 116.368404),   # 36 号打卡点
]


def add_campus_lane(loop: list[tuple[float, float]]):
    """在环路上接入田径场西侧小路，绕到 36 号点再折返。"""
    d, i, q = _nearest_on_path(loop, CAMPUS_LANE[0])
    if d > 60:
        return loop, ""
    path = [q] + CAMPUS_LANE
    back = list(reversed(path))[1:]
    pts = loop[:i + 1] + path[1:] + back + loop[i + 1:]
    return _dedupe(pts), f"西侧小路接头({d:.0f}m)"

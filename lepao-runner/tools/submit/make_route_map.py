"""把 road_track 生成的环路画到腾讯静态地图上，输出路线图 PNG。

用法: python make_route_map.py [route.json] [out.png]
"""
from __future__ import annotations

import json
import math
import sys
import urllib.parse
import urllib.request

from PIL import Image, ImageDraw, ImageFont

KEY = "J7BBZ-XBVLJ-FOYFI-XIL6E-3HXR5-KWBYH"
TILE = 256


def merc(lat: float, lng: float, zoom: int, scale: int = 2) -> tuple[float, float]:
    n = TILE * (2 ** zoom) * scale
    x = (lng + 180.0) / 360.0 * n
    s = math.sin(math.radians(lat))
    y = (0.5 - math.log((1 + s) / (1 - s)) / (4 * math.pi)) * n
    return x, y


def fetch_static(center, zoom, size=640, scale=2):
    q = urllib.parse.urlencode({
        "center": f"{center[0]:.6f},{center[1]:.6f}",
        "zoom": str(zoom), "size": f"{size}x{size}", "scale": str(scale), "key": KEY,
    })
    url = "https://apis.map.qq.com/ws/staticmap/v2/?" + q
    with urllib.request.urlopen(url, timeout=25) as r:
        return Image.open(r).convert("RGB")


def font(size: int):
    for p in (r"C:\Windows\Fonts\msyh.ttc", r"C:\Windows\Fonts\simhei.ttf"):
        try:
            return ImageFont.truetype(p, size)
        except OSError:
            continue
    return ImageFont.load_default()


def main():
    route = json.load(open(sys.argv[1] if len(sys.argv) > 1 else "route.json", encoding="utf-8"))
    out = sys.argv[2] if len(sys.argv) > 2 else "route_map.png"
    verts = [(float(a), float(b)) for a, b in route["verts"]]
    cps = route.get("checkpoints") or []
    zone = route.get("zone") or []

    lat = [p[0] for p in verts]
    lng = [p[1] for p in verts]
    center = ((min(lat) + max(lat)) / 2, (min(lng) + max(lng)) / 2)
    zoom, size, scale = 18, 640, 2
    img = fetch_static(center, zoom, size, scale)
    W, H = img.size
    scale_eff = max(1, W // size)   # 腾讯可能忽略 scale 参数，按实际图片尺寸换算
    TOP = 84
    Hmap = H
    canvas = Image.new("RGB", (W, H + TOP), (255, 255, 255))
    canvas.paste(img, (0, TOP))
    img = canvas
    H = img.size[1]

    def to_px(ll):
        x, y = merc(ll[0], ll[1], zoom, scale_eff)
        cx, cy = merc(center[0], center[1], zoom, scale_eff)
        return (W / 2 + (x - cx), TOP + Hmap / 2 + (y - cy))

    d = ImageDraw.Draw(img, "RGBA")

    # 跑区多边形
    if zone:
        zp = []
        for item in zone:
            xy = str(item).split(",")
            zp.append(to_px((float(xy[1]), float(xy[0]))))
        d.line(zp + [zp[0]], fill=(0, 120, 255, 150), width=4)

    # 路线：白色描边 + 蓝色主线
    pts = [to_px(p) for p in verts]
    d.line(pts + [pts[0]], fill=(255, 255, 255, 230), width=11, joint="curve")
    d.line(pts + [pts[0]], fill=(25, 118, 210, 255), width=6, joint="curve")

    # 起点（绿）与各节点小圆
    for i, (x, y) in enumerate(pts):
        r = 5 if i else 9
        col = (46, 204, 113, 255) if i == 0 else (255, 255, 255, 255)
        d.ellipse([x - r, y - r, x + r, y + r], fill=col, outline=(25, 118, 210, 255), width=2)

    f_big, f_small = font(26), font(20)
    # 打卡点
    for c in cps:
        x, y = to_px((float(c["lat"]), float(c["lng"])))
        d.ellipse([x - 10, y - 10, x + 10, y + 10], fill=(231, 76, 60, 255), outline=(255, 255, 255, 255), width=3)
        label = f"{c['id']} {c.get('name', '')}"
        tw = d.textlength(label, font=f_small)
        tx = x + 14 if x + 14 + tw < W - 8 else x - 14 - tw
        ty = y - 26
        d.text((tx, ty), label, font=f_small, fill=(0, 0, 0, 255),
               stroke_width=3, stroke_fill=(255, 255, 255, 255))

    # 标题条
    d.rectangle([0, 0, W, 74], fill=(255, 255, 255, 215))
    d.text((18, 12), "公大跑者 · 道路环路", font=f_big, fill=(20, 20, 20, 255))
    d.text((18, 46), f"环路 {route.get('loop_m', 0):.0f} m · 节点 {len(verts)} · 起点绿色圆点 · 红点为打卡点",
           font=f_small, fill=(60, 60, 60, 255))

    # 比例尺（水平方向每像素米数）
    m_lng, _ = 111320 * math.cos(math.radians(center[0])), 1.0
    mpp = 156543.03392 * math.cos(math.radians(center[0])) / (2 ** zoom) / scale
    bar = 100 / mpp
    x0, y0 = W - 20 - bar, H - 40
    d.rectangle([x0, y0, x0 + bar, y0 + 8], fill=(20, 20, 20, 255))
    d.text((x0, y0 - 30), "100 m", font=f_small, fill=(0, 0, 0, 255),
           stroke_width=3, stroke_fill=(255, 255, 255, 255))

    img.save(out)
    print("saved", out, img.size)


if __name__ == "__main__":
    main()

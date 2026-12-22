#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
fetch_citygeo.py — 自动生成足迹地图的「省界」与「城市边界」矢量底图数据

完全自动，无需硬编码城市列表：
  1. 读取 assets/js/real_tracks.js 的全部 GPS 轨迹起点 [lat, lng]
  2. 从 DataV.GeoAtlas 下载 34 个省级 _full.json（含下辖地级市边界）与 100000_full.json（省界+九段线）
  3. 用点在多边形内判定，自动找出轨迹覆盖的地级市 adcode，只保留命中城市的边界
  4. DP 简化后输出：
       assets/js/real_provincegeo.js  → window.REAL_PROVINCEGEO（34 省级 + 九段线，全国矢量底板）
       assets/js/real_citygeo.js      → window.REAL_CITYGEO（实际到访城市的边界，城市热力图）

坐标系：DataV.GeoAtlas GCJ-02（与轨迹一致）。原始响应缓存在 tools/.geo_cache/，
        避免每次同步重复下载 ~7MB；--refresh 可强制刷新缓存。

用法：
  /Users/yuanpengtao/opt/anaconda3/bin/python tools/fetch_citygeo.py
  /Users/yuanpengtao/opt/anaconda3/bin/python tools/fetch_citygeo.py --refresh
"""
import json
import math
import os
import sys
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, ".."))
CACHE = os.path.join(HERE, ".geo_cache")
OUT_PROVINCE = os.path.join(ROOT, "assets", "js", "real_provincegeo.js")
OUT_CITY = os.path.join(ROOT, "assets", "js", "real_citygeo.js")
TRACKS = os.path.join(ROOT, "assets", "js", "real_tracks.js")

BASE = "https://geo.datav.aliyun.com/areas_v3/bound/{}.json"
ROUND_CITY = 4
ROUND_PROV = 3
EPS_CITY = 0.004       # ~400m
EPS_PROV = 0.012       # ~1.2km，省界底板适度粗化以控体积
# 直辖市 / 特别行政区：_full 是区县，市级轮廓要用不带 _full 的 {adcode}.json
MUNICIPALITIES = {"110000", "120000", "310000", "500000", "810000", "820000"}
# 不参与地级市遍历的省级（无 _full 下级或境外）
SKIP_PROV = {"810000", "820000", "710000"}


def _round_pt(p, nd):
    return [round(p[0], nd), round(p[1], nd)]


def _perp_dist(p, a, b):
    ax, ay = a; bx, by = b; px, py = p
    dx, dy = bx - ax, by - ay
    if dx == 0 and dy == 0:
        return math.hypot(px - ax, py - ay)
    t = ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)
    t = max(0.0, min(1.0, t))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def _dp(points, eps):
    if len(points) < 3:
        return points
    keep = [False] * len(points)
    keep[0] = keep[-1] = True
    stack = [(0, len(points) - 1)]
    while stack:
        i, j = stack.pop()
        if j <= i + 1:
            continue
        dmax, idx = 0.0, -1
        for k in range(i + 1, j):
            d = _perp_dist(points[k], points[i], points[j])
            if d > dmax:
                dmax, idx = d, k
        if dmax > eps:
            keep[idx] = True
            stack.append((i, idx)); stack.append((idx, j))
    return [p for p, k in zip(points, keep) if k]


def simplify_coords(coords, eps, nd):
    if isinstance(coords[0][0], (int, float)):
        pts = [_round_pt(p, nd) for p in coords]
        out = _dp(pts, eps)
        return out if len(out) >= 4 else pts
    return [simplify_coords(c, eps, nd) for c in coords]


def fetch(key, refresh=False):
    """带磁盘缓存的 DataV GeoJSON 下载"""
    os.makedirs(CACHE, exist_ok=True)
    path = os.path.join(CACHE, key.replace("_", "__") + ".json")
    if os.path.exists(path) and not refresh:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    url = BASE.format(key)
    last = None
    for i in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "workouts-page/1.0"})
            with urllib.request.urlopen(req, timeout=20) as r:
                data = json.loads(r.read().decode("utf-8"))
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, separators=(",", ":"))
            return data
        except Exception as e:  # noqa: BLE001
            last = e
            print(f"  retry {i + 1}/3 for {key}: {e}", file=sys.stderr)
    raise SystemExit(f"下载失败 {key}: {last}")


def feat_bbox(geom):
    b = [181, 91, -181, -91]
    polys = [geom["coordinates"]] if geom["type"] == "Polygon" else geom.get("coordinates", [])

    def walk(ring):
        for x, y in ring:
            if x < b[0]: b[0] = x
            if y < b[1]: b[1] = y
            if x > b[2]: b[2] = x
            if y > b[3]: b[3] = y

    for poly in polys:
        if poly and poly[0]:
            walk(poly[0])
    return b


def point_in_ring(x, y, ring):
    inside = False
    for i in range(len(ring) - 1):
        xi, yi = ring[i]
        xj, yj = ring[i + 1]
        if ((yi > y) != (yj > y)) and (x < (xj - xi) * (y - yi) / (yj - yi) + xi):
            inside = not inside
    return inside


def point_in_geom(x, y, geom):
    polys = [geom["coordinates"]] if geom["type"] == "Polygon" else geom.get("coordinates", [])
    for poly in polys:
        in_poly = False
        for ring in poly:
            if point_in_ring(x, y, ring):
                in_poly = not in_poly
        if in_poly:
            return True
    return False


def read_track_starts():
    s = open(TRACKS, encoding="utf-8").read()
    s = s[s.index("["):].rstrip().rstrip(";")
    tracks = json.loads(s)
    # 轨迹点为 [lat, lng]，起点即归属城市
    return [(t[0][1], t[0][0]) for t in tracks if t and len(t) >= 2]


def pick_features(data, eps, nd):
    out = []
    for f in data.get("features") or []:
        props = f.get("properties") or {}
        geom = f.get("geometry") or {}
        if not geom.get("coordinates"):
            continue
        out.append({
            "type": "Feature",
            "properties": {
                "adcode": props.get("adcode"),
                "name": props.get("name", ""),
                "adchar": props.get("adchar", ""),
            },
            "geometry": {
                "type": geom["type"],
                "coordinates": simplify_coords(geom["coordinates"], eps, nd),
            },
            "_bbox": feat_bbox(geom),
        })
    return out


def write_js(path, comment, features, with_bbox=False):
    clean = []
    for f in features:
        item = {k: v for k, v in f.items() if k != "_bbox"}
        clean.append(item)
    fc = {"type": "FeatureCollection", "features": clean}
    body = json.dumps(fc, ensure_ascii=False, separators=(",", ":"))
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("// " + comment + "\n")
        fh.write("window." + ("REAL_PROVINCEGEO" if "province" in path else "REAL_CITYGEO") + " = " + body + ";\n")
    print(f"输出 {os.path.basename(path)}（{os.path.getsize(path) / 1024:.0f} KB，{len(clean)} features）")


def main():
    refresh = "--refresh" in sys.argv
    starts = read_track_starts()
    print(f"读取轨迹起点 {len(starts)} 个")

    # 1) 省级边界（含九段线 100000_JD）→ 全国矢量底板
    prov_raw = fetch("100000_full", refresh)
    prov_feats = pick_features(prov_raw, EPS_PROV, ROUND_PROV)
    write_js(
        OUT_PROVINCE,
        "由 tools/fetch_citygeo.py 自动生成（数据源 DataV.GeoAtlas，含省级行政区与九段线，GCJ-02，已 DP 简化），请勿手动编辑",
        prov_feats,
    )

    # 2) 遍历省级 _full 取全部地级市边界，用轨迹起点自动筛选命中城市
    city_pool = []
    for pf in prov_feats:
        ad = str(pf["properties"]["adcode"])
        if pf["properties"].get("adchar") == "JD" or ad in SKIP_PROV:
            continue
        key = ad if ad in MUNICIPALITIES else ad + "_full"
        try:
            raw = fetch(key, refresh)
        except SystemExit:
            print(f"⚠️ 跳过 {key}")
            continue
        feats = pick_features(raw, EPS_CITY, ROUND_CITY)
        city_pool.extend(feats)
        print(f"  {ad} {pf['properties']['name']} → {len(feats)} 个下级边界")

    # 直辖市/港澳补市级整体轮廓（_full 是区县）
    for ad in MUNICIPALITIES:
        try:
            feats = pick_features(fetch(ad, refresh), EPS_CITY, ROUND_CITY)
            city_pool.extend(feats)
        except SystemExit:
            pass

    # 建 bbox 索引，点在多边形内判定命中
    idx = [{"f": f, "b": f["_bbox"]} for f in city_pool]
    hit = {}
    for x, y in starts:
        for it in idx:
            b = it["b"]
            if x < b[0] or x > b[2] or y < b[1] or y > b[3]:
                continue
            if not point_in_geom(x, y, it["f"]["geometry"]):
                continue
            ad = it["f"]["properties"]["adcode"]
            if ad not in hit:
                hit[ad] = it["f"]
            break

    # 按 adcode 去重，保留命中城市
    city_feats = sorted(hit.values(), key=lambda f: str(f["properties"]["adcode"]))
    print(f"轨迹命中 {len(city_feats)} 个城市边界：{', '.join(f['properties']['name'] for f in city_feats)}")
    write_js(
        OUT_CITY,
        "由 tools/fetch_citygeo.py 自动生成（从真实 GPS 轨迹自动反查，数据源 DataV.GeoAtlas，GCJ-02，已 DP 简化），请勿手动编辑",
        city_feats,
    )


if __name__ == "__main__":
    main()

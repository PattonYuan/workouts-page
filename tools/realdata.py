#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
realdata.py — 真实运动数据的统一读写（被 sync_coros.py / sync_keep.py 共用）

负责把各平台的活动合并写入 assets/js/real_data.js（window.REALDATA）。
多平台分别运行各自的脚本时，活动会累加而非互相覆盖（按 日期|标题|距离|时长 去重）。
"""
import json
import os


def _load_tracks(path):
    """读取与 real_data.js 同目录、按活动顺序对齐的轨迹文件 real_tracks.js。
    返回轨迹数组（与活动一一对应，无轨迹处为 null）；文件不存在返回 None。"""
    tp = os.path.join(os.path.dirname(path), "real_tracks.js")
    if not os.path.exists(tp):
        return None
    try:
        with open(tp, encoding="utf-8") as f:
            txt = f.read()
        s = txt.index("[")
        e = txt.rindex("]") + 1
        return json.loads(txt[s:e])
    except Exception:
        return None


def load_existing(path):
    """读取已有的 real_data.js，解析出 window.REALDATA 内容。
    轨迹拆分存储在 real_tracks.js，这里自动合回活动上（保证增量合并不丢轨迹）。"""
    if not os.path.exists(path):
        return {"profile": None, "activities": [], "checkins": []}
    try:
        with open(path, encoding="utf-8") as f:
            txt = f.read()
        marker = txt.index("window")
        s = txt.index("{", marker)
        e = txt.rindex("}") + 1
        data = json.loads(txt[s:e])
    except Exception:
        return {"profile": None, "activities": [], "checkins": []}
    tracks = _load_tracks(path)
    if tracks:
        for a, t in zip(data.get("activities", []), tracks):
            if t:
                a["track"] = t
    return data


def _key(a):
    return f"{a.get('date')}|{a.get('title')}|{a.get('distanceKm')}|{a.get('movingTimeSec')}"


# 平台优先级：高驰数据更准（含真实标题/心率/GPS），重复时以高驰为准
_SOURCE_RANK = {"coros": 2, "keep": 1}


def _rank(src):
    return _SOURCE_RANK.get(src or "", 0)


# 训练动作名片段 → 习惯打卡 item 键（与 fetch_keep.TRAINING_HABIT_MAP 保持一致）
_HABIT_NAME_MAP = {
    "平板支撑": "plank",
    "俯卧撑": "pushup",
    "卷腹": "situp",
    "仰卧起坐": "situp",
    "深蹲": "squat",
}


def _habit_key_from_name(name):
    for kw, key in _HABIT_NAME_MAP.items():
        if kw in (name or ""):
            return key
    return None


def derive_checkins(activities):
    """兜底：从已有 activities 按动作名关键词派生打卡记录。

    保证即使 fetch_keep 未传 checkins（或训练类来自高驰），打卡板块仍有数据。
    返回 [{item, date, reps, sec}, ...]，按 (item,date) 去重。
    注意：活动本身不含真实次数（Keep 的 actualRep 只在详情接口里有），
    因此这里 reps 恒为 None，时长放 sec —— 严禁拿时长秒数冒充次数。
    """
    out = []
    seen = set()
    for a in activities:
        key = _habit_key_from_name(a.get("title"))
        if not key:
            continue
        date = a.get("date")
        ck = (key, date)
        if ck in seen:
            continue
        seen.add(ck)
        sec = a.get("movingTimeSec") or None
        out.append({"item": key, "date": date, "reps": None, "sec": int(sec) if sec else None})
    return out


# Keep 在无真实 GPS 信号（室内训练 / 手动记录 / 信号丢失）时，会把整条轨迹钉在固定
# 回退坐标 [39.908201, 116.390984]（北京）。这些退化轨迹若写入，会把本不在北京的活动
# 错误归因到北京，污染足迹地图 / 城市热度。这里在合并时直接清空这类轨迹。
# 判定用 6 位小数精确相等（而非模糊半径），避免误伤真实落在北京、坐标各异的活动。
_KEEP_DEFAULT_COORD = (39.908201, 116.390984)


def _sanitize_track(track):
    """清空 Keep 回退坐标的退化轨迹；正常轨迹原样返回；None/空轨迹原样返回。"""
    if not track or len(track) < 1:
        return track
    dlat, dlng = _KEEP_DEFAULT_COORD
    if all(round(p[0], 6) == dlat and round(p[1], 6) == dlng for p in track):
        return None
    return track


def _time_min(t):
    """把活动记录的 time 字段（"HH:MM"）解析为当日分钟数；缺失/非法返回 None。

    用于 _fuzzy_dup 的时间维度判重：同一天两次真实不同的运动（如早晚各一次健走）
    开始时间必然相隔较远，不能仅凭距离/时长相近就判为同一条。
    """
    if not t:
        return None
    try:
        s = str(t).strip()
        if ":" in s:
            h, m = s.split(":", 1)
            return int(h) * 60 + int(m)
        return int(float(s))
    except Exception:  # noqa: BLE001
        return None


def _fuzzy_dup(new, existing):
    """跨平台重复判定（用于 Coros→Keep 同步场景）。

    当两条记录 同日 + 同运动类型 + 距离接近 + 时长接近 时，视为同一次运动，
    即使标题/数值因导出方式不同而有差异，也判定为重复。
    """
    if not new.get("date") or new.get("date") != existing.get("date"):
        return False
    if new.get("type") != existing.get("type"):
        return False
    # 时间维度（2026-12-10 踩坑）：同日同类型但开始时间相差较大 → 两次真实不同的运动，
    # 不能判重。否则同一天早晚两次健走（距离/时长恰好接近）会被同源覆盖丢一条。
    _tn, _te = _time_min(new.get("time")), _time_min(existing.get("time"))
    if _tn is not None and _te is not None and abs(_tn - _te) > 30:
        return False
    nd, ed = new.get("distanceKm") or 0, existing.get("distanceKm") or 0
    nt, et = new.get("movingTimeSec") or 0, existing.get("movingTimeSec") or 0
    # 距离容差：0.3km 或 3%，取较大者
    if abs(nd - ed) > max(0.3, 0.03 * max(nd, ed, 1)):
        return False
    # 时长容差：120s 或 5%，取较大者
    if abs(nt - et) > max(120, 0.05 * max(nt, et, 1)):
        return False
    # 无距离的活动（训练/核心动作，distance≈0）必须按动作名去重：同日同类但不同动作
    # （如 卷腹 vs 俯卧撑）时长往往相近，若只靠时间容差会被误判为同一条而互相覆盖、丢失记录。
    if max(nd, ed) < 0.01:
        nk = _habit_key_from_name(new.get("title")) or (new.get("title") or "").strip()
        ek = _habit_key_from_name(existing.get("title")) or (existing.get("title") or "").strip()
        if nk and ek and nk != ek:
            return False
    return True


# 运动大类归并：Apple Watch 经 Keep 记录的 type 与高驰可能不同（如 高驰 hike「徒步」
# 对应 Keep walk「户外行走」、高驰 ride 对应 Keep cycling），但它们是同一场运动。
# 按运动大类归并后再判重，避免「同日同运动、不同 type 字符串」被漏判为两条。
_SPORT_GROUP = {
    "run": "run",
    "walk": "walk", "hike": "walk",
    "ride": "ride", "cycling": "ride",
    "moto": "moto",
    "workout": "workout", "training": "workout", "strength": "workout",
    "swim": "swim",
}


def _group(t):
    return _SPORT_GROUP.get(t, t or "")


def _coros_overlap_dup(keep_a, coros_acts):
    """时间重叠去重（Coros 优先）：在 coros_acts 中找与 keep_a 同一场运动的记录。

    判定：同日 + 同运动大类 + 距离相近。
      · max(距离) < 0.5km 不判重，避免 0km 力量训练与短距离跑步被误删；
      · 距离容差 max(0.5km, 15%)，覆盖两设备 GPS 漂移。
    命中返回那条高驰记录（供审计），否则返回 None。
    """
    kg = _group(keep_a.get("type"))
    if not kg:
        return None
    kd = keep_a.get("distanceKm") or 0
    for c in coros_acts:
        if c.get("date") != keep_a.get("date"):
            continue
        if _group(c.get("type")) != kg:
            continue
        cd = c.get("distanceKm") or 0
        if max(kd, cd) < 0.5:
            continue
        if abs(kd - cd) <= max(0.5, 0.15 * max(kd, cd, 1)):
            return c
    return None


def _rebuild_checkins(activities, existing_checkins, incoming_checkins):
    """由合并后的活动重建打卡列表（按 动作+日期 去重）。

    字段语义（勿混）：
      · reps = 真实次数（俯卧撑/卷腹/深蹲，来自 Keep traininglog 的 actualRep）；
      · sec  = 时长秒数（全部动作都有；平板支撑只有秒数没有次数）。
    reps 与 sec 严格分开：历史上曾把时长秒数回退成"次数"存进 reps，导致
    统计口径错乱（如"卷腹 240 个"实为 240 秒）。重建时优先沿用既有/传入值，
    活动级信息只用于补 sec（活动不含真实次数）。
    """
    reps = {}
    sec = {}
    for c in (existing_checkins or []):
        ik = (c.get("item"), c.get("date"))
        if c.get("reps") is not None:
            reps[ik] = int(c["reps"])
        if c.get("sec") is not None:
            sec[ik] = int(c["sec"])
    for c in (incoming_checkins or []):
        ik = (c.get("item"), c.get("date"))
        if c.get("reps") is not None:
            reps[ik] = int(c["reps"])
        if c.get("sec") is not None:
            sec[ik] = int(c["sec"])
    # 同日同动作可能有多条活动（如早晚各一次卷腹）：sec 累加，reps 取首个非空
    agg = {}
    order = []
    for a in activities:
        hk = _habit_key_from_name(a.get("title"))
        if not hk:
            continue
        ck = (hk, a.get("date"))
        if ck not in agg:
            agg[ck] = {"sec": 0, "reps": None}
            order.append(ck)
        agg[ck]["sec"] += int(a.get("movingTimeSec") or 0)
        if agg[ck]["reps"] is None and a.get("reps"):
            agg[ck]["reps"] = int(a["reps"])
    out = []
    for ck in order:
        e = agg[ck]
        r = reps.get(ck) if reps.get(ck) is not None else e["reps"]
        s = sec.get(ck) if sec.get(ck) is not None else e["sec"]
        out.append({
            "item": ck[0],
            "date": ck[1],
            "reps": int(r) if r else None,
            "sec": int(s) if s else None,
        })
    return out


def merge_and_write(new_activities, profile=None, checkins=None, out_path=None, source=None,
                    replace_source=False):
    """replace_source=True 时，先剔除该 source 的全部既有记录再合并（整源重建）。

    适用场景：解析逻辑变化导致同一批活动的 type/title 整体改变（如高驰摩托骑行
    从 workout 纠正为 moto）。_fuzzy_dup 要求 type 相同才判重，此时旧记录匹配不到
    新记录，会被当成新活动 append，产生 11 条幽灵重复。整源重建可避免。
    注意：会丢弃历史上被本源覆盖掉的其它来源记录（同场运动只保留本源那条），
    恢复这些记录需要重跑对应来源的同步脚本。
    """
    if out_path is None:
        here = os.path.dirname(os.path.abspath(__file__))
        out_path = os.path.join(here, "..", "assets", "js", "real_data.js")
    out_path = os.path.abspath(out_path)

    data = load_existing(out_path)

    # 合并策略（增量友好）：
    #   · 保留全部既有活动（含本源历史），不再「整源丢弃」——
    #     否则增量同步时本源只返回新活动，会把历史全清掉（曾导致 Keep 3500+ 记录丢失）。
    #   · 遍历本次新增活动，按以下规则并入 merged（初始为全部既有记录）：
    #       - 同源(模糊相同) → 用新拉取的覆盖旧记录（允许更新/重分类）；
    #       - 跨源模糊重复 → 既有优先级 >= 本次则丢弃本次，否则用本次覆盖既有。
    #   即「高驰的轨迹优先」：同场运动两平台都有时只保留高驰那条；本源重拉则原地更新。
    if replace_source and source:
        before = len(data["activities"])
        data["activities"] = [o for o in data["activities"] if (o.get("source") or "") != source]
        print(f"♻️  整源重建：剔除既有 source={source} 记录 {before - len(data['activities'])} 条，"
              f"保留其它来源 {len(data['activities'])} 条")
    merged = list(data["activities"])
    for a in new_activities:
        a_src = source or a.get("source") or ""
        a_rank = _rank(a_src)
        handled = False
        for i, o in enumerate(merged):
            if not _fuzzy_dup(a, o):
                continue
            o_src = o.get("source") or ""
            o_rank = _rank(o_src)
            if o_src == a_src:
                # 同源：以新拉取的覆盖旧记录（允许更新/重分类）
                merged[i] = a
            elif o_rank >= a_rank:
                # 跨源且既有优先级更高或相等 → 丢弃本次，保留既有
                print(f"↺ 去重跳过（与 {o_src} 重复）: {a.get('date')} {a.get('title')} "
                      f"{a.get('distanceKm')}km")
                handled = True
                break
            else:
                # 跨源且本次优先级更高 → 替换既有记录
                print(f"⇄ 以高优先级 {a_src} 覆盖 {o_src}: "
                      f"{a.get('date')} {a.get('title')} {a.get('distanceKm')}km")
                merged[i] = a
            handled = True
            break
        if not handled:
            merged.append(a)

    # 时间重叠去重（Coros 优先）：Keep（Apple Watch / 高驰经 Keep 同步）与高驰直接同步
    # 记录同一场运动时，丢弃 Keep 那条，仅保留高驰。只删 keep、绝不删 coros。
    # 注：活动记录仅含日期不含时分，"时间重叠"在数据层等价于"同一天"。
    coros_acts = [o for o in merged if (o.get("source") or "") == "coros"]
    removed = []
    kept = []
    for a in merged:
        if (a.get("source") or "") == "keep":
            c = _coros_overlap_dup(a, coros_acts)
            if c:
                removed.append((a, c))
                continue
        kept.append(a)
    if removed:
        print(f"✂️  时间重叠去重（Coros 优先）删除 Keep 重复 {len(removed)} 条：")
        for a, c in removed[:50]:
            print(f"   - 删 Keep {a.get('date')} {a.get('type')} {a.get('title')} "
                  f"{a.get('distanceKm')}km  →  留 Coros {c.get('type')} {c.get('title')} {c.get('distanceKm')}km")
    merged = kept

    data["activities"] = merged
    data["activities"].sort(key=lambda a: a["date"])

    if profile:
        data["profile"] = profile

    # 重建打卡：由合并后的全部活动按「动作 + 日期」去重派生；reps 优先用既有/本次传入
    # 打卡里的精确值（Keep traininglog 的 actualRep），缺失时回退到活动时长。
    # 此前用 title|距离|时长 作去重键，而打卡记录无这些字段，导致同一天多条打卡被错误
    # 合并成一条（如 2026-08-24 只留下深蹲，卷腹/俯卧撑/平板支撑丢失）。
    data["checkins"] = _rebuild_checkins(merged, data.get("checkins", []), checkins)
    if not data["checkins"]:
        derived = derive_checkins(merged)
        if derived:
            data["checkins"] = derived
            print(f"↪ 从活动派生 {len(derived)} 条打卡（未从上游接收到 checkins）")

    # 轨迹拆分：real_data.js 只存活动摘要（首屏体积从 ~7MB 降到 <1MB），
    # GPS 轨迹按活动顺序写入 real_tracks.js（数组对齐，无轨迹处 null），
    # 由前端异步注入加载后再渲染轨迹墙/地图/足迹。
    # 注意：拆出的轨迹已在内存 data 中移除，须先取引用再写文件。
    tracks = []
    for a in data["activities"]:
        t = _sanitize_track(a.pop("track", None))
        tracks.append(t if t else None)

    with open(out_path, "w", encoding="utf-8") as f:
        f.write("// 由 tools/sync_*.py 自动生成，请勿手动编辑\n")
        f.write("window.REALDATA = ")
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write(";\n")

    tracks_path = os.path.join(os.path.dirname(out_path), "real_tracks.js")
    with open(tracks_path, "w", encoding="utf-8") as f:
        f.write("// 由 tools/realdata.py 自动生成（轨迹与 REALDATA.activities 按下标对齐），请勿手动编辑\n")
        f.write("window.REALTRACKS = ")
        json.dump(tracks, f, ensure_ascii=False, separators=(",", ":"))
        f.write(";\n")

    print(f"✅ 已写入 {out_path}（共 {len(data['activities'])} 条活动）"
          f" + {tracks_path}（{sum(1 for t in tracks if t)} 条轨迹）")


def dedup_coros_priority(out_path=None):
    """对已有的 real_data.js 重新执行「时间重叠去重（Coros 优先）」。

    用于历史数据补去重（如新增了跨源同运动大类的判重规则后，对既有文件重跑）。
    轨迹随活动一并保留（load_existing 已把轨迹合回活动，写盘时再拆出）。
    """
    if out_path is None:
        here = os.path.dirname(os.path.abspath(__file__))
        out_path = os.path.join(here, "..", "assets", "js", "real_data.js")
    out_path = os.path.abspath(out_path)

    data = load_existing(out_path)
    merged = data["activities"]
    coros_acts = [o for o in merged if (o.get("source") or "") == "coros"]
    removed = []
    kept = []
    for a in merged:
        if (a.get("source") or "") == "keep":
            c = _coros_overlap_dup(a, coros_acts)
            if c:
                removed.append((a, c))
                continue
        kept.append(a)

    data["activities"] = kept
    data["activities"].sort(key=lambda a: a["date"])
    data["checkins"] = _rebuild_checkins(kept, data.get("checkins", []), None)

    tracks = []
    for a in data["activities"]:
        t = _sanitize_track(a.pop("track", None))
        tracks.append(t if t else None)

    with open(out_path, "w", encoding="utf-8") as f:
        f.write("// 由 tools/sync_*.py 自动生成，请勿手动编辑\n")
        f.write("window.REALDATA = ")
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write(";\n")
    tracks_path = os.path.join(os.path.dirname(out_path), "real_tracks.js")
    with open(tracks_path, "w", encoding="utf-8") as f:
        f.write("// 由 tools/realdata.py 自动生成（轨迹与 REALDATA.activities 按下标对齐），请勿手动编辑\n")
        f.write("window.REALTRACKS = ")
        json.dump(tracks, f, ensure_ascii=False, separators=(",", ":"))
        f.write(";\n")

    print(f"✂️  时间重叠去重完成：删除 Keep 重复 {len(removed)} 条，保留 {len(kept)} 条")
    for a, c in removed[:50]:
        print(f"   - 删 Keep {a.get('date')} {a.get('type')} {a.get('title')} "
              f"{a.get('distanceKm')}km  →  留 Coros {c.get('type')} {c.get('title')} {c.get('distanceKm')}km")
    return len(removed)


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "dedup":
        dedup_coros_priority()
    else:
        print("用法: python realdata.py dedup   # 对现有 real_data.js 执行 Coros 优先时间重叠去重")

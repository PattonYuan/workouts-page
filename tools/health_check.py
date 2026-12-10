#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
health_check.py —— 运动主页同步健康检查（8 项，三层）

背景：同步链路多次「静默失败数天后才发现」（代理端口漂移、Rosetta 丢失、
gh token 失效、Keep 游标停滞、Pages 部署竞态、数据写坏）。本脚本把失败
从「事后发现」变成「当天知道」。

用法：
  python3 tools/health_check.py     # 运行全部检查；退出码 0=无 FAIL，1=有 FAIL
  由 tools/health_check.sh 包装调用（负责 osascript 通知与 Rosetta 检测）

检查项（三层）：
  L1 数据层  coros_fresh       Coros API 最新活动 vs 本地最新（漏没漏的最准判据）
             data_integrity    real_data.js / real_tracks.js 可解析 + 条数
  L2 链路层  push_pending      git 领先远端提交数（推送失败）
             pages_deploy      GitHub Actions 最近一次 Deploy 结论（部署失败）
             keep_cursor       Keep 游标停滞（>48h 未推进 → WARN）
  L3 环境层  gh_auth           gh token 有效性
             deps_ok           conda python 能 import 同步依赖
             github_reachable  github.com 连通性
"""
import asyncio
import datetime as _dt
import json
import os
import platform
import subprocess
import sys

PROJ = "/Users/yuanpengtao/WorkBuddy/Personal/workouts-page"
TOOLS = os.path.join(PROJ, "tools")
PY = "/Users/yuanpengtao/opt/anaconda3/bin/python"
REPO = "PattonYuan/workouts-page"
DATA = os.path.join(PROJ, "assets", "js", "real_data.js")
TRACKS = os.path.join(PROJ, "assets", "js", "real_tracks.js")
STATE = os.path.join(TOOLS, ".keep_state.json")
OUT_JSON = os.path.join(PROJ, "logs", "health_status.json")

# conda base python 是 x86_64（Rosetta）。它 spawn 的 /usr/bin/git（通用二进制）
# 会以 x86_64 身份运行，进而调用只有 arm64 的 libxcrun → "missing compatible
# architecture" 失败（2026-12-10 踩坑）。x86_64 环境下用 arch -arm64 包裹 git。
_IS_X86 = platform.machine() == "x86_64"


def _git_cmd(args):
    """构造 git 命令：x86_64 python 下强制 arm64 运行，避免 libxcrun 架构错误。"""
    if _IS_X86:
        return ["arch", "-arm64", "/usr/bin/git"] + list(args)
    return ["git"] + list(args)

RESULTS = []  # [(name, status, detail)]


def add(name, status, detail=""):
    RESULTS.append((name, status, detail))
    icon = {"PASS": "✅", "WARN": "⚠️", "FAIL": "❌"}[status]
    print(f"[{icon} {status}] {name}: {detail}" if detail else f"[{icon} {status}] {name}")


def _run(cmd, timeout=30):
    """运行外部命令，返回 (returncode, stdout+stderr)。"""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).strip()
    except subprocess.TimeoutExpired:
        return 124, "timeout"
    except FileNotFoundError as e:
        return 127, f"command not found: {e}"
    except Exception as e:  # noqa: BLE001
        return 1, str(e)


# ---------------------------------------------------------------- L1 数据层

def check_coros_fresh():
    """Coros API 最新活动日期 vs 本地最新。API 比本地新 >1 天 → FAIL（漏同步）。"""
    try:
        sys.path.insert(0, TOOLS)
        import fetch_coros as fc
        try:
            email, pwd = fc.load_credentials()
        except SystemExit as e:
            add("coros_fresh", "FAIL", f"无 Coros 凭证：{e}")
            return
        except Exception as e:  # noqa: BLE001
            add("coros_fresh", "FAIL", f"凭证加载失败：{e}")
            return

        async def _latest():
            c = fc.Coros(email, pwd)
            await c.login()
            r = await c.req.get(f"{fc.COROS_URL['ACTIVITY_LIST']}&pageNumber=1&size=50")
            items = r.json().get("data", {}).get("dataList") or []
            await c.req.aclose()
            dates = [int(a["date"]) for a in items if a.get("date")]
            return max(dates) if dates else None

        try:
            api_max = asyncio.run(asyncio.wait_for(_latest(), timeout=45))
        except Exception as e:  # noqa: BLE001
            add("coros_fresh", "WARN", f"Coros API 不可达（代理/网络/凭证？）：{type(e).__name__}: {e}")
            return

        # 本地最新活动日期
        try:
            s = open(DATA, encoding="utf-8").read()
            s = s[s.index("{"):]
            d = json.loads(s.rstrip().rstrip(";"))
            local_max = max(a["date"] for a in d.get("activities", []) if a.get("date"))
            local_dt = _dt.datetime.strptime(local_max, "%Y-%m-%d").date()
        except Exception as e:  # noqa: BLE001
            add("coros_fresh", "WARN", f"本地数据读取失败，无法比对：{e}")
            return

        if api_max is None:
            add("coros_fresh", "WARN", "Coros API 返回空列表")
            return
        api_dt = _dt.datetime.strptime(str(api_max), "%Y%m%d").date()
        gap = (api_dt - local_dt).days
        if gap > 1:
            add("coros_fresh", "FAIL", f"Coros 有未同步活动：API 最新 {api_dt} vs 本地 {local_dt}（差 {gap} 天）")
        else:
            add("coros_fresh", "PASS", f"API 最新 {api_dt}，本地最新 {local_dt}（差 {gap} 天，正常）")
    except Exception as e:  # noqa: BLE001
        add("coros_fresh", "FAIL", f"检查异常：{type(e).__name__}: {e}")


def check_data_integrity():
    """real_data.js / real_tracks.js 可解析为 JSON，报告条数。"""
    try:
        s = open(DATA, encoding="utf-8").read()
        s = s[s.index("{"):]
        d = json.loads(s.rstrip().rstrip(";"))
        n_act = len(d.get("activities", []))
        n_ck = len(d.get("checkins", []))
    except Exception as e:  # noqa: BLE001
        add("data_integrity", "FAIL", f"real_data.js 解析失败（可能被竞态写坏）：{e}")
        return
    try:
        t = open(TRACKS, encoding="utf-8").read()
        # 结构：window.REALTRACKS = [[[lat,lon],...], [...]]  —— 顶层是数组
        t = t[t.index("=") + 1:].strip().rstrip(";")
        td = json.loads(t)
        n_track = len(td) if isinstance(td, list) else 0
    except Exception as e:  # noqa: BLE001
        add("data_integrity", "WARN", f"real_data.js OK（{n_act} 活动/{n_ck} 打卡），但 real_tracks.js 解析失败：{e}")
        return
    add("data_integrity", "PASS", f"real_data.js {n_act} 活动/{n_ck} 打卡；real_tracks.js {n_track} 轨迹")


# ---------------------------------------------------------------- L2 链路层

def check_push_pending():
    rc, out = _run(_git_cmd(["-C", PROJ, "rev-list", "--count", "origin/main..HEAD"]))
    if rc != 0:
        add("push_pending", "WARN", f"git 命令失败：{out[:120]}")
        return
    try:
        n = int(out.strip().splitlines()[-1])
    except Exception:  # noqa: BLE001
        add("push_pending", "WARN", f"无法解析领先提交数：{out[:80]}")
        return
    if n > 0:
        add("push_pending", "FAIL", f"本地领先远端 {n} 个提交未推送（推送失败？）")
    else:
        add("push_pending", "PASS", "本地与远端一致")


def check_pages_deploy():
    rc, out = _run(["gh", "run", "list", "--repo", REPO, "--limit", "15",
                     "--json", "databaseId,conclusion,status,workflowName,headSha"], timeout=45)
    if rc != 0:
        add("pages_deploy", "WARN", f"gh run list 失败：{out[:120]}")
        return
    try:
        runs = json.loads(out)
    except Exception:  # noqa: BLE001
        add("pages_deploy", "WARN", f"无法解析 gh run list 输出：{out[:80]}")
        return
    # 取最近一次「已完成」的 Deploy 运行
    done = [r for r in runs if r.get("status") == "completed"]
    if not done:
        add("pages_deploy", "WARN", "无已完成的部署运行")
        return
    latest = done[0]
    concl = latest.get("conclusion")
    rid = latest.get("databaseId")
    if concl == "failure":
        add("pages_deploy", "FAIL", f"最近部署失败（run {rid}）：gh run rerun {rid} --repo {REPO}")
    elif concl == "cancelled":
        add("pages_deploy", "WARN", f"最近部署被取消（run {rid}，通常是被新提交取代，无害）")
    elif concl == "success":
        add("pages_deploy", "PASS", f"最近部署成功（run {rid}）")
    else:
        add("pages_deploy", "WARN", f"最近部署结论异常：{concl}（run {rid}）")


def check_keep_cursor():
    try:
        with open(STATE, encoding="utf-8") as f:
            ts = json.load(f).get("last_sync_ts")
        if not ts:
            add("keep_cursor", "WARN", "游标文件无 last_sync_ts")
            return
        age_h = (_dt.datetime.now().timestamp() * 1000 - ts) / 3600_000
        if age_h > 48:
            add("keep_cursor", "WARN", f"游标已 {age_h:.0f}h 未推进（若近期无 Keep 活动属正常）")
        else:
            add("keep_cursor", "PASS", f"游标 {age_h:.1f}h 前有推进")
    except FileNotFoundError:
        add("keep_cursor", "WARN", "游标文件不存在（Keep 未同步过？）")
    except Exception as e:  # noqa: BLE001
        add("keep_cursor", "WARN", f"游标读取失败：{e}")


# ---------------------------------------------------------------- L3 环境层

def check_gh_auth():
    rc, out = _run(["gh", "auth", "status"], timeout=20)
    low = out.lower()
    if rc != 0 or "invalid" in low or "failed" in low:
        add("gh_auth", "FAIL", f"gh 凭据异常：{out[:160]}；修复：gh auth login --web --git-protocol https")
    else:
        add("gh_auth", "PASS", "gh 已登录（keyring token 有效）")


def check_deps_ok():
    rc, out = _run([PY, "-c", "import httpx, aiofiles, yaml, fitdecode; print('deps ok')"], timeout=30)
    if rc != 0 or "deps ok" not in out:
        add("deps_ok", "FAIL", f"conda python 依赖导入失败：{out[:160]}")
    else:
        add("deps_ok", "PASS", "httpx/aiofiles/yaml/fitdecode 可导入")


def check_github_reachable():
    # 直连探测（launchd 干净环境下即测 TUN/直连；手动环境会带上代理变量）
    code, out = _run(["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}",
                       "--connect-timeout", "6", "--max-time", "12", "https://github.com"], timeout=20)
    try:
        c = int(out.strip().splitlines()[-1])
    except Exception:  # noqa: BLE001
        c = 0
    if 200 <= c < 400:
        add("github_reachable", "PASS", f"github.com HTTP {c}")
    else:
        add("github_reachable", "WARN", f"github.com 不可达（HTTP {c}）：Clash 未开/端口变了？")


# ---------------------------------------------------------------- 主流程

CHECKS = [
    ("L1", check_coros_fresh),
    ("L1", check_data_integrity),
    ("L2", check_push_pending),
    ("L2", check_pages_deploy),
    ("L2", check_keep_cursor),
    ("L3", check_gh_auth),
    ("L3", check_deps_ok),
    ("L3", check_github_reachable),
]


def main():
    for _, fn in CHECKS:
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            add(fn.__name__, "FAIL", f"检查器崩溃：{type(e).__name__}: {e}")

    n_fail = sum(1 for _, s, _ in RESULTS if s == "FAIL")
    n_warn = sum(1 for _, s, _ in RESULTS if s == "WARN")
    n_pass = sum(1 for _, s, _ in RESULTS if s == "PASS")
    summary = f"SUMMARY: FAIL={n_fail} WARN={n_warn} PASS={n_pass}"
    print(summary)

    try:
        os.makedirs(os.path.dirname(OUT_JSON), exist_ok=True)
        with open(OUT_JSON, "w", encoding="utf-8") as f:
            json.dump({
                "timestamp": _dt.datetime.now().isoformat(timespec="seconds"),
                "results": [{"name": n, "status": s, "detail": d} for n, s, d in RESULTS],
                "summary": {"FAIL": n_fail, "WARN": n_warn, "PASS": n_pass},
            }, f, ensure_ascii=False, indent=2)
    except Exception:  # noqa: BLE001
        pass

    sys.exit(1 if n_fail else 0)


if __name__ == "__main__":
    main()

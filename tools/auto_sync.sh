#!/usr/bin/env bash
# ============================================================================
# 运动主页 全量自动同步脚本（本机定时运行，无需 WorkBuddy 介入）
# 串联：高驰 Coros 拉取 + Keep 训练/步行/跑步拉取 → 合并 → 提交 → 推送 GitHub Pages
#
# 用法：
#   手动运行：  bash /Users/yuanpengtao/WorkBuddy/Personal/workouts-page/tools/auto_sync.sh
#   不推送：    bash .../auto_sync.sh --no-push
#
# 定时（cron 示例，每天 03:17 跑）：
#   17 3 * * * /Users/yuanpengtao/WorkBuddy/Personal/workouts-page/tools/auto_sync.sh >> /Users/yuanpengtao/WorkBuddy/Personal/workouts-page/logs/auto_sync.log 2>&1
# ============================================================================
set -u

# 互斥锁：防止 bash 工具双跑 / launchd 与手动并发导致多个实例同时运行。
# 多实例会竞争写 real_data.js / .keep_state.json，造成数据损坏（已踩坑 2026-10-23）。
LOCK_DIR="/tmp/workouts_autosync.lock"
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
  _OLD_PID=$(cat "$LOCK_DIR/pid" 2>/dev/null)
  if [ -n "$_OLD_PID" ] && kill -0 "$_OLD_PID" 2>/dev/null; then
    echo "⚠️ 已有 auto_sync 实例在运行（PID=$_OLD_PID），本次退出避免竞态"
    exit 0
  fi
  rm -rf "$LOCK_DIR"
  mkdir "$LOCK_DIR" 2>/dev/null || { echo "❌ 无法获取锁，退出"; exit 1; }
fi
echo $$ > "$LOCK_DIR/pid"
trap 'rm -rf "$LOCK_DIR"' EXIT INT TERM

PROJ="/Users/yuanpengtao/WorkBuddy/Personal/workouts-page"
PY="/Users/yuanpengtao/opt/anaconda3/bin/python"
REMOTE_BRANCH="main"
CONFIG="$HOME/github/running_page/config.yaml"
PUSH=1
TS="$(date '+%Y-%m-%d %H:%M:%S')"

for a in "$@"; do
  case "$a" in
    --no-push) PUSH=0 ;;
  esac
done

mkdir -p "$PROJ/logs"
cd "$PROJ" || exit 1

# 0. 基础设置 + 代理探测（探测一次，全局导出，供 Keep 拉取与 git 推送共用）
git config --global http.version HTTP/1.1 2>/dev/null || true

# 代理可用性判定：必须真实成功（2xx/3xx）。沙箱/本地代理常对 github 返回 502，
# 但 curl -w %{http_code} 会拿到 "502"（非 000），旧逻辑误判为"可达"→ 推送必然失败。
proxy_ok() { local c="$1"; [ -n "$c" ] && [ "$c" -ge 200 ] && [ "$c" -lt 400 ]; }

# 代理探测：优先沿用已设置的环境变量，否则读 macOS 系统代理 / 扫描常见端口
detect_proxy() {
  local p sp code
  # 1) 沿用已设置的环境变量（仅当真实可达时）
  if [ -n "${http_proxy:-}" ]; then
    code=$(curl -s -o /dev/null -w "%{http_code}" --connect-timeout 3 -x "$http_proxy" https://github.com 2>/dev/null)
    if proxy_ok "$code"; then p="${http_proxy##*:}"; echo "${p%/}"; return; fi
  fi
  # 2) 读 macOS 系统代理（networksetup 里填的端口，如 7890）
  for svc in "Wi-Fi" "Ethernet" "Thunderbolt Bridge"; do
    sp=$(networksetup -getwebproxy "$svc" 2>/dev/null | awk -F': ' '/Port/{print $2}')
    [ -n "$sp" ] || continue
    code=$(curl -s -o /dev/null -w "%{http_code}" --connect-timeout 3 -x "http://127.0.0.1:$sp" https://github.com 2>/dev/null)
    if proxy_ok "$code"; then echo "$sp"; return; fi
  done
  # 3) 兜底扫描常见端口（含本机常开的 7877/7890 及 WorkBuddy 沙箱代理 50715）
  for p in 7890 7891 7892 7893 7877 1080 1081 8080 8888 8118 3128 9090 33210 33211 52074 63863 62459 50715; do
    if (exec 3<>/dev/tcp/127.0.0.1/$p) 2>/dev/null; then
      exec 3>&-
      code=$(curl -s -o /dev/null -w "%{http_code}" --connect-timeout 3 -x "http://127.0.0.1:$p" https://github.com 2>/dev/null)
      if proxy_ok "$code"; then echo "$p"; return; fi
    fi
  done
  # 4) TUN 模式（Clash/Mihomo 全局接管，不监听任何本地端口）：curl 绕过环境变量直连探测。
  #    直连可达则返回标记 direct —— 此时 git/Keep 都走系统 TUN，无需设置任何代理变量。
  code=$(curl -s -o /dev/null -w "%{http_code}" --noproxy '*' --connect-timeout 5 --max-time 12 https://github.com 2>/dev/null)
  if proxy_ok "$code"; then echo "direct"; return; fi
}
PROXY_PORT="$(detect_proxy)"
# 首次未检测到则温和重试：登录后代理 app（MyClash 等）常晚几秒才监听端口，
# 直接放弃会导致"只提交不推送"，而提交后 git status 干净，下次又判无变化 → 永久卡在未推送。
if [ -z "$PROXY_PORT" ]; then
  for _w in $(seq 1 12); do
    sleep 15
    PROXY_PORT="$(detect_proxy)"
    if [ -n "$PROXY_PORT" ]; then
      echo "🔌 重试第 ${_w} 次检测到代理 127.0.0.1:$PROXY_PORT"
      break
    fi
  done
fi
if [ "$PROXY_PORT" = "direct" ]; then
  # TUN 全局模式：显式清空代理变量，让 curl/git 全部走系统 TUN 直连
  unset HTTP_PROXY HTTPS_PROXY http_proxy https_proxy
  echo "🌐 TUN 直连模式（Clash 全局接管，无需本地代理端口）"
elif [ -n "$PROXY_PORT" ]; then
  export HTTP_PROXY="http://127.0.0.1:$PROXY_PORT"
  export HTTPS_PROXY="http://127.0.0.1:$PROXY_PORT"
  export http_proxy="$HTTP_PROXY"
  export https_proxy="$HTTPS_PROXY"
  echo "🔌 使用代理 127.0.0.1:$PROXY_PORT"
else
  echo "⚠️ 未检测到可用代理（Keep 拉取与 git 推送可能失败）"
fi

# 推送封装：认证类失败（GitHub token 过期/被撤销）重试无意义 —— 旧逻辑会拿
# 同一个坏 token 重试 15 次 × 20s，每天白等 5 分钟且静默失败（2026-11-29 踩坑）。
# 命中认证错误即短路、醒目告警并给出修复指引。返回 0=成功 1=重试耗尽 2=凭据失效。
push_with_retry() {
  local _okmsg="$1" _failmsg="$2" _out i
  _out="$(mktemp /tmp/autosync_push.XXXXXX 2>/dev/null)" || _out="/tmp/autosync_push.$$"
  for i in $(seq 1 15); do
    if git push origin "$REMOTE_BRANCH" >"$_out" 2>&1; then
      cat "$_out" >> "$PROJ/logs/auto_sync.log"
      rm -f "$_out"
      echo "    $_okmsg" | tee -a "$PROJ/logs/auto_sync.log"
      return 0
    fi
    cat "$_out" >> "$PROJ/logs/auto_sync.log"
    if /usr/bin/grep -qiE "Authentication failed|Invalid username or token|Bad credentials|Password authentication is not supported|The token in keyring is invalid" "$_out"; then
      rm -f "$_out"
      {
        echo "    ╔═══════════════════════════════════════════════════════════════════╗"
        echo "    ║ ❌ GitHub 凭据失效（token 过期/被撤销），已停止无意义重试           ║"
        echo "    ║    修复：终端执行  gh auth login --web --git-protocol https          ║"
        echo "    ║    登录后重跑本脚本即可补推滞留提交（无需改任何脚本）               ║"
        echo "    ╚═══════════════════════════════════════════════════════════════════╝"
      } | tee -a "$PROJ/logs/auto_sync.log"
      return 2
    fi
    sleep 20
  done
  rm -f "$_out"
  echo "    $_failmsg" | tee -a "$PROJ/logs/auto_sync.log"
  return 1
}

echo "=============================="
echo "[$TS] 开始自动同步"
echo "=============================="

# 1. 高驰 Coros（中国区 teamcnapi，凭证在 config.yaml）
if [ -f "$CONFIG" ]; then
  echo "==> [1/3] 拉取高驰活动 ..."
  if "$PY" tools/fetch_coros.py >> "$PROJ/logs/auto_sync.log" 2>&1; then
    "$PY" tools/sync_fit.py --parse coros_activities >> "$PROJ/logs/auto_sync.log" 2>&1 \
      && echo "    高驰 OK" \
      || echo "    ⚠️ 高驰解析失败（见日志）"
  else
    echo "    ⚠️ 高驰拉取失败（见日志），跳过此源"
  fi
else
  echo "    ⚠️ 未找到 Coros 凭证 $CONFIG，跳过高驰"
fi

# 2. Keep（训练类 + 步行 + 跑步，含每日打卡 checkins）
echo "==> [2/3] 拉取 Keep 活动 ..."
if KEEP_ENABLED=true "$PY" tools/fetch_keep.py >> "$PROJ/logs/auto_sync.log" 2>&1; then
  echo "    Keep OK"
else
  echo "    ⚠️ Keep 拉取失败（见日志），保留已有数据"
fi

# 3. 桥接：把同步到的运动数据产出到 Obsidian 周总结（即使 --no-push 也写）
echo "==> [3/4] 生成周总结健身桥接数据 ..."
if "$PY" tools/workout_to_obsidian.py >> "$PROJ/logs/auto_sync.log" 2>&1; then
  echo "    桥接 OK"
else
  echo "    ⚠️ 桥接生成失败（见日志），不影响运动数据同步"
fi

# 3.5 标准矢量底图：从真实 GPS 起点自动反查城市边界 + 省界底板（缓存命中约 2s）
echo "==> [3.5/4] 更新标准矢量底图边界 ..."
if "$PY" tools/fetch_citygeo.py >> "$PROJ/logs/auto_sync.log" 2>&1; then
  echo "    底图边界 OK"
else
  echo "    ⚠️ 底图边界更新失败（见日志），沿用已有边界"
fi

# 4. 提交 + 推送（仅在有变化时）
echo "==> [3/3] 检查变更并提交 ..."
# 只检测数据文件本身，避免把 untracked 脚本/日志误判为"有变化"。
# real_data.js（活动摘要）与 real_tracks.js（GPS 轨迹，2026-08 拆分）必须一起提交：
# 缺少 real_tracks.js 时页面无轨迹，且增量合并会因读不到历史轨迹而逐步丢失它们。
# real_citygeo.js / real_provincegeo.js 为从轨迹自动反查的标准矢量底图边界。
DATA_FILES="assets/js/real_data.js assets/js/real_tracks.js assets/js/real_citygeo.js assets/js/real_provincegeo.js"
_changed=$(git status --porcelain -- $DATA_FILES 2>/dev/null | wc -l | tr -d ' ')
if [ "$_changed" = "0" ]; then
  # 无变化
  echo "    ✅ 无新增数据，无需提交/推送"
else
  # 数据有变化 → 同步 bump 版本号（否则 CDN 按「完整 URL + 查询串」缓存，会一直喂旧内容）
  # 只 bump 真正变化的两个数据文件对应的 ?v= 标签：
  #   index.html 里的 real_data.js?v=  与  assets/js/app.js 里的 real_tracks.js?v=
  # ⚠️ app.js 在 assets/js/ 下；本脚本 cwd 是仓库根目录，写成 "app.js" 会
  #    No such file or directory 且因未用 set -e 而静默跳过，导致轨迹版本永远不更新。
  _idx="index.html"
  _app="assets/js/app.js"
  _base="$(date +%Y%m%d)"
  _cur=$(grep -o "real_data.js?v=${_base}[a-z]*" "$_idx" | head -1 | sed 's/.*=//')
  if [ -n "$_cur" ]; then
    _suf="${_cur##*$_base}"
    _last="${_suf: -1}"
    if [ -z "$_suf" ]; then
      _new="${_base}a"                                        # 无字母后缀
    elif [ "$_last" = "z" ]; then
      _new="${_base}${_suf}a"                                 # 字母用尽（z / az）→ 追加，保证唯一
    else
      _new="${_base}${_suf%?}$(printf '%s' "$_last" | tr 'a-y' 'b-z')"
    fi
  else
    _new="${_base}a"                                          # 跨天自然回滚（如 20260830m → 20260901a）
  fi
  # ⚠️ 必须用 /usr/bin/sed：macOS 上 PATH 里的 sed 可能是 toybox（不支持 BSD -i ''），
  #    会让 bump 静默失败（报 No such file or directory 后继续，留下"数据变了但没 bump"的提交）。
  /usr/bin/sed -i '' "s/real_data.js?v=[0-9a-z]*/real_data.js?v=${_new}/g" "$_idx"
  /usr/bin/sed -i '' "s/real_tracks.js?v=[0-9a-z]*/real_tracks.js?v=${_new}/g" "$_app"
  /usr/bin/sed -i '' "s/real_citygeo.js?v=[0-9a-z]*/real_citygeo.js?v=${_new}/g" "$_app"
  /usr/bin/sed -i '' "s/real_provincegeo.js?v=[0-9a-z]*/real_provincegeo.js?v=${_new}/g" "$_app"
  echo "    🔖 版本号 bump → ?v=${_new}"
  # 校验：标签都必须真的改到，否则说明路径/模式失效，避免静默不生效
  _bump_ok=1
  grep -q "real_data.js?v=${_new}" "$_idx" || { echo "    ⚠️ real_data.js 版本号未生效，请检查 $_idx"; _bump_ok=0; }
  grep -q "real_tracks.js?v=${_new}" "$_app" || { echo "    ⚠️ real_tracks.js 版本号未生效，请检查 $_app"; _bump_ok=0; }
  grep -q "real_citygeo.js?v=${_new}" "$_app" || { echo "    ⚠️ real_citygeo.js 版本号未生效，请检查 $_app"; _bump_ok=0; }
  grep -q "real_provincegeo.js?v=${_new}" "$_app" || { echo "    ⚠️ real_provincegeo.js 版本号未生效，请检查 $_app"; _bump_ok=0; }
  if [ "$_bump_ok" != "1" ]; then
    echo "    ❌ 版本号 bump 未生效，中止提交（避免产生无 bump 的数据提交）；修复后重跑即可"
    exit 1
  fi
  git add $DATA_FILES "$_idx" "$_app"
  git commit -m "auto sync: $(date '+%Y-%m-%d') 数据更新" >> "$PROJ/logs/auto_sync.log" 2>&1 \
    && echo "    已提交" \
    || echo "    ⚠️ 提交失败"
  if [ "$PUSH" = "1" ]; then
    if [ -z "$PROXY_PORT" ]; then
      echo "    ⚠️ 未检测到本机代理（Clash/Shadowrocket 未运行？），已提交本地，待代理开启后重跑可补推"
    else
      echo "    通过代理 127.0.0.1:$PROXY_PORT 推送中 ..."
      push_with_retry \
        "✅ 推送成功，GitHub Pages 将重新部署" \
        "⚠️ 推送失败（代理 502 或不稳），本地已提交，可稍后手动 git push" || true
    fi
  else
    echo "    ℹ️ 已跳过推送（--no-push）"
  fi
fi

# 5. 兜底补推：若本地已领先远端（例如上次因无代理只提交未推送、或合并冲突后残留），
#    代理恢复后必须补推，否则会永久停留在"未推送"状态。
echo "==> [4/4] 检查未推送提交 ..."
_ahead=$(git rev-list --count "origin/$REMOTE_BRANCH..HEAD" 2>/dev/null || echo 0)
if [ "$_ahead" != "0" ] && [ "$PUSH" = "1" ]; then
  if [ -z "$PROXY_PORT" ]; then
    echo "    ⚠️ 存在 $_ahead 个未推送提交，但当前无可用代理，稍后重跑可补推"
  else
    echo "    存在 $_ahead 个未推送提交，通过代理补推 ..."
    push_with_retry \
      "✅ 补推成功" \
      "⚠️ 补推失败（代理 502 或不稳），可稍后重跑" || true
  fi
else
  echo "    ✅ 本地与远端一致，无需补推"
fi

# 6. 健康自检（2026-12-10 新增）：8 项检查，存在 FAIL 时 macOS 系统通知。
#    把「静默失败数天后才发现」变成「当天知道」。看门狗（21:00）独立兜底。
echo "==> [5/5] 同步健康自检 ..."
if [ -x "$PROJ/tools/health_check.sh" ]; then
  bash "$PROJ/tools/health_check.sh" >> "$PROJ/logs/auto_sync.log" 2>&1 \
    && echo "    健康检查通过" \
    || echo "    ⚠️ 健康检查发现 FAIL（已发系统通知，详见 logs/health_check.log）"
else
  echo "    ℹ️ 未找到 health_check.sh，跳过自检"
fi

echo "[$(date '+%Y-%m-%d %H:%M:%S')] 自动同步结束"

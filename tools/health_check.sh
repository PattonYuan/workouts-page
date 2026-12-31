#!/usr/bin/env bash
# ============================================================================
# health_check.sh —— 运动主页同步健康检查包装器
#
# 职责：
#   1. 检测 conda python 是否可用（Rosetta 丢失时 python 起不来，此时
#      health_check.py 根本无法运行，必须由本包装器兜底告警）
#   2. 运行 tools/health_check.py（8 项检查）
#   3. 存在 FAIL 时发 macOS 系统通知（osascript，零配置）
#
# 调用方：
#   - launchd 看门狗 com.yuanpengtao.workouts.healthcheck（每天 21:00）
#   - auto_sync.sh 末尾（同步后自检）
#   - 手动：bash tools/health_check.sh
# ============================================================================
set -u

# launchd 看门狗默认 PATH 只有 /usr/bin:/bin:/usr/sbin:/sbin，
# 找不到 /opt/homebrew/bin/gh 会误报 gh_auth FAIL 与 pages_deploy WARN（并弹失败通知）。
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

PROJ="/Users/yuanpengtao/WorkBuddy/Personal/workouts-page"
PY="/Users/yuanpengtao/opt/anaconda3/bin/python"
LOG="$PROJ/logs/health_check.log"
mkdir -p "$PROJ/logs"

notify() {
  # $1=消息正文  $2=声音名（Basso=低频警示，默认）
  osascript -e "display notification \"$1\" with title \"运动主页同步健康检查\" sound name \"${2:-Basso}\"" >/dev/null 2>&1
}

# ---------------------------------------------------------------- 1. python 可用性（Rosetta）
if ! "$PY" -c 'import sys' >/dev/null 2>&1; then
  MSG="❌ conda python 无法运行（Rosetta 可能丢失），同步与健康检查都会失败。修复：softwareupdate --install-rosetta --agree-to-license"
  echo "[$(date '+%Y-%m-%d %H:%M:%S')] $MSG" >> "$LOG"
  notify "$MSG"
  exit 1
fi

# ---------------------------------------------------------------- 2. 运行健康检查
OUT="$("$PY" "$PROJ/tools/health_check.py" 2>&1)"
RC=$?
{
  echo "[$(date '+%Y-%m-%d %H:%M:%S')] ---- health_check ----"
  echo "$OUT"
} >> "$LOG"

# ---------------------------------------------------------------- 3. FAIL 时通知
if [ "$RC" -ne 0 ]; then
  SUM="$(echo "$OUT" | grep '^SUMMARY' | tail -1)"
  FAILS="$(echo "$OUT" | grep '^\[❌' | sed 's/^\[❌ FAIL\] //' | cut -d: -f1 | paste -sd ' ' -)"
  notify "⚠️ ${SUM:-存在 FAIL}｜失败项：${FAILS:-未知}（详见 logs/health_check.log）"
fi

exit "$RC"

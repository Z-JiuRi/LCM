#!/usr/bin/env bash
# 开发阶段对照矩阵（不含 LLM）：开发地块 × 情况 × 测量种子 × 策略，每轮一个 exps/<实验名>/。
#
# 用法（在任意目录）：
#   BASE=base-s17 CALIB=calib-s17 JOBS=4 bash src/manager/scripts/dev_matrix.sh
#
# 可用环境变量覆盖：
#   PYTHON    torch 环境的 python（默认 python）
#   CONFIG    配置模板（默认 src/manager/configs/development.json）
#   BASE      基础模型实验名（必填）；CALIB 校准实验名（必填）
#   PREFIX    实验名前缀（默认 dev-<BASE>）
#   PARCELS   开发地块编号（默认 10 个容量够用的开发地块，不含 0024）
#   EVENTS    情况：normal label_noise shared_bias pollution（另有 unavailable）
#   SEEDS     测量种子（默认 17 29 43）
#   POLICIES  策略（默认 keep_base fixed_workflow rule）
#   JOBS      并行轮数（默认 1；每轮 torch 用 run.threads=2 个 CPU 线程）
#
# 已有 summary.json 的轮次直接跳过（可断点续跑）；目录存在但没有 summary.json 的轮次视为失败，
# 不覆盖，只在最后列出。所有轮次结束后自动新建一个汇总实验 <PREFIX>-summary-<时间>。
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../../.."
export PY="${PYTHON:-python}"
export CONFIG="${CONFIG:-src/manager/configs/development.json}"
export BASE="${BASE:?设置 BASE=<基础模型实验名>}"
export CALIB="${CALIB:?设置 CALIB=<校准实验名>}"
export PREFIX="${PREFIX:-dev-$BASE}"
PARCELS="${PARCELS:-0002 0006 0010 0017 0021 0022 0023 0038 0050 0056}"
EVENTS="${EVENTS:-normal label_noise shared_bias pollution}"
SEEDS="${SEEDS:-17 29 43}"
POLICIES="${POLICIES:-keep_base fixed_workflow rule}"
JOBS="${JOBS:-1}"
export LOGS="exps/$PREFIX-logs"
mkdir -p "$LOGS"

# 各情况的事件参数（实验设计 04 篇 4.3 节的开发起点）
event_json() {
  case "$1" in
    normal) echo '{"kind":"normal"}' ;;
    label_noise) echo '{"kind":"label_noise","label_noise_multiplier":10.0}' ;;
    shared_bias) echo '{"kind":"shared_bias","phase_std_deg":10.0}' ;;
    pollution) echo '{"kind":"pollution","pollution_fraction":0.1,"pollution_norm":0.1}' ;;
    unavailable) echo '{"kind":"unavailable","unavailable_source":"B"}' ;;
    *) echo "未知情况: $1" >&2; return 1 ;;
  esac
}
export -f event_json

# 跑一轮；参数：地块 情况 种子 策略
run_one() {
  local parcel=$1 event=$2 seed=$3 policy=$4
  local name="$PREFIX-p$parcel-$event-s$seed-$policy"
  if [[ -f "exps/$name/summary.json" ]]; then echo "skip  $name"; return 0; fi
  if [[ -e "exps/$name" ]]; then echo "FAIL  $name（目录已存在但没有 summary.json）"; return 0; fi
  if "$PY" -B -m src.manager run --config "$CONFIG" --exp-name "$name" \
      --set base_exp="$BASE" --set calibration_exp="$CALIB" \
      --set parcel_id="parcel-$parcel" --set seed="$seed" --set policy="$policy" \
      --set "event=$(event_json "$event")" > "$LOGS/$name.log" 2>&1; then
    echo "done  $name"
  else
    echo "FAIL  $name（见 $LOGS/$name.log）"
  fi
}
export -f run_one

for p in $PARCELS; do for e in $EVENTS; do for s in $SEEDS; do for pol in $POLICIES; do
  echo "$p $e $s $pol"
done; done; done; done | xargs -P "$JOBS" -L 1 bash -c 'run_one "$@"' _ | tee "$LOGS/progress.txt"

finished=$(for d in exps/"$PREFIX"-p*; do [[ -f "$d/summary.json" ]] && basename "$d"; done || true)
failed=$(grep -c '^FAIL' "$LOGS/progress.txt" || true)
echo "完成 $(echo "$finished" | grep -c . || true) 轮，失败 $failed 轮"
if [[ -n "$finished" ]]; then
  # shellcheck disable=SC2086
  "$PY" -B -m src.manager summarize --config "$CONFIG" \
    --exp-name "$PREFIX-summary-$(date +%Y%m%d-%H%M%S)" --runs $finished
fi

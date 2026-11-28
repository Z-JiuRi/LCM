#!/usr/bin/env bash
# Same environment-variable interface as UniversalCSI, foreground execution.
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# 默认输出到仓库根的 exps/（与 manager 相同）
repo="$(cd "$root/../.." && pwd)"
: "${train_path:?Set train_path}" "${val_path:?Set val_path}" "${test_path:?Set test_path}"
device=(--cpu)
if [[ "${cpu:-1}" == 0 ]]; then device=(--gpu "${gpu:-0}"); fi
exec "${PYTHON:-python}" -u "$root/main.py" \
 --train_path "$train_path" --val_path "$val_path" --test_path "$test_path" \
 --output_root "${output_root:-$repo/exps}" --exp_name "${exp_name:-basic}" \
 --encoder "${encoder:-transnet}" --decoder "${decoder:-transnet}" \
 --channel "${channel:-2}" --nt "${nt:-32}" --nc "${nc:-32}" --cr "${cr:-4}" \
 --d_model "${d_model:-64}" --dim_feedforward "${dim_feedforward:-2048}" \
 --hidden "${hidden:-16}" --num_blocks "${num_blocks:-2}" \
 --epochs "${epochs:-200}" --batch_size "${batch_size:-256}" --workers "${workers:-0}" \
 --scheduler "${scheduler:-cosine}" --lr_init "${lr_init:-2e-4}" \
 --weight_decay "${weight_decay:-1e-3}" --seed "${seed:-42}" \
 --torch_num_threads "${torch_num_threads:-4}" "${device[@]}"

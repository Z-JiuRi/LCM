#!/usr/bin/env bash
set -euo pipefail
if [[ $# != 1 ]]; then
    echo "Usage: bash $0 SPLITS.txt" >&2
    exit 2
fi

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
output="${output_root:-$root/exps}"
run="${exp_name:-basic}"
device=(--cpu)
if [[ "${cpu:-1}" == 0 ]]; then device=(--gpu "${gpu:-0}"); fi

exec "${PYTHON:-python}" -u "$root/main.py" --evaluate \
    --pretrained "${pretrained:-$output/$run/checkpoints/best_nmse.pth}" \
    --output_root "$output" --exp_name "${test_exp_name:-$run-test}" \
    --batch_size "${batch_size:-32}" --workers "${workers:-0}" \
    --seed "${seed:-42}" --torch_num_threads "${torch_num_threads:-4}" \
    "${device[@]}" -- "$1"

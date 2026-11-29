#!/usr/bin/env bash
set -euo pipefail
if [[ $# != 1 ]]; then
    echo "Usage: bash $0 SPLITS.txt" >&2
    exit 2
fi

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
args=(--cpu)
if [[ "${cpu:-1}" == 0 ]]; then args=(--gpu "${gpu:-0}"); fi

for option in output_root exp_name architecture mode quant_bits code_dim max_clusters cluster_energy \
              angle_oversample delay_oversample phase_bits encoder decoder channel nt nc cr d_model \
              dim_feedforward hidden num_blocks epochs batch_size workers scheduler lr_init lr_min warmup_epochs \
              weight_decay seed torch_num_threads pretrained; do
    if [[ -n "${!option:-}" ]]; then
        args+=("--$option" "${!option}")
    fi
done

exec "${PYTHON:-python}" -u "$root/main.py" "${args[@]}" -- "$1"

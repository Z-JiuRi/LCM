#!/usr/bin/env bash
set -euo pipefail

project=/home/zxd/zxd/Huawei/LCM
module="$project/src/UniversalNet"
manifest="$project/data/csi/city-1km-batch28-run01/splits-base10-val2-test2.txt"
python=/nfs5/zxd/.envs/miniconda3/envs/lcm/bin/python
packages=/nfs5/zxd/.envs/lcm-packages/universalnet
fallback_python=/nfs5/zxd/.envs/miniconda3/envs/torch/bin/python
host="$(hostname -s)"
nodes=(vipa-106 vipa-106 vipa-151 vipa-151 vipa-151)
gpus=(0 2 0 1 2)
declare -A node_ip=([vipa-106]=10.13.94.21 [vipa-151]=10.13.94.26)
# 两台集群节点的已核验 SSH 公钥。
declare -A trusted_keys=(
    [vipa-106]='[10.13.94.21]:18022 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOuYekNje8pVowefeLKbWKuKf93k3do/HeZc+QY40mH2'
    [vipa-151]='[10.13.94.26]:18022 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIIv55tcof5iUDFaDw6w89WnGG8asJ7sxk294ZdkgMoBq'
)
epochs="${LCM_GRID_EPOCHS:-500}"
slots_per_gpu=4
if [[ "${1:-}" == --probe ]]; then epochs=10; fi
batch="${LCM_GRID_BATCH:-32}"
length="${LCM_GRID_CODE_DIM:-256}"
seed="${LCM_GRID_SEED:-42}"
for value in "$epochs" "$batch" "$length"; do
    [[ "$value" =~ ^[1-9][0-9]*$ ]] || { echo "Invalid grid setting: $value" >&2; exit 2; }
done
[[ "$seed" =~ ^[0-9]+$ ]] || { echo "Invalid seed: $seed" >&2; exit 2; }
ffn=256
lr_peak=2e-4
lr_floor=1e-5
decay=0.01
warmup=$((epochs > 5 ? 5 : epochs - 1))
config_tag="ff${ffn}-wu${warmup}-lr${lr_peak}-min${lr_floor}-wd${decay}"
output="$module/exps/base54-e${epochs}-b${batch}-c${length}-s${seed}-$config_tag"

case_plan() {
    local i=0 arch mode bits device_slot lane
    for bits in {0..8}; do
        for arch in csinet_plus crnet transnet; do
            for mode in plain eg; do
                device_slot=$((i % ${#gpus[@]}))
                lane=$((i / ${#gpus[@]} % slots_per_gpu))
                printf '%s %s %s %s %s %s\n' "${nodes[$device_slot]}" "${gpus[$device_slot]}" "$arch" "$mode" "$bits" "$lane"
                i=$((i + 1))
            done
        done
    done
}

local_gpu() {
    local slot
    for slot in "${!gpus[@]}"; do
        if [[ "${nodes[$slot]}" == "$host" && "${gpus[$slot]}" == "$1" ]]; then
            return 0
        fi
    done
    return 1
}

check_node() {
    local card
    if [[ "$host" != vipa-106 && "$host" != vipa-151 ]]; then
        echo "Invalid worker host: $host" >&2
        return 2
    fi
    [[ -r "$manifest" && -x "$python" ]] || { echo "Missing manifest or lcm Python" >&2; return 2; }
    if [[ -d "$packages" ]]; then
        export PYTHONPATH="$packages${PYTHONPATH:+:$PYTHONPATH}"
    fi
    local cuda_probe='import numpy,torch; assert torch.cuda.is_available(), "No usable CUDA PyTorch"; print(torch.__version__)'
    if ! "$python" -c "$cuda_probe"; then
        echo "Using the torch Conda environment on $host." >&2
        python="$fallback_python"
        unset PYTHONPATH
        "$python" -c "$cuda_probe" || return 2
    fi
    for card in 0 1 2; do
        if local_gpu "$card"; then
            nvidia-smi -i "$card" --query-gpu=index,name,memory.free --format=csv,noheader
        fi
    done
}

train_case() {
    local card="$1" arch="$2" mode="$3" bits="$4" label uuid free
    printf -v label '%s-%s-q%02d' "$arch" "$mode" "$bits"
    if [[ -s "$output/$label/checkpoints/best_nmse.pth" && -s "$output/$label/metrics.json" ]]; then
        printf 'SKIP %s %s GPU %s\n' "$label" "$host" "$card"
        return 0
    fi
    if [[ -e "$output/$label" ]]; then
        printf 'Incomplete run: %s\n' "$output/$label" >&2
        return 1
    fi
    uuid="$(nvidia-smi -i "$card" --query-gpu=uuid --format=csv,noheader)" || return
    free="$(nvidia-smi -i "$card" --query-gpu=memory.free --format=csv,noheader,nounits)" || return
    if ((free < 8192)); then
        printf '%s GPU %s only has %s MiB free\n' "$host" "$card" "$free" >&2
        return 1
    fi
    mkdir -p "$output/logs" || return
    printf 'START %s %s GPU %s\n' "$label" "$host" "$card"
    CUDA_VISIBLE_DEVICES="$uuid" PYTHON="${LCM_TRAIN_DRIVER:-$python}" cpu=0 gpu=0 \
        architecture="$arch" mode="$mode" quant_bits="$bits" code_dim="$length" \
        epochs="$epochs" batch_size="$batch" seed="$seed" workers=0 torch_num_threads=2 \
        scheduler=cosine lr_init="$lr_peak" lr_min="$lr_floor" warmup_epochs="$warmup" weight_decay="$decay" dim_feedforward="$ffn" d_model=64 \
        nt=32 nc=64 max_clusters=8 cluster_energy=0.99 angle_oversample=2 delay_oversample=2 phase_bits=2 \
        output_root="$output" exp_name="$label" \
        env -u encoder -u decoder -u hidden -u num_blocks -u cr -u pretrained channel=2 \
            bash "$module/scripts/train.sh" "$manifest" > "$output/logs/$label.log" 2>&1 || {
            printf 'FAILED %s. See %s\n' "$label" "$output/logs/$label.log" >&2
            return 1
        }
    printf 'DONE %s %s GPU %s\n' "$label" "$host" "$card"
}

run_lane() {
    local card="$1" lane="$2" node gpu arch mode bits planned_lane rc=0
    while read -r node gpu arch mode bits planned_lane; do
        if [[ "$node" == "$host" && "$gpu" == "$card" && "$planned_lane" == "$lane" ]]; then
            train_case "$card" "$arch" "$mode" "$bits" || rc=1
        fi
    done < <(case_plan)
    return "$rc"
}

worker() (
    local card="$1" lane
    local -a pids=()
    exec 9>"/tmp/LCM-UniversalNet-${UID}-gpu${card}.lock"
    flock -n 9 || { echo "UniversalNet runner already holds $host GPU $card" >&2; exit 1; }
    for ((lane=0; lane<slots_per_gpu; lane++)); do
        run_lane "$card" "$lane" &
        pids+=("$!")
    done
    wait_workers "${pids[@]}"
)

wait_workers() {
    local pid rc=0
    for pid in "$@"; do
        wait "$pid" || rc=1
    done
    return "$rc"
}

submit() (
    local node="$1" action="$2" known_hosts
    local ssh_opts=(-o BatchMode=yes -o ConnectTimeout=5 -o ServerAliveInterval=15 -o ServerAliveCountMax=4)
    if [[ "$node" == "$host" ]]; then
        bash "$module/scripts/run.sh" "$action"
    elif [[ "$host" == vipa-106 || "$host" == vipa-151 ]]; then
        known_hosts="$(mktemp)"
        trap 'rm -f -- "$known_hosts"' EXIT
        printf '%s\n' "${trusted_keys[$node]}" > "$known_hosts"
        ssh "${ssh_opts[@]}" -o StrictHostKeyChecking=yes -o UserKnownHostsFile="$known_hosts" \
            -p 18022 "zxd@${node_ip[$node]}" "$remote $action"
    else
        ssh "${ssh_opts[@]}" "$node" "$remote $action"
    fi
)

case "${1:---cluster}" in
    --plan)
        printf 'NODE GPU ARCHITECTURE MODE QUANT_BITS SLOT\n'
        case_plan
        ;;
    --check)
        check_node
        ;;
    --local)
        check_node
        pids=()
        for card in 0 1 2; do
            if local_gpu "$card"; then
                worker "$card" &
                pids+=("$!")
            fi
        done
        wait_workers "${pids[@]}"
        ;;
    --cluster|--cluster-check)
        # 从任一指定节点或有 vipa-* SSH 别名的工作站启动。
        printf -v remote 'LCM_GRID_EPOCHS=%q LCM_GRID_BATCH=%q LCM_GRID_CODE_DIM=%q LCM_GRID_SEED=%q bash %q' \
            "$epochs" "$batch" "$length" "$seed" "$module/scripts/run.sh"
        for node in vipa-106 vipa-151; do
            submit "$node" --check
        done
        if [[ "${1:---cluster}" == --cluster-check ]]; then exit 0; fi
        pids=()
        for node in vipa-106 vipa-151; do
            submit "$node" --local &
            pids+=("$!")
        done
        wait_workers "${pids[@]}"
        ;;
    --probe)
        if [[ $# != 2 ]] || ! local_gpu "$2"; then
            echo "Usage: run.sh --probe GPU_INDEX (one of this node's designated GPUs)" >&2
            exit 2
        fi
        check_node
        card="$2"
        output="$module/exps/base10-probe-$host-gpu$card-b${batch}-c${length}-s${seed}-$config_tag"
        exec 9>"/tmp/LCM-UniversalNet-${UID}-gpu${card}.lock"
        flock -n 9 || { echo "UniversalNet runner already holds $host GPU $card" >&2; exit 1; }
        train_case "$card" transnet eg 4
        ;;
    *)
        echo "Usage: run.sh [--plan | --check | --local | --cluster | --cluster-check | --probe GPU_INDEX]" >&2
        exit 2
        ;;
esac

#!/usr/bin/env bash
# 在 vipa-137 上运行。--plan 仅展示计划，--execute 才复制和启动计算。
set -euo pipefail
set +m
shopt -s inherit_errexit

source_project=/nfs5/zxd/Huawei/LCM
project=/nfs8/zxd/Huawei/LCM
env_path=/nfs5/zxd/.envs/miniconda3/envs/lcm
python="$env_path/bin/python"
torch_packages=/nfs5/zxd/.envs/lcm-packages/universalnet
run_root="$project/exps/site-bank-1km-2p5m"
entry="$project/scripts/run_site_bank_2p5m.sh"
rt_dir="$project/scripts/CSI-generate"
host=$(hostname -s)
epochs=200
interval=10
slots=5
training_seed=42
rt_variant=cuda_ad_mono_polarized
allocations=(vipa-137:0 vipa-137:1 vipa-106:2)

# 与已有集群入口使用同一个已核验的主机公钥。
remote_endpoint=zxd@10.13.94.21
remote_port=18022
remote_key='[10.13.94.21]:18022 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOuYekNje8pVowefeLKbWKuKf93k3do/HeZc+QY40mH2'
ssh_options=(-o BatchMode=yes -o ConnectTimeout=8 -o ServerAliveInterval=15
             -o ServerAliveCountMax=4 -o StrictHostKeyChecking=yes
             -o "UserKnownHostsFile=$run_root/known_hosts" -p "$remote_port")
owned=()
owned_group=

die() { printf '错误：%s\n' "$*" >&2; exit 1; }

jobs() {
    local site code fmt arch mode bits job=0 pair node card lane
    for site in BS-1K-{001..006}; do
        for code in 1024 256 64; do
            for fmt in csinet_plus:plain:2 crnet:plain:4 transnet:eg:1; do
                IFS=: read -r arch mode bits <<< "$fmt"
                pair="${allocations[(job + job / ${#allocations[@]}) % ${#allocations[@]}]}"
                IFS=: read -r node card <<< "$pair"
                lane=$((job / ${#allocations[@]} % slots))
                printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' \
                    "$node" "$card" "$lane" "$site" "$arch" "$mode" "$bits" "$code" \
                    "$site-$arch-$mode-q$bits-c$code"
                job=$((job+1))
            done
        done
    done
}

usage() {
    printf '%s\n' "用法：bash ${0##*/} [--plan|--execute]" \
        '  --plan       打印阶段与任务分配，默认。' \
        '  --execute    在 vipa-137 执行；同一命令可继续已有运行。'
}

prepare_env() {
    [[ -x "$python" ]] || die "缺少 lcm Python：$python"
    # 使用 lcm 自带的软件包及节点驱动，避免继承交互式环境的库路径。
    export PATH="$env_path/bin:$PATH"
    unset PYTHONHOME PYTHONPATH LD_LIBRARY_PATH
}

remote() {
    ssh "${ssh_options[@]}" "$remote_endpoint" "$@"
}

gpu_uuid() {
    local uuid
    uuid=$(nvidia-smi -i "$1" --query-gpu=uuid --format=csv,noheader) || return 1
    [[ "$uuid" == GPU-* && "$uuid" != *$'\n'* ]] || return 1
    printf '%s\n' "$uuid"
}

lock_gpu() {
    local card="$1" lock_fd
    exec {lock_fd}>"/tmp/LCM-UniversalNet-${UID}-gpu${card}.lock"
    flock -n "$lock_fd" || die "$host GPU $card 正被本用户的其他 LCM 任务占用"
    printf -v "$2" '%s' "$lock_fd"
}

stop_owned() {
    trap '' HUP INT TERM
    local pid
    if [[ -n "$owned_group" ]]; then
        kill -TERM -- "-$owned_group" 2>/dev/null || :
    fi
    for pid in "${owned[@]}"; do kill -TERM "$pid" 2>/dev/null || :; done
    for pid in "${owned[@]}"; do wait "$pid" 2>/dev/null || :; done
    exit 130
}

wait_owned() {
    local pid status=0
    for pid in "${owned[@]}"; do wait "$pid" || status=1; done
    owned=()
    owned_group=
    return "$status"
}

run_logged() {
    local log="$1"
    shift
    setsid "$@" >>"$log" 2>&1 &
    owned_group=$!
    owned=("$owned_group")
    wait_owned
}

check_job() {
    "$python" -B - "$@" <<'PY'
import json
from pathlib import Path
import sys

out, manifest = map(Path, sys.argv[1:3])
expected = dict(architecture=sys.argv[3], mode=sys.argv[4], quant_bits=int(sys.argv[5]),
                code_dim=int(sys.argv[6]))
try:
    a = json.loads((out / "args.json").read_text())
    history = json.loads((out / "history.json").read_text())
    val = json.loads((out / "metrics.json").read_text())
    test = json.loads((out / "test_best.json").read_text())
    assert a["manifest_text"] == manifest.read_text()
    assert all(a["feedback_config"][k] == v for k, v in expected.items())
    assert a["epochs"] == 200 and a["eval_interval"] == 10 and a["eval_test"]
    assert [row["epoch"] for row in history] == list(range(1, 201))
    assert [row["epoch"] for row in history if "validation" in row and "test" in row] == list(range(10, 201, 10))
    assert val["split"] == "val" and test["split"] == "test"
    assert (out / "checkpoints" / "best_nmse.pth").stat().st_size > 0
except (OSError, ValueError, KeyError, TypeError, AssertionError):
    sys.exit(1)
PY
}

train_job() {
    local uuid="$1" site="$2" arch="$3" mode="$4" bits="$5" code="$6" job="$7"
    local out="$run_root/models/$job" manifest="$run_root/splits/$site.txt" rc=0
    local -a resume=()
    if check_job "$out" "$manifest" "$arch" "$mode" "$bits" "$code"; then
        printf 'SKIP %s\n' "$job"
        return
    fi
    if [[ -e "$out" ]]; then
        if [[ ! -s "$out/args.json" ]]; then
            printf 'FAIL %s：训练目录存在，但缺少可核验的 args.json\n' "$job" >&2
            return 1
        fi
        resume=(--resume)
    fi
    printf '\n[%s] START %s GPU=%s resume=%s\n' "$(date -Is)" "$job" "$uuid" "${#resume[@]}"
    CUDA_VISIBLE_DEVICES="$uuid" PYTHONPATH="$torch_packages" \
        "$python" -Bu "$project/src/UniversalNet/main.py" "$manifest" \
        --gpu 0 --output_root "$run_root/models" --exp_name "$job" \
        --architecture "$arch" --mode "$mode" --quant_bits "$bits" --code_dim "$code" \
        --nt 32 --nc 64 --channel 2 --d_model 64 --dim_feedforward 256 \
        --max_clusters 8 --cluster_energy 0.99 --angle_oversample 2 --delay_oversample 2 --phase_bits 2 \
        --epochs "$epochs" --eval_interval "$interval" --eval_test "${resume[@]}" \
        --batch_size 32 --workers 0 --torch_num_threads 2 --seed "$training_seed" \
        --scheduler cosine --lr_init 2e-4 --lr_min 1e-5 --warmup_epochs 5 --weight_decay 0.01 \
        >>"$run_root/logs/$job.log" 2>&1 &
    owned=("$!")
    wait_owned || rc=$?
    if ((rc)) || ! check_job "$out" "$manifest" "$arch" "$mode" "$bits" "$code"; then
        printf '[%s] FAIL %s · %s\n' "$(date -Is)" "$job" "$run_root/logs/$job.log" >&2
        return 1
    fi
    printf '[%s] DONE %s\n' "$(date -Is)" "$job"
}

lane() {
    local card="$1" wanted="$2" uuid="$3" rc=0 node job_gpu slot site arch mode bits code job
    owned=()
    trap stop_owned HUP INT TERM
    while IFS=$'\t' read -r node job_gpu slot site arch mode bits code job; do
        if [[ "$node:$job_gpu:$slot" == "$host:$card:$wanted" ]]; then
            train_job "$uuid" "$site" "$arch" "$mode" "$bits" "$code" "$job" || rc=1
        fi
    done <"$run_root/jobs.tsv"
    return "$rc"
}

worker() {
    local card="$1" uuid i gpu_fd
    [[ "$host:$card" == vipa-137:0 || "$host:$card" == vipa-137:1 || "$host:$card" == vipa-106:2 ]] \
        || die "未分配 $host GPU $card"
    [[ -s "$run_root/training.ready" && -s "$run_root/jobs.tsv" ]] || die "CSI 或训练划分未通过先决校验"
    cd "$project"
    prepare_env
    lock_gpu "$card" gpu_fd
    uuid=$(gpu_uuid "$card") || die "$host GPU $card 不可用"
    owned=()
    trap stop_owned HUP INT TERM
    for ((i=0;i<slots;i++)); do
        lane "$card" "$i" "$uuid" &
        owned+=("$!")
    done
    wait_owned
}

copy_project() (
    [[ ! -L "$project" && -d "$source_project" && -d "$project" ]] || die "源或目标目录无效"
    [[ "$(realpath "$source_project")" != "$(realpath "$project")" ]] || die "源和目标指向同一目录"
    # 保留整个工作树和 Git 仓库，排除旧同步留下的临时备份及 Git 写锁。
    local -a entries=() opts=(-aH --no-owner --no-group --chmod=Du+rwx
                            --exclude='/.git/lcm-sync-*/' --exclude='/.git/index.lock'
                            --partial-dir=.site-bank-rsync-partial)
    local difference attempt status
    shopt -s dotglob nullglob
    entries=("$source_project"/*)
    ((${#entries[@]} > 0)) || die "源项目为空"
    for attempt in 1 2 3; do
        status=0
        rsync "${opts[@]}" --info=progress2,stats2 -- "${entries[@]}" "$project/" || status=$?
        if ((status == 0)); then
            if difference=$(rsync "${opts[@]}" --dry-run --itemize-changes -- "${entries[@]}" "$project/"); then
                [[ -z "$difference" ]] && break
                printf '%s\n' "$difference" >&2
            fi
        elif ((status != 23 && status != 24)); then
            die "复制失败，rsync 退出码 $status"
        fi
        ((attempt < 3)) || die "三次增量复制后仍未通过校验"
        printf '再次核对并增量复制。\n' >&2
        sleep 10
    done
    printf '%s\n' "$(date -Is)" >"$run_root/copy.complete.tmp"
    mv -T "$run_root/copy.complete.tmp" "$run_root/copy.complete"
)

case_path() {
    local marker="$run_root/$1.current" saved
    if [[ -s "$marker" ]]; then
        read -r saved <"$marker"
        [[ "$(dirname -- "$saved")" == "$run_root/$1" && "$(basename -- "$saved")" == attempt.* \
            && -d "$saved" && ! -L "$saved" ]] || die "阶段指针无效：$marker"
        printf '%s\n' "$saved"
    fi
}

new_attempt() {
    local stage="$1" path
    mkdir -p "$run_root/$stage"
    path=$(mktemp -d "$run_root/$stage/attempt.XXXXXXXX")
    printf '%s\n' "$path" >"$run_root/$stage.current.tmp"
    mv -T "$run_root/$stage.current.tmp" "$run_root/$stage.current"
    printf '%s\n' "$path"
}

make_geometry() {
    local attempt
    attempt=$(case_path geometry)
    if [[ -n "$attempt" && -f "$attempt/complete" &&
          -s "$attempt/output/geometry-manifest.json" && -s "$attempt/output/ue_candidates.npy" ]]; then
        geometry="$attempt/output"
        return
    fi
    attempt=$(new_attempt geometry)
    printf '生成 2.5 米几何和 UE，日志 %s/run.log\n' "$attempt" >&2
    run_logged "$attempt/run.log" "$python" -Bu "$rt_dir/city_geometry.py" \
        --scene "$project/data/cities/city-1km/scene.json.gz" --spacing 2.5 --output "$attempt/output" \
        || die "生成几何失败，见 $attempt/run.log"
    touch "$attempt/complete"
    geometry="$attempt/output"
}

complete_rt() {
    local target="$1" geometry="$2"
    [[ -s "$target/report.json" ]] || return 1
    "$python" -B - "$target" "$geometry" <<'PY'
import hashlib
import json
from pathlib import Path
import sys

target, geometry = map(Path, sys.argv[1:])
r = json.loads((target / "report.json").read_text())
sha = hashlib.sha256((geometry / "geometry-manifest.json").read_bytes()).hexdigest()
sectors = r["sectors"]
done = r.get("raw_sectors", [])
assert r["status"] == "complete" and r["input_hashes"]["geometry_manifest"] == sha
assert r["geometry_manifest"]["ue_stats"]["grid_spacing_m"] == 2.5
assert len(sectors) == 18 and r["counts"]["ue_candidates"] == r["geometry_manifest"]["ue_stats"]["ue_candidates"]
assert [(s["index"], s["sector"]["id"]) for s in done] == [(i, s["id"]) for i, s in enumerate(sectors)]
assert (target / "association.npz").is_file()
for item in done:
    folder = Path(item["folder"])
    assert folder.is_relative_to(target) and all((folder / name).is_file()
                                                 for name in ("csi.npy", "link_stats.npz", "metadata.json"))
PY
}

make_csi() {
    local attempt uuid0 uuid1 gpu0_fd gpu1_fd rt_slots
    attempt=$(case_path csi)
    if [[ -n "$attempt" ]] && complete_rt "$attempt/output" "$geometry" 2>/dev/null; then
        csi="$attempt/output"
        return
    fi
    lock_gpu 0 gpu0_fd
    lock_gpu 1 gpu1_fd
    uuid0=$(gpu_uuid 0) || die "vipa-137 GPU 0 不可用"
    uuid1=$(gpu_uuid 1) || die "vipa-137 GPU 1 不可用"
    # 沿用旧批次物理参数和 32 UE 批次，仅调整几何密度及 GPU 调度。
    local -a args=(
        --geometry "$geometry" --deployment "$project/data/cities/city-1km/bs-deployment.json"
        --gpus "$uuid0" "$uuid1"
        --task-granularity batch --chunk 32 --samples-per-src 100000 --max-depth 7
        --max-num-paths-per-src 200000 --propagation-profile source-informed
        --diffraction --no-edge-diffraction --diffuse-reflection --no-refraction
        --terrain-scattering off --significant-db 25 --seed 42
        --num-antennas 32 --n-sc 64 --n-fft 1024 --carrier-hz 3500000000 --bandwidth-hz 20000000
        --tx-power-dbm 44 --tx-pattern tr38901 --variant "$rt_variant"
        --convention centered --coefficient-mode physical-baseband --normalization unit
        --delay-window none --raw-compression compressed --disk-reserve-gib 100
    )
    for rt_slots in 5 2 1; do
        attempt=$(new_attempt csi)
        printf '生成全量 CSI（每卡 %s 个 RT 进程），日志 %s/run.log\n' "$rt_slots" "$attempt" >&2
        run_logged "$attempt/run.log" env CUDA_VISIBLE_DEVICES="$uuid0,$uuid1" \
            "$python" -Bu "$rt_dir/generate_city_csi.py" "${args[@]}" \
            --output "$attempt/output" --workers-per-gpu "$rt_slots" --dry-run \
            || die "CSI 参数或几何预检失败，见 $attempt/run.log"
        if run_logged "$attempt/run.log" env CUDA_VISIBLE_DEVICES="$uuid0,$uuid1" \
            "$python" -Bu "$rt_dir/generate_city_csi.py" "${args[@]}" \
            --output "$attempt/output" --workers-per-gpu "$rt_slots"; then
            complete_rt "$attempt/output" "$geometry"
            exec {gpu0_fd}>&- {gpu1_fd}>&-
            csi="$attempt/output"
            return
        fi
        # 只在资源耗尽或工作进程异常退出时降并发，保留原批大小、种子和搜索参数。
        if ((rt_slots == 1)) || ! grep -Eqi \
            'out[ _]of[ _]memory|memory[ _]allocation[ _]failed|std::bad_alloc|MemoryError|BrokenProcessPool' \
            "$attempt/run.log"; then
            die "CSI 生成失败，见 $attempt/run.log"
        fi
        printf 'RT 资源不足或工作进程退出，降低 RT 并发后重试。\n' >&2
    done
}

run_training_workers() {
    bash "$entry" --worker 0 &
    owned+=("$!")
    bash "$entry" --worker 1 &
    owned+=("$!")
    # 使用远端 PTY，使本地 SSH 退出时远端 worker 收到挂断信号。
    ssh -tt "${ssh_options[@]}" "$remote_endpoint" "stty -onlcr && exec bash '$entry' --worker 2" &
    owned+=("$!")
    wait_owned
}

execute_pipeline() {
    local geometry csi launcher uuid0 uuid1 uuid2 uuid
    [[ "$host" == vipa-137 ]] || die "请在 vipa-137 启动主入口"
    prepare_env
    [[ -d "$project" && -w "$project" && ! -L "$project" ]] || die "需要已创建且可写的 $project"
    launcher=$(realpath -- "${BASH_SOURCE[0]}")
    if [[ -s "$run_root/copy.complete" && "$launcher" != "$entry" ]]; then
        exec bash "$entry" --execute
    fi
    mkdir -p "$run_root/logs"
    [[ "$(realpath -- "$run_root")" == "$run_root" ]] || die "工作目录必须位于 $project 内"
    exec {PIPELINE_FD}>"$run_root/pipeline.lock"
    if ! flock -n "$PIPELINE_FD"; then
        printf '等待上一轮释放流水线锁。\n' >&2
        flock "$PIPELINE_FD" || die "无法获取流水线锁"
    fi
    exec > >(tee -a "$run_root/pipeline.log") 2>&1
    trap stop_owned HUP INT TERM

    printf '%s\n' "$remote_key" >"$run_root/known_hosts"
    [[ "$(remote 'hostname -s')" == vipa-106 ]] || die "远端训练节点身份不符"
    remote "test -r '$run_root/known_hosts' && test -w '$run_root'" \
        || die "两台服务器需要共享可写的 /nfs8 实验目录"
    uuid0=$(gpu_uuid 0) || die "vipa-137 GPU 0 不可用"
    uuid1=$(gpu_uuid 1) || die "vipa-137 GPU 1 不可用"
    uuid2=$(remote 'nvidia-smi -i 2 --query-gpu=uuid --format=csv,noheader')
    [[ "$uuid2" =~ ^GPU-[a-fA-F0-9-]+$ ]] || die "vipa-106 GPU 2 不可用"
    CUDA_VISIBLE_DEVICES="$uuid0,$uuid1" PYTHONPATH="$torch_packages" "$python" -B \
        -c 'import numpy, torch; assert torch.cuda.device_count() == 2' \
        || die "vipa-137 的训练环境无法使用指定 CUDA 卡"
    remote "env -u PYTHONHOME -u LD_LIBRARY_PATH CUDA_VISIBLE_DEVICES=$uuid2 PYTHONPATH=$torch_packages $python -B -c 'import numpy, torch; assert torch.cuda.device_count() == 1'" \
        || die "vipa-106 的训练环境无法使用指定 CUDA 卡"
    for uuid in "$uuid0" "$uuid1"; do
        CUDA_VISIBLE_DEVICES="$uuid" "$python" -B - "$rt_variant" <<'PY' \
            || die "vipa-137 的 CSI 预检无法使用 $uuid 上的 OptiX"
import sys
import drjit as dr
import mitsuba as mi
import numpy as np
from shapely import constrained_delaunay_triangles

mi.set_variant(sys.argv[1])
from sionna.rt import PathSolver

with dr.scoped_set_flag(dr.JitFlag.ForceOptiX, True):
    value = dr.copysign(dr.opaque(mi.Float, 1.25), dr.opaque(mi.Float, -1.0))
    dr.eval(value)
    dr.sync_thread()
    np.testing.assert_array_equal(np.array(value), [-1.25])
PY
    done
    if [[ ! -s "$run_root/copy.complete" ]]; then
        printf '复制项目到 %s\n' "$project"
        copy_project
    fi
    cd "$project"
    [[ -s "$entry" && -s "$rt_dir/prepare_site_bank.py" ]] || die "项目副本缺少已同步的入口或划分器"
    cmp -s "$launcher" "$entry" || die "复制期间入口变化，请用同一命令重新启动"
    make_geometry
    make_csi
    "$python" -Bu "$rt_dir/prepare_site_bank.py" "$csi" "$run_root/splits" --seed "$training_seed"
    jobs >"$run_root/jobs.tsv.tmp"
    mv -T "$run_root/jobs.tsv.tmp" "$run_root/jobs.tsv"
    printf '%s\n' "$csi" >"$run_root/training.ready.tmp"
    mv -T "$run_root/training.ready.tmp" "$run_root/training.ready"

    if ! run_training_workers; then
        printf '部分训练失败，30 秒后重试，跳过已经完成的任务。\n' >&2
        sleep 30
        run_training_workers || die "训练重试后仍有失败任务，见 $run_root/logs"
    fi
    PYTHONPATH="$torch_packages" "$python" -B - "$run_root" <<'PY'
from pathlib import Path
import sys

from src.LCMAgent.bank.registry import Bank

root = Path(sys.argv[1])
expected = {line.split("\t")[-1] for line in (root / "jobs.tsv").read_text().splitlines()}
actual = set(Bank.discover(root / "models").profiles)
if actual != expected:
    raise ValueError(f"模型库缺少 {sorted(expected - actual)}，额外包含 {sorted(actual - expected)}")
PY
    printf '%s\n' "$(date -Is)" >"$run_root/training.complete.tmp"
    mv -T "$run_root/training.complete.tmp" "$run_root/training.complete"
    printf '完成，产物位于 %s\n' "$run_root"
}

case "${1:---plan}" in
    --plan)
        printf '%s\n' "复制 $source_project 到 $project" \
            '1 km / 2.5 m / 18 扇区，CSI 在 vipa-137 GPU 0、1 生成。' \
            "6 站 x 9 格，$epochs epoch，每 $interval 轮验证和测试，每卡 $slots 个训练槽。" \
            'NODE GPU SLOT SITE ARCH MODE Q CODE_DIM JOB'
        jobs
        ;;
    --execute) [[ $# == 1 ]] || die "多余参数"; execute_pipeline ;;
    --worker) [[ $# == 2 ]] || die "需要 GPU 编号"; worker "$2" ;;
    -h|--help) usage ;;
    *) usage >&2; exit 2 ;;
esac

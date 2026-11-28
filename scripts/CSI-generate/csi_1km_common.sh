#!/usr/bin/env bash
# Shared implementation for the three explicit 1 km CUDA entry points.
# Source from a wrapper; paths supplied by users remain relative to their cwd.
set -euo pipefail

CSI_SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
CSI_ROOT="$(cd -- "$CSI_SCRIPT_DIR/../.." && pwd)"

csi_usage() {
  printf 'Usage: bash %s [--output PATH] [--dry-run] [--yes]\n' "${0##*/}"
  printf '%s\n' \
    'prepare: CPU geometry/UE/parcel export only; no RT, refuses existing output.' \
    'check: input/disk checks + tiny per-GPU OptiX kernels; no ray tracing.' \
    'preflight: real 128 UE x 4 sector RT with production search budgets.' \
    'full: all UE/all sectors; requires --yes (except --dry-run).' \
    'Activate Conda lcm first. Scripts never install or activate another environment.' \
    'Overrides: CSI_GPUS="0 1 2 3", CSI_GEOMETRY, CSI_CHUNK=32,' \
    'CSI_SAMPLES=100000, CSI_MAX_PATHS=200000, CSI_DISK_RESERVE_GIB=100,' \
    'CSI_RAW_COMPRESSION=compressed|stored, CSI_FLUSH_BATCHES=8,' \
    'CSI_WORKERS_PER_GPU: full defaults5, other modes1; CSI_TASK_GRANULARITY=sector|batch.'
}

csi_main() {
  local mode="$1"; shift
  local out='' dry=0 confirmed=0
  while (($#)); do
    case "$1" in
      --output) [[ $# -ge 2 && -n "$2" ]] || { echo 'Missing --output value' >&2; return 2; }; out="$2"; shift 2 ;;
      --dry-run) dry=1; shift ;;
      --yes) confirmed=1; shift ;;
      -h|--help) csi_usage; return 0 ;;
      *) echo "Unknown option: $1" >&2; csi_usage >&2; return 2 ;;
    esac
  done
  [[ -n "${CONDA_PREFIX:-}" && "${CONDA_PREFIX##*/}" == lcm ]] || {
    echo 'Activate the prepared Conda lcm environment first (including its activation hooks).' >&2
    return 2
  }
  local py="$CONDA_PREFIX/bin/python"
  [[ -x "$py" ]] || { echo "Missing Python: $py" >&2; return 2; }
  if [[ "$mode" == full && "$dry" == 0 && "$confirmed" == 0 ]]; then
    echo 'Full-city RT is not started. Re-run with --yes, or inspect with --dry-run.' >&2
    return 2
  fi
  local geometry="${CSI_GEOMETRY:-$CSI_ROOT/data/csi/city-1km-geometry}"
  # 4090 full-city tuning: up to 18 sectors concurrently; generic generator stays at1.
  local slot_default=1
  if [[ "$mode" == full ]]; then slot_default=5; fi
  if [[ "$mode" == prepare ]]; then
    if [[ "$dry" == 1 ]]; then
      echo 'prepare does CPU export only; --dry-run is not supported. No files changed.' >&2
      return 2
    fi
    local target="${out:-$geometry}"
    [[ ! -e "$target" && ! -L "$target" ]] || {
      echo "Geometry output already exists; choose a new --output: $target" >&2
      return 2
    }
    echo 'Exporting NEW CPU geometry/UE/parcel inputs; not restoring deleted results or running RT.'
    "$py" -B "$CSI_SCRIPT_DIR/city_geometry.py" \
      --scene "$CSI_ROOT/data/cities/city-1km/scene.json.gz" --output "$target"
    printf 'Geometry ready: %s\n' "$target"
    printf 'If using a custom directory, set CSI_GEOMETRY to it for check/preflight/full.\n'
    return 0
  fi
  [[ -f "$geometry/geometry-manifest.json" ]] || {
    printf 'Missing geometry manifest: %s/geometry-manifest.json\n' "$geometry" >&2
    printf 'Prepare CPU inputs explicitly: bash %q\n' "$CSI_SCRIPT_DIR/prepare_1km.sh" >&2
    printf 'Or set CSI_GEOMETRY to an existing valid geometry directory. No RT started.\n' >&2
    return 2
  }
  local gpu_spec="${CSI_GPUS:-${CUDA_VISIBLE_DEVICES:-0 1 2 3}}"
  gpu_spec="${gpu_spec//,/ }"
  local -a gpus args
  read -r -a gpus <<< "$gpu_spec"
  [[ ${#gpus[@]} -eq 4 ]] || { echo 'These launchers require exactly four allocated GPU identifiers.' >&2; return 2; }
  if [[ -z "$out" ]]; then
    out="$CSI_ROOT/data/csi/city-1km-${mode}-$(date +%Y%m%d-%H%M%S)-$$"
  fi
  # abspath uses invocation cwd; do not cd before resolving user arguments.
  out="$("$py" -B -c 'import os,sys; print(os.path.abspath(sys.argv[1]))' "$out")"
  args=(--geometry "$geometry" --deployment "$CSI_ROOT/data/cities/city-1km/bs-deployment.json"
    --output "$out" --variant cuda_ad_mono_polarized --gpus "${gpus[@]}" --workers 1
    --workers-per-gpu "${CSI_WORKERS_PER_GPU:-$slot_default}"
    --task-granularity "${CSI_TASK_GRANULARITY:-sector}"
    --chunk "${CSI_CHUNK:-32}" --samples-per-src "${CSI_SAMPLES:-100000}"
    --max-num-paths-per-src "${CSI_MAX_PATHS:-200000}" --max-depth 7
    --propagation-profile source-informed --diffraction --diffuse-reflection
    --no-edge-diffraction --no-refraction --terrain-scattering off
    --carrier-hz 3500000000 --bandwidth-hz 20000000 --tx-power-dbm 44
    --num-antennas 32 --n-fft 1024 --n-sc 64 --tx-pattern tr38901
    --coefficient-mode physical-baseband --convention centered --normalization unit --delay-window none
    --raw-compression "${CSI_RAW_COMPRESSION:-compressed}" --async-write --flush-batches "${CSI_FLUSH_BATCHES:-8}"
    --disk-reserve-gib "${CSI_DISK_RESERVE_GIB:-100}" --seed 42)
  # check validates the full inputs/estimate. Only preflight limits actual scope.
  if [[ "$mode" == preflight ]]; then args+=(--limit-ues 128 --limit-sectors 4); fi
  export OMP_NUM_THREADS="${OMP_NUM_THREADS:-1}" MKL_NUM_THREADS="${MKL_NUM_THREADS:-1}"
  export OPENBLAS_NUM_THREADS="${OPENBLAS_NUM_THREADS:-1}" NUMEXPR_NUM_THREADS="${NUMEXPR_NUM_THREADS:-1}"
  printf 'Mode: %s\nOutput: %s\nPython: %s\n' "$mode" "$out" "$py"
  printf 'Command: '; printf '%q ' "$py" -u -B "$CSI_SCRIPT_DIR/generate_city_csi.py" "${args[@]}"; printf '\n'
  # The generator dry-run validates inputs/provenance/topology/parcels, not GPU memory.
  "$py" -B "$CSI_SCRIPT_DIR/generate_city_csi.py" "${args[@]}" --dry-run
  "$py" -B - "$out" "$geometry" "$CSI_ROOT/data/cities/city-1km/bs-deployment.json" "$mode" "${CSI_DISK_RESERVE_GIB:-100}" <<'PY'
import json, pathlib, shutil, sys
import numpy as np
out, geo, dep = map(pathlib.Path, sys.argv[1:4])
if out.exists() or out.is_symlink() or pathlib.Path(str(out)+'.logs').exists():
    raise SystemExit('Output or log directory already exists; choose a new --output.')
u = len(np.load(geo/'ue_candidates.npy', mmap_mode='r', allow_pickle=False))
s = len(json.loads(dep.read_text())['sectors'])
if sys.argv[4] == 'preflight': u, s = min(u,128), min(s,4)
per = 32*64*8
known = u*s*per + 2*u*per + 2*u*s*8 + u*256
reserve = float(sys.argv[5])*2**30
parent = out.parent
while not parent.exists(): parent = parent.parent
if not parent.is_dir(): raise SystemExit('Output ancestor is not a directory')
free = shutil.disk_usage(parent).free
print(f'Disk: {free/2**30:.1f} GiB free, known arrays {known/2**30:.2f} GiB, reserve {reserve/2**30:g} GiB')
if free < known+reserve: raise SystemExit('Insufficient free space')
print('Raw paths are additional and unknown. Reserve is a start-time check, NOT a runtime quota or guarantee.')
PY
  nvidia-smi --query-gpu=index,uuid,name,memory.free,utilization.gpu --format=csv
  nvidia-smi --query-compute-apps=pid,gpu_uuid,used_memory --format=csv
  local gpu
  for gpu in "${gpus[@]}"; do
    CUDA_VISIBLE_DEVICES="$gpu" "$py" -B - "$gpu" <<'PY'
import ctypes, inspect, sys
import numpy as np
import mitsuba as mi
import drjit as dr
mi.set_variant('cuda_ad_mono_polarized')
import sionna.rt as rt
cuda=ctypes.CDLL('libcuda.so.1'); count=ctypes.c_int()
assert cuda.cuInit(0)==0 and cuda.cuDeviceGetCount(ctypes.byref(count))==0
assert count.value == 1, 'GPU identifier must expose exactly one CUDA device'
assert 'deterministic' in inspect.signature(rt.PathSolver.__init__).parameters
needed = {'diffraction','edge_diffraction','diffraction_lit_region','diffuse_reflection',
          'refraction','samples_per_src','max_num_paths_per_src','synthetic_array'}
assert needed <= set(inspect.signature(rt.PathSolver.__call__).parameters)
with dr.scoped_set_flag(dr.JitFlag.ForceOptiX, True):
    x=dr.opaque(mi.Float,1.25); y=dr.opaque(mi.Float,-1.)
    z=dr.copysign(x,y); dr.eval(z); dr.sync_thread()
np.testing.assert_array_equal(np.array(z),[-1.25])
print('OptiX/API passed:', sys.argv[1], 'Dr.Jit:', dr.__file__, flush=True)
PY
  done
  if [[ "$mode" == check || "$dry" == 1 ]]; then
    echo 'Precheck passed; no ray tracing or result directory created. Production VRAM/runtime not certified.'
    return 0
  fi
  local logdir="${out}.logs"
  mkdir -p -- "$(dirname -- "$out")"
  mkdir -- "$logdir"  # atomic refusal if another launch reserved these logs
  printf '%q ' "$py" -u -B "$CSI_SCRIPT_DIR/generate_city_csi.py" "${args[@]}" > "$logdir/command.txt"
  printf '\n' >> "$logdir/command.txt"
  "$py" -B -m pip freeze > "$logdir/requirements.txt"
  echo "Running REAL RT; logs: $logdir/run.log. No automatic resume."
  local -a result
  set +e
  "$py" -u -B "$CSI_SCRIPT_DIR/generate_city_csi.py" "${args[@]}" 2>&1 | tee "$logdir/run.log"
  result=("${PIPESTATUS[@]}")
  set -e
  printf '%s\n' "${result[0]}" > "$logdir/generator-exit-code.txt"
  printf '%s\n' "${result[1]}" > "$logdir/tee-exit-code.txt"
  if [[ ${result[0]} -ne 0 ]]; then
    echo 'Generator failed; preserve its output/logs and choose a new output for a retry.' >&2
    return "${result[0]}"
  fi
  [[ ${result[1]} -eq 0 ]] || { echo 'Log writer failed.' >&2; return "${result[1]}"; }
  "$py" -B - "$out" <<'PY'
import json, pathlib, sys
r=json.loads((pathlib.Path(sys.argv[1])/'report.json').read_text())
assert r['status']=='complete', r.get('error', r['status'])
print(json.dumps({'status':r['status'],'seconds':r['seconds'],'counts':r['counts']},ensure_ascii=False,indent=2))
PY
}

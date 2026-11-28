#!/usr/bin/env bash
# Explicit UE-batch task scheduling, 24 resident GPU workers by default.
# Keep original chunk32/seed/search; --yes required for full generation.
set -euo pipefail
export CSI_TASK_GRANULARITY="${CSI_TASK_GRANULARITY:-batch}"
export CSI_WORKERS_PER_GPU="${CSI_WORKERS_PER_GPU:-6}"
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/csi_1km_common.sh"
csi_main full "$@"

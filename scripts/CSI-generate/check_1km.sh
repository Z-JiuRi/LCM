#!/usr/bin/env bash
# Explicit input/disk/API/OptiX checks; no RT solver call.
set -euo pipefail
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/csi_1km_common.sh"
csi_main check "$@"

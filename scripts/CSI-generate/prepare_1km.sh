#!/usr/bin/env bash
# Explicit CPU-only geometry/UE/parcel preparation. Refuses existing output.
set -euo pipefail
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/csi_1km_common.sh"
csi_main prepare "$@"

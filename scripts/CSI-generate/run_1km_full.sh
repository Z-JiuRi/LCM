#!/usr/bin/env bash
# Explicit full 1 km REAL RT; --yes required, unless --dry-run.
set -euo pipefail
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/csi_1km_common.sh"
csi_main full "$@"

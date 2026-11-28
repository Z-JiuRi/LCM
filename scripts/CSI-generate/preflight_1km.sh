#!/usr/bin/env bash
# Explicit REAL RT: up to 128 UE x 4 sectors, production search budgets.
set -euo pipefail
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/csi_1km_common.sh"
csi_main preflight "$@"

#!/usr/bin/env bash
# 将完整 CSI 批次和基础模型库从共享 NFS 拉到本地仓库。
set -euo pipefail

usage() {
    cat <<'EOF'
用法：scripts/sync_from_server.sh [--dry-run | --verify-only] [--host SSH别名] [--dest 本地项目目录]

默认下载完整 city-1km-batch28-run01（含 raw/）和 base54 的整个训练输出目录。
保留仓库相对路径和本地独有文件。中断后重跑同一命令可续传。
  --dry-run      按大小和修改时间快速预览待同步内容
  --verify-only  按文件内容校验；缺少文件或发现差异时返回非零
  --host         指定节点，默认依次尝试 vipa-137、vipa-106、vipa-151
  --dest         本地项目根目录，默认取本脚本所在仓库
EOF
}

destination=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
mode=sync
hosts=(vipa-137 vipa-106 vipa-151)
while (($#)); do
    case "$1" in
        --dry-run|--verify-only)
            [[ $mode == sync ]] || { usage >&2; exit 2; }
            mode=${1#--}
            shift ;;
        --host|--dest)
            [[ -n ${2:-} && $2 != --* ]] || { usage >&2; exit 2; }
            if [[ $1 == --host ]]; then hosts=("$2"); else destination=$2; fi
            shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; exit 2 ;;
    esac
done

remote_root=/nfs5/zxd/Huawei/LCM
sources=(
    data/csi/city-1km-batch28-run01
    src/UniversalNet/exps/base54-e500-b32-c256-s42-ff256-wu5-lr2e-4-min1e-5-wd0.01
)
ssh_options=(-T -o BatchMode=yes -o ConnectTimeout=6 -o ServerAliveInterval=20 -o ServerAliveCountMax=3)
host=
for candidate in "${hosts[@]}"; do
    if ssh "${ssh_options[@]}" -- "$candidate" \
        "test -d '$remote_root/${sources[0]}' && test -d '$remote_root/${sources[1]}'"; then
        host=$candidate
        break
    fi
done
[[ -n $host ]] || { echo '无法连接到含有两个源目录的服务器。' >&2; exit 1; }

destination=$(realpath -m -- "$destination")
printf '来源：%s:%s\n目标：%s\n' "$host" "$remote_root" "$destination"
options=(--recursive --links --times --omit-dir-times --files-from=-
         --no-implied-dirs --mkpath --secluded-args --rsh="ssh ${ssh_options[*]}")
sync_files() {
    printf '%s/\n' "${sources[@]}" | rsync "${options[@]}" "$@" -- "$host:$remote_root/" "$destination/"
}

if [[ $mode == dry-run ]]; then
    sync_files --dry-run --stats
    exit 0
fi
if [[ $mode == sync ]]; then
    sync_files --checksum --partial-dir=.rsync-partial --human-readable --info=progress2 --stats
fi

echo '正在逐文件校验本地副本……'
changes=$(mktemp)
trap 'rm -f -- "$changes"' EXIT
sync_files --dry-run --checksum --itemize-changes > "$changes"
if [[ -s $changes ]]; then
    echo '校验发现缺失或有差异的条目（最多显示前 20 条），重跑同步命令可修复。' >&2
    head -n 20 -- "$changes" >&2
    exit 1
fi
echo '校验通过，两个源目录的内容均已同步到本地。'

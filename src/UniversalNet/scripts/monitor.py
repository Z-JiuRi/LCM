#!/usr/bin/env python3
"""从本机每秒查看集群训练进度。只用 SSH 和 Python 标准库。"""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import PurePosixPath
import json
import re
import shlex
import subprocess
import sys
import time


RUN_SCRIPT = "/nfs5/zxd/Huawei/LCM/src/UniversalNet/scripts/run.sh"
PLAN_HOSTS = ("vipa-137", "vipa-106", "vipa-151")
INTERVAL = 1
COLUMNS = ("Done", "Running", "Waiting", "Issue", "Unknown")
ACTIVE_STATUSES = ("Running", "Starting", "Kernel wait")
REMOTE_SNAPSHOT = r"""
import json
import os
from pathlib import Path
import sys
import time

root = os.path.realpath(sys.argv[1])
active = {}
for process in Path("/proc").iterdir():
    if not process.name.isdigit():
        continue
    try:
        if process.stat().st_uid != os.getuid():
            continue
        args = (process / "cmdline").read_bytes().decode(errors="replace").split("\0")
        if "--output_root" in args and "--exp_name" in args:
            if os.path.realpath(args[args.index("--output_root") + 1]) == root:
                status = (process / "stat").read_text().rsplit(")", 1)[1].split()[0]
                active[args[args.index("--exp_name") + 1]] = status
    except (OSError, IndexError):
        continue

def tail(path):
    try:
        with path.open("rb") as stream:
            stream.seek(max(0, path.stat().st_size - 65536))
            return stream.read().decode(errors="replace")
    except FileNotFoundError:
        return ""

def state(label):
    output = Path(root) / label
    driver_log = Path(root) / "logs" / (label + ".log")
    run_log = output / "run.log"
    epoch, nmse = 0, None
    for line in reversed(tail(run_log if run_log.is_file() else driver_log).splitlines()):
        start = line.find('{"epoch":')
        if start >= 0:
            try:
                record = json.loads(line[start:])
                epoch = record["epoch"]
                nmse = record["validation"]["nmse_db"]
                break
            except (ValueError, KeyError):
                continue

    try:
        done = ((output / "checkpoints/best_nmse.pth").stat().st_size > 0
                and isinstance(json.loads((output / "metrics.json").read_text()), dict))
    except (FileNotFoundError, ValueError):
        done = False
    if done:
        status = "Done"
    elif label in active:
        status = "Kernel wait" if active[label] == "D" else ("Running" if epoch else "Starting")
    elif not (driver_log.exists() or output.exists()):
        status = "Waiting"
    elif driver_log.exists() and time.time() - driver_log.stat().st_mtime < 10:
        status = "Starting"
    else:
        status = "Issue"
    return [status, epoch, nmse]

print(json.dumps({label: state(label) for label in sys.argv[2:]}))
"""


def ssh(host, command, stdin=None):
    return subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=3", host, shlex.join(command)],
        input=stdin, stdin=subprocess.DEVNULL if stdin is None else None,
        capture_output=True, text=True, timeout=4, check=True,
    ).stdout


def error_text(exc):
    return str(exc.stderr or exc).strip().splitlines()[-1] if isinstance(
        exc, subprocess.CalledProcessError
    ) else str(exc)


def read_plan():
    errors = []
    for host in PLAN_HOSTS:
        try:
            lines = ssh(host, [
                "bash", "-c", 'source "$1" --plan; printf "%s %s\\n" "$epochs" "$output"',
                "monitor", RUN_SCRIPT,
            ]).splitlines()
            if not lines or lines[0] != "NODE GPU ARCHITECTURE MODE QUANT_BITS SLOT":
                raise ValueError("Unexpected run.sh --plan header")
            epochs, run_dir = lines[-1].split(maxsplit=1)
            tasks = []
            for line in lines[1:-1]:
                node, gpu, arch, mode, bits, _ = line.split()
                tasks.append((node, int(gpu), f"{arch}-{mode}-q{int(bits):02d}"))
            if not tasks or len({label for _, _, label in tasks}) != len(tasks):
                raise ValueError("Empty plan or duplicate tasks")
            return tasks, int(epochs), run_dir
        except (subprocess.SubprocessError, OSError, ValueError) as exc:
            errors.append(f"{host}: {error_text(exc)}")
    raise RuntimeError("Cannot read the cluster plan. " + " | ".join(errors))


def snapshot(host, run_dir, labels):
    return json.loads(ssh(host, ["python3", "-", run_dir, *labels], REMOTE_SNAPSHOT))


def table(headers, rows):
    cells = [[str(cell) for cell in row] for row in (headers, *rows)]
    widths = [max(map(len, column)) for column in zip(*cells)]
    return "\n".join("  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip()
                     for row in cells)


def render(tasks, states, epochs, run_dir, errors):
    cards = {}
    details = []
    for node, gpu, label in tasks:
        status, epoch, nmse = states.get(label, ("Unknown", 0, None))
        epoch = epochs if status == "Done" else max(0, min(epochs, epoch))
        if node in errors and status != "Done":
            status = "Unknown"
        cards.setdefault((node, gpu), []).append((status, epoch))
        if status in ACTIVE_STATUSES or status == "Issue":
            details.append((node, gpu, label, status, f"{epoch}/{epochs}",
                            "-" if nmse is None else f"{nmse:.2f}"))

    total = [item for items in cards.values() for item in items]
    rows = []
    for (node, gpu), items in [*cards.items(), (("ALL", "-"), total)]:
        counts = Counter(status for status, _ in items)
        trained = sum(epoch for _, epoch in items)
        budget = epochs * len(items)
        active_count = sum(counts[status] for status in ACTIVE_STATUSES)
        rows.append((node, gpu, len(items), counts["Done"], active_count,
                     counts["Waiting"], counts["Issue"], counts["Unknown"],
                     f"{trained}/{budget}", f"{trained / budget:.1%}"))

    lines = [f"UniversalNet | {datetime.now():%Y-%m-%d %H:%M:%S} | {INTERVAL}s refresh",
             str(PurePosixPath(run_dir).name), "",
             table(("Node", "GPU", "Jobs", *COLUMNS, "Epochs", "Progress"), rows)]
    if details:
        lines.extend(("", table(("Node", "GPU", "Task", "Status", "Epoch", "Val NMSE dB"),
                                sorted(details))))
    if errors:
        lines.extend(("", *(f"{host}: {error} (last successful data shown if available)"
                             for host, error in errors.items())))
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="只读一次")
    parser.add_argument("--run-dir", help="指定服务器上的 base54-e... 实验目录，可填写 exps 下的目录名")
    args = parser.parse_args()
    try:
        tasks, epochs, run_dir = read_plan()
    except RuntimeError as exc:
        parser.exit(1, f"{exc}\n")
    if args.run_dir:
        selected = PurePosixPath(args.run_dir)
        match = re.match(r"base54-e([1-9]\d*)-", selected.name)
        if not match:
            parser.error("--run-dir 须使用包含 epoch 数的 base54-e... 实验目录")
        epochs = int(match[1])
        run_dir = str(PurePosixPath(run_dir).parent / selected)
    by_host = {}
    for host, _, label in tasks:
        by_host.setdefault(host, []).append(label)

    states = {}
    tty = sys.stdout.isatty()
    with ThreadPoolExecutor(max_workers=len(by_host)) as executor:
        while True:
            next_refresh = time.monotonic() + INTERVAL
            jobs = {host: executor.submit(snapshot, host, run_dir, labels)
                    for host, labels in by_host.items()}
            errors = {}
            for host, job in jobs.items():
                try:
                    states.update(job.result())
                except (subprocess.SubprocessError, OSError, ValueError) as exc:
                    errors[host] = error_text(exc)
            if tty and not args.once:
                sys.stdout.write("\033[H\033[J")
            print(render(tasks, states, epochs, run_dir, errors), end="", flush=True)
            if args.once:
                return int(bool(errors))
            time.sleep(max(0, next_refresh - time.monotonic()))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)

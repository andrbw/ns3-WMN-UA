#!/usr/bin/env python3
"""Run the experiment groups of the 5G NR lab (ns-3.48 with 5G-LENA v5.1)."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import itertools
import os
from pathlib import Path
import subprocess

NUMEROLOGIES = [0, 1, 2]
PATTERNS = ["dl-heavy", "ul-heavy", "dynamic"]
SCHEDULERS = ["rr", "pf", "mr"]
NEAR_FAR = "400,400,800,800"  # UEs 1-2 near (high MCS), UEs 3-4 far (low MCS)


def frange(start, stop, step):
    """Values from start to stop (inclusive) in steps of step."""
    count = round((stop - start) / step)
    return [round(start + i * step, 3) for i in range(count + 1)]


def cases(group):
    """Parameter sets of a group, and the default runs."""
    if group == "frame":
        # Light load: 1 Mbit/s of small or large packets.
        return [dict(direction=d, numerology=m, pattern=p, payload=b, rateMbps=1, duration=10)
                for b, d, m, p in itertools.product([50, 1000], ["dl", "ul"], NUMEROLOGIES, PATTERNS)], 3
    if group == "frame-load":
        # One UDP flow that offers more than the carrier can carry. (TCP gives erratic
        # results with 5G-LENA v5.1, see the instructor notes.)
        return [dict(direction=d, numerology=m, pattern=p, rateMbps=200, duration=1)
                for d, m, p in itertools.product(["dl", "ul"], NUMEROLOGIES, PATTERNS)], 10
    if group == "harq-bler":
        # Fixed MCS, full buffer, SNR set by the gNB power at 400 m.
        powers = {4: frange(3, 13, 0.5), 16: frange(11, 23, 0.5), 28: frange(19, 37, 0.5)}
        return [dict(amc=0, mcs=m, combining=c, txPower=p, distance=400, rateMbps=100, duration=0.5)
                for m, c in itertools.product(powers, ["cc", "ir"]) for p in powers[m]], 5
    if group == "harq-goodput":
        # Saturated UDP: TCP stalls on HARQ retransmissions in 5G-LENA v5.1.
        return [dict(amc=0, mcs=16, harq=h, txPower=p, distance=400, rateMbps=150, duration=1)
                for h, p in itertools.product([0, 1], frange(11, 25, 0.5))], 5
    if group == "amc-goodput":
        configs = [dict(amc=1), dict(amc=0, mcs=15)]
        return [dict(c, txPower=p, distance=400, rateMbps=150, duration=1)
                for c, p in itertools.product(configs, frange(5, 35, 1))], 5
    if group == "sched":
        return [dict(distance=NEAR_FAR, scheduler=s, rateMbps=50, duration=2) for s in SCHEDULERS], 5
    if group == "sched-lowlat":
        # UEs 1 (near) and 3 (far) carry low-latency flows (5QI 83).
        return [dict(distance=NEAR_FAR, lowLatencyUes="1,3", scheduler=s, rateMbps=20, duration=2)
                for s in SCHEDULERS + ["qos"]], 5
    raise ValueError(group)


GROUPS = ["frame", "frame-load", "harq-bler", "harq-goodput", "amc-goodput", "sched", "sched-lowlat"]


def find_program(root):
    """The 5g-lab executable built by ./ns3 build 5g-lab."""
    programs = sorted((root / "build" / "scratch").glob("ns3*-5g-lab-*"))
    programs = [p for p in programs if p.is_file() and os.access(p, os.X_OK)]
    return programs[-1] if programs else None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("group", choices=GROUPS)
    parser.add_argument("--ns3-root", type=Path, required=True)
    parser.add_argument("--out", type=Path, default=Path("results"))
    parser.add_argument("--runs", help="Comma-separated RngRun values (default depends on the group)")
    parser.add_argument("--jobs", type=int, default=os.cpu_count(),
                        help="Simulations that run at the same time (default: number of CPUs)")
    parser.add_argument("--list", action="store_true", help="Print the cases and exit")
    args = parser.parse_args()
    matrix, default_runs = cases(args.group)
    runs = [int(r) for r in args.runs.split(",")] if args.runs else list(range(1, default_runs + 1))
    if args.list:
        for number, params in enumerate(matrix, 1):
            print(number, params)
        print(f"{len(matrix)} cases x {len(runs)} runs")
        return
    if not runs or any(r < 1 for r in runs) or args.jobs < 1:
        parser.error("Use positive run numbers and --jobs")
    root = args.ns3_root.resolve()
    program = find_program(root)
    if program is None:
        parser.error(f"No 5g-lab program in {root}/build/scratch; run ./ns3 build 5g-lab first")
    output = (args.out / args.group).resolve()
    output.mkdir(parents=True, exist_ok=True)
    todo = []
    for (number, params), run in itertools.product(enumerate(matrix, 1), runs):
        prefix = output / f"case{number:03d}-r{run}"
        if Path(str(prefix) + "-config.csv").is_file():
            continue  # already done; delete the files of a case to repeat it
        settings = dict(params, RngSeed=1, RngRun=run, prefix=prefix)
        todo.append([str(program)] + [f"--{k}={v}" for k, v in settings.items()])
    print(f"{args.group}: {len(todo)} simulations to run ({len(matrix) * len(runs) - len(todo)} done before)",
          flush=True)

    def simulate(command):
        result = subprocess.run(command, cwd=root, capture_output=True, text=True)
        if result.returncode != 0:
            raise RuntimeError(f"{' '.join(command)}\n{result.stdout}{result.stderr}")

    with ThreadPoolExecutor(args.jobs) as pool:
        for done, _ in enumerate(pool.map(simulate, todo), 1):
            if done % 10 == 0 or done == len(todo):
                print(f"{args.group}: {done}/{len(todo)}", flush=True)


if __name__ == "__main__":
    main()

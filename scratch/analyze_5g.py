#!/usr/bin/env python3
"""Summarize and plot the results of the 5G NR lab. Plotting requires matplotlib.

Each figure writes its data to a CSV file next to the image (same name, .csv).
"""
import argparse
import csv
from collections import defaultdict
import math
from pathlib import Path
import statistics

# Fixed colours, assigned by entity (never by rank). Colour-blind safe as a set.
COLOURS = ["#257de0", "#f47230", "#00b894", "#f2a600"]
PATTERN_COLOURS = dict(zip(["dl-heavy", "ul-heavy", "dynamic"], COLOURS))
SCHEDULER_COLOURS = dict(zip(["rr", "pf", "mr", "qos"], COLOURS))
SCHEDULER_NAMES = {"rr": "RR", "pf": "PF", "mr": "MR", "qos": "QoS"}
TEXT = "#3a3a3a"
GRID = "#e4e4e4"


def read(path):
    with open(path, newline="") as stream:
        return list(csv.DictReader(stream))


def write(path, rows):
    fields = list(dict.fromkeys(k for row in rows for k in row))
    with open(path, "w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def number(value):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def quantile(values, q):
    """Quantile with linear interpolation between sorted values."""
    values = sorted(values)
    if not values:
        return None
    position = q * (len(values) - 1)
    low = math.floor(position)
    high = min(low + 1, len(values) - 1)
    return values[low] + (values[high] - values[low]) * (position - low)


def weighted_quantile(histogram, q):
    """Nearest-rank quantile of a {value: count} histogram."""
    total = sum(histogram.values())
    if not total:
        return None
    rank = max(math.ceil(q * total), 1)
    seen = 0
    for value in sorted(histogram):
        seen += histogram[value]
        if seen >= rank:
            return value
    return None


def load(results):
    """One record per run: configuration, flows, TB counters and delay histogram."""
    runs = []
    for path in sorted(Path(results).rglob("*-config.csv")):
        prefix = str(path)[:-len("-config.csv")]
        delays = defaultdict(lambda: defaultdict(int))
        for row in read(prefix + "-delays.csv"):
            delays[int(row["ue"])][float(row["delay_ms"])] += int(row["packets"])
        runs.append(dict(config=read(path)[0],
                         flows={int(f["ue"]): f for f in read(prefix + "-flows.csv")},
                         tbs={int(t["ue"]): t for t in read(prefix + "-tb.csv")},
                         delays=delays))
    if not runs:
        raise SystemExit(f"No results in {results}")
    return runs


def group_by(runs, *fields):
    groups = defaultdict(list)
    for run in runs:
        groups[tuple(run["config"][f] for f in fields)].append(run)
    return groups


def style_axes(ax):
    ax.grid(axis="y", color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    for side in ["top", "right"]:
        ax.spines[side].set_visible(False)
    for side in ["left", "bottom"]:
        ax.spines[side].set_color("#9c9c9c")
    ax.tick_params(colors=TEXT)
    ax.xaxis.label.set_color(TEXT)
    ax.yaxis.label.set_color(TEXT)
    ax.title.set_color(TEXT)


def grouped_bars(ax, groups, series, values, colours, labels=None):
    """Bars at x = groups, one bar per series; values[(group, series)] = (y, low, high)."""
    width = 0.8 / len(series)
    for si, s in enumerate(series):
        points = [(gi + (si - (len(series) - 1) / 2) * width, values[(g, s)])
                  for gi, g in enumerate(groups) if values.get((g, s), (None,))[0] is not None]
        xs = [x for x, _ in points]
        ys = [y for _, (y, _, _) in points]
        err = [[y - low for _, (y, low, _) in points if low is not None],
               [high - y for _, (y, _, high) in points if high is not None]]
        ax.bar(xs, ys, width * 0.92, color=colours[s], label=(labels or {}).get(s, s),
               yerr=err if err[0] else None, error_kw=dict(ecolor=TEXT, elinewidth=1, capsize=2.5),
               zorder=2)
    ax.set_xticks(range(len(groups)))


def figure_frame_delay(runs, args, plt):
    """Delay of the light-load runs: one panel per direction, mu on x, one bar per pattern."""
    runs = [r for r in runs if r["config"]["payload_bytes"] == str(args.payload)]
    if not runs:
        raise SystemExit(f"No runs with payload {args.payload}")
    fig, axes = plt.subplots(1, 2, figsize=(9, 3.8), layout="constrained", sharey=True)
    rows, numerologies = [], sorted({r["config"]["numerology"] for r in runs}, key=int)
    patterns = [p for p in PATTERN_COLOURS if any(r["config"]["pattern"] == p for r in runs)]
    for ax, direction in zip(axes, ["dl", "ul"]):
        values = {}
        for (mu, pattern), same in group_by(runs, "numerology", "pattern").items():
            same = [r for r in same if r["config"]["direction"] == direction]
            pooled = defaultdict(int)  # packets of all runs together
            for run in same:
                for histogram in run["delays"].values():
                    for delay, count in histogram.items():
                        pooled[delay] += count
            if not pooled:
                continue
            mean = sum(d * c for d, c in pooled.items()) / sum(pooled.values())
            p5, p95 = weighted_quantile(pooled, 0.05), weighted_quantile(pooled, 0.95)
            values[(mu, pattern)] = (mean, p5, p95)
            rows.append(dict(direction=direction, numerology=mu, pattern=pattern, runs=len(same),
                             packets=sum(pooled.values()), mean_delay_ms=mean, p5_delay_ms=p5,
                             p95_delay_ms=p95))
        grouped_bars(ax, numerologies, patterns, values, PATTERN_COLOURS)
        ax.set_xticklabels([f"$\\mu$={m}" for m in numerologies])
        ax.set_title(direction.upper())
        ax.set_xlabel("Numerology")
        style_axes(ax)
    axes[0].set_ylabel("One-way delay (ms)")
    fig.suptitle("Mean delay per numerology and TDD pattern", color=TEXT)
    axes[1].legend(title="TDD pattern", frameon=False, fontsize=8)
    return fig, rows


def figure_frame_goodput(runs, args, plt):
    """Saturated goodput: one panel per direction, mu on x, one bar per pattern."""
    fig, axes = plt.subplots(1, 2, figsize=(9, 3.8), layout="constrained", sharey=True)
    rows, numerologies = [], sorted({r["config"]["numerology"] for r in runs}, key=int)
    patterns = [p for p in PATTERN_COLOURS if any(r["config"]["pattern"] == p for r in runs)]
    for ax, direction in zip(axes, ["dl", "ul"]):
        values = {}
        for (mu, pattern), same in group_by(runs, "numerology", "pattern").items():
            goodputs = [float(r["flows"][1]["goodput_mbps"]) for r in same
                        if r["config"]["direction"] == direction]
            if not goodputs:
                continue
            values[(mu, pattern)] = (statistics.mean(goodputs), quantile(goodputs, 0.05),
                                     quantile(goodputs, 0.95))
            rows.append(dict(direction=direction, numerology=mu, pattern=pattern, runs=len(goodputs),
                             mean_goodput_mbps=values[(mu, pattern)][0],
                             p5_goodput_mbps=values[(mu, pattern)][1],
                             p95_goodput_mbps=values[(mu, pattern)][2]))
        grouped_bars(ax, numerologies, patterns, values, PATTERN_COLOURS)
        ax.set_xticklabels([f"$\\mu$={m}" for m in numerologies])
        ax.set_title(direction.upper())
        ax.set_xlabel("Numerology")
        style_axes(ax)
    axes[0].set_ylabel("Goodput (Mbit/s)")
    fig.suptitle("Mean goodput per numerology and TDD pattern", color=TEXT)
    axes[1].legend(title="TDD pattern", frameon=False, fontsize=8)
    return fig, rows


def sinr_bins(runs, width):
    """Group runs by their measured mean SINR of first transmissions, in bins of width dB."""
    bins = defaultdict(list)
    for run in runs:
        sinr = number(run["tbs"][1]["mean_sinr_db"])
        if sinr is not None:
            bins[round(sinr / width) * width].append(run)
    return dict(sorted(bins.items()))


def figure_harq_bler(runs, args, plt):
    """BLER at attempt k against SINR: one panel per MCS, solid CC, dashed IR, colour per k."""
    mcss = sorted({r["config"]["mcs"] for r in runs}, key=int)
    fig, axes = plt.subplots(1, len(mcss), figsize=(4 * len(mcss), 4), layout="constrained",
                             sharey=True, squeeze=False)
    rows = []
    for ax, mcs in zip(axes[0], mcss):
        for combining, style in [("cc", "-"), ("ir", "--")]:
            same = [r for r in runs if r["config"]["mcs"] == mcs and r["config"]["combining"] == combining]
            for k in range(1, 5):
                points = []
                for sinr, binned in sinr_bins(same, args.bin).items():
                    new = sum(int(r["tbs"][1]["new_tbs"]) for r in binned)
                    corrupt = sum(int(r["tbs"][1][f"corrupt_{k}"]) for r in binned)
                    if not new:
                        continue
                    bler = corrupt / new
                    rows.append(dict(mcs=mcs, combining=combining, attempt=k, sinr_db=sinr,
                                     runs=len(binned), new_tbs=new, corrupt=corrupt, bler=bler))
                    points.append((sinr, bler))
                # A zero cannot be drawn on a log axis; draw it at the bottom of the axis.
                points = [(x, max(y, args.floor)) for x, y in points]
                if points:
                    ax.plot(*zip(*points), linestyle=style, linewidth=1.8, color=COLOURS[k - 1],
                            label=f"k={k}, {combining.upper()}")
        ax.set_yscale("log")
        ax.set_ylim(args.floor * 0.8, 1.3)
        ax.axhline(0.1, color="#9c9c9c", linewidth=0.8)
        ax.set_title(f"MCS {mcs} (Table 1)")
        ax.set_xlabel("Mean SINR (dB)")
        style_axes(ax)
        ax.grid(axis="x", color=GRID, linewidth=0.8)
    axes[0][0].set_ylabel("BLER$_k$")
    handles, labels = axes[0][-1].get_legend_handles_labels()
    fig.legend(handles, labels, loc="outside right center", frameon=False, fontsize=8)
    fig.suptitle("BLER per attempt against SINR", color=TEXT)
    return fig, rows


def figure_goodput_sinr(runs, args, plt):
    """Goodput against measured SINR, one curve per value of --series."""
    fig, ax = plt.subplots(figsize=(7, 4.2), layout="constrained")
    rows = []
    fields = args.series.split(",")
    series = group_by(runs, *fields)
    for si, (key, same) in enumerate(sorted(series.items())):
        label = ", ".join(f"{f}={v}" for f, v in zip(fields, key))
        colour = COLOURS[si % len(COLOURS)]
        ax.scatter([number(r["tbs"][1]["mean_sinr_db"]) for r in same],
                   [float(r["flows"][1]["goodput_mbps"]) for r in same],
                   s=10, color=colour, alpha=0.35, linewidths=0)
        points = []
        for sinr, binned in sinr_bins(same, args.bin).items():
            mean = statistics.mean(float(r["flows"][1]["goodput_mbps"]) for r in binned)
            points.append((sinr, mean))
            rows.append(dict(series=label, sinr_db=sinr, runs=len(binned), mean_goodput_mbps=mean))
        ax.plot(*zip(*points), color=colour, linewidth=2, marker="o", markersize=4, label=label)
    ax.set_xlabel("Mean SINR (dB)")
    ax.set_ylabel("Goodput (Mbit/s)")
    ax.set_title("Goodput against SINR")
    style_axes(ax)
    ax.grid(axis="x", color=GRID, linewidth=0.8)
    ax.legend(frameon=False, fontsize=8)
    return fig, rows


def per_ue(runs):
    """Per-run, per-UE values of the scheduling experiments."""
    rows = []
    for run in runs:
        total = sum(float(t["rb_symbols"]) for t in run["tbs"].values())
        goodputs = [float(f["goodput_mbps"]) for f in run["flows"].values()]
        jain = sum(goodputs) ** 2 / (len(goodputs) * sum(g * g for g in goodputs)) if any(goodputs) else None
        for ue, flow in run["flows"].items():
            rows.append(dict(rate_mbps=run["config"]["rate_mbps"], scheduler=run["config"]["scheduler"],
                             run=run["config"]["run"], ue=ue, five_qi=flow["five_qi"],
                             rb_share=float(run["tbs"][ue]["rb_symbols"]) / total if total else None,
                             goodput_mbps=float(flow["goodput_mbps"]), pdr=number(flow["pdr"]),
                             within_pdb=number(flow["within_pdb"]),
                             cell_goodput_mbps=sum(goodputs), jain=jain))
    return rows


def figure_sched(runs, args, plt):
    """Per-UE bars for the scheduling experiments: one panel per offered rate."""
    from matplotlib.ticker import FuncFormatter, LogLocator, NullFormatter
    metric = args.figure
    schedulers = [s for s in SCHEDULER_COLOURS if any(r["config"]["scheduler"] == s for r in runs)]
    rates = sorted({r["config"]["rate_mbps"] for r in runs}, key=float)
    ues = sorted({ue for r in runs for ue in r["flows"]})
    low_latency = {ue for r in runs for ue, f in r["flows"].items() if f["five_qi"] != "9"}
    runs_by = group_by(runs, "rate_mbps", "scheduler")
    samples = defaultdict(list)
    for row in per_ue(runs):
        samples[(row["rate_mbps"], row["scheduler"], row["ue"])].append(row)
    fig, axes = plt.subplots(1, len(rates), figsize=(5.2 * len(rates), 4), layout="constrained",
                             squeeze=False, sharey=(metric == "rb-share"))
    rows = []
    for ax, rate in zip(axes[0], rates):
        values = {}
        for scheduler in schedulers:
            for ue in ues:
                s = samples[(rate, scheduler, ue)]
                if not s:
                    continue
                cells = {x["run"]: (x["cell_goodput_mbps"], x["jain"]) for x in s}
                pooled = defaultdict(int)
                for run in runs_by[(rate, scheduler)]:
                    for delay, count in run["delays"][ue].items():
                        pooled[delay] += count
                row = dict(rate_mbps=rate, scheduler=scheduler, ue=ue, low_latency=ue in low_latency,
                           runs=len(s), rb_share=statistics.mean(x["rb_share"] for x in s),
                           goodput_mbps=statistics.mean(x["goodput_mbps"] for x in s),
                           pdr=statistics.mean(x["pdr"] for x in s if x["pdr"] is not None),
                           within_pdb=statistics.mean(x["within_pdb"] for x in s),
                           mean_delay_ms=(sum(d * c for d, c in pooled.items()) / sum(pooled.values())
                                          if pooled else None),
                           p95_delay_ms=weighted_quantile(pooled, 0.95),
                           cell_goodput_mbps=statistics.mean(c for c, _ in cells.values()),
                           jain=statistics.mean(j for _, j in cells.values() if j is not None))
                rows.append(row)
                key = {"rb-share": "rb_share", "user-goodput": "goodput_mbps",
                       "user-delay": "mean_delay_ms"}[metric]
                values[(ue, scheduler)] = (row[key], None, None)
        grouped_bars(ax, ues, schedulers, values, SCHEDULER_COLOURS, SCHEDULER_NAMES)
        ax.set_xticklabels([f"UE {ue}\nlow latency" if ue in low_latency else f"UE {ue}" for ue in ues])
        ax.set_title(f"{float(rate):g} Mbit/s per UE")
        style_axes(ax)
        if metric == "user-goodput":
            ax.axhline(float(rate), color=TEXT, linewidth=1, linestyle=(0, (4, 3)), label="Offered load")
        delays = [v[0] for v in values.values() if v[0]]
        if metric == "user-delay" and delays and max(delays) > 20 * min(delays):
            # Delays that span several orders of magnitude: log axis.
            ax.set_yscale("log")
            ax.yaxis.set_major_locator(LogLocator(subs=(1, 2, 5)))
            ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:g}"))
            ax.yaxis.set_minor_formatter(NullFormatter())
    label = {"rb-share": "Share of the RB x symbols used",
             "user-goodput": "Goodput (Mbit/s)",
             "user-delay": "Mean delay (ms)"}[metric]
    axes[0][0].set_ylabel(label)
    handles, labels = axes[0][-1].get_legend_handles_labels()
    fig.legend(handles, labels, title="Scheduler", loc="outside right center", frameon=False, fontsize=8)
    return fig, rows


FIGURES = {"frame-delay": figure_frame_delay, "frame-goodput": figure_frame_goodput,
           "harq-bler": figure_harq_bler, "goodput-sinr": figure_goodput_sinr,
           "rb-share": figure_sched, "user-goodput": figure_sched, "user-delay": figure_sched}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path, help="Directory of one experiment group")
    parser.add_argument("--figure", choices=FIGURES, required=True)
    parser.add_argument("--output", type=Path, required=True, help="Image file (.png or .pdf)")
    parser.add_argument("--payload", type=int, default=50, help="frame-delay: packet size to plot")
    parser.add_argument("--series", default="harq", help="goodput-sinr: configuration field(s) of the curves")
    parser.add_argument("--bin", type=float, help="SINR bin width in dB (default 0.5 for harq-bler, 1 otherwise)")
    parser.add_argument("--floor", type=float, default=1e-3, help="harq-bler: lowest BLER on the axis")
    args = parser.parse_args()
    if args.bin is None:
        args.bin = 0.5 if args.figure == "harq-bler" else 1.0
    try:
        import matplotlib
    except ImportError:
        parser.error("Plotting requires the matplotlib package (pip install matplotlib)")
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    plt.rcParams.update({"font.size": 9, "axes.titlesize": 10})
    fig, rows = FIGURES[args.figure](load(args.results), args, plt)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(args.output, dpi=180)
    write(args.output.with_suffix(".csv"), rows)
    print(f"Wrote {args.output} and {args.output.with_suffix('.csv')}")


if __name__ == "__main__":
    main()

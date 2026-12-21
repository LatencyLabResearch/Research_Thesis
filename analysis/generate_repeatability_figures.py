from pathlib import Path
import statistics

import matplotlib

matplotlib.use("Agg")

import matplotlib.pyplot as plt
from matplotlib.lines import Line2D
import pandas as pd
import numpy as np


# =============================================
# 1. Configuration
# =============================================

ANALYSIS = Path(__file__).resolve().parent

FIGURES = ANALYSIS.parent / "figures"

FIGURES.mkdir(parents=True, exist_ok=True)

performance = pd.read_csv(
    ANALYSIS / "trial_performance.csv"
)

ml = pd.read_csv(
    ANALYSIS / "trial_ml.csv"
)

assert len(performance) == 27
assert len(ml) == 9

SYSTEMS = [
    "system-a",
    "system-b",
    "system-c"
]

SYSTEM_LABELS = [
    "System A",
    "System B",
    "System C"
]

EXPERIMENTS = [
    "Exp-19",
    "Exp-20",
    "Exp-21"
]

PATTERNS = [
    "Steady",
    "Peak",
    "Burst"
]

COLORS = {
    "system-a": "#3973AC",
    "system-b": "#D99032",
    "system-c": "#31856B"
}

ML_COLOR = "#31856B"

plt.rcParams.update({
    "font.family": "serif",
    "font.serif": [
        "DejaVu Serif",
        "Times New Roman"
    ],
    "font.size": 11,
    "axes.labelsize": 11,
    "axes.titlesize": 12,
    "axes.spines.top": False,
    "axes.spines.right": False,
    "xtick.labelsize": 10,
    "ytick.labelsize": 10,
    "pdf.fonttype": 42,
    "savefig.dpi": 300,
    "figure.facecolor": "white"
})


# =============================================
# 2. Reusable visualization functions
# =============================================

def save_figure(fig, filename):

    for extension in ["png", "pdf"]:

        path = FIGURES / f"{filename}.{extension}"

        fig.savefig(
            path,
            dpi=300,
            bbox_inches="tight",
            facecolor="white"
        )

        print(f"Saved: {path.name}")

    plt.close(fig)


def draw_trials(
    ax,
    position,
    values,
    color,
    show_sd=True
):

    values = pd.Series(values).dropna().astype(float)

    if values.empty:
        ax.text(
            position,
            0,
            "N/A",
            ha="center"
        )
        return

    numbers = values.tolist()

    mean = statistics.mean(numbers)

    sd = (
        statistics.stdev(numbers)
        if len(numbers) > 1
        else 0
    )

    offsets = np.linspace(
        -0.13,
        0.13,
        len(numbers)
    )

    # Individual experimental trials
    ax.scatter(
        position + offsets,
        numbers,
        color=color,
        s=38,
        alpha=0.65,
        edgecolors="white",
        linewidths=0.5,
        zorder=3
    )

    # Trial mean
    ax.errorbar(
        position,
        mean,
        yerr=sd if show_sd else None,
        fmt="D",
        color=color,
        markeredgecolor="black",
        markeredgewidth=0.6,
        markersize=7,
        capsize=6,
        elinewidth=1.7,
        zorder=4
    )


def style_axis(ax):

    ax.grid(
        axis="y",
        alpha=0.22,
        linestyle="--"
    )

    ax.set_axisbelow(True)


def add_legend(fig, show_sd=True):

    handles = [

        Line2D(
            [0], [0],
            marker="o",
            linestyle="none",
            color="#777777",
            markersize=6,
            label="Individual trial"
        ),

        Line2D(
            [0], [0],
            marker="D",
            linestyle="none",
            color="#555555",
            markersize=7,
            label=(
                "Mean (whiskers: +/- 1 SD)"
                if show_sd
                else "Trial mean"
            )
        )
    ]

    fig.legend(
        handles=handles,
        loc="lower center",
        bbox_to_anchor=(0.5, 0.01),
        ncol=2,
        frameon=False,
        fontsize=10
    )


# =============================================
# 3. System performance comparison
# =============================================

def performance_figure(
    metric,
    ylabel,
    filename,
    show_sd=True
):

    fig, axes = plt.subplots(
        1,
        3,
        figsize=(11.5, 4.1)
    )

    for ax, experiment, pattern in zip(
        axes,
        EXPERIMENTS,
        PATTERNS
    ):

        subset = performance[
            performance["Experiment"] == experiment
        ]

        for position, system in enumerate(SYSTEMS):

            values = subset[
                subset["System"] == system
            ][metric]

            draw_trials(
                ax,
                position,
                values,
                COLORS[system],
                show_sd
            )

        ax.set_title(
            f"{experiment}\n{pattern}"
        )

        ax.set_xticks(
            range(len(SYSTEMS)),
            SYSTEM_LABELS
        )

        ax.set_ylabel(ylabel)
        ax.set_xlim(-0.5, 2.5)
        ax.set_ylim(bottom=0)

        style_axis(ax)

    add_legend(fig, show_sd)

    fig.tight_layout(
        rect=(0, 0.12, 1, 1)
    )

    save_figure(fig, filename)


# Figure 1: Mean request latency

performance_figure(
    "AvgLatency_ms",
    "Average latency (ms)",
    "repeatability_average_latency"
)


# Figure 2: P95 request latency

performance_figure(
    "P95Latency_ms",
    "P95 latency (ms)",
    "repeatability_p95_latency"
)


# Figure 3: Throughput

performance_figure(
    "Throughput_req_s",
    "Throughput (requests/s)",
    "repeatability_throughput"
)


# Figure 4: HTTP failure rate

performance_figure(
    "ErrorRate_pct",
    "HTTP failure rate (%)",
    "repeatability_http_failure_rate",
    show_sd=False
)


# =============================================
# 4. System C ML comparison
# =============================================

def draw_ml_metric(
    ax,
    metric,
    ylabel,
    zero_line=False
):

    for position, experiment in enumerate(
        EXPERIMENTS
    ):

        values = ml[
            ml["Experiment"] == experiment
        ][metric]

        draw_trials(
            ax,
            position,
            values,
            ML_COLOR,
            show_sd=True
        )

    ax.set_xticks(
        range(3),
        [
            "Exp-19\nSteady",
            "Exp-20\nPeak",
            "Exp-21\nBurst"
        ]
    )

    ax.set_ylabel(ylabel)

    if zero_line:

        ax.axhline(
            0,
            color="#555555",
            linewidth=1,
            linestyle="--"
        )

    else:

        ax.set_ylim(bottom=0)

    style_axis(ax)


# Figure 5: MAE and RMSE

fig, axes = plt.subplots(
    1,
    2,
    figsize=(9.5, 4.4),
    sharey=False
)

draw_ml_metric(
    axes[0],
    "MAE_ms",
    "MAE (ms)"
)

draw_ml_metric(
    axes[1],
    "RMSE_ms",
    "RMSE (ms)"
)

upper = max(ax.get_ylim()[1] for ax in axes)
for ax in axes:
    ax.set_ylim(0, upper)

axes[0].set_title("(a) Mean absolute error")
axes[1].set_title("(b) Root mean squared error")

add_legend(fig)

fig.tight_layout(
    rect=(0, 0.12, 1, 1)
)

save_figure(
    fig,
    "repeatability_ml_prediction_errors"
)


# Figure 6: R-squared

fig, ax = plt.subplots(
    figsize=(7.3, 4.5)
)

draw_ml_metric(
    ax,
    "R2",
    "Coefficient of determination (R²)",
    zero_line=True
)

add_legend(fig)

fig.tight_layout(
    rect=(0, 0.12, 1, 1)
)

save_figure(
    fig,
    "repeatability_ml_r2"
)


# Figure 7: Prediction availability

fig, ax = plt.subplots(
    figsize=(7.3, 4.5)
)

draw_ml_metric(
    ax,
    "PredictionAvailability_pct",
    "Prediction availability (%)"
)

ax.set_ylim(0, 105)

add_legend(fig)

fig.tight_layout(
    rect=(0, 0.12, 1, 1)
)

save_figure(
    fig,
    "repeatability_prediction_availability"
)


# =============================================
# 5. Runtime inference overhead
# =============================================

# Figure 8: P95 inference and pre-routing time

fig, axes = plt.subplots(
    1,
    2,
    figsize=(9.5, 4.5),
    sharey=False
)

draw_ml_metric(
    axes[0],
    "InferenceP95_ms",
    "P95 inference time (ms)"
)

draw_ml_metric(
    axes[1],
    "PreRouteP95_ms",
    "P95 pre-routing time (ms)"
)

axes[0].set_title(
    "(a) Valid model predictions"
)

axes[1].set_title(
    "(b) All recorded gateway requests"
)

add_legend(fig)

fig.tight_layout(
    rect=(0, 0.12, 1, 1)
)

save_figure(
    fig,
    "repeatability_inference_overhead"
)


# =============================================
# 6. Completion report
# =============================================

print("\n========== VISUALIZATION COMPLETE ==========")

print("Performance trials:", len(performance))

print("ML evaluation trials:", len(ml))

print("Expected PNG figures: 8")
print("Expected PDF figures: 8")

print("Figure directory:", FIGURES)
import csv
import statistics
from pathlib import Path
from collections import defaultdict


ROOT = Path(__file__).resolve().parent


def read_csv(name):

    with (ROOT / name).open(
        encoding="utf-8-sig",
        newline=""
    ) as file:

        return list(csv.DictReader(file))


def write_csv(name, rows):

    if not rows:
        return

    with (ROOT / name).open(
        "w",
        encoding="utf-8-sig",
        newline=""
    ) as file:

        writer = csv.DictWriter(
            file,
            fieldnames=list(rows[0].keys())
        )

        writer.writeheader()
        writer.writerows(rows)

    print(f"Saved {name}: {len(rows)} records")


def calculate(values, calculate_cv=False):

    values = [
        float(x)
        for x in values
        if x is not None and str(x).strip() != ""
    ]

    if not values:
        return {
            "N": 0,
            "Mean": None,
            "SD": None,
            "Min": None,
            "Max": None,
            "CV_pct": None,
        }

    mean = statistics.mean(values)

    sd = (
        statistics.stdev(values)
        if len(values) > 1
        else None
    )

    cv = None

    if (
        calculate_cv
        and mean > 0
        and sd is not None
    ):
        cv = 100 * sd / mean

    return {
        "N": len(values),
        "Mean": mean,
        "SD": sd,
        "Min": min(values),
        "Max": max(values),
        "CV_pct": cv,
    }


performance = read_csv("trial_performance.csv")
ml = read_csv("trial_ml.csv")

assert len(performance) == 27
assert len(ml) == 9

performance_groups = defaultdict(list)
ml_groups = defaultdict(list)

for row in performance:

    key = (
        row["System"],
        row["Experiment"],
        row["Pattern"],
    )

    performance_groups[key].append(row)

for row in ml:

    key = (
        row["Experiment"],
        row["Pattern"],
    )

    ml_groups[key].append(row)


# -----------------------------------------
# 1. System performance statistics
# -----------------------------------------

performance_metrics = [
    "TotalRequests",
    "Throughput_req_s",
    "AvgLatency_ms",
    "MedianLatency_ms",
    "P90Latency_ms",
    "P95Latency_ms",
    "MaxLatency_ms",
    "ErrorRate_pct",
    "FailedRequests",
]

performance_statistics = []
performance_summary = []
mean_lookup = {}

for key, rows in sorted(performance_groups.items()):

    system, experiment, pattern = key

    assert len(rows) == 3

    summary_row = {
        "System": system,
        "Experiment": experiment,
        "Pattern": pattern,
        "Trials": len(rows),
    }

    for name in performance_metrics:

        result = calculate(
            [row.get(name) for row in rows],
            calculate_cv=(
                name not in [
                    "ErrorRate_pct",
                    "FailedRequests",
                ]
            )
        )

        performance_statistics.append({
            "System": system,
            "Experiment": experiment,
            "Pattern": pattern,
            "Metric": name,
            **result,
        })

        summary_row[f"{name}_Mean"] = result["Mean"]
        summary_row[f"{name}_SD"] = result["SD"]

        mean_lookup[
            (system, experiment, name)
        ] = result["Mean"]

    passed = sum(
        row["AllThresholdsPassed"].lower() == "true"
        for row in rows
    )

    summary_row["ThresholdPassCount"] = passed

    summary_row["ThresholdPassRate_pct"] = (
        100 * passed / len(rows)
    )

    performance_summary.append(summary_row)


# -----------------------------------------
# 2. System C versus baseline comparison
# -----------------------------------------

comparison_rows = []

for experiment in [
    "Exp-19",
    "Exp-20",
    "Exp-21",
]:

    for baseline in [
        "system-a",
        "system-b",
    ]:

        for name in [
            "AvgLatency_ms",
            "P95Latency_ms",
            "Throughput_req_s",
            "ErrorRate_pct",
        ]:

            baseline_value = mean_lookup[
                (baseline, experiment, name)
            ]

            c_value = mean_lookup[
                ("system-c", experiment, name)
            ]

            improvement = None

            if baseline_value != 0:

                if name == "Throughput_req_s":

                    improvement = (
                        (c_value - baseline_value)
                        / baseline_value * 100
                    )

                else:

                    improvement = (
                        (baseline_value - c_value)
                        / baseline_value * 100
                    )

            error_difference_pp = None

            if name == "ErrorRate_pct":

                error_difference_pp = (
                    baseline_value - c_value
                )

            comparison_rows.append({
                "Experiment": experiment,
                "Baseline": baseline,
                "Metric": name,
                "BaselineMean": baseline_value,
                "SystemCMean": c_value,
                "Improvement_pct": improvement,
                "ErrorReduction_pp": error_difference_pp,
            })


# -----------------------------------------
# 3. ML repeatability statistics
# -----------------------------------------

ml_metrics = [
    "MAE_ms",
    "RMSE_ms",
    "R2",
    "PredictionAvailability_pct",
    "PredictionMatchingCoverage_pct",
    "MatchedBackendCoverage_pct",
    "Underprediction_pct",
    "Overprediction_pct",
    "InferenceMean_ms",
    "InferenceP95_ms",
    "RPCMean_ms",
    "RPCP95_ms",
    "PreRouteMean_ms",
    "PreRouteP95_ms",
]

ml_statistics = []

for key, rows in sorted(ml_groups.items()):

    experiment, pattern = key

    assert len(rows) == 3

    for name in ml_metrics:

        result = calculate(
            [row.get(name) for row in rows],
            calculate_cv=name.endswith("_ms")
        )

        ml_statistics.append({
            "Experiment": experiment,
            "Pattern": pattern,
            "Metric": name,
            **result,
        })


# -----------------------------------------
# 4. Save results
# -----------------------------------------

write_csv(
    "performance_statistics.csv",
    performance_statistics
)

write_csv(
    "performance_summary.csv",
    performance_summary
)

write_csv(
    "system_c_baseline_comparison.csv",
    comparison_rows
)

write_csv(
    "ml_repeatability_statistics.csv",
    ml_statistics
)

print("\n========== STATISTICAL ANALYSIS COMPLETE ==========")
print("Performance groups:", len(performance_groups))
print("ML experiment groups:", len(ml_groups))
print("Results directory:", ROOT)
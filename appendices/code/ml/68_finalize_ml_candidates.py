
import gc
import hashlib
import json
import time
from pathlib import Path

import joblib
import numpy as np
import pandas as pd

from request_training_data_loader import (
    iter_training_batches,
)

from request_ml_training_config import (
    TARGET_COLUMN,
    SAMPLING_SEED,
)


# ==========================================================
# 1. CONFIGURATION
# ==========================================================

ML_ROOT = Path(__file__).resolve().parents[1]

OPT_ROOT = (
    ML_ROOT / "reports" / "ml"
    / "request_level_optimization"
)

INPUT_ROOT = (
    OPT_ROOT / "tuned_training_size_confirmation"
)

OUTPUT_ROOT = OPT_ROOT / "finalization"

OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)

THRESHOLDS = {
    "mae": 1.0,
    "rmse": 3.0,
    "high_latency_mae": 3.0,
}

WARMUP = 10
REPEATS = 100
BENCHMARK_ROWS = 200

BATCH_SIZES = [1, 3, 5]

# No deployment latency budget has been approved.
# Benchmark results are therefore descriptive.
MAX_P95_MS = None


# ==========================================================
# 2. HELPERS
# ==========================================================

def require(condition, message):

    if not condition:
        raise RuntimeError(message)


def sha256_file(path):

    digest = hashlib.sha256()

    with path.open("rb") as file:

        for chunk in iter(
            lambda: file.read(1024 * 1024),
            b"",
        ):
            digest.update(chunk)

    return digest.hexdigest()


def read_json(path):

    return json.loads(
        path.read_text(encoding="utf-8")
    )


def save_json(path, value):

    temporary = path.with_suffix(".json.tmp")

    temporary.write_text(
        json.dumps(
            value,
            indent=4,
            allow_nan=False,
        ),
        encoding="utf-8",
    )

    temporary.replace(path)


def save_csv(name, records):

    path = OUTPUT_ROOT / name

    temporary = path.with_suffix(".csv.tmp")

    pd.DataFrame(records).to_csv(
        temporary,
        index=False,
    )

    temporary.replace(path)

    print("Saved:", name)


def as_bool(value):

    return str(value).lower() == "true"


def normalize(value):

    if isinstance(value, dict):

        return {
            str(k): normalize(v)
            for k, v in value.items()
        }

    if isinstance(value, (tuple, list)):

        return [normalize(v) for v in value]

    if isinstance(value, np.generic):

        return normalize(value.item())

    if isinstance(value, float):

        if not np.isfinite(value):
            return None

    return value


def candidate_id(row):

    return (
        f"{row['configuration']}__"
        f"{row['model_name']}__"
        f"{row['source_trial_id']}__"
        f"{int(row['training_rows'])}"
    )


# ==========================================================
# 3. VERIFY FILE 67 REPORTS
# ==========================================================

print("=" * 75)
print("ACCELERATED ML FINALIZATION")
print("=" * 75)

summary = read_json(
    INPUT_ROOT
    / "training_size_confirmation_summary.json"
)

require(
    summary["all_training_size_runs_complete"]
    is True,
    "File 67 is incomplete",
)

require(
    summary["completed_total_results"] == 42,
    "Expected 42 results",
)

require(
    summary["completed_new_training_runs"] == 30,
    "Expected 30 new training runs",
)

require(
    summary["test_data_used"] is False,
    "Unexpected test data usage",
)

require(
    summary["screening_thresholds_pct"]
    == THRESHOLDS,
    "Screening thresholds changed",
)

results = pd.read_csv(
    INPUT_ROOT / "training_size_results.csv"
)

subgroups = pd.read_csv(
    INPUT_ROOT
    / "training_size_subgroup_results.csv"
)

missing = pd.read_csv(
    INPUT_ROOT / "missing_runs.csv"
)

require(len(results) == 42, "Invalid result count")
require(len(subgroups) == 34, "Invalid subgroup count")
require(missing.empty, "Missing experiments")

require(
    results["model_load_verified"]
    .map(as_bool).all(),
    "Unverified models found",
)

require(
    not results["test_data_used"]
    .map(as_bool).any(),
    "Test data usage detected",
)

results["candidate_id"] = results.apply(
    candidate_id,
    axis=1,
)

require(
    results["candidate_id"].is_unique,
    "Duplicate candidate identities",
)

require(
    np.isfinite(
        results[
            ["mae", "rmse", "r2", "high_latency_mae"]
        ].to_numpy(dtype=float)
    ).all(),
    "Invalid metrics",
)

require(
    (results["training_rows"]
     == results["full_training_rows"]).sum() == 12,
    "Expected 12 full-data results",
)

eligible = results[
    results["own_reference_eligible"].map(as_bool)
].copy()

rank_columns = [
    "mae",
    "rmse",
    "high_latency_mae",
    "feature_count",
    "training_rows",
]

best_by_algorithm = (
    eligible.sort_values(rank_columns)
    .groupby(
        ["configuration", "model_name"],
        sort=False,
    )
    .head(1)
    .copy()
)

require(
    len(best_by_algorithm) == 12,
    "Expected 12 algorithm winners",
)

best_by_configuration = (
    best_by_algorithm.sort_values(rank_columns)
    .groupby("configuration", sort=False)
    .head(1)
    .copy()
)

require(
    len(best_by_configuration) == 6,
    "Expected six configuration winners",
)

save_csv(
    "training_size_comparison.csv",
    results,
)

save_csv(
    "best_by_algorithm.csv",
    best_by_algorithm,
)

save_csv(
    "best_by_configuration.csv",
    best_by_configuration,
)


# ==========================================================
# 4. UPDATED COMBINED MODEL SCREENING
# ==========================================================

comparison_records = []
combined_records = []

combined = results[
    results["system"] == "combined_ab"
]

require(
    len(combined) == 17,
    "Expected 17 combined candidates",
)

for _, candidate in combined.iterrows():

    current_subgroups = subgroups[
        (
            subgroups["configuration"]
            == candidate["configuration"]
        )
        & (
            subgroups["model_name"]
            == candidate["model_name"]
        )
        & (
            subgroups["source_trial_id"]
            == candidate["source_trial_id"]
        )
        & (
            subgroups["training_rows"]
            == candidate["training_rows"]
        )
    ]

    require(
        len(current_subgroups) == 2,
        "Missing subgroup results",
    )

    require(
        set(current_subgroups["evaluation_system"])
        == {"system_a", "system_b"},
        "Incorrect subgroup systems",
    )

    require(
        int(current_subgroups["evaluation_rows"].sum())
        == int(candidate["evaluation_rows"]),
        "Combined row count mismatch",
    )

    pooled_mae = np.average(
        current_subgroups["mae"],
        weights=current_subgroups["evaluation_rows"],
    )

    require(
        np.isclose(
            pooled_mae,
            candidate["mae"],
            atol=1e-4,
            rtol=1e-8,
        ),
        "Combined MAE mismatch",
    )

    screen_results = {}

    for reference_type in [
        "same_algorithm",
        "best_separate_algorithm",
    ]:

        violations = []

        for _, subgroup in current_subgroups.iterrows():

            pool = (
                best_by_algorithm
                if reference_type == "same_algorithm"
                else best_by_configuration
            )

            reference = pool[
                (
                    pool["system"]
                    == subgroup["evaluation_system"]
                )
                & (
                    pool["method"]
                    == candidate["method"]
                )
            ]

            if reference_type == "same_algorithm":

                reference = reference[
                    reference["model_name"]
                    == candidate["model_name"]
                ]

            require(
                len(reference) == 1,
                "Separate reference missing",
            )

            reference = reference.iloc[0]

            require(
                int(reference["evaluation_rows"])
                == int(subgroup["evaluation_rows"]),
                "Different validation row counts",
            )

            record = {
                "candidate_id":
                    candidate["candidate_id"],

                "configuration":
                    candidate["configuration"],

                "model_name":
                    candidate["model_name"],

                "training_rows":
                    int(candidate["training_rows"]),

                "evaluation_system":
                    subgroup["evaluation_system"],

                "reference_type":
                    reference_type,

                "reference_candidate_id":
                    reference["candidate_id"],
            }

            subgroup_violations = []

            for metric, threshold in THRESHOLDS.items():

                baseline = float(reference[metric])
                actual = float(subgroup[metric])

                require(
                    np.isfinite(baseline)
                    and np.isfinite(actual)
                    and baseline > 0,
                    "Invalid comparison metric",
                )

                change = (
                    (actual - baseline)
                    / baseline * 100
                )

                record[f"combined_{metric}"] = actual

                record[f"separate_{metric}"] = baseline

                record[f"{metric}_change_pct"] = change

                subgroup_violations.append(
                    max(0.0, change - threshold)
                )

            record["screen_passed"] = (
                max(subgroup_violations) <= 1e-9
            )

            violations.extend(subgroup_violations)

            comparison_records.append(record)

        screen_results[
            f"{reference_type}_passed"
        ] = max(violations) <= 1e-9

        screen_results[
            f"{reference_type}_violation"
        ] = max(violations)

    record = candidate.to_dict()

    record.update(screen_results)

    combined_records.append(record)

combined_analysis = pd.DataFrame(
    combined_records
)

save_csv(
    "combined_vs_separate.csv",
    comparison_records,
)

save_csv(
    "combined_subgroup_analysis.csv",
    combined_analysis,
)


# ==========================================================
# 5. SHORTLIST MODELS
# ==========================================================

shortlist = best_by_algorithm.copy()

# Preserve subgroup-balanced alternatives if they
# differ from the lowest-MAE candidate.

for _, group in combined_analysis.groupby(
    ["configuration", "model_name"]
):

    group = group[
        group["own_reference_eligible"].map(as_bool)
    ]

    if group.empty:
        continue

    balanced = group.sort_values([
        "best_separate_algorithm_violation",
        "same_algorithm_violation",
        "mae",
    ]).head(1)

    shortlist = pd.concat(
        [
            shortlist,
            results[
                results["candidate_id"].isin(
                    balanced["candidate_id"]
                )
            ],
        ],
        ignore_index=True,
    )

shortlist = shortlist.drop_duplicates(
    "candidate_id"
)

print("Shortlisted models:", len(shortlist))


# ==========================================================
# 6. LOAD SMALL VALIDATION SAMPLE
# ==========================================================

def get_benchmark_sample(row, features):

    frames = []
    remaining = BENCHMARK_ROWS

    for batch in iter_training_batches(
        row["system"],
        row["method"],
        "validation",
        features,
    ):

        if isinstance(batch, pd.DataFrame):

            frame = batch

        else:

            frame = batch.to_pandas()

        frame = frame[features].head(remaining)

        frames.append(frame.copy())

        remaining -= len(frame)

        if remaining <= 0:
            break

    require(
        bool(frames),
        "Validation sample is empty",
    )

    sample = pd.concat(
        frames,
        ignore_index=True,
    )

    require(
        len(sample) >= max(BATCH_SIZES),
        "Insufficient benchmark rows",
    )

    return sample


# ==========================================================
# 7. VERIFY AND BENCHMARK IN ONE MODEL LOAD
# ==========================================================

verification_records = []
benchmark_records = []

rng = np.random.default_rng(SAMPLING_SEED)

for _, row in shortlist.iterrows():

    print()
    print("=" * 75)
    print("Processing:", row["candidate_id"])

    path = ML_ROOT / row["model_relative_path"]

    require(
        path.is_file(),
        f"Missing model: {path}",
    )

    require(
        sha256_file(path) == row["model_sha256"],
        "Model checksum mismatch",
    )

    features = json.loads(row["features"])

    require(
        TARGET_COLUMN not in features,
        "Target leakage",
    )

    require(
        len(features) == int(row["feature_count"]),
        "Feature count mismatch",
    )

    pipeline = joblib.load(path)

    require(
        list(pipeline.feature_names_in_) == features,
        "Feature order mismatch",
    )

    estimator = pipeline.steps[-1][1]

    expected_class = {
        "random_forest": "RandomForestRegressor",
        "xgboost": "XGBRegressor",
    }[row["model_name"]]

    require(
        estimator.__class__.__name__
        == expected_class,
        "Estimator mismatch",
    )

    require(
        normalize(estimator.get_params())
        == normalize(json.loads(row["hyperparameters"])),
        "Hyperparameter mismatch",
    )

    sample = get_benchmark_sample(
        row,
        features,
    )

    predictions = np.asarray(
        pipeline.predict(sample.head(5)),
        dtype=float,
    )

    require(
        len(predictions) == 5
        and np.isfinite(predictions).all(),
        "Prediction verification failed",
    )

    verification_records.append({
        "candidate_id": row["candidate_id"],
        "model_sha256": row["model_sha256"],
        "checksum_verified": True,
        "feature_order_verified": True,
        "hyperparameters_verified": True,
        "prediction_verified": True,
        "full_validation_repeated": False,
        "runtime_feature_availability_verified": False,
        "model_size_mb":
            path.stat().st_size / 1024**2,
    })

    for batch_size in BATCH_SIZES:

        batches = []

        for _ in range(REPEATS):

            indices = rng.integers(
                0,
                len(sample),
                size=batch_size,
            )

            batches.append(
                sample.iloc[indices].copy()
            )

        for _ in range(WARMUP):

            pipeline.predict(batches[0])

        times = []

        for batch in batches:

            start = time.perf_counter_ns()

            prediction = pipeline.predict(batch)

            elapsed = (
                time.perf_counter_ns() - start
            ) / 1e6

            times.append(elapsed)

            require(
                np.isfinite(prediction).all(),
                "Invalid benchmark prediction",
            )

        record = {
            "candidate_id": row["candidate_id"],
            "configuration": row["configuration"],
            "model_name": row["model_name"],
            "training_rows": int(row["training_rows"]),
            "candidate_batch_size": batch_size,
            "repetitions": REPEATS,
            "mean_ms": float(np.mean(times)),
            "median_ms": float(np.median(times)),
            "p95_ms": float(np.percentile(times, 95)),
            "p99_ms": float(np.percentile(times, 99)),
            "max_ms": float(np.max(times)),
        }

        benchmark_records.append(record)

        print(
            "Batch:", batch_size,
            "| P95:", round(record["p95_ms"], 4),
            "ms",
        )

    del pipeline
    del estimator
    del sample

    gc.collect()

    save_csv(
        "candidate_verification.csv",
        verification_records,
    )

    save_csv(
        "inference_benchmark.csv",
        benchmark_records,
    )


# ==========================================================
# 8. FINAL OFFLINE CANDIDATE SELECTION
# ==========================================================

benchmarks = pd.DataFrame(benchmark_records)

verification = pd.DataFrame(verification_records)

selected = []
rankings = []

for _, row in shortlist.iterrows():

    record = row.to_dict()

    # System A uses three instances.
    # System B / combined models support up to five.

    batch_size = (
        3 if row["system"] == "system_a"
        else 5
    )

    benchmark = benchmarks[
        (
            benchmarks["candidate_id"]
            == row["candidate_id"]
        )
        & (
            benchmarks["candidate_batch_size"]
            == batch_size
        )
    ].iloc[0]

    record["routing_batch_p95_ms"] = float(
        benchmark["p95_ms"]
    )

    record["latency_budget_passed"] = (
        None
        if MAX_P95_MS is None
        else record["routing_batch_p95_ms"]
        <= MAX_P95_MS
    )

    record["model_size_mb"] = float(
        verification[
            verification["candidate_id"]
            == row["candidate_id"]
        ].iloc[0]["model_size_mb"]
    )

    if row["system"] == "combined_ab":

        comparison = combined_analysis[
            combined_analysis["candidate_id"]
            == row["candidate_id"]
        ].iloc[0]

        record["combined_screen_passed"] = bool(
            comparison["same_algorithm_passed"]
            and comparison[
                "best_separate_algorithm_passed"
            ]
        )

        record["selection_status"] = (
            "offline_screen_passed"
            if record["combined_screen_passed"]
            else "experimental_only"
        )

    else:

        record["combined_screen_passed"] = None

        record["selection_status"] = (
            "offline_research_candidate"
        )

    record["deployment_validated"] = False

    rankings.append(record)

rankings = pd.DataFrame(rankings)

for configuration, group in rankings.groupby(
    "configuration"
):

    if MAX_P95_MS is not None:

        group = group[
            group["latency_budget_passed"].eq(True)
        ]

    require(
        not group.empty,
        f"No eligible candidate: {configuration}",
    )

    if configuration in {"CU", "CW"}:

        passed = group[
            group["combined_screen_passed"].eq(True)
        ]

        if not passed.empty:

            group = passed

    # Primary selection: validation MAE.
    # Inference time is a secondary criterion.
    winner = group.sort_values([
        "mae",
        "rmse",
        "routing_batch_p95_ms",
        "model_size_mb",
    ]).iloc[0]

    selected.append(winner.to_dict())

selected = pd.DataFrame(selected)

require(
    len(selected) == 6,
    "Expected six research finalists",
)

save_csv(
    "final_candidate_rankings.csv",
    rankings,
)

save_csv(
    "selected_final_candidates.csv",
    selected,
)

save_json(
    OUTPUT_ROOT / "finalization_summary.json",
    {
        "training_size_results_analyzed": 42,
        "algorithm_winners": 12,
        "combined_candidates_analyzed": 17,

        "combined_passing_same_algorithm_screen":
            int(combined_analysis[
                "same_algorithm_passed"
            ].sum()),

        "combined_passing_best_separate_screen":
            int(combined_analysis[
                "best_separate_algorithm_passed"
            ].sum()),

        "models_verified": len(verification_records),

        "models_benchmarked": len(shortlist),

        "selected_research_models": len(selected),

        "new_models_trained": 0,

        "full_validation_repeated": False,

        "test_data_used": False,

        "offline_selection_completed": True,

        "runtime_feature_availability_verified": False,

        "deployment_validated": False,

        "selection_sha256": sha256_file(
            OUTPUT_ROOT
            / "selected_final_candidates.csv"
        ),
    },
)

print()
print("=" * 75)
print("FINAL OFFLINE CANDIDATES SELECTED")
print("=" * 75)

print(
    selected[[
        "configuration",
        "model_name",
        "training_rows",
        "mae",
        "routing_batch_p95_ms",
        "selection_status",
    ]].to_string(index=False)
)

print("No new models trained.")
print("Test data was not used.")
print("Next: File 69.")


import argparse
import gc
import hashlib
import importlib.metadata
import json
import shutil
import sys
from pathlib import Path

import joblib
import numpy as np
import pandas as pd

from request_ml_utils_v2 import (
    evaluate_full_split,
)

from request_training_data_loader import (
    count_rows,
)


# ==========================================================
# 1. CONFIGURATION
# ==========================================================

ML_ROOT = Path(__file__).resolve().parents[1]

FINALIZATION_ROOT = (
    ML_ROOT
    / "reports"
    / "ml"
    / "request_level_optimization"
    / "finalization"
)

DELIVERY_ROOT = ML_ROOT / "final_ml_delivery"

MODEL_ROOT = DELIVERY_ROOT / "models"

REPORT_ROOT = DELIVERY_ROOT / "reports"

for directory in [
    DELIVERY_ROOT,
    MODEL_ROOT,
    REPORT_ROOT,
]:

    directory.mkdir(
        parents=True,
        exist_ok=True,
    )

parser = argparse.ArgumentParser()

parser.add_argument(
    "--allow-reused-test",
    action="store_true",
    help="Acknowledge earlier preliminary test usage",
)

args = parser.parse_args()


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


def normalize(value):

    if isinstance(value, dict):

        return {
            str(k): normalize(v)
            for k, v in value.items()
        }

    if isinstance(value, (list, tuple)):

        return [normalize(v) for v in value]

    if isinstance(value, np.generic):

        return normalize(value.item())

    if isinstance(value, float):

        if not np.isfinite(value):
            return None

    return value


def save_json(path, value):

    path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    temporary = path.with_suffix(".json.tmp")

    temporary.write_text(
        json.dumps(
            normalize(value),
            indent=4,
            allow_nan=False,
        ),
        encoding="utf-8",
    )

    temporary.replace(path)


def read_json(path):

    return json.loads(
        path.read_text(encoding="utf-8")
    )


def save_csv(path, records):

    temporary = path.with_suffix(".csv.tmp")

    pd.DataFrame(records).to_csv(
        temporary,
        index=False,
    )

    temporary.replace(path)


# ==========================================================
# 3. VERIFY AND FREEZE SELECTION
# ==========================================================

print("=" * 75)
print("FINAL EVALUATION AND PORTABLE MODEL EXPORT")
print("=" * 75)

require(
    args.allow_reused_test,
    "Existing test partitions were previously used "
    "in preliminary research. "
    "Use --allow-reused-test to acknowledge this.",
)

selection_path = (
    FINALIZATION_ROOT
    / "selected_final_candidates.csv"
)

summary = read_json(
    FINALIZATION_ROOT
    / "finalization_summary.json"
)

require(
    summary["offline_selection_completed"]
    is True,
    "File 68 is incomplete",
)

selection_hash = sha256_file(selection_path)

require(
    selection_hash == summary["selection_sha256"],
    "Selection changed after finalization",
)

selected = pd.read_csv(selection_path)

require(
    len(selected) == 6,
    "Expected six frozen candidates",
)

require(
    set(selected["configuration"])
    == {"AU", "AW", "BU", "BW", "CU", "CW"},
    "Incorrect configuration coverage",
)

freeze_path = DELIVERY_ROOT / "frozen_selection.json"

freeze = {
    "selection_sha256": selection_hash,

    "selection_based_on": "validation",

    "test_protocol": "previously_used_test_partitions",

    "independent_holdout": False,

    "models": normalize(
        selected.to_dict(orient="records")
    ),
}

if freeze_path.exists():

    previous = read_json(freeze_path)

    require(
        previous == freeze,
        "Frozen selection changed. "
        "Do not replace models after viewing test results.",
    )

else:

    save_json(freeze_path, freeze)

print("Six model identities frozen before testing.")


# ==========================================================
# 4. EVALUATE AND EXPORT
# ==========================================================

test_records = []
subgroup_records = []
registry = []

for _, row in selected.iterrows():

    print()
    print("=" * 75)
    print("Processing:", row["candidate_id"])

    source = ML_ROOT / row["model_relative_path"]

    require(
        source.is_file(),
        f"Source model missing: {source}",
    )

    require(
        sha256_file(source) == row["model_sha256"],
        "Source model checksum mismatch",
    )

    directory = (
        MODEL_ROOT
        / row["system"]
        / row["method"]
    )

    directory.mkdir(
        parents=True,
        exist_ok=True,
    )

    destination = directory / "model.joblib"

    metadata_path = directory / "metadata.json"

    features = json.loads(row["features"])

    if destination.exists():

        require(
            sha256_file(destination)
            == row["model_sha256"],
            "Exported model checksum mismatch",
        )

    else:

        temporary = directory / "model.joblib.tmp"

        shutil.copy2(source, temporary)

        require(
            sha256_file(temporary)
            == row["model_sha256"],
            "Model copy verification failed",
        )

        temporary.replace(destination)

    expected_test_rows = count_rows(
        row["system"],
        row["method"],
        "test",
    )

    identity = {
        "candidate_id": row["candidate_id"],
        "selection_sha256": selection_hash,
        "model_sha256": row["model_sha256"],
        "expected_test_rows": expected_test_rows,
        "test_protocol":
            "previously_used_test_partitions",
    }

    existing = None

    if metadata_path.exists():

        candidate_metadata = read_json(
            metadata_path
        )

        if (
            candidate_metadata.get("identity")
            == identity

            and candidate_metadata.get(
                "test_evaluation_completed"
            ) is True
        ):

            existing = candidate_metadata

    if existing is not None:

        print("Reusing completed test evaluation.")

        metadata = existing

    else:

        pipeline = joblib.load(destination)

        require(
            list(pipeline.feature_names_in_)
            == features,
            "Feature order mismatch",
        )

        print("Evaluating complete test partition...")

        overall = normalize(
            evaluate_full_split(
                pipeline,
                row["system"],
                row["method"],
                "test",
                features,
            )
        )

        require(
            int(overall["evaluation_rows"])
            == expected_test_rows,
            "Test row count mismatch",
        )

        for metric in ["mae", "rmse", "r2"]:

            require(
                overall[metric] is not None
                and np.isfinite(overall[metric]),
                f"Invalid test metric: {metric}",
            )

        subgroup_metrics = []

        if row["system"] == "combined_ab":

            for evaluation_system in [
                "system_a",
                "system_b",
            ]:

                metrics = normalize(
                    evaluate_full_split(
                        pipeline,
                        evaluation_system,
                        row["method"],
                        "test",
                        features,
                    )
                )

                require(
                    int(metrics["evaluation_rows"])
                    == count_rows(
                        evaluation_system,
                        row["method"],
                        "test",
                    ),
                    "Subgroup test count mismatch",
                )

                metrics["evaluation_system"] = (
                    evaluation_system
                )

                subgroup_metrics.append(metrics)

            weights = [
                item["evaluation_rows"]
                for item in subgroup_metrics
            ]

            pooled_mae = np.average(
                [
                    item["mae"]
                    for item in subgroup_metrics
                ],
                weights=weights,
            )

            pooled_rmse = np.sqrt(
                np.average(
                    [
                        item["rmse"] ** 2
                        for item in subgroup_metrics
                    ],
                    weights=weights,
                )
            )

            require(
                sum(weights) == expected_test_rows,
                "Combined test row count mismatch",
            )

            require(
                np.isclose(
                    pooled_mae,
                    overall["mae"],
                    atol=1e-4,
                    rtol=1e-8,
                ),
                "Combined test MAE mismatch",
            )

            require(
                np.isclose(
                    pooled_rmse,
                    overall["rmse"],
                    atol=1e-4,
                    rtol=1e-8,
                ),
                "Combined test RMSE mismatch",
            )

        metadata = {
            "identity": identity,

            "configuration": row["configuration"],

            "system": row["system"],

            "method": row["method"],

            "model_name": row["model_name"],

            "features": features,

            "feature_count": len(features),

            "training_rows": int(row["training_rows"]),

            "training_mode": row["training_mode"],

            "hyperparameters":
                json.loads(row["hyperparameters"]),

            "validation_metrics": {
                "mae": float(row["mae"]),
                "rmse": float(row["rmse"]),
                "r2": float(row["r2"]),
                "high_latency_mae":
                    float(row["high_latency_mae"]),
            },

            "routing_batch_p95_ms":
                float(row["routing_batch_p95_ms"]),

            "selection_status":
                row["selection_status"],

            "combined_screen_passed":
                normalize(row["combined_screen_passed"]),

            "model_sha256": row["model_sha256"],

            "test_metrics": overall,

            "test_subgroup_metrics": subgroup_metrics,

            "test_evaluation_completed": True,

            "independent_holdout": False,

            "runtime_feature_availability_verified":
                False,

            "deployment_validated": False,
        }

        save_json(
            metadata_path,
            metadata,
        )

        del pipeline
        gc.collect()

    test_record = {
        "configuration": row["configuration"],
        "candidate_id": row["candidate_id"],
        "model_name": row["model_name"],
        "training_rows": int(row["training_rows"]),
        "validation_mae": float(row["mae"]),
        "validation_rmse": float(row["rmse"]),
        "validation_r2": float(row["r2"]),
        "selection_status": row["selection_status"],
        "independent_holdout": False,
    }

    test_record.update({
        f"test_{key}": value

        for key, value
        in metadata["test_metrics"].items()
    })

    test_records.append(test_record)

    for subgroup in metadata[
        "test_subgroup_metrics"
    ]:

        subgroup_records.append({
            "configuration": row["configuration"],
            "candidate_id": row["candidate_id"],
            "model_name": row["model_name"],
            **subgroup,
        })

    registry.append({
        "configuration": row["configuration"],

        "model_relative_path":
            destination.relative_to(
                DELIVERY_ROOT
            ).as_posix(),

        "metadata_relative_path":
            metadata_path.relative_to(
                DELIVERY_ROOT
            ).as_posix(),

        "model_sha256": row["model_sha256"],

        "features": features,

        "selection_status":
            row["selection_status"],

        "deployment_validated": False,
    })

    save_csv(
        REPORT_ROOT / "final_test_results.csv",
        test_records,
    )

    save_csv(
        REPORT_ROOT / "final_subgroup_results.csv",
        subgroup_records,
    )

    save_json(
        DELIVERY_ROOT / "model_registry.json",
        registry,
    )

    print(
        "Test MAE:",
        metadata["test_metrics"]["mae"],
    )

    print(
        "Completed:",
        len(test_records),
        "/ 6",
    )


# ==========================================================
# 5. EXPORT RESEARCH REPORTS
# ==========================================================

for filename in [
    "selected_final_candidates.csv",
    "final_candidate_rankings.csv",
    "candidate_verification.csv",
    "inference_benchmark.csv",
    "combined_vs_separate.csv",
    "combined_subgroup_analysis.csv",
    "training_size_comparison.csv",
    "finalization_summary.json",
]:

    shutil.copy2(
        FINALIZATION_ROOT / filename,
        REPORT_ROOT / filename,
    )


# ==========================================================
# 6. EXPORT INFERENCE ENVIRONMENT
# ==========================================================

packages = [
    "numpy",
    "pandas",
    "scipy",
    "scikit-learn",
    "xgboost",
    "joblib",
    "threadpoolctl",
]

requirements = []

for package in packages:

    version = importlib.metadata.version(
        package
    )

    requirements.append(
        f"{package}=={version}"
    )

(
    DELIVERY_ROOT / "requirements-inference.txt"
).write_text(
    "\n".join(requirements) + "\n",
    encoding="utf-8",
)

save_json(
    DELIVERY_ROOT / "environment.json",
    {
        "python_version": sys.version,
        "packages": requirements,
    },
)


# ==========================================================
# 7. FINAL DELIVERY SUMMARY
# ==========================================================

require(
    len(test_records) == 6,
    "Incomplete final evaluation",
)

require(
    len(subgroup_records) == 4,
    "Incomplete combined subgroup evaluation",
)

save_json(
    DELIVERY_ROOT / "delivery_summary.json",
    {
        "exported_models": len(registry),

        "completed_test_evaluations":
            len(test_records),

        "combined_test_subgroup_results":
            len(subgroup_records),

        "new_models_trained": 0,

        "selection_frozen_before_test": True,

        "test_data_used": True,

        "independent_holdout": False,

        "offline_ml_delivery_completed": True,

        "runtime_feature_availability_verified":
            False,

        "deployment_validated": False,

        "selection_sha256": selection_hash,
    },
)

print()
print("=" * 75)
print("OFFLINE ML DELIVERY COMPLETED")
print("=" * 75)

print("Exported models:", len(registry))
print("Delivery folder:", DELIVERY_ROOT)
print("No new model training performed.")
print("Runtime deployment verification still required.")

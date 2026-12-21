"""Join real System C request predictions to backend CSV response_time_ms."""
import argparse
import collections
import csv
import json
import math
from pathlib import Path
import re


def finite(value):
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def metrics(pairs):
    if not pairs:
        return {"n": 0, "mae": None, "rmse": None, "r2": None,
                "underprediction_rate": None, "overprediction_rate": None}
    errors = [pred - actual for pred, actual in pairs]
    mean_actual = sum(actual for _, actual in pairs) / len(pairs)
    total = sum((actual - mean_actual) ** 2 for _, actual in pairs)
    residual = sum(error ** 2 for error in errors)
    return {
        "n": len(pairs),
        "mae": sum(abs(error) for error in errors) / len(errors),
        "rmse": math.sqrt(residual / len(errors)),
        "r2": 1 - residual / total if len(pairs) > 1 and total > 0 else None,
        "underprediction_rate": sum(error < 0 for error in errors) / len(errors),
        "overprediction_rate": sum(error > 0 for error in errors) / len(errors),
    }


def grouped(pairs, field):
    result = collections.defaultdict(list)
    for row, pair in pairs:
        result[str(row.get(field) or "unknown")].append(pair)
    return {key: metrics(value) for key, value in sorted(result.items())}


def evaluate(decision_path, csv_paths, target):
    predictions = []
    duplicate_prediction_ids = collections.Counter()
    with decision_path.open(encoding="utf-8-sig") as stream:
        for line in stream:
            if not line.strip():
                continue
            row = json.loads(line)
            if row.get("source") != "model":
                continue
            request_id = row.get("request_id")
            prediction = finite(row.get("prediction_ms"))
            if isinstance(request_id, str) and request_id and prediction is not None:
                predictions.append((request_id, prediction, row))
                duplicate_prediction_ids[request_id] += 1

    actuals = []
    duplicate_actual_ids = collections.Counter()
    for path in csv_paths:
        with path.open(newline="", encoding="utf-8-sig") as stream:
            for row in csv.DictReader(stream):
                request_id = row.get("request_id")
                actual = finite(row.get(target))
                if isinstance(request_id, str) and request_id and actual is not None:
                    actuals.append((request_id, actual, row))
                    duplicate_actual_ids[request_id] += 1

    pred_map = {}
    for request_id, prediction, row in predictions:
        if duplicate_prediction_ids[request_id] == 1:
            pred_map[request_id] = (prediction, row)
    actual_map = {}
    for request_id, actual, row in actuals:
        if duplicate_actual_ids[request_id] == 1:
            actual_map[request_id] = (actual, row)
    joined = []
    for request_id in pred_map.keys() & actual_map.keys():
        prediction, decision = pred_map[request_id]
        actual, backend = actual_map[request_id]
        joined.append(({**decision, "endpoint_id": backend.get("endpoint_id")}, backend,
                       (prediction, actual)))

    paired = [(decision, pair) for decision, _, pair in joined]
    base = metrics([pair for _, pair in paired])
    reference_alignment = {"same_reference_backend": [], "different_backend": []}
    for decision, backend, pair in joined:
        actual_instance = re.sub(r"^instance-", "instance", str(backend.get("instance_id") or ""))
        group = ("same_reference_backend"
                 if actual_instance and actual_instance == decision.get("reference_backend_id")
                 else "different_backend")
        reference_alignment[group].append(pair)
    base.update({
        "target_column": target,
        "real_model_prediction_records": len(predictions),
        "backend_actual_records": len(actuals),
        "duplicate_prediction_request_ids": sorted(k for k, n in duplicate_prediction_ids.items() if n > 1),
        "duplicate_actual_request_ids": sorted(k for k, n in duplicate_actual_ids.items() if n > 1),
        "unmatched_prediction_records": sum(k not in actual_map for k, _, _ in predictions),
        "unmatched_actual_records": sum(k not in pred_map for k, _, _ in actuals),
        "prediction_coverage": len(joined) / len(predictions) if predictions else None,
        "error_by_reference_execution_alignment": {
            key: metrics(value) for key, value in reference_alignment.items()
        },
        "prediction_error_by_endpoint": grouped(paired, "endpoint_id"),
        "prediction_error_by_experiment": grouped(paired, "experiment_id"),
        "prediction_error_by_routing_policy": grouped(paired, "policy"),
        "prediction_error_by_feature_mapping_mode": grouped(paired, "feature_mapping_mode"),
        "prediction_error_by_reference_backend": grouped(paired, "reference_backend_id"),
        "prediction_error_by_selected_backend": grouped(paired, "selected"),
        "actual_measurement": target,
        "interpretation": "Uses backend middleware response_time_ms; does not use gateway or k6 latency.",
    })
    return base


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("decisions", type=Path)
    parser.add_argument("backend_csv", nargs="+", type=Path)
    parser.add_argument("--target-column", default="response_time_ms")
    args = parser.parse_args()
    print(json.dumps(evaluate(args.decisions, args.backend_csv, args.target_column), indent=2))

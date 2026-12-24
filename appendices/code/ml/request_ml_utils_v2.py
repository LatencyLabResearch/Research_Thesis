# request_ml_utils_v2.py

import json
import time

import joblib
import numpy as np

from request_model_utils import (
    get_models,
    build_pipeline,
)

from request_feature_audit import (
    FEATURE_AUDIT,
    check_deployment_features,
)

from request_ml_training_config import (
    TARGET_COLUMN,
    EXCLUDED_FEATURES,
)

from request_training_data_loader import (
    iter_training_batches,
)


# ==========================================
# 1. Offline feature validation
# ==========================================

def validate_offline_features(features):

    for feature in features:

        if feature not in FEATURE_AUDIT:

            raise ValueError(
                f"Unaudited feature: {feature}"
            )

        if feature in EXCLUDED_FEATURES:

            raise ValueError(
                f"Excluded feature: {feature}"
            )

        if FEATURE_AUDIT[feature]["status"] == "excluded":

            raise ValueError(
                f"Excluded feature: {feature}"
            )


# ==========================================
# 2. Create a fresh model pipeline
# ==========================================

def create_pipeline(
    features,
    model_name,
    parameters=None,
):

    validate_offline_features(features)

    models = get_models()

    estimator = models[model_name]

    if parameters:

        estimator.set_params(
            **parameters
        )

    pipeline = build_pipeline(
        features,
        estimator,
    )

    return pipeline


# ==========================================
# 3. Train a fresh model
# ==========================================

def fit_pipeline(
    train,
    features,
    model_name,
    parameters=None,
):

    pipeline = create_pipeline(
        features,
        model_name,
        parameters,
    )

    X_train = train[features]

    y_train = train[TARGET_COLUMN]

    start = time.perf_counter()

    pipeline.fit(
        X_train,
        y_train,
    )

    training_seconds = (
        time.perf_counter() - start
    )

    return pipeline, training_seconds


# ==========================================
# 4. Evaluate complete split in batches
# ==========================================

def evaluate_full_split(
    pipeline,
    system,
    method,
    split,
    features,
):

    total_rows = 0

    absolute_error_sum = 0.0

    squared_error_sum = 0.0

    target_sum = 0.0

    target_squared_sum = 0.0

    underprediction_count = 0

    prediction_seconds = 0.0

    high_latency_rows = 0

    high_latency_error_sum = 0.0

    columns = features + [TARGET_COLUMN]

    for batch in iter_training_batches(
        system,
        method,
        split,
        columns,
    ):

        X = batch[features]

        y = batch[TARGET_COLUMN].to_numpy(
            dtype=np.float64
        )

        start = time.perf_counter()

        predictions = pipeline.predict(X)

        prediction_seconds += (
            time.perf_counter() - start
        )

        predictions = np.maximum(
            predictions,
            0.0,
        ).astype(np.float64)

        if not np.isfinite(predictions).all():

            raise ValueError(
                "Invalid model predictions"
            )

        if not np.isfinite(y).all():

            raise ValueError(
                "Invalid target values"
            )

        errors = y - predictions

        absolute_error_sum += (
            np.abs(errors).sum()
        )

        squared_error_sum += (
            np.square(errors).sum()
        )

        target_sum += y.sum()

        target_squared_sum += (
            np.square(y).sum()
        )

        underprediction_count += (
            errors > 0
        ).sum()

        high_mask = y > 1000

        high_latency_rows += (
            high_mask.sum()
        )

        high_latency_error_sum += (
            np.abs(errors[high_mask]).sum()
        )

        total_rows += len(y)

    if total_rows == 0:

        raise ValueError(
            "Evaluation dataset is empty"
        )

    mae = absolute_error_sum / total_rows

    rmse = np.sqrt(
        squared_error_sum / total_rows
    )

    total_variation = (
        target_squared_sum
        - target_sum ** 2 / total_rows
    )

    r2 = (
        1 - squared_error_sum / total_variation
        if total_variation > 0
        else None
    )

    return {
        "evaluation_rows": int(total_rows),

        "mae": float(mae),

        "rmse": float(rmse),

        "r2": (
            float(r2)
            if r2 is not None
            else None
        ),

        "underprediction_rate": float(
            underprediction_count / total_rows
        ),

        "prediction_seconds": float(
            prediction_seconds
        ),

        "batch_prediction_ms_per_row": float(
            prediction_seconds
            * 1000
            / total_rows
        ),

        "high_latency_rows": int(
            high_latency_rows
        ),

        "high_latency_mae": (
            float(
                high_latency_error_sum
                / high_latency_rows
            )
            if high_latency_rows > 0
            else None
        ),
    }


# ==========================================
# 5. Save JSON reports
# ==========================================

def save_json(path, data):

    path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    temporary_path = path.with_suffix(
        path.suffix + ".tmp"
    )

    temporary_path.write_text(
        json.dumps(
            data,
            indent=4,
            allow_nan=False,
        ),
        encoding="utf-8",
    )

    temporary_path.replace(path)


# ==========================================
# 6. Save trained model
# ==========================================

def save_model(
    output_dir,
    pipeline,
    metadata,
):

    output_dir.mkdir(
        parents=True,
        exist_ok=True,
    )

    model_path = (
        output_dir / "model.joblib"
    )

    temporary_path = (
        output_dir / "model.joblib.tmp"
    )

    joblib.dump(
        pipeline,
        temporary_path,
        compress=3,
    )

    temporary_path.replace(model_path)

    metadata = metadata.copy()

    metadata["model_size_mb"] = (
        model_path.stat().st_size
        / (1024 ** 2)
    )

    metadata["feature_availability"] = (
        check_deployment_features(
            metadata["features"]
        )
    )

    metadata["deployment_validated"] = False

    save_json(
        output_dir / "metadata.json",
        metadata,
    )

    return metadata

# old request_ml_utils_v2.py

# import argparse
# import json
# import time

# import joblib
# import numpy as np

# from request_model_utils import (
#     get_models,
#     build_pipeline,
#     calculate_metrics,
# )

# from request_feature_audit import (
#     assert_offline_features,
#     check_deployment_features,
# )

# from request_ml_training_config import (
#     TRAINING_SYSTEMS,
#     METHODS,
#     TARGET_COLUMN,
# )

# from request_training_data_loader import (
#     iter_training_batches,
# )

# def add_configuration_arguments(parser):

#     parser.add_argument(
#         "--system",
#         choices=TRAINING_SYSTEMS,
#     )

#     parser.add_argument(
#         "--method",
#         choices=METHODS,
#     )

#     return parser

# def get_configurations(args):

#     systems = (
#         [args.system]
#         if args.system
#         else TRAINING_SYSTEMS
#     )

#     methods = (
#         [args.method]
#         if args.method
#         else METHODS
#     )

#     for system in systems:

#         for method in methods:

#             yield system, method

# def fit_pipeline(
#     train,
#     features,
#     model_name,
#     parameters=None,
#     allow_experimental=False,
# ):

#     assert_offline_features(
#         features,
#         allow_experimental=allow_experimental,
#     )

#     estimator = get_models()[model_name]

#     if parameters:

#         estimator.set_params(
#             **parameters
#         )

#     pipeline = build_pipeline(
#         features,
#         estimator,
#     )

#     start = time.perf_counter()

#     pipeline.fit(
#         train[features],
#         train[TARGET_COLUMN],
#     )

#     seconds = (
#         time.perf_counter() - start
#     )

#     return pipeline, seconds

# def predict_latency(pipeline, frame, features):

#     predictions = np.asarray(

#         pipeline.predict(
#             frame[features]
#         ),

#         dtype="float64",

#     )

#     if not np.isfinite(predictions).all():

#         raise ValueError(
#             "Non-finite predictions detected"
#         )

#     return np.maximum(
#         predictions,
#         0,
#     )

# def evaluate_frame(
#     pipeline,
#     frame,
#     features,
# ):

#     actual = frame[
#         TARGET_COLUMN
#     ].to_numpy(dtype="float64")

#     predicted = predict_latency(
#         pipeline,
#         frame,
#         features,
#     )

#     metrics = calculate_metrics(
#         actual,
#         predicted,
#     )

#     metrics["rows"] = len(frame)

#     metrics["underprediction_rate"] = float(
#         np.mean(predicted < actual)
#     )

#     return metrics

# def evaluate_full_split(
#     pipeline,
#     system,
#     method,
#     split,
#     features,
# ):

#     columns = list(dict.fromkeys(
#         features + [TARGET_COLUMN]
#     ))

#     rows = 0
#     absolute_error = 0.0
#     squared_error = 0.0

#     target_sum = 0.0
#     target_squared_sum = 0.0

#     underpredictions = 0
#     prediction_seconds = 0.0

#     for frame in iter_training_batches(
#         system,
#         method,
#         split,
#         columns,
#     ):

#         actual = frame[
#             TARGET_COLUMN
#         ].to_numpy(dtype="float64")

#         start = time.perf_counter()

#         predicted = predict_latency(
#             pipeline,
#             frame,
#             features,
#         )

#         prediction_seconds += (
#             time.perf_counter() - start
#         )

#         error = predicted - actual

#         rows += len(frame)

#         absolute_error += float(
#             np.abs(error).sum()
#         )

#         squared_error += float(
#             np.square(error).sum()
#         )

#         target_sum += float(
#             actual.sum()
#         )

#         target_squared_sum += float(
#             np.square(actual).sum()
#         )

#         underpredictions += int(
#             (predicted < actual).sum()
#         )

#     if rows == 0:

#         raise RuntimeError(
#             "Evaluation dataset is empty"
#         )

#     total_variation = (
#         target_squared_sum
#         - target_sum ** 2 / rows
#     )

#     r2 = (
#         1 - squared_error / total_variation
#         if total_variation > 0
#         else None
#     )

#     return {

#         "rows": rows,

#         "mae": absolute_error / rows,

#         "rmse": float(
#             np.sqrt(squared_error / rows)
#         ),

#         "r2": r2,

#         "underprediction_rate":
#             underpredictions / rows,

#         "batch_prediction_ms_per_row":
#             prediction_seconds * 1000 / rows,

#     }

# def save_json(path, data):

#     path.parent.mkdir(
#         parents=True,
#         exist_ok=True,
#     )

#     path.write_text(

#         json.dumps(
#             data,
#             indent=4,
#             allow_nan=False,
#         ),

#         encoding="utf-8",

#     )

# def save_model(directory, pipeline, metadata):

#     directory.mkdir(
#         parents=True,
#         exist_ok=True,
#     )

#     metadata = dict(metadata)

#     metadata["availability_audit"] = (
#         check_deployment_features(
#             metadata["features"]
#         )
#     )

#     metadata["deployment_validated"] = False

#     joblib.dump(
#         pipeline,
#         directory / "model.joblib",
#     )

#     save_json(
#         directory / "metadata.json",
#         metadata,
#     )
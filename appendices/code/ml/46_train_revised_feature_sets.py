# 46_train_revised_feature_sets.py

import argparse
import gc
import json

import pandas as pd

from request_ml_training_config import (
    SYSTEMS,
    METHODS,
    MODEL_NAMES,
    MODEL_ROOT,
    REPORT_ROOT,
    SAMPLING_SEED,
    get_feature_sets,
    get_training_sizes,
)

from request_training_data_loader import (
    count_rows,
    load_nested_sample,
    load_full_split,
)

from request_ml_utils_v2 import (
    fit_pipeline,
    evaluate_full_split,
    save_model,
    save_json,
)


parser = argparse.ArgumentParser()

parser.add_argument(
    "--system",
    choices=SYSTEMS,
    required=True,
)

parser.add_argument(
    "--method",
    choices=METHODS,
    required=True,
)

parser.add_argument(
    "--size",
    default="all",
)

parser.add_argument(
    "--model",
    choices=MODEL_NAMES,
)

parser.add_argument(
    "--family",
    choices=[
        "F1_v2",
        "F2_v2",
        "F3_v2",
        "F4_v2",
    ],
)

parser.add_argument(
    "--allow-full",
    action="store_true",
)

args = parser.parse_args()


system = args.system

method = args.method

feature_sets = get_feature_sets(system)

if args.family:

    feature_sets = {
        args.family: feature_sets[args.family]
    }

model_names = (
    [args.model]
    if args.model
    else MODEL_NAMES
)

total_rows = count_rows(
    system,
    method,
    "train",
)

sizes = get_training_sizes(total_rows)

if args.size == "full":

    sizes = [total_rows]

elif args.size != "all":

    requested_size = int(args.size)

    if requested_size not in sizes:

        raise ValueError(
            f"Invalid training size: "
            f"{requested_size}"
        )

    sizes = [requested_size]


report_dir = (
    REPORT_ROOT
    / "progressive_training"
    / system
    / method
)

model_dir = (
    MODEL_ROOT
    / "progressive_training"
    / system
    / method
)

report_dir.mkdir(
    parents=True,
    exist_ok=True,
)

result_path = (
    report_dir / "learning_curve_results.csv"
)


def refresh_results():

    results = []

    for metadata_path in model_dir.rglob(
        "metadata.json"
    ):

        model_path = (
            metadata_path.parent
            / "model.joblib"
        )

        if not model_path.exists():
            continue

        row = json.loads(
            metadata_path.read_text(
                encoding="utf-8"
            )
        )

        results.append(row)

    if results:

        frame = pd.DataFrame(results)

        frame = frame.sort_values([
            "training_rows",
            "feature_set",
            "model_name",
        ])

        frame.to_csv(
            result_path,
            index=False,
        )


for size in sizes:

    full_mode = size == total_rows

    if full_mode and not args.allow_full:

        print(
            "\nFull training skipped."
            "\nUse --allow-full after "
            "checking memory availability."
        )

        continue

    size_label = (
        "full"
        if full_mode
        else str(size)
    )

    print("\n" + "=" * 70)

    print("System:", system)

    print("Method:", method)

    print("Training rows:", size)

    print("Mode:", size_label)

    required_features = list(
        dict.fromkeys(
            feature
            for features in feature_sets.values()
            for feature in features
        )
    )

    if full_mode:

        train = load_full_split(
            system,
            method,
            "train",
            required_features,
        )

    else:

        train = load_nested_sample(
            system,
            method,
            required_features,
            size,
        )

    assert len(train) == size

    for family, features in (
        feature_sets.items()
    ):

        for model_name in model_names:

            output_dir = (
                model_dir
                / size_label
                / family
                / model_name
            )

            metadata_path = (
                output_dir / "metadata.json"
            )

            model_path = (
                output_dir / "model.joblib"
            )

            if (
                metadata_path.exists()
                and model_path.exists()
            ):

                print(
                    "Already completed:",
                    size_label,
                    family,
                    model_name,
                )

                continue

            print(
                "\nTraining:",
                family,
                model_name,
            )

            pipeline, training_seconds = (
                fit_pipeline(
                    train,
                    features,
                    model_name,
                )
            )

            metrics = evaluate_full_split(
                pipeline,
                system,
                method,
                "validation",
                features,
            )

            metadata = {
                "system": system,
                "method": method,
                "feature_set": family,
                "model_name": model_name,
                "features": features,
                "feature_count": len(features),
                "training_rows": len(train),
                "full_training_rows": total_rows,
                "training_mode": size_label,
                "training_seconds": training_seconds,
                "sampling_seed": SAMPLING_SEED,
                "validation_mode": "full",
                "deployment_validated": False,
                **metrics,
            }

            metadata = save_model(
                output_dir,
                pipeline,
                metadata,
            )

            print(
                f"MAE: {metrics['mae']:.4f}"
            )

            print(
                f"RMSE: {metrics['rmse']:.4f}"
            )

            print(
                f"R2: {metrics['r2']}"
            )

            refresh_results()

            del pipeline

            gc.collect()

    del train

    gc.collect()


refresh_results()

save_json(
    report_dir / "run_configuration.json",
    {
        "system": system,
        "method": method,
        "requested_sizes": sizes,
        "sampling_seed": SAMPLING_SEED,
        "full_training_allowed": args.allow_full,
    },
)

print(
    "\nPROGRESSIVE TRAINING COMPLETED"
)

# old_46_train_revised_feature_sets.py
# import argparse
# import gc
# import json

# import pandas as pd

# from request_ml_training_config import (
#     MODEL_ROOT,
#     REPORT_ROOT,
#     TARGET_COLUMN,
#     TRAINING_FEATURES,
#     ALGORITHMS,
#     MAX_TRAIN_ROWS,
#     MAX_VALIDATION_ROWS,
#     get_training_feature_sets,
# )

# from request_training_data_loader import (
#     load_training_sample,
# )

# from request_ml_utils_v2 import (
#     add_configuration_arguments,
#     get_configurations,
#     fit_pipeline,
#     evaluate_frame,
#     save_model,
# )

# parser = argparse.ArgumentParser()

# add_configuration_arguments(parser)

# args = parser.parse_args()

# for system, method in get_configurations(args):

#     print("\n" + "=" * 70)

#     print(system, method)

#     feature_sets = get_training_feature_sets(
#         system
#     )

#     train = load_training_sample(
#         system,
#         method,
#         "train",
#         TRAINING_FEATURES,
#         MAX_TRAIN_ROWS,
#     )

#     validation = load_training_sample(
#         system,
#         method,
#         "validation",
#         TRAINING_FEATURES,
#         MAX_VALIDATION_ROWS,
#     )

#     output_dir = (
#         REPORT_ROOT
#         / "feature_family"
#         / system
#         / method
#     )

#     output_dir.mkdir(
#         parents=True,
#         exist_ok=True,
#     )

#     results = []

#     for family, features in feature_sets.items():

#         for model_name in ALGORITHMS:

#             print(
#                 "\nTraining:",
#                 family,
#                 model_name,
#             )

#             pipeline, seconds = fit_pipeline(

#                 train,

#                 features,

#                 model_name,

#                 allow_experimental=(
#                     family == "F4_v2"
#                 ),

#             )

#             metrics = evaluate_frame(
#                 pipeline,
#                 validation,
#                 features,
#             )

#             metadata = {

#                 "system": system,

#                 "method": method,

#                 "feature_set": family,

#                 "model": model_name,

#                 "features": features,

#                 "feature_count": len(features),

#                 "target": TARGET_COLUMN,

#                 "train_rows": len(train),

#                 "validation_rows": len(validation),

#                 "training_seconds": seconds,

#                 "experimental_only":
#                     family == "F4_v2",

#                 **metrics,

#             }

#             model_dir = (

#                 MODEL_ROOT

#                 / "feature_family"

#                 / system

#                 / method

#                 / f"{family}_{model_name}"

#             )

#             save_model(
#                 model_dir,
#                 pipeline,
#                 metadata,
#             )

#             results.append({

#                 **metadata,

#                 "features": json.dumps(
#                     features
#                 ),

#             })

#             pd.DataFrame(results).to_csv(

#                 output_dir
#                 / "model_comparison.csv",

#                 index=False,

#             )

#             print(metrics)

#             del pipeline

#             gc.collect()

#     comparison = pd.DataFrame(
#         results
#     ).sort_values("mae")

#     comparison.to_csv(

#         output_dir
#         / "model_comparison.csv",

#         index=False,

#     )

#     print(
#         comparison[
#             [
#                 "feature_set",
#                 "model",
#                 "mae",
#                 "rmse",
#                 "r2",
#             ]
#         ].to_string(index=False)
#     )

#     del train
#     del validation

#     gc.collect()

# print("\nREVISED TRAINING COMPLETED")

import traceback

from spark_config import configure_spark_environment

configure_spark_environment()

from pyspark.sql import SparkSession
from pyspark.sql import functions as F

from request_ml_config import (
    GOLD_ROOT,
    SPLIT_ROOT,
    SYSTEMS,
    SYSTEM_SOURCE_VALUES,
    TRAIN_EXPERIMENTS,
    VALIDATION_EXPERIMENTS,
    TEST_EXPERIMENTS,
)


# ==================================================
# SPARK CONFIGURATION
# ==================================================

spark = (
    SparkSession.builder
    .appName("Request_Level_Splits")
    .master("local[1]")
    .config("spark.driver.memory", "1g")
    .config("spark.ui.enabled", "false")
    .config("spark.driver.host", "127.0.0.1")
    .config("spark.driver.bindAddress", "127.0.0.1")
    .config("spark.sql.shuffle.partitions", "4")
    .config("spark.sql.session.timeZone", "UTC")
    .getOrCreate()
)

spark.sparkContext.setLogLevel("WARN")


EXPECTED_EXPERIMENTS = {
    f"exp{i}" for i in range(1, 24)
}


# ==================================================
# SAVE DATASET SPLITS
# ==================================================

def save_splits(df, system, method):

    for split in ("train", "validation", "test"):

        output = (
            SPLIT_ROOT
            / system
            / method
            / split
        )

        subset = df.filter(
            F.col("split") == split
        ).drop("split")

        count = subset.count()

        if count == 0:
            raise ValueError(
                f"Empty split: {system}/{method}/{split}"
            )

        print(
            f"Writing {system}/{method}/{split}...",
            flush=True
        )

        (
            subset.write
            .mode("errorifexists")
            .partitionBy("source_experiment")
            .parquet(str(output))
        )

        print(
            f"{system} | {method} | "
            f"{split}: {count:,}",
            flush=True
        )


# ==================================================
# MAIN EXECUTION
# ==================================================

try:

    print(
        "\n[STEP 1] Reading request-level Gold dataset...",
        flush=True
    )

    gold = spark.read.parquet(str(GOLD_ROOT))

    print(
        "\nAvailable source systems:",
        flush=True
    )

    gold.groupBy("source_system").count().show()

    print(
        "\nHTTP status distribution:",
        flush=True
    )

    gold.groupBy(
        "source_system",
        "is_successful"
    ).count().show()

    # Primary regression cohort:
    # successfully completed HTTP requests.

    gold = gold.filter(
        F.col("is_successful") == True
    )

    print(
        "\n[STEP 2] Successful requests filtered",
        flush=True
    )

    for system in SYSTEMS:

        print("\n" + "=" * 60, flush=True)

        print(
            f"PROCESSING: {system}",
            flush=True
        )

        print("=" * 60, flush=True)

        # Map folder name to actual Gold partition value.

        source_value = SYSTEM_SOURCE_VALUES[system]

        print(
            f"Actual source_system: {source_value}",
            flush=True
        )

        df = gold.filter(
            F.col("source_system") == source_value
        )

        system_rows = df.count()

        print(
            f"Successful requests: {system_rows:,}",
            flush=True
        )

        if system_rows == 0:

            raise ValueError(
                f"No successful records found for {system}. "
                f"Expected source_system={source_value}"
            )

        # Verify experiment identifiers before splitting.

        experiments = {
            row.source_experiment
            for row in (
                df.select("source_experiment")
                .distinct()
                .collect()
            )
        }

        print(
            f"Available experiments: {sorted(experiments)}",
            flush=True
        )

        missing = EXPECTED_EXPERIMENTS - experiments
        unexpected = experiments - EXPECTED_EXPERIMENTS

        if missing or unexpected:

            raise ValueError(
                f"Experiment mismatch for {system}. "
                f"Missing: {missing}. "
                f"Unexpected: {unexpected}"
            )

        # ==========================================
        # METHOD A: CHRONOLOGICAL
        # ==========================================

        print(
            "\n[STEP 3] Creating Method A splits...",
            flush=True
        )

        boundaries = (
            df.groupBy("source_experiment")
            .agg(
                F.min("event_time").alias("start"),
                F.max("event_time").alias("end")
            )
            .withColumn(
                "start_us",
                F.unix_micros("start")
            )
            .withColumn(
                "end_us",
                F.unix_micros("end")
            )
            .withColumn(
                "train_end",
                F.col("start_us")
                + (
                    F.col("end_us")
                    - F.col("start_us")
                ) * 0.55
            )
            .withColumn(
                "validation_end",
                F.col("start_us")
                + (
                    F.col("end_us")
                    - F.col("start_us")
                ) * 0.80
            )
            .select(
                "source_experiment",
                "train_end",
                "validation_end"
            )
        )

        method_a = df.join(
            boundaries,
            "source_experiment"
        )

        method_a = method_a.withColumn(
            "arrival_us",
            F.unix_micros("event_time")
        ).withColumn(
            "completion_us",
            F.unix_micros(
                "estimated_completion_time"
            )
        )

        method_a = method_a.withColumn(
            "split",

            F.when(
                (
                    F.col("arrival_us")
                    < F.col("train_end")
                )
                & (
                    F.col("completion_us")
                    < F.col("train_end")
                ),
                "train"
            )

            .when(
                (
                    F.col("arrival_us")
                    >= F.col("train_end")
                )
                & (
                    F.col("arrival_us")
                    < F.col("validation_end")
                )
                & (
                    F.col("completion_us")
                    < F.col("validation_end")
                ),
                "validation"
            )

            .when(
                F.col("arrival_us")
                >= F.col("validation_end"),
                "test"
            )
        )

        print(
            "\nMethod A split distribution:",
            flush=True
        )

        method_a.groupBy("split").count().show()

        purged_rows = method_a.filter(
            F.col("split").isNull()
        ).count()

        print(
            f"Unassigned/purged records: {purged_rows:,}",
            flush=True
        )

        method_a = method_a.filter(
            F.col("split").isNotNull()
        ).drop(
            "arrival_us",
            "completion_us",
            "train_end",
            "validation_end"
        )

        save_splits(
            method_a,
            system,
            "within_experiment"
        )

        print(
            f"Method A completed for {system}",
            flush=True
        )

        # ==========================================
        # METHOD B: UNSEEN EXPERIMENTS
        # ==========================================

        print(
            "\n[STEP 4] Creating Method B splits...",
            flush=True
        )

        method_b = df.withColumn(
            "split",

            F.when(
                F.col("source_experiment").isin(
                    sorted(TRAIN_EXPERIMENTS)
                ),
                "train"
            )

            .when(
                F.col("source_experiment").isin(
                    sorted(VALIDATION_EXPERIMENTS)
                ),
                "validation"
            )

            .when(
                F.col("source_experiment").isin(
                    sorted(TEST_EXPERIMENTS)
                ),
                "test"
            )
        )

        if method_b.filter(
            F.col("split").isNull()
        ).count():

            raise ValueError(
                "Unexpected experiment identifiers"
            )

        print(
            "\nMethod B split distribution:",
            flush=True
        )

        method_b.groupBy("split").count().show()

        save_splits(
            method_b,
            system,
            "unseen_experiments"
        )

        print(
            f"Method B completed for {system}",
            flush=True
        )

    print("\n" + "=" * 60, flush=True)

    print(
        "SUCCESS: All request-level splits created",
        flush=True
    )

    print(
        f"Output directory: {SPLIT_ROOT}",
        flush=True
    )

    print("=" * 60, flush=True)


except Exception:

    print(
        "\n[ERROR] Request-level splitting failed",
        flush=True
    )

    traceback.print_exc()

    raise


finally:

    print(
        "\nStopping Spark session...",
        flush=True
    )

    spark.stop()

import json
from pathlib import Path

from pyspark.sql import SparkSession
from pyspark.sql import functions as F

from spark_config import configure_spark_environment

# Configure Java, Hadoop and PySpark
configure_spark_environment()

# Import PySpark only after configuration
from pyspark.sql import SparkSession


BASE = Path(__file__).resolve().parents[1]
BRONZE = BASE / "data" / "bronze_combined"
SILVER = BASE / "data" / "silver" / "clean_requests"
REPORT = BASE / "reports" / "silver_quality_report.json"

EXPECTED_ROWS = 2_679_156

# Type conversion rules.
# All other columns remain as their original string types.
TYPES = {
    "instance_count": "int",
    "concurrent_users": "int",
    "endpoint_complexity": "string",
    "complexity_score": "double",
    "db_query_count": "int",
    "payload_size_kb": "double",
    "cpu_utilization_pct": "double",
    "memory_usage_mb": "double",
    "active_connections": "int",
    "event_loop_lag_ms": "double",
    "rolling_avg_cpu_5s": "double",
    "rolling_avg_latency_5s": "double",
    "p95_latency_5s": "double",
    "p99_latency_5s": "double",
    "req_per_sec": "double",
    "short_term_error_rate": "double",
    "response_time_ms": "double",
    "status_code": "int",
}

REQUIRED = {
    "request_id",
    "timestamp",
    "instance_id",
    "source_system",
    "source_experiment",
    "source_file",
    "response_time_ms",
    "status_code",
}

spark = (
    SparkSession.builder
    .appName("K6SilverPreprocessing")
    .master("local[2]")
    .config("spark.driver.host", "127.0.0.1")
    .config("spark.driver.bindAddress", "127.0.0.1")
    .config("spark.ui.enabled", "false")
    .config("spark.sql.shuffle.partitions", "4")
    .config("spark.sql.session.timeZone", "UTC")
    .getOrCreate()
)

try:
    print("STEP 1: Reading Bronze files...", flush=True)

    files = [
        str(BRONZE / system / f"exp{i}.parquet")
        for system in ("system_a", "system_b")
        for i in range(1, 24)
    ]

    missing_files = [
        p for p in files if not Path(p).is_file()
    ]

    if missing_files:
        raise FileNotFoundError(missing_files)

    df = spark.read.parquet(*files)

    missing_columns = REQUIRED - set(df.columns)
    missing_columns |= set(TYPES) - set(df.columns)

    if missing_columns:
        raise ValueError(
            f"Missing columns: {sorted(missing_columns)}"
        )

    input_rows = df.count()
    print(f"Bronze records: {input_rows:,}", flush=True)

    if input_rows != EXPECTED_ROWS:
        raise ValueError(
            f"Expected {EXPECTED_ROWS}, found {input_rows}"
        )
        
    print("STEP 2: Converting data types...", flush=True)

    # Preserve original timestamp text for traceability.
    df = df.withColumn(
        "timestamp_raw",
        F.col("timestamp")
    )

    # try_to_timestamp returns null for malformed values.
    df = df.withColumn(
        "event_time",
        F.expr("try_to_timestamp(`timestamp`)")
    )

    for name, data_type in TYPES.items():
        # try_cast avoids aborting immediately on malformed
        # values; conversion problems are checked below.
        df = df.withColumn(
            name,
            F.expr(f"try_cast(`{name}` as {data_type})")
        )

    print("STEP 3: Checking conversion quality...", flush=True)

    # Count invalid conversions using original Bronze values.
    # Empty strings are treated as missing, not invalid.
    bronze = spark.read.parquet(*files)

    invalid_counts = {}

    for name, data_type in TYPES.items():
        source = bronze.select(
            F.col(name).alias("raw")
        )

        invalid = source.filter(
            F.col("raw").isNotNull()
            & (F.trim(F.col("raw")) != "")
            & F.expr(
                f"try_cast(`raw` as {data_type}) IS NULL"
            )
        ).count()

        invalid_counts[name] = invalid

    invalid_timestamp = df.filter(
        F.col("event_time").isNull()
    ).count()

    print("Invalid numeric conversions:", invalid_counts)
    print("Invalid/missing timestamps:", invalid_timestamp)

    print("STEP 4: Checking measurements...", flush=True)

    quality = {
        "negative_response_time": df.filter(
            F.col("response_time_ms") < 0
        ).count(),
        "missing_response_time": df.filter(
            F.col("response_time_ms").isNull()
        ).count(),
        "invalid_cpu_range": df.filter(
            (F.col("cpu_utilization_pct") < 0)
            | (F.col("cpu_utilization_pct") > 100)
        ).count(),
        "negative_memory": df.filter(
            F.col("memory_usage_mb") < 0
        ).count(),
        "missing_request_id": df.filter(
            F.col("request_id").isNull()
            | (F.trim(F.col("request_id")) == "")
        ).count(),
    }

    print("Quality measurements:", quality)

    print("STEP 5: Checking duplicate IDs...", flush=True)

    duplicates = (
        df.filter(
            F.col("request_id").isNotNull()
        )
        .groupBy(
            "source_system",
            "source_experiment",
            "request_id"
        )
        .count()
        .filter(F.col("count") > 1)
    )

    duplicate_groups = duplicates.count()

    print("Duplicate ID groups:", duplicate_groups)

    print("STEP 6: Validating critical data...", flush=True)

    # Fail rather than silently discard malformed values.
    if invalid_timestamp:
        raise ValueError(
            "Invalid/missing timestamps detected. "
            "Investigate timestamp format before writing Silver."
        )

    if any(invalid_counts.values()):
        raise ValueError(
            "Numeric conversion errors detected. "
            "Inspect the invalid_counts output."
        )

    if quality["missing_response_time"]:
        raise ValueError(
            "Missing response_time_ms detected."
        )

    if quality["missing_request_id"]:
        raise ValueError(
            "Missing request IDs detected."
        )

    print("STEP 7: Writing Silver Parquet...", flush=True)

    if SILVER.exists():
        raise FileExistsError(
            f"Silver output already exists: {SILVER}"
        )

    # Store a logical dataset with partitions by system
    # and experiment. Spark chooses the part-file count.
    (
        df.write
        .mode("errorifexists")
        .partitionBy(
            "source_system",
            "source_experiment"
        )
        .parquet(str(SILVER))
    )

    print("STEP 8: Verifying saved records...", flush=True)

    saved = spark.read.parquet(str(SILVER))
    saved_rows = saved.count()

    if saved_rows != input_rows:
        raise RuntimeError(
            f"Row mismatch: {input_rows} != {saved_rows}"
        )

    report = {
        "bronze_rows": input_rows,
        "silver_rows": saved_rows,
        "row_count_preserved": saved_rows == input_rows,
        "invalid_conversions": invalid_counts,
        "invalid_or_missing_timestamps": invalid_timestamp,
        "duplicate_request_id_groups": duplicate_groups,
        "quality_checks": quality,
        "output": str(SILVER),
    }

    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(
        json.dumps(report, indent=2),
        encoding="utf-8"
    )

    print("\nSUCCESS: Silver preprocessing completed!")
    print(f"Records saved: {saved_rows:,}")
    print(f"Silver output: {SILVER}")
    print(f"Quality report: {REPORT}")

finally:
    spark.stop()

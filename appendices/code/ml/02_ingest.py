from pathlib import Path
from pyspark.sql import SparkSession
from pyspark.sql import functions as F
import hashlib
import json
import shutil
import time

from spark_config import configure_spark_environment

# Configure Java, Hadoop and PySpark
configure_spark_environment()

# Import PySpark only after configuration
from pyspark.sql import SparkSession

ROOT = Path(__file__).resolve().parents[2]

RAW = ROOT / "raw-data" / "logfiles"
BRONZE = ROOT / "ml" / "data" / "bronze"
REPORTS = ROOT / "ml" / "reports"

INVENTORY = REPORTS / "inventory.json"
INGEST_REPORT = REPORTS / "ingestion_report.json"

print("")
with INVENTORY.open("r", encoding="utf-8") as f:
    manifest = json.load(f)

if manifest["errors"]:
    raise RuntimeError("Inventory contains errors.")

print("STEP 0: Starting Spark session... ",flush=True)

spark = (
    SparkSession.builder
    .appName("K6ResearchIngestion")
    .master("local[2]")
    .config("spark.driver.host", "127.0.0.1")
    .config("spark.driver.bindAddress", "127.0.0.1")
    .config("spark.ui.enabled", "false")
    .config("spark.sql.shuffle.partitions", "4")
    .getOrCreate()
)

print("STEP 0: Spark session started successfully!", flush=True)

def checksum(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()

results = []

try:
    for item in manifest["files"]:
        system = item["system"]
        experiment = item["experiment"]
        print(
             f"PROCESSING: System {system.upper()} - {experiment}",
             flush=True
            )
        source = RAW / item["relative_path"]

        if checksum(source) != item["sha256"]:
            raise RuntimeError(
                f"Source file changed: {source}"
            )

        # Spark reads the CSV without type inference.
        df = (
            spark.read
            .option("header", "true")
            .option("inferSchema", "false")
            .option("mode", "FAILFAST")
            .option("encoding", "UTF-8")
            .csv(str(source))
        )

        if df.columns != item["columns"]:
            raise RuntimeError(
                f"Column mismatch: {source}"
            )

        # Protect original column names.
        metadata_columns = [
            "source_system",
            "source_experiment",
            "source_file"
        ]

        if any(c in df.columns for c in metadata_columns):
            raise RuntimeError(
                f"Metadata column conflict: {source}"
            )

        df = (
            df.withColumn(
                "source_system", F.lit(system.upper())
            )
            .withColumn(
                "source_experiment", F.lit(experiment)
            )
            .withColumn(
                "source_file",
                F.lit(item["relative_path"])
            )
        )

        # Unique directory for each source CSV.
        target = (
            BRONZE
            / f"system_{system}"
            / experiment
            / source.stem
        )

        if target.exists():
            raise RuntimeError(
                f"Output already exists: {target}"
            )

        # Write to temporary directory first.
        temporary = target.with_name(
            target.name + "_incomplete"
        )

        if temporary.exists():
            raise RuntimeError(
                f"Temporary output exists: {temporary}"
            )

        target.parent.mkdir(
            parents=True, exist_ok=True
        )
        
        print(f"WRITING: {source.name}", flush=True)

        df.write.mode("errorifexists").parquet(
            str(temporary)
        )
        print(f"WRITE COMPLETED: {source.name}", flush=True)

        # Verify saved Parquet row count.
        saved = spark.read.parquet(str(temporary))
        saved_rows = saved.count()

        if saved_rows != item["row_count"]:
            raise RuntimeError(
                f"Row mismatch for {source}: "
                f"expected {item['row_count']}, "
                f"saved {saved_rows}"
            )

        # Move validated temporary output.
        shutil.move(str(temporary), str(target))

        results.append({
            "source": item["relative_path"],
            "output": str(target),
            "expected_rows": item["row_count"],
            "saved_rows": saved_rows,
            "validated": True
        })

        print(
            f"PASS: {item['relative_path']} "
            f"({saved_rows} rows)"
        )

    with INGEST_REPORT.open(
        "w", encoding="utf-8"
    ) as f:
        json.dump(results, f, indent=2)

    print("\nAll files imported successfully.")

finally:
    spark.stop()

"""Request mapping for explicit experimental reference-backend predictions.

The selected model was trained on per-request, per-serving-instance telemetry.
System C has no approved system-level aggregation. This module therefore uses
one configured healthy backend snapshot only when the experimental mapping is
explicitly enabled, and never predicts per backend.
"""
from decimal import Decimal, ROUND_HALF_UP
import math
import os


REQUEST_FEATURES = (
    "endpoint_id",
    "http_method",
    "complexity_score",
    "db_query_count",
    "payload_size_kb",
)
SYSTEM_FEATURES = ("instance_count",)
BACKEND_FEATURES = (
    "cpu_utilization_pct",
    "memory_usage_mb",
    "active_connections",
    "event_loop_lag_ms",
    "rolling_avg_cpu_5s",
    "req_per_sec",
    "rolling_avg_latency_5s",
    "p95_latency_5s",
    "p99_latency_5s",
)
EXPERIMENTAL_MODE = "reference_backend_experimental"
CU_FEATURES = [
    "endpoint_id", "http_method", "complexity_score", "db_query_count",
    "payload_size_kb", "cpu_utilization_pct", "memory_usage_mb",
    "active_connections", "event_loop_lag_ms", "rolling_avg_cpu_5s",
    "req_per_sec", "instance_count", "rolling_avg_latency_5s",
    "p95_latency_5s", "p99_latency_5s",
]
CW_FEATURES = [
    "endpoint_id", "payload_size_kb", "cpu_utilization_pct", "memory_usage_mb",
    "active_connections", "event_loop_lag_ms", "rolling_avg_cpu_5s",
    "req_per_sec", "instance_count", "rolling_avg_latency_5s",
    "p95_latency_5s", "p99_latency_5s",
]


class FeatureMappingError(ValueError):
    """The request context cannot satisfy the model's declared inputs."""


def _number(value, name, *, maximum=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise FeatureMappingError(f"{name} must be numeric")
    value = float(value)
    if not math.isfinite(value) or value < 0 or (maximum is not None and value > maximum):
        raise FeatureMappingError(f"{name} is outside its valid range")
    return value


def _reference_snapshot(context, reference_id, max_age_ms):
    pool = context.get("pool")
    peers = pool.get("peers") if isinstance(pool, dict) else None
    now_ms = _number(context.get("observed_at_ms"), "observed_at_ms")
    if not isinstance(peers, list) or not peers:
        raise FeatureMappingError("peer telemetry is unavailable")
    matches = [peer for peer in peers if isinstance(peer, dict) and peer.get("id") == reference_id]
    if len(matches) != 1:
        raise FeatureMappingError("configured reference backend is not in the active pool")
    peer = matches[0]
    telemetry = peer.get("telemetry")
    if not isinstance(telemetry, dict) or telemetry.get("healthy") is not True:
        raise FeatureMappingError("reference backend is unhealthy")
    for timestamp_name, timestamp in (
        ("peer observed_at_ms", telemetry.get("observed_at_ms")),
        ("serving_features observed_at_ms",
         telemetry.get("serving_features", {}).get("observed_at_ms")
         if isinstance(telemetry.get("serving_features"), dict) else None),
    ):
        age = now_ms - _number(timestamp, timestamp_name)
        if age < -1000 or age > max_age_ms:
            raise FeatureMappingError("reference backend telemetry is stale")
    features = telemetry.get("serving_features")
    if not isinstance(features, dict):
        raise FeatureMappingError("serving_features are unavailable")
    values = {}
    for name in BACKEND_FEATURES:
        maximum = 100 if name in ("cpu_utilization_pct", "rolling_avg_cpu_5s") else None
        values[name] = _number(features.get(name), name, maximum=maximum)
    return values


def build_features(context, contract):
    """Return exactly one ordered feature row using the configured reference.

    The experimental mode must be enabled both in the contract and process
    environment. The actual execution backend remains a routing decision made
    later by OpenResty.
    """
    if not isinstance(context, dict) or context.get("schema_version") != 1:
        raise FeatureMappingError("unsupported observation context")
    if (contract.get("feature_mapping_mode") != EXPERIMENTAL_MODE
            or os.getenv("C_FEATURE_MAPPING_MODE", "disabled") != EXPERIMENTAL_MODE):
        raise FeatureMappingError("experimental reference-backend mapping is disabled")

    names = contract.get("feature_names")
    if (not isinstance(names, list) or not names
            or any(not isinstance(name, str) or not name for name in names)
            or len(names) != len(set(names))):
        raise FeatureMappingError("invalid contract feature names")
    expected = {"CU": CU_FEATURES, "CW": CW_FEATURES}.get(contract.get("configuration"))
    if expected is None or names != expected:
        raise FeatureMappingError("feature order does not match the selected verified candidate")

    request = context.get("request")
    pool = context.get("pool")
    if not isinstance(request, dict) or not isinstance(pool, dict):
        raise FeatureMappingError("request or pool observations are missing")
    endpoint = request.get("endpoint_id")
    if not isinstance(endpoint, str) or not endpoint:
        raise FeatureMappingError("endpoint_id must be a non-empty string")
    if "http_method" in names:
        method = request.get("http_method")
        if not isinstance(method, str) or not method:
            raise FeatureMappingError("endpoint_id and http_method must be non-empty strings")
    content_length = request.get("content_length_bytes")
    if content_length is None:
        payload_kb = 0.0
    else:
        if isinstance(content_length, bool) or not isinstance(content_length, int):
            raise FeatureMappingError("content_length_bytes must be an integer")
        length = _number(content_length, "content_length_bytes")
        payload_kb = float((Decimal(str(length)) / Decimal(1024)).quantize(
            Decimal("0.001"), rounding=ROUND_HALF_UP
        ))

    count = pool.get("instance_count")
    peers = pool.get("peers")
    if (isinstance(count, bool) or not isinstance(count, int) or count < 1
            or not isinstance(peers, list) or count != len(peers)):
        raise FeatureMappingError("instance_count does not match the observed active pool")

    reference_id = os.getenv("C_REFERENCE_BACKEND_ID", "instance1")
    if reference_id not in {f"instance{i}" for i in range(1, 6)}:
        raise FeatureMappingError("invalid C_REFERENCE_BACKEND_ID")
    max_age_ms = float(os.getenv("C_HEALTH_TTL_MS", "5000"))
    if not math.isfinite(max_age_ms) or max_age_ms <= 0:
        raise FeatureMappingError("invalid telemetry freshness setting")
    backend = _reference_snapshot(context, reference_id, max_age_ms)

    vocabulary = contract.get("_categorical_vocabulary", {})
    categorical_values = {"endpoint_id": endpoint}
    if "http_method" in names:
        categorical_values["http_method"] = method
    for name, value in categorical_values.items():
        categories = vocabulary.get(name)
        if not isinstance(categories, list) or value not in categories:
            raise FeatureMappingError(f"{name} is not in the fitted model vocabulary")

    values = {
        "endpoint_id": endpoint,
        "payload_size_kb": payload_kb,
        **backend,
        "instance_count": count,
    }
    if "http_method" in names:
        values["http_method"] = method
    if "complexity_score" in names:
        values["complexity_score"] = _number(request.get("complexity_score"), "complexity_score")
    if "db_query_count" in names:
        values["db_query_count"] = _number(request.get("db_query_count"), "db_query_count")
    values["endpoint_id"] = endpoint
    return {name: values[name] for name in names}

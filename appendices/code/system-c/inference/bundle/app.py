"""UDS-only ASGI inference service. Does not train or create a model."""
import hashlib
import asyncio
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
import math
import os
from pathlib import Path
import sys
import time

BUNDLE = Path(os.getenv('C_MODEL_BUNDLE', '/bundle')).resolve()
MODE = os.getenv('C_INFERENCE_MODE', 'off')
FEATURE_MAPPING_MODE = os.getenv('C_FEATURE_MAPPING_MODE', 'disabled')
REFERENCE_BACKEND_ID = os.getenv('C_REFERENCE_BACKEND_ID', 'instance1')
ADAPTER = MODEL = CONTRACT = None
LOAD_ERROR = None
EXECUTOR = None
WORKERS = None
MAX_CONCURRENCY = None
QUEUE_CAPACITY = None
COORDINATOR = None
REQUESTED_IMPLEMENTATION = os.getenv('C_INFERENCE_IMPLEMENTATION', 'pipeline')
MODEL_VARIANT = os.getenv('C_MODEL_VARIANT', 'CU')
EFFECTIVE_IMPLEMENTATION = 'pipeline'
SINGLE_ROW_PREPROCESSOR = None
IMPLEMENTATION_FALLBACK_REASON = None


class CapacityRejected(Exception):
    pass


class DeadlineExceeded(Exception):
    def __init__(self, queue_wait_ms=0.0, queued=True):
        self.queue_wait_ms = queue_wait_ms
        self.queued = queued


class InferenceInternalError(Exception):
    def __init__(self, stage, cause):
        self.stage = stage
        self.cause = cause
        super().__init__(str(cause))


class InferenceQueue:
    """One active synchronous execution and a strictly bounded FIFO wait queue."""
    def __init__(self, executor, capacity):
        self.executor = executor
        self.capacity = capacity
        self.queue = deque()
        self.active = 0
        self.lock = asyncio.Lock()
        self.stats = {'capacity_rejections': 0, 'queued_expiries': 0, 'queue_wait_ms': 0.0,
                      'completed': 0}

    def snapshot(self):
        return {'active_inference_count': self.active, 'queue_length': len(self.queue),
                'queue_capacity': self.capacity,
                'capacity_rejections': self.stats['capacity_rejections'],
                'queued_expiries': self.stats['queued_expiries'],
                'total_queue_wait_ms': self.stats['queue_wait_ms'],
                'completed': self.stats['completed']}

    async def submit(self, context, budget_ms):
        loop = asyncio.get_running_loop()
        item = {'context': context, 'future': loop.create_future(), 'deadline': loop.time()+budget_ms/1000,
                'queued_at': loop.time(), 'cancelled': False, 'started': False,
                'execution_started': False}
        async with self.lock:
            if self.active == 0 and not self.queue:
                self.active = 1
                asyncio.create_task(self._run(item))
            elif len(self.queue) < self.capacity:
                self.queue.append(item)
            else:
                self.stats['capacity_rejections'] += 1
                raise CapacityRejected
        try:
            remaining = item['deadline'] - loop.time()
            if remaining <= 0:
                raise DeadlineExceeded((loop.time()-item['queued_at'])*1000,
                                       not item['execution_started'])
            return await asyncio.wait_for(asyncio.shield(item['future']), timeout=remaining)
        except asyncio.TimeoutError:
            queued_expiry = not item['execution_started']
            item['cancelled'] = True
            item['future'].cancel()
            if not item['started']:
                async with self.lock:
                    try:
                        self.queue.remove(item)
                    except ValueError:
                        pass
                self.stats['queued_expiries'] += 1
            raise DeadlineExceeded((loop.time()-item['queued_at'])*1000, queued_expiry) from None
        except asyncio.CancelledError:
            item['cancelled'] = True
            item['future'].cancel()
            if not item['started']:
                async with self.lock:
                    try:
                        self.queue.remove(item)
                    except ValueError:
                        pass
            raise

    async def _run(self, item):
        loop = asyncio.get_running_loop()
        while True:
            item['started'] = True
            item['queue_wait_ms'] = (loop.time()-item['queued_at'])*1000
            item['queue_length_at_start'] = len(self.queue)
            self.stats['queue_wait_ms'] += item['queue_wait_ms']
            if item['cancelled'] or loop.time() >= item['deadline']:
                if not item['cancelled'] and not item['future'].done():
                    self.stats['queued_expiries'] += 1
                    item['future'].set_exception(DeadlineExceeded(item['queue_wait_ms'], True))
            else:
                try:
                    item['execution_started'] = True
                    result = await loop.run_in_executor(self.executor, prediction, item['context'])
                    if not item['future'].done():
                        result['_queue_wait_ms'] = item['queue_wait_ms']
                        result['active_inference_count'] = 1
                        result['queue_length'] = item['queue_length_at_start']
                        result['queue_capacity'] = self.capacity
                        result['capacity_rejections'] = self.stats['capacity_rejections']
                        result['queued_expiries'] = self.stats['queued_expiries']
                        item['future'].set_result(result)
                    self.stats['completed'] += 1
                except Exception as exc:
                    if not item['future'].done():
                        item['future'].set_exception(exc)
            async with self.lock:
                if self.queue:
                    item = self.queue.popleft()
                else:
                    self.active = 0
                    return


def request_budget(scope):
    """Interpret the gateway's relative budget on this process's own monotonic clock."""
    raw = next((v.decode('latin1') for k, v in scope.get('headers', [])
                if k.lower() == b'x-inference-budget-ms'), None)
    try:
        value = float(raw) if raw is not None else float(os.getenv('C_RPC_TIMEOUT_MS', '50'))
    except (TypeError, ValueError):
        value = 0
    if not math.isfinite(value) or value <= 0:
        return 0.0
    budget = min(value, float(os.getenv('C_RPC_TIMEOUT_MS', '50')))
    # Reserve part of the unchanged gateway deadline for ASGI response assembly,
    # serialization, and delivery so a deadline expiry can remain structured.
    return max(0.0, budget - min(5.0, budget * 0.1))


def runtime_config():
    variant = os.getenv('C_MODEL_VARIANT', 'CU')
    if variant not in ('CU', 'CW'):
        raise ValueError('C_MODEL_VARIANT must be CU or CW')
    mode = os.getenv('C_INFERENCE_MODE', 'off')
    mapping = os.getenv('C_FEATURE_MAPPING_MODE', 'disabled')
    if mode not in ('off', 'model', 'synthetic'):
        raise ValueError('C_INFERENCE_MODE must be off, model, or synthetic')
    if mode == 'model' and mapping != 'reference_backend_experimental':
        raise ValueError('model mode requires reference_backend_experimental mapping')
    if mode == 'off' and mapping != 'disabled':
        raise ValueError('inference-off mode requires disabled feature mapping')
    if mode == 'synthetic' and mapping not in ('disabled', 'synthetic'):
        raise ValueError('unsupported mapping for synthetic mode')
    reference_id = os.getenv('C_REFERENCE_BACKEND_ID', 'instance1')
    if mode == 'model' and reference_id not in {f'instance{i}' for i in range(1, 6)}:
        raise ValueError('C_REFERENCE_BACKEND_ID must be instance1 through instance5')
    synthetic_ms = finite_ms(os.getenv('C_SYNTHETIC_MS', '450'))
    if not math.isfinite(synthetic_ms):
        raise ValueError('C_SYNTHETIC_MS must be finite and non-negative')
    workers = int(os.getenv('C_INFERENCE_WORKERS', '1'))
    concurrency = int(os.getenv('C_INFERENCE_MAX_CONCURRENCY', '1'))
    queue_capacity = int(os.getenv('C_INFERENCE_QUEUE_CAPACITY', '0'))
    implementation = os.getenv('C_INFERENCE_IMPLEMENTATION', 'pipeline')
    if workers not in (1, 2):
        raise ValueError('C_INFERENCE_WORKERS must be 1 or 2')
    cpus = float(os.getenv('C_INFERENCE_CPUS', '0.5'))
    if cpus not in (0.5, 1.0, 2.0):
        raise ValueError('C_INFERENCE_CPUS must be 0.5, 1.0, or 2.0')
    if not os.getenv('C_INFERENCE_MEM', '512m').strip():
        raise ValueError('C_INFERENCE_MEM must not be empty')
    # Concurrent use of this fitted sklearn/XGBoost pipeline has not been
    # demonstrated safe; retain one execution slot per worker for now.
    if concurrency != 1:
        raise ValueError('C_INFERENCE_MAX_CONCURRENCY must be 1 until model thread-safety is verified')
    if queue_capacity not in (0, 2):
        raise ValueError('C_INFERENCE_QUEUE_CAPACITY must be 0 or 2')
    if implementation not in ('pipeline', 'single_row'):
        raise ValueError('C_INFERENCE_IMPLEMENTATION must be pipeline or single_row')
    if implementation == 'single_row' and mode != 'model':
        raise ValueError('single_row implementation requires model inference mode')
    for name, default, low, high in (
        ('C_RPC_TIMEOUT_MS', 50, 1, 10000),
        ('C_MAX_PENDING', 32, 1, 100000),
        ('C_CIRCUIT_FAILURE_THRESHOLD', 5, 1, 1000),
        ('C_CIRCUIT_OPEN_MS', 250, 1, 60000),
        ('C_CIRCUIT_HALF_OPEN_MAX_PROBES', 1, 1, 16),
    ):
        value = int(os.getenv(name, str(default)))
        if not low <= value <= high:
            raise ValueError(f'{name} is outside its supported range')
    for name in ('C_ROUTING_ENABLED', 'C_SCALING_ENABLED'):
        if os.getenv(name, '0') not in ('0', '1'):
            raise ValueError(f'{name} must be 0 or 1')
        if mode == 'off' and os.getenv(name, '0') == '1':
            raise ValueError(f'{name} requires inference enabled')
    return mode, mapping, workers, concurrency, queue_capacity, implementation


def finite_ms(value):
    result = float(value)
    if not math.isfinite(result) or result < 0:
        raise ValueError('invalid latency')
    return result


def bundle_selection(variant):
    if variant not in ('CU', 'CW'):
        raise ValueError('C_MODEL_VARIANT must be CU or CW')
    return {
        'CU': ('contract.json', 'model.joblib', 'CU__xgboost__T00__100000',
               'd15a490add0d39d3489a9f61861e8adec9c8812e12e8597636314b06d5b250b8'),
        'CW': ('contract.cw.json', 'model-cw.joblib', 'CW__xgboost__T00__400000',
               '99531b48308e63bf0082771235365cb740696bec4c8ee00c97ba2c308719b89d'),
    }[variant]


def validate_contract_identity(contract, variant):
    contract_name, artifact_name, expected_id, expected_sha = bundle_selection(variant)
    if (contract.get('configuration') != variant or contract.get('model_id') != expected_id
            or contract.get('artifact_sha256') != expected_sha
            or contract.get('selection_status') != 'experimental_only'):
        raise ValueError('model variant and runtime contract identity mismatch')
    expected_count = 15 if variant == 'CU' else 12
    if len(contract.get('feature_names', [])) != expected_count:
        raise ValueError('model variant and runtime contract feature count mismatch')
    return contract_name, artifact_name

def load_bundle(path):
    variant = os.getenv('C_MODEL_VARIANT', 'CU')
    contract_name, artifact_name, expected_id, expected_sha = bundle_selection(variant)
    contract = json.loads((path / contract_name).read_text())
    validate_contract_identity(contract, variant)
    names = contract['feature_names']
    if (contract['scope'] != 'reference_backend_conditional_request_estimate_experimental'
            or contract.get('feature_mapping_mode') != 'reference_backend_experimental'
            or FEATURE_MAPPING_MODE != contract.get('feature_mapping_mode')
            or contract['unit'] != 'ms'
            or not contract['target_definition']
            or (contract['prediction_horizon_ms'] is None
                and not contract.get('prediction_horizon_status'))
            or (contract['prediction_horizon_ms'] is not None
                and (type(contract['prediction_horizon_ms']) not in (int, float)
                     or not math.isfinite(contract['prediction_horizon_ms'])
                     or contract['prediction_horizon_ms'] < 0))
            or not isinstance(names, list) or not names
            or not all(isinstance(x, str) and x for x in names)
            or len(names) != len(set(names))):
        raise ValueError('invalid model contract')
    artifact = (path / artifact_name).resolve()
    if not artifact.is_relative_to(path.resolve()):
        raise ValueError('artifact outside bundle')
    with artifact.open('rb') as f:
        digest = hashlib.file_digest(f, 'sha256').hexdigest()
    if digest != contract['artifact_sha256']:
        raise ValueError('artifact checksum mismatch')
    sys.path.insert(0, str(path.resolve()))
    spec = importlib.util.spec_from_file_location('approved_adapter', path / 'adapter.py')
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    model = adapter.load_model(artifact, contract)
    return adapter, model, contract


def initialize():
    global ADAPTER, MODEL, CONTRACT, LOAD_ERROR
    global EFFECTIVE_IMPLEMENTATION, SINGLE_ROW_PREPROCESSOR, IMPLEMENTATION_FALLBACK_REASON
    if MODE == 'model':
        if FEATURE_MAPPING_MODE != 'reference_backend_experimental':
            LOAD_ERROR = 'experimental_mapping_disabled'
            if REQUESTED_IMPLEMENTATION == 'single_row':
                IMPLEMENTATION_FALLBACK_REASON = 'experimental_mapping_disabled'
            print('MODEL_DISABLED', LOAD_ERROR, flush=True)
            return
        try:
            ADAPTER, MODEL, CONTRACT = load_bundle(BUNDLE)
            print('MODEL_READY', json.dumps({
                'variant':MODEL_VARIANT, 'model_id':CONTRACT['model_id'],
                'artifact_sha256':CONTRACT['artifact_sha256'],
                'feature_count':len(CONTRACT['feature_names']),
                'selection_status':CONTRACT['selection_status'],
                'categorical_vocabulary':CONTRACT['_categorical_vocabulary'],
            }, sort_keys=True), flush=True)
            estimator = MODEL.named_steps['model']
            try:
                from threadpoolctl import threadpool_info
                pools = [{'user_api':pool.get('user_api'), 'internal_api':pool.get('internal_api'),
                          'prefix':pool.get('prefix'), 'num_threads':pool.get('num_threads')}
                         for pool in threadpool_info()]
            except Exception:
                pools = None
            print('MODEL_THREADING', json.dumps({
                'estimator_n_jobs': estimator.get_params().get('n_jobs'),
                'OMP_NUM_THREADS': os.getenv('OMP_NUM_THREADS'),
                'OPENBLAS_NUM_THREADS': os.getenv('OPENBLAS_NUM_THREADS'),
                'MKL_NUM_THREADS': os.getenv('MKL_NUM_THREADS'),
                'detected_native_pools': pools,
            }, sort_keys=True), flush=True)
            EFFECTIVE_IMPLEMENTATION = 'pipeline'
            if REQUESTED_IMPLEMENTATION == 'single_row':
                try:
                    SINGLE_ROW_PREPROCESSOR = ADAPTER.build_single_row_preprocessor(MODEL, CONTRACT)
                    from benchmark import expanded_rows
                    parity = ADAPTER.verify_single_row_preprocessor(
                        MODEL, SINGLE_ROW_PREPROCESSOR, expanded_rows(CONTRACT), CONTRACT)
                    print('SINGLE_ROW_PARITY', json.dumps(parity, sort_keys=True), flush=True)
                    if parity['passed']:
                        EFFECTIVE_IMPLEMENTATION = 'single_row'
                    else:
                        IMPLEMENTATION_FALLBACK_REASON = 'startup_parity_failed'
                        SINGLE_ROW_PREPROCESSOR = None
                except Exception as exc:
                    IMPLEMENTATION_FALLBACK_REASON = type(exc).__name__ + ':' + str(exc)
                    SINGLE_ROW_PREPROCESSOR = None
        except Exception as exc:
            LOAD_ERROR = type(exc).__name__
            if REQUESTED_IMPLEMENTATION == 'single_row':
                IMPLEMENTATION_FALLBACK_REASON = 'model_unavailable:' + LOAD_ERROR
            print('MODEL_UNAVAILABLE', repr(exc), flush=True)


def prediction(context):
    if not isinstance(context, dict) or context.get('schema_version') != 1:
        raise ValueError('invalid observation context')
    if MODE == 'synthetic':
        inference_start = time.perf_counter_ns()
        value = finite_ms(os.getenv('C_SYNTHETIC_MS', '450'))
        return dict(predicted_latency_ms=value, source='synthetic', model_id='SYNTHETIC_NOT_ML',
                    inference_ms=(time.perf_counter_ns()-inference_start)/1e6,
                    mapping_mode='synthetic', reference_backend_id='')
    if MODE != 'model' or ADAPTER is None:
        raise RuntimeError('model unavailable')
    feature_mapping_start = time.perf_counter_ns()
    try:
        features = ADAPTER.build_features(context, CONTRACT)
    except ValueError as exc:
        if type(exc).__name__ != 'FeatureMappingError':
            raise InferenceInternalError('feature_mapping', exc) from exc
        message = str(exc).lower()
        if 'stale' in message:
            raise FeatureRequestError('stale_telemetry') from None
        if 'telemetry' in message or 'reference backend' in message or 'serving_features' in message:
            raise FeatureRequestError('missing_telemetry') from None
        raise FeatureRequestError('invalid_features') from None
    except Exception as exc:
        raise InferenceInternalError('feature_mapping', exc) from exc
    feature_mapping_ms = (time.perf_counter_ns()-feature_mapping_start)/1e6
    feature_validation_start = time.perf_counter_ns()
    try:
        ordered = ADAPTER.validate_ordered_features(features, CONTRACT)
    except (ValueError, KeyError, TypeError) as exc:
        raise FeatureRequestError('invalid_features') from exc
    except Exception as exc:
        raise InferenceInternalError('feature_validation', exc) from exc
    feature_validation_ms = (time.perf_counter_ns()-feature_validation_start)/1e6
    if EFFECTIVE_IMPLEMENTATION == 'single_row' and SINGLE_ROW_PREPROCESSOR is not None:
        try:
            value, timings = ADAPTER.predict_single_row_profiled(
                MODEL, SINGLE_ROW_PREPROCESSOR, ordered, CONTRACT, validate=False)
        except Exception as exc:
            raise InferenceInternalError('single_row_transform_or_prediction', exc) from exc
    else:
        # Default reference route remains the fitted Pipeline.predict call.
        try:
            value, timings = ADAPTER.predict_pipeline_profiled(
                MODEL, ordered, CONTRACT, validate=False)
        except Exception as exc:
            raise InferenceInternalError('pipeline_transform_or_prediction', exc) from exc
    try:
        result = dict(predicted_latency_ms=value, source='model', model_id=CONTRACT['model_id'],
                      model_variant=CONTRACT.get('configuration', MODEL_VARIANT),
                      artifact_sha256=CONTRACT.get('artifact_sha256'),
                      feature_count=len(CONTRACT.get('feature_names', [])),
                      feature_build_ms=feature_mapping_ms+feature_validation_ms,
                      feature_mapping_ms=feature_mapping_ms,
                      feature_validation_ms=feature_validation_ms,
                      output_validation_ms=timings['output_validation_ms'],
                      model_path_ms=timings['inference_ms'],
                      inference_ms=timings['inference_ms'],
                      mapping_mode=CONTRACT['feature_mapping_mode'],
                      reference_backend_id=REFERENCE_BACKEND_ID,
                      inference_implementation=EFFECTIVE_IMPLEMENTATION,
                      dataframe_construction_avoided=timings.get('dataframe_construction_avoided', False))
        # These measurements do not exist on the single-row path. Do not emit
        # fabricated zeroes or access pipeline-only timing keys.
        for name in ('dataframe_build_ms', 'pipeline_predict_ms',
                     'preprocessing_ms', 'estimator_prediction_ms'):
            if name in timings:
                result[name] = timings[name]
        return result
    except Exception as exc:
        raise InferenceInternalError('result_construction', exc) from exc


async def app(scope, receive, send):
    global EXECUTOR, WORKERS, MAX_CONCURRENCY, QUEUE_CAPACITY, COORDINATOR
    global REQUESTED_IMPLEMENTATION, EFFECTIVE_IMPLEMENTATION
    if scope['type'] == 'lifespan':
        while True:
            message = await receive()
            if message['type'] == 'lifespan.startup':
                try:
                    (mode, mapping, WORKERS, MAX_CONCURRENCY, QUEUE_CAPACITY,
                     REQUESTED_IMPLEMENTATION) = runtime_config()
                    EXECUTOR = ThreadPoolExecutor(max_workers=MAX_CONCURRENCY,
                                                  thread_name_prefix='model-inference')
                    COORDINATOR = InferenceQueue(EXECUTOR, QUEUE_CAPACITY)
                    print('INFERENCE_CONFIG', json.dumps({
                        'mode': mode, 'feature_mapping_mode': mapping,
                        'model_variant': os.getenv('C_MODEL_VARIANT', 'CU'),
                        'workers': WORKERS, 'max_concurrency_per_worker': MAX_CONCURRENCY,
                        'queue_capacity_per_worker': QUEUE_CAPACITY,
                        'inference_implementation_requested': REQUESTED_IMPLEMENTATION,
                        'cpus': os.getenv('C_INFERENCE_CPUS', '0.5'),
                        'memory_limit': os.getenv('C_INFERENCE_MEM', '512m'),
                        'run_id': os.getenv('C_RUN_ID', 'dev'),
                        'reference_backend_id': REFERENCE_BACKEND_ID,
                        'rpc_timeout_ms': os.getenv('C_RPC_TIMEOUT_MS', '50'),
                        'routing_enabled': os.getenv('C_ROUTING_ENABLED', '0'),
                        'scaling_enabled': os.getenv('C_SCALING_ENABLED', '0'),
                    }, sort_keys=True), flush=True)
                    initialize()
                    print('INFERENCE_IMPLEMENTATION', json.dumps({
                        'model_variant':MODEL_VARIANT,
                        'model_id':CONTRACT.get('model_id') if CONTRACT else None,
                        'artifact_sha256':CONTRACT.get('artifact_sha256') if CONTRACT else None,
                        'feature_count':len(CONTRACT.get('feature_names', [])) if CONTRACT else None,
                        'requested':REQUESTED_IMPLEMENTATION,
                        'effective':EFFECTIVE_IMPLEMENTATION,
                        'fallback_reason':IMPLEMENTATION_FALLBACK_REASON,
                        'preprocessor_audit':(SINGLE_ROW_PREPROCESSOR.audit()
                                              if SINGLE_ROW_PREPROCESSOR else None),
                    }, sort_keys=True), flush=True)
                except Exception as exc:
                    await send({'type':'lifespan.startup.failed','message':str(exc)})
                    return
                await send({'type':'lifespan.startup.complete'})
            elif message['type'] == 'lifespan.shutdown':
                if EXECUTOR is not None:
                    EXECUTOR.shutdown(wait=True, cancel_futures=True)
                await send({'type':'lifespan.shutdown.complete'})
                return
    if scope['type'] != 'http':
        return
    start = time.perf_counter_ns()
    status = 200
    if scope['path'] == '/health' and scope['method'] == 'GET':
        ready = MODE == 'synthetic' or (MODE == 'model' and ADAPTER is not None)
        status = 200 if ready else 503
        result = {'ready':ready, 'mode':MODE, 'feature_mapping_mode':FEATURE_MAPPING_MODE,
                  'reference_backend_id':REFERENCE_BACKEND_ID, 'error':LOAD_ERROR,
                  **(COORDINATOR.snapshot() if COORDINATOR else {})}
    elif scope['path'] != '/predict' or scope['method'] != 'POST':
        status, result = 404, {'error':'not_found'}
    else:
        try:
            data = bytearray()
            while True:
                message = await receive()
                if message['type'] == 'http.disconnect':
                    return
                data.extend(message.get('body', b''))
                if len(data) > 32768:
                    raise ValueError('request too large')
                if not message.get('more_body', False):
                    break
            if COORDINATOR is None:
                raise RuntimeError('inference_not_initialized')
            context = json.loads(data)
            disconnected = asyncio.create_task(receive())
            try:
                inference = asyncio.create_task(COORDINATOR.submit(context, request_budget(scope)))
                done, _ = await asyncio.wait((inference, disconnected), return_when=asyncio.FIRST_COMPLETED)
            except BaseException:
                if 'inference' in locals(): inference.cancel()
                disconnected.cancel()
                raise
            if disconnected in done and disconnected.result().get('type') == 'http.disconnect':
                inference.cancel()  # Active synchronous work retains its permit until it exits.
                return
            disconnected.cancel()
            try:
                result = await inference
            except CapacityRejected:
                status, result = 429, {'error':'inference_overloaded', 'queue_wait_ms':0.0}
            except DeadlineExceeded as exc:
                status, result = 504, {
                    'error':'inference_queued_expired' if exc.queued else 'inference_active_deadline_exceeded',
                    'queue_wait_ms':exc.queue_wait_ms, 'queued_request_expiry':exc.queued}
            if status == 200:
                result['queue_wait_ms'] = result.pop('_queue_wait_ms', 0.0)
            result['request_id'] = context.get('request_id')
            result.setdefault('inference_implementation', EFFECTIVE_IMPLEMENTATION)
        except RuntimeError:
            status, result = 503, {'error':'model_unavailable'}
        except FeatureRequestError as exc:
            status, result = 422, {'error':str(exc)}
        except InferenceInternalError as exc:
            request_id = context.get('request_id') if isinstance(context, dict) else None
            log_internal_exception(request_id, exc.stage, exc)
            status, result = 500, {'error':'internal_inference_error'}
        except (ValueError, KeyError, TypeError):
            status, result = 422, {'error':'invalid_or_unavailable_features'}
        except Exception as exc:
            context_value = locals().get('context')
            request_id = context_value.get('request_id') if isinstance(context_value, dict) else None
            log_internal_exception(request_id, 'request_handler', exc)
            status, result = 500, {'error':'internal_inference_error'}
    # Preserve legacy server_ms: request handling through inference, before final
    # response construction and serialization.
    result.setdefault('inference_implementation', EFFECTIVE_IMPLEMENTATION)
    result['server_ms'] = (time.perf_counter_ns()-start)/1e6
    response_construction_start = time.perf_counter_ns()
    if COORDINATOR is not None:
        result.update({k: v for k, v in COORDINATOR.snapshot().items()
                       if k not in result})
    result.setdefault('capacity_rejection', status == 429)
    result.setdefault('queued_request_expiry', False)
    result.setdefault('service_failure', status >= 500 and not result['queued_request_expiry'])
    result['inference_worker_pid'] = os.getpid()
    response_construction_ms = (time.perf_counter_ns()-response_construction_start)/1e6
    serialization_start = time.perf_counter_ns()
    body = json.dumps(result, allow_nan=False, separators=(',', ':')).encode()
    response_serialization_ms = (time.perf_counter_ns()-serialization_start)/1e6
    server_processing_ms = (time.perf_counter_ns()-start)/1e6
    await send({'type':'http.response.start','status':status,
                'headers':[(b'content-type',b'application/json'),(b'content-length',str(len(body)).encode()),
                           (b'x-inference-response-construction-ms',f'{response_construction_ms:.6f}'.encode()),
                           (b'x-inference-response-serialization-ms',f'{response_serialization_ms:.6f}'.encode()),
                           (b'x-inference-server-processing-ms',f'{server_processing_ms:.6f}'.encode())]})
    await send({'type':'http.response.body','body':body})


class FeatureRequestError(ValueError):
    pass


def sanitized_exception_message(exc, limit=240):
    """Keep diagnostic messages single-line and bounded; never log request bodies."""
    message = ' '.join(str(exc).split())
    for token in ('authorization', 'password', 'secret', 'token'):
        marker = token + '='
        lower_message = message.lower()
        if marker in lower_message:
            message = message[:lower_message.find(marker)] + marker + '<redacted>'
            break
    return message[:limit]


def log_internal_exception(request_id, stage, exc):
    cause = exc.cause if isinstance(exc, InferenceInternalError) else exc
    record = {
        'request_id':request_id,
        'worker_pid':os.getpid(),
        'implementation':EFFECTIVE_IMPLEMENTATION,
        'stage':stage,
        'exception_type':type(cause).__name__,
        'message':sanitized_exception_message(cause),
    }
    print('INFERENCE_ERROR', json.dumps(record, sort_keys=True), flush=True)

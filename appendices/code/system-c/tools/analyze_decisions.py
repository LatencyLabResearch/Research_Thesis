"""Analyze one System C gateway JSONL log; never substitutes for k6 baseline metrics."""
import argparse, collections, json, math, pathlib

FIELD_ALIASES={
    # Current Nginx JSONL field plus the earlier sidecar metric name.
    'queue_wait_ms':('inference_queue_wait_ms','queue_wait_ms'),
}


def number(row,key):
    try:
        n=float(row.get(key,'')); return n if math.isfinite(n) else None
    except (ValueError,TypeError): return None


def metric_number(row,key):
    for field in FIELD_ALIASES.get(key,(key,)):
        value=number(row,field)
        if value is not None:return value
    return None


def summary(values):
    v=sorted(values)
    if not v:return {'n':0}
    def q(p): return v[max(0,math.ceil(p*len(v))-1)]
    return {'n':len(v),'p50':q(.5),'p95':q(.95),'p99':q(.99),'mean':sum(v)/len(v)}


def analyze(rows):
    by_source=collections.Counter(row.get('source') or 'no_valid_prediction' for row in rows)
    out={'requests':len(rows),'prediction_sources':dict(by_source), 'policies':dict(collections.Counter(r.get('policy') for r in rows)),
         'reasons':dict(collections.Counter(r.get('reason') for r in rows)),
         'http_statuses':dict(collections.Counter(r.get('status') for r in rows))}
    eligible=[r for r in rows if r.get('source')=='model' and r.get('clock')=='monotonic_ns']
    out['valid_real_model_high_resolution_rows']=len(eligible)
    for name in ('inference_ms','feature_build_ms','feature_mapping_ms','feature_validation_ms',
                 'dataframe_build_ms','preprocessing_ms','estimator_prediction_ms',
                 'pipeline_predict_ms','output_validation_ms','model_path_ms','queue_wait_ms',
                 'server_ms','response_construction_ms','response_serialization_ms',
                 'server_processing_ms','rpc_ms','rpc_residual_ms','pre_route_ms'):
        vals=[v for r in eligible if (v:=metric_number(r,name)) is not None]
        out[name]=summary(vals)
    attempts=[r for r in rows if r.get('prediction_attempted')=='1' and r.get('clock')=='monotonic_ns']
    out['inference_attempts']=len(attempts)
    out['attempt_timing_ms']={name:summary([v for r in attempts if (v:=metric_number(r,name)) is not None])
        for name in ('queue_wait_ms','server_ms','response_construction_ms',
                     'response_serialization_ms','server_processing_ms','rpc_ms','pre_route_ms')}
    vals=[v for r in eligible if (v:=number(r,'pre_route_ms')) is not None]
    out['real_model_pre_route_under_1ms_fraction']=sum(v<1 for v in vals)/len(vals) if vals else None
    out['real_model_pre_route_p95_under_1ms']=out['pre_route_ms'].get('p95',math.inf)<1 if vals else None
    out['real_model_rpc_residual_negative_count']=sum(1 for r in eligible if (v:=number(r,'rpc_residual_ms')) is not None and v<0)
    for k in ('actual_upstream_s','gateway_total_s'):
        out[k.replace('_s','_ms')]=summary([v*1000 for r in rows if (v:=number(r,k)) is not None])
    out['note']='Gateway actual times are not backend middleware latency. Success-only ML overhead excludes timeouts; also inspect all-request pre-route overhead and prediction coverage.'
    out['all_requests_pre_route_ms']=summary([v for r in rows if r.get('clock')=='monotonic_ns' and (v:=number(r,'pre_route_ms')) is not None])
    return out

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('log',type=pathlib.Path);p.add_argument('--run-id');p.add_argument('--experiment-id');a=p.parse_args()
    # Keep run IDs separate; no mixing of policies/model versions across runs.
    groups=collections.defaultdict(list)
    for line in a.log.open(encoding='utf-8-sig'):
        if not line.strip():continue
        row=json.loads(line)
        if a.run_id and row.get('run_id')!=a.run_id:continue
        if a.experiment_id and row.get('experiment_id')!=a.experiment_id:continue
        groups[(row.get('run_id'),row.get('experiment_id'))].append(row)
    print(json.dumps([{'run_id':k[0],'experiment_id':k[1],**analyze(v)} for k,v in groups.items()],indent=2))

local state=require 'state'
local clock=require 'clock'
local started=clock.ms()
local pool,tele=state.pool(),state.telemetry()
local mode=os.getenv('C_INFERENCE_MODE') or 'off'
local context=require('features').context(pool,tele,state)
local routing_enabled=os.getenv('C_ROUTING_ENABLED')=='1'
local d=ngx.shared.routing_state
local circuit=require 'circuit'
local model_identity=require 'model_identity'
local model_variant=os.getenv('C_MODEL_VARIANT') or 'CU'
local function finite(n) return type(n)=='number' and n==n and n>=0 and n<math.huge end
local prediction,reason
ngx.var.c_capacity_rejection='0';ngx.var.c_queued_expiry='0';ngx.var.c_service_failure='0'
ngx.var.c_clock=clock.resolution
ngx.var.c_run=os.getenv('C_RUN_ID') or 'dev'
ngx.var.c_arrival=tostring(ngx.now()*1000)
if context then
    ngx.var.c_log='1';ngx.var.c_pred_pool=tostring(#pool)
    if mode~='model' and mode~='synthetic' then reason='inference_disabled'
    else
        local token,circuit_reason,cstate,failures=circuit.admit()
        ngx.var.c_circuit_state=cstate or 'UNKNOWN';ngx.var.c_circuit_failures=tostring(failures or 0)
        if not token then reason=circuit_reason
        else
            ngx.ctx.circuit_token=token
            local pending=d:incr('pending',1,0)
            if not pending then
                reason='pending_counter_error';circuit.complete(token,false,false);ngx.ctx.circuit_token=nil
            elseif pending>(tonumber(os.getenv('C_MAX_PENDING')) or 32) then
                d:incr('pending',-1);reason='local_admission_rejected'
                circuit.complete(token,false,false);ngx.ctx.circuit_token=nil
            else
                ngx.var.c_attempted='1';ngx.var.c_pending=tostring(pending)
                ngx.ctx.pending=true
                local begin=clock.ms();ngx.var.c_pred_start=tostring(ngx.now()*1000)
                local ok,res,err,meta=pcall(require('rpc').predict,context)
                local elapsed=clock.ms()-begin
                d:incr('pending',-1);ngx.ctx.pending=false
                ngx.var.c_rpc=string.format('%.6f',elapsed)
                local metrics=type(res)=='table' and res or (type(meta)=='table' and meta or nil)
                if metrics then
                    ngx.var.c_active=tostring(metrics.active_inference_count or '')
                    ngx.var.c_queue_length=tostring(metrics.queue_length or '')
                    ngx.var.c_queue_capacity=tostring(metrics.queue_capacity or '')
                    ngx.var.c_queue_wait=tonumber(metrics.queue_wait_ms) and tostring(metrics.queue_wait_ms) or ''
                    ngx.var.c_capacity_rejection=metrics.capacity_rejection and '1' or '0'
                    ngx.var.c_queued_expiry=metrics.queued_request_expiry and '1' or '0'
                    ngx.var.c_capacity_rejections=tostring(metrics.capacity_rejections or '')
                    ngx.var.c_queued_expiries=tostring(metrics.queued_expiries or '')
                    ngx.var.c_service_failure=metrics.service_failure and '1' or '0'
                    ngx.var.c_implementation=tostring(metrics.inference_implementation or '')
                    ngx.var.c_dataframe_avoided=metrics.dataframe_construction_avoided and '1' or '0'
                    ngx.var.c_server=tostring(metrics.server_ms or '')
                    ngx.var.c_feature_mapping=tostring(metrics.feature_mapping_ms or '')
                    ngx.var.c_pipeline_predict=tostring(metrics.pipeline_predict_ms or '')
                    ngx.var.c_model_path=tostring(metrics.model_path_ms or '')
                    ngx.var.c_response_construction=tostring(metrics.response_construction_ms or '')
                    ngx.var.c_response_serialization=tostring(metrics.response_serialization_ms or '')
                    ngx.var.c_server_processing=tostring(metrics.server_processing_ms or '')
                end
                local valid_mapping=type(res)=='table' and (
                    (mode=='model' and res.mapping_mode=='reference_backend_experimental'
                        and type(res.reference_backend_id)=='string' and res.reference_backend_id:match('^instance[1-5]$'))
                    or (mode=='synthetic' and res.mapping_mode=='synthetic'))
                local validation_error
                if ok then
                    if res==nil then validation_error=nil
                    elseif type(res)~='table' then validation_error='invalid_prediction_response_type'
                    elseif res.request_id~=ngx.var.request_id then validation_error='prediction_request_id_mismatch'
                    elseif res.source~=mode then validation_error='prediction_source_mismatch'
                    elseif not valid_mapping then validation_error='prediction_mapping_mismatch'
                    elseif not finite(res.predicted_latency_ms) then validation_error='invalid_prediction_value'
                    elseif not finite(res.inference_ms) or (mode~='synthetic' and not finite(res.feature_build_ms))
                        or not finite(res.server_ms) then validation_error='invalid_prediction_metrics'
                    elseif mode=='model' then
                        local identity_valid,identity_error=model_identity.validate(res,model_variant)
                        if not identity_valid then validation_error=identity_error end
                    elseif res.model_id~='SYNTHETIC_NOT_ML' then
                        validation_error='synthetic_model_identity_mismatch'
                    end
                end
                local valid=ok and res and res.request_id==ngx.var.request_id and res.source==mode
                    and valid_mapping and finite(res.predicted_latency_ms) and finite(res.inference_ms)
                    and (mode=='synthetic' or finite(res.feature_build_ms))
                    and finite(res.server_ms) and type(res.model_id)=='string'
                    and ((mode=='model' and ((os.getenv('C_MODEL_VARIANT') or 'CU')=='CU'
                            and res.model_id=='CU__xgboost__T00__100000'
                            and res.model_variant=='CU'
                            and res.artifact_sha256=='d15a490add0d39d3489a9f61861e8adec9c8812e12e8597636314b06d5b250b8'
                            and res.feature_count==15)
                        or ((os.getenv('C_MODEL_VARIANT') or 'CU')=='CW'
                            and res.model_id=='CW__xgboost__T00__400000'
                            and res.model_variant=='CW'
                            and res.artifact_sha256=='99531b48308e63bf0082771235365cb740696bec4c8ee00c97ba2c308719b89d'
                            and res.feature_count==12))
                        or (mode=='synthetic' and res.model_id=='SYNTHETIC_NOT_ML'))
                if valid then
                    prediction=res.predicted_latency_ms;circuit.complete(token,true,false);ngx.ctx.circuit_token=nil
                    ngx.var.c_success='1';ngx.var.c_pred_at=tostring(ngx.now()*1000)
                    ngx.var.c_prediction=tostring(prediction);ngx.var.c_source=res.source;ngx.var.c_model=res.model_id
                    ngx.var.c_variant=res.model_variant or '';ngx.var.c_artifact_sha256=res.artifact_sha256 or ''
                    ngx.var.c_feature_count=tostring(res.feature_count or '')
                    ngx.var.c_mapping=res.mapping_mode;ngx.var.c_reference=res.reference_backend_id or ''
                    ngx.var.c_inference=tostring(res.inference_ms);ngx.var.c_features=tostring(res.feature_build_ms)
                    ngx.var.c_server=tostring(res.server_ms);ngx.var.c_residual=string.format('%.6f',elapsed-res.server_ms)
                    ngx.var.c_feature_validation=tostring(res.feature_validation_ms or '')
                    ngx.var.c_worker_pid=tostring(res.inference_worker_pid or '')
                    ngx.var.c_dataframe=tostring(res.dataframe_build_ms or '')
                    ngx.var.c_preprocessing=tostring(res.preprocessing_ms or '')
                    ngx.var.c_estimator=tostring(res.estimator_prediction_ms or '')
                    ngx.var.c_output_validation=tostring(res.output_validation_ms or '')
                    require('trend').record(state.signature(pool),mode,prediction)
                    reason=routing_enabled and 'prediction_ok' or 'shadow_prediction'
                else
                    reason=ok and (validation_error or err or 'invalid_prediction_response') or (type(res)=='table' and res.error or err or 'rpc_exception')
                    if ok and validation_error then
                        ngx.log(ngx.WARN,'prediction response rejected reason=',validation_error,
                            ' model_variant=',model_variant)
                    end
                    if reason=='inference_overloaded' then
                        ngx.var.c_capacity_rejection='1';d:incr('capacity_rejections',1,0)
                    elseif reason=='inference_queued_expired' then ngx.var.c_queued_expiry='1'
                    elseif circuit.is_service_failure(reason) then ngx.var.c_service_failure='1' end
                    circuit.complete(token,false,circuit.is_service_failure(reason));ngx.ctx.circuit_token=nil
                end
            end
        end
    end
else reason='unsupported_endpoint' end
-- A prediction is discarded when the active pool changes while the RPC yields.
local previous_signature=state.signature(pool)
pool,tele=state.pool(),state.telemetry()
if prediction and previous_signature~=state.signature(pool) then prediction=nil;reason='pool_changed_during_inference' end
local threshold=tonumber(os.getenv('C_ROUTING_THRESHOLD_MS')) or 300
local adaptive=routing_enabled and prediction~=nil and prediction>=threshold
ngx.var.instance_count=tostring(#pool)
ngx.var.c_policy=adaptive and 'least_inflight' or 'round_robin'
ngx.var.c_reason=reason or 'unknown'
local peer=state.reserve(state.candidates(pool,tele),adaptive)
ngx.var.c_routing_at=tostring(ngx.now()*1000)
local final_state,failures,pending=circuit.snapshot()
ngx.var.c_circuit_state=final_state;ngx.var.c_circuit_failures=tostring(failures);ngx.var.c_pending=tostring(pending)
if not peer then
    ngx.var.c_reason='no_healthy_backend:'..ngx.var.c_reason
    ngx.var.c_overhead=string.format('%.6f',clock.ms()-started)
    return ngx.exit(503)
end
ngx.ctx.peer=peer;ngx.var.c_selected=peer.id
ngx.var.c_overhead=string.format('%.6f',clock.ms()-started)

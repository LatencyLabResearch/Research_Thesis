-- A minimal bounded HTTP/1.1 client for the private UDS endpoint.
-- ASGI sidecar always returns small Content-Length JSON bodies; no chunked responses.
local json=require 'cjson.safe'
local clock=require 'clock'
local prediction_validation=require 'prediction_validation'
local M={}
function M.predict(context)
    local budget=tonumber(os.getenv('C_RPC_TIMEOUT_MS')) or 50
    local deadline=clock.ms()+budget
    local body,err=json.encode(context)
    if not body then return nil,err end
    local sock=ngx.socket.tcp()
    local function timeout()
        local remaining=deadline-clock.ms()
        if remaining<=0 then return false end
        sock:settimeout(math.max(1,math.ceil(remaining))); return true
    end
    local function remaining_ms() return math.max(0,math.floor(deadline-clock.ms())) end
    local function fail(reason) sock:close(); return nil,reason end
    if not timeout() then return fail('deadline') end
    local ok; ok,err=sock:connect('unix:/run/ml/predict.sock')
    if not ok then return fail('rpc_connection_failure:'..tostring(err)) end
    if not timeout() then return fail('deadline') end
    ok,err=sock:send('POST /predict HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\nX-Inference-Budget-Ms: '..remaining_ms()..'\r\nConnection: keep-alive\r\nContent-Length: '..#body..'\r\n\r\n'..body)
    if not ok then return fail('rpc_send_failure:'..tostring(err)) end
    if not timeout() then return fail('deadline') end
    local line; line,err=sock:receive('*l')
    if not line then return fail(err=='timeout' and 'rpc_status_timeout' or 'rpc_status_read_failure:'..tostring(err)) end
    local status=tonumber(line:match('^HTTP/1%.[01] (%d%d%d)'))
    local length,close,chunked
    local response_timings={}
    for _=1,24 do
        if not timeout() then return fail('deadline') end
        line,err=sock:receive('*l'); if not line then return fail(err=='timeout' and 'rpc_header_timeout' or 'rpc_header_read_failure:'..tostring(err)) end
        if line=='' then break end
        local key,value=line:match('^([^:]+):%s*(.*)$')
        if not key then return fail('bad_header') end
        key=key:lower()
        if key=='content-length' then length=tonumber(value) end
        if key=='connection' and value:lower()=='close' then close=true end
        if key=='transfer-encoding' then chunked=true end
        if key=='x-inference-response-construction-ms' then response_timings.response_construction_ms=tonumber(value) end
        if key=='x-inference-response-serialization-ms' then response_timings.response_serialization_ms=tonumber(value) end
        if key=='x-inference-server-processing-ms' then response_timings.server_processing_ms=tonumber(value) end
    end
    if line~='' or chunked or not length or length<1 or length>16384 or length%1~=0 then return fail('bad_length') end
    if not timeout() then return fail('deadline') end
    local payload; payload,err=sock:receive(length)
    if not payload then return fail(err=='timeout' and 'rpc_body_timeout' or 'rpc_body_read_failure:'..tostring(err)) end
    if close then sock:close() else sock:setkeepalive(30000,32) end
    if clock.ms()>deadline then return nil,'rpc_deadline_exceeded' end
    if status~=200 then
        local rejected=json.decode(payload)
        if type(rejected)=='table' then for k,v in pairs(response_timings) do rejected[k]=v end end
        if status==422 and type(rejected)=='table' and type(rejected.error)=='string' then return nil,rejected.error,rejected end
        if status==429 then return nil,'inference_overloaded',rejected end
        if status==504 then
            return nil,(type(rejected)=='table' and rejected.error) or 'inference_active_deadline_exceeded',rejected
        end
        if status==422 then return nil,'invalid_features',rejected end
        if status==503 then return nil,'model_unavailable',rejected end
        if status==404 then return nil,'unsupported_endpoint',rejected end
        return nil,'inference_http_'..tostring(status),rejected
    end
    local response=json.decode(payload)
    if type(response)~='table' then return nil,'invalid_json' end
    for k,v in pairs(response_timings) do response[k]=v end
    if clock.ms()>deadline then return nil,'rpc_deadline_exceeded' end
    if response.request_id~=context.request_id then return nil,'stale_or_mismatched_request' end
    if not prediction_validation.nonnegative_finite(response.predicted_latency_ms) then
        return nil,'invalid_prediction_value'
    end
    return response
end
return M

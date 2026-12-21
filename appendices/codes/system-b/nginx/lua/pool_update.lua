-- ================================================================
-- pool_update.lua   (System B only)
--
-- Receives POST /internal/pool from the autoscaler and stores the
-- active backend list in shared memory, where balancer.lua reads it.
--
-- Body:  {"pool":[{"id":"instance1","host":"172.18.0.4","port":3001}, ...]}
-- ================================================================
local cjson  = require("cjson.safe")
local shared = ngx.shared.autoscaler

if ngx.req.get_method() ~= "POST" then
    ngx.status = 405
    ngx.say('{"error":"method not allowed"}')
    return ngx.exit(405)
end

ngx.req.read_body()
local body = ngx.req.get_body_data()
if not body then
    ngx.status = 400
    ngx.say('{"error":"empty body"}')
    return ngx.exit(400)
end

local data = cjson.decode(body)
if type(data) ~= "table" or type(data.pool) ~= "table" or #data.pool == 0 then
    ngx.status = 400
    ngx.say('{"error":"pool must be a non-empty array"}')
    return ngx.exit(400)
end

-- Validate every peer before accepting the update
for _, peer in ipairs(data.pool) do
    if type(peer.host) ~= "string" or type(peer.port) ~= "number" then
        ngx.status = 400
        ngx.say('{"error":"each peer needs string host and numeric port"}')
        return ngx.exit(400)
    end
end

local ok, err = shared:set("active_pool", cjson.encode(data.pool))
if not ok then
    ngx.log(ngx.ERR, "[pool_update] shared dict set failed: ", err)
    ngx.status = 500
    ngx.say('{"error":"failed to store pool"}')
    return ngx.exit(500)
end

ngx.log(ngx.NOTICE, "[pool_update] active pool updated: ", #data.pool, " backends")
ngx.header["Content-Type"] = "application/json"
ngx.say(cjson.encode({ status = "ok", backends = #data.pool }))

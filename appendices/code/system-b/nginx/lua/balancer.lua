local balancer = require("ngx.balancer")
local cjson = require("cjson.safe")

local shared = ngx.shared.autoscaler
local idx = shared:incr("rr_index", 1, 0)
local pool_json = shared:get("active_pool")

if not pool_json then
    pool_json = [[
        [
            {"id": "instance1", "host": "instance1", "port": 3001},
            {"id": "instance2", "host": "instance2", "port": 3002}
        ]
    ]]
end

local pool = cjson.decode(pool_json)
if not pool or #pool == 0 then
    ngx.log(ngx.ERR, "[balancer] empty backend pool")
    return ngx.exit(503)
end

local peer = pool[(idx % #pool) + 1]
if not peer or not peer.host or not peer.port then
    ngx.log(ngx.ERR, "[balancer] invalid backend peer")
    return ngx.exit(502)
end

-- Retrieve resolved IP from shared cache or use peer.host directly if already an IP
local target_ip = peer.host
if not target_ip:match("^%d+%.%d+%.%d+%.%d+$") then
    target_ip = shared:get("dns:" .. peer.host) or peer.host
end

local ok, err = balancer.set_current_peer(target_ip, peer.port)
if not ok then
    ngx.log(ngx.ERR, "[balancer] set_current_peer failed for ", target_ip, ": ", err)
    return ngx.exit(502)
end
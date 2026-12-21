-- ================================================================
-- instance_count.lua   (System B only)
--
-- Sets $instance_count from the live autoscaler pool so every
-- proxied request carries X-Instance-Count for the ML dataset.
-- Runs in access_by_lua_file, BEFORE proxy_set_header reads the variable.
-- Resolves any hostnames in the pool to IP addresses for balancer.lua.
-- ================================================================
local cjson    = require("cjson.safe")
local resolver = require("resty.dns.resolver")
local shared   = ngx.shared.autoscaler

-- Helper to resolve container/host names via Docker DNS (127.0.0.11)
local function resolve_to_ip(host)
    if host:match("^%d+%.%d+%.%d+%.%d+$") then
        return host -- Already an IPv4 address
    end

    local cached = shared:get("dns:" .. host)
    if cached then
        return cached
    end

    local r, err = resolver:new{
        nameservers = {"127.0.0.11"},
        retrans = 2,
        timeout = 1000,
    }
    if not r then
        ngx.log(ngx.ERR, "[dns] failed to instantiate resolver: ", err)
        return host
    end

    local answers, err = r:query(host, { qtype = r.TYPE_A })
    if not answers or answers.errcode then
        ngx.log(ngx.ERR, "[dns] failed to resolve host '", host, "': ", err or answers.errstr)
        return host
    end

    for _, ans in ipairs(answers) do
        if ans.address then
            shared:set("dns:" .. host, ans.address, 10) -- Cache IP for 10s
            return ans.address
        end
    end

    return host
end

local pool_json = shared:get("active_pool")
local count = 2  -- matches balancer.lua's fallback pool size

if pool_json then
    local pool = cjson.decode(pool_json)
    if type(pool) == "table" and #pool > 0 then
        count = #pool
        -- Warm resolution cache for all hosts in active_pool
        for _, peer in ipairs(pool) do
            if peer.host then resolve_to_ip(peer.host) end
        end
    end
else
    -- Warm resolution cache for fallback default hostnames
    resolve_to_ip("instance1")
    resolve_to_ip("instance2")
end

ngx.var.instance_count = tostring(count)
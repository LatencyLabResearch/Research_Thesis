
-- Raw observations, NOT a model feature vector. Model team owns the mapping.
local M = {}

local meta = {
    ['GET /api/users/:id'] = {'light', 1, 1},
    ['GET /api/orders/:id'] = {'light', 1, 1},
    ['POST /api/orders'] = {'moderate', 2, 2},
    ['PATCH /api/orders/:id/status'] = {'moderate', 2, 2},
    ['GET /api/reports/user-orders'] = {'heavy', 3, 1},
    ['GET /api/analytics/order-summary'] = {'heavy', 3, 1}
}

function M.context(pool, tele, state)
    local method = ngx.req.get_method()
    local path = ngx.var.uri:gsub('/%d+', '/:id')
    local endpoint = method .. ' ' .. path
    local m = meta[endpoint]

    if not m then
        return nil
    end

    local headers = ngx.req.get_headers()

    -- Always return exactly one value.
    local function h(k)
        local v = headers[k]

        if type(v) == 'string' then
            return v
        end

        return nil
    end

    local content_length = tonumber(h('content-length'))
    local k6_vu_id = tonumber(h('x-concurrent-users'))

    local peers = {}

    for _, p in ipairs(pool) do
        local t = tele[p.id]

        peers[#peers + 1] = {
            id = p.id,
            telemetry = t,
            router_inflight = state.inflight(p.id)
        }
    end

    return {
        schema_version = 1,
        observed_at_ms = ngx.now() * 1000,
        request_id = ngx.var.request_id,

        request = {
            http_method = method,
            endpoint_id = endpoint,
            endpoint_complexity = m[1],
            complexity_score = m[2],
            db_query_count = m[3],

            content_length_bytes = content_length,
            system_label = h('x-system-type'),
            traffic_pattern = h('x-traffic-pattern'),
            workload_type = h('x-workload-type'),
            endpoint_group = h('x-endpoint-group'),
            experiment_id = h('x-experiment-id'),
            test_tool = h('x-test-tool'),
            k6_vu_id = k6_vu_id
        },

        pool = {
            instance_count = #pool,
            peers = peers
        }
    }
end

return M

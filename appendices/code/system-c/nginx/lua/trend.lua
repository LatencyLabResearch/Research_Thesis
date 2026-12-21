local M={}
local d=ngx.shared.predictions
function M.record(signature,source,ms)
    local second=math.floor(ngx.now()); local key=signature..':'..source..':'..second
    -- Bounded one-second buckets; readers use only closed seconds.
    local sum,err=d:incr(key..':sum',ms,0,60)
    if not sum then ngx.log(ngx.ERR,'prediction sum: ',err); return end
    local n; n,err=d:incr(key..':n',1,0,60)
    if not n then ngx.log(ngx.ERR,'prediction count: ',err) end
end
function M.read(signature,source,seconds)
    local last=math.floor(ngx.now())-1; local out={}
    for t=last-seconds+1,last do
        local key=signature..':'..source..':'..t
        local n=d:get(key..':n') or 0; local sum=d:get(key..':sum')
        if n>0 and sum then out[#out+1]={second=t,count=n,mean_ms=sum/n} end
    end
    return {now_second=last+1,pool_signature=signature,source=source,buckets=out}
end
return M

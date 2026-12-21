-- Selection was completed in access phase. No network calls / ML here.
local peer=ngx.ctx.peer
if not peer then return ngx.exit(ngx.ERROR) end
local ok,err=require('ngx.balancer').set_current_peer(peer.ip,peer.port)
if not ok then ngx.log(ngx.ERR,'set_current_peer: ',err); return ngx.exit(ngx.ERROR) end

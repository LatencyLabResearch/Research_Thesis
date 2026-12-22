import Docker from 'dockerode';
import {lookup} from 'node:dns/promises';
import {summarize,decide} from './policy.js';
const env=(k,d)=>process.env[k]??d;
const num=(k,d)=>Number(env(k,d));
const project=env('COMPOSE_PROJECT_NAME','system-c');
const poolURL=env('NGINX_POOL_URL','http://nginx:3100/internal/pool');
const root=new URL(poolURL).origin;
const mode=env('C_INFERENCE_MODE','off');
const featureMappingMode=env('C_FEATURE_MAPPING_MODE','disabled');
const referenceBackendId=env('C_REFERENCE_BACKEND_ID','instance1');
const enabled=env('C_SCALING_ENABLED','0')==='1' && ['model','synthetic'].includes(mode);
const config={upMs:num('C_SCALE_UP_MS',400),downMs:num('C_SCALE_DOWN_MS',150),windowSeconds:num('C_WINDOW_SECONDS',10),
  upHoldMs:num('C_UP_HOLD_MS',10000),downHoldMs:num('C_DOWN_HOLD_MS',30000),cooldownMs:num('C_COOLDOWN_MS',30000),minSamples:num('C_MIN_SAMPLES',20)};
if (!Object.values(config).every(x=>Number.isFinite(x)&&x>0)||config.downMs>=config.upMs||!Number.isInteger(config.windowSeconds)||config.windowSeconds<2||config.windowSeconds>55) throw Error('invalid policy configuration');
const docker=new Docker({socketPath:'/var/run/docker.sock'});
const peers=Array.from({length:5},(_,i)=>({id:`instance${i+1}`,host:`instance${i+1}`,port:3001+i}));
const base=peers.slice(0,2);
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
const log=(event,details={})=>console.log(JSON.stringify({ts:new Date().toISOString(),event,mode,
  feature_mapping_mode:featureMappingMode,reference_backend_id:referenceBackendId,
  run_id:env('C_RUN_ID','dev'),...details}));
let pool=[...base], telemetry={};
let monitorBusy=false;
const state={highSince:null,lowSince:null,lastChange:Date.now()};
const signature=p=>p.map(x=>x.id).sort().join(',');
async function getJSON(url,options={},ms=2000) {
  const response=await fetch(url,{...options,signal:AbortSignal.timeout(ms)});
  if (!response.ok) throw Error(`${url} HTTP ${response.status}`);
  return response.json();
}
async function post(url,body) {return getJSON(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});}
async function container(p) {
  const list=await docker.listContainers({all:true,filters:{label:[`com.docker.compose.project=${project}`,`com.docker.compose.service=${p.id}`]}});
  if (list.length!==1) throw Error(`expected one container for ${p.id}`);
  return docker.getContainer(list[0].Id);
}
async function inspectRunning(p) {return (await (await container(p)).inspect()).State.Running;}
async function probe(p) {
  try {
    const {address}=await lookup(p.host,{family:4});
    const url=`http://${address}:${p.port}`;
    await getJSON(`${url}/health`,{},750);
    let m={};
    try {m=await getJSON(`${url}/metrics`,{},750);} catch {}
    return {healthy:true,ip:address,observed_at_ms:Date.now(),cpu:m.cpu,mem:m.mem,event_loop_lag_ms:m.eventLoopLagMs,uptime:m.uptime,
      serving_features:m.serving_features??null};
  } catch {return {healthy:false,observed_at_ms:Date.now()};}
}
async function monitor() {
  if (monitorBusy) return;
  monitorBusy=true;
  try {
    // Probe only current pool. A candidate is explicitly probed before addition.
    const snapshot=[...pool];
    const entries=await Promise.all(snapshot.map(async p=>[p.id,await probe(p)]));
    const current=signature(pool);
    if (current!==signature(snapshot)) return; // discard stale topology snapshot
    telemetry=Object.fromEntries(entries);
    await post(`${root}/internal/telemetry`,telemetry);
    log('telemetry',{pool:pool.map(p=>p.id),telemetry});
    // Re-publish following nginx restart; don't overwrite concurrent pool changes.
    const remote=await getJSON(`${poolURL}/status`);
    if (!changing && current===signature(pool) && signature(remote)!==current) await publish(pool);
  } catch(e) {log('monitor_error',{error:e.message});}
  finally {monitorBusy=false;}
}
let changing=false;
async function publish(next) {
  // A lost POST response does not establish failure: inspect authoritative pool.
  try {await post(poolURL,{pool:next});} catch(e) {
    const remote=await getJSON(`${poolURL}/status`);
    if (signature(remote)!==signature(next)) throw e;
  }
  pool=[...next];
}
async function startOne() {
  const target=peers.find(p=>!pool.some(x=>x.id===p.id));
  if (!target) return;
  const c=await container(target);
  if (!(await c.inspect()).State.Running) await c.start();
  log('container_start',{instance:target.id});
  const deadline=Date.now()+45000;
  let h;
  do {h=await probe(target);if(h.healthy) break;await sleep(1000);} while(Date.now()<deadline);
  if (!h.healthy) throw Error(`startup health timeout ${target.id}`);
  // Add health observation before activating peer. The next monitor refreshes it.
  await post(`${root}/internal/telemetry`,{...telemetry,[target.id]:h});
  const before=pool.length;
  await publish([...pool,target]);
  log('scale_up',{instance:target.id,before,after:pool.length});
}
async function stopOne() {
  const victim=[...pool].reverse().find(p=>!base.some(x=>x.id===p.id));
  if (!victim) return;
  const before=pool.length;
  // Pool removal must be acknowledged before stopping a container.
  await publish(pool.filter(p=>p.id!==victim.id));
  log('drain_start',{instance:victim.id,before,after:pool.length});
  await sleep(5000);
  const deadline=Date.now()+35000;
  let drained=false;
  while(Date.now()<deadline) {
    const counts=await getJSON(`${root}/internal/inflight`);
    if (counts[victim.id]===0) {drained=true;break;}
    await sleep(500);
  }
  if (!drained) {
    // Preserve availability; do not kill potentially in-flight work.
    const h=await probe(victim);
    if (h.healthy) {await post(`${root}/internal/telemetry`,{...telemetry,[victim.id]:h});await publish([...pool,victim]);}
    log('drain_aborted',{instance:victim.id});return;
  }
  await (await container(victim)).stop({t:10});
  log('scale_down',{instance:victim.id,before,after:pool.length});
}
async function scalingCycle() {
  let stats=null;
  try {
    if (['model','synthetic'].includes(mode)) {
      const w=await getJSON(`${root}/internal/predictions?source=${mode}&seconds=${config.windowSeconds}`);
      if(w.pool_signature===signature(pool)) stats=summarize(w,config);
    }
    const healthy=pool.every(p=>telemetry[p.id]?.healthy && Date.now()-telemetry[p.id].observed_at_ms<num('C_HEALTH_TTL_MS',5000));
    const choice=decide(config,state,{stats,activeCount:pool.length,enabled,healthy},Date.now());
    log('scaling_decision',{...choice,stats,pool:pool.map(p=>p.id)});
    if(choice.action==='hold') return;
    changing=true;
    // Avoid concurrent pool writes from monitor's reconciliation.
    while(monitorBusy) await sleep(10);
    try {if(choice.action==='up') await startOne();else await stopOne();}
    finally {changing=false;state.lastChange=Date.now();state.highSince=null;state.lowSince=null;}
  } catch(e) {log('scaling_error',{error:e.message});state.highSince=null;state.lowSince=null;}
}
async function main() {
  // Preserve healthy running standby instances across controller restarts.
  for(const p of peers.slice(2)) if(await inspectRunning(p)) pool.push(p);
  // In a fresh run, only base containers were started by Compose.
  // Wait for control endpoint; then publish observed running pool.
  while(true) {try {await publish(pool);break;} catch(e){log('startup_wait',{error:e.message});await sleep(1000);}}
  await monitor();
  setInterval(monitor,num('C_MONITOR_INTERVAL_MS',1000));
  log('controller_ready',{config,enabled,pool:pool.map(p=>p.id)});
  while(true) {await scalingCycle();await sleep(5000);}
}
main().catch(e=>{log('fatal',{error:e.message});process.exit(1);});

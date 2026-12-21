import Docker from "dockerode";
import fetch from "node-fetch";

// ── Config (all overridable via environment) ──────────────
const env = (k, d) => process.env[k] ?? d;

const POLL_INTERVAL_MS         = Number(env("POLL_INTERVAL_MS", 5000));
const CPU_SCALE_UP_THRESHOLD   = Number(env("CPU_SCALE_UP_THRESHOLD", 70));
const CPU_SCALE_DOWN_THRESHOLD = Number(env("CPU_SCALE_DOWN_THRESHOLD", 40));
const SCALE_UP_COOLDOWN_MS     = Number(env("SCALE_UP_COOLDOWN_MS", 30000));
const SCALE_DOWN_COOLDOWN_MS   = Number(env("SCALE_DOWN_COOLDOWN_MS", 30000));
const FAST_SCALE_UP_CPU        = Number(env("FAST_SCALE_UP_CPU", 85));
const FAST_SCALE_UP_COOLDOWN_MS = Number(env("FAST_SCALE_UP_COOLDOWN_MS", 10000));

// Control port of the OpenResty container (see system-b/nginx/nginx.conf)
const NGINX_POOL_URL = env("NGINX_POOL_URL", "http://nginx:3100/internal/pool");

// Docker Compose project name, used to find containers exactly (not by fuzzy match)
const COMPOSE_PROJECT = env("COMPOSE_PROJECT_NAME", "system-b");

// ── Instances ─────────────────────────────────────────────
const BASE_INSTANCES = [
  { id: "instance1", host: "instance1", port: 3001 },
  { id: "instance2", host: "instance2", port: 3002 },
];
const STANDBY_INSTANCES = [
  { id: "instance3", host: "instance3", port: 3003 },
  { id: "instance4", host: "instance4", port: 3004 },
  { id: "instance5", host: "instance5", port: 3005 },
];
const BASE_IDS = new Set(BASE_INSTANCES.map((i) => i.id));

// ── State ─────────────────────────────────────────────────
const docker = new Docker({ socketPath: "/var/run/docker.sock" });

let activePool = [...BASE_INSTANCES];
let standbyPool = [...STANDBY_INSTANCES];
let belowSince = null;
let inCycle = false;
let lastScaleUpTime = 0;

// ── Helpers ───────────────────────────────────────────────
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const ts = () => new Date().toISOString();
const log = (...a) => console.log(`[${ts()}] [autoscaler]`, ...a);

async function safeFetch(url, options = {}, timeoutMs = 5000) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    return await fetch(url, { ...options, signal: controller.signal });
  } finally {
    clearTimeout(timer);
  }
}

// Find a container by its compose service label (exact match, survives restarts)
async function getContainer(serviceName) {
  const list = await docker.listContainers({
    all: true,
    filters: JSON.stringify({
      label: [
        `com.docker.compose.project=${COMPOSE_PROJECT}`,
        `com.docker.compose.service=${serviceName}`,
      ],
    }),
  });
  if (!list.length) throw new Error(`Container not found for service: ${serviceName}`);
  return docker.getContainer(list[0].Id);
}

// ── Instance control ──────────────────────────────────────
async function waitUntilHealthy(instance, timeoutMs = 45000) {
  const url = `http://${instance.host}:${instance.port}/health`;
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const res = await safeFetch(url, {}, 2000);
      if (res.ok) return;
    } catch { /* not up yet */ }
    await sleep(1000);
  }
  throw new Error(`${instance.id} failed health check`);
}

async function startInstance(instance) {
  log(`starting ${instance.id}...`);
  const container = await getContainer(instance.id);
  await container.start();
  await waitUntilHealthy(instance);
  log(`${instance.id} is healthy`);
}

async function stopInstance(instance) {
  log(`stopping ${instance.id}...`);
  const container = await getContainer(instance.id);
  await container.stop({ t: 10 });
  log(`${instance.id} stopped`);
}

// ── Metrics ───────────────────────────────────────────────
async function fetchCpu(instance) {
  try {
    const res = await safeFetch(`http://${instance.host}:${instance.port}/metrics`, {}, 2000);
    if (!res.ok) return null;
    const data = await res.json();
    return typeof data.cpu === "number" ? data.cpu : null;
  } catch {
    return null;
  }
}

// ── Nginx sync ────────────────────────────────────────────
// Hostnames are pushed as-is; OpenResty resolves them through Docker DNS,
// so a restarted container with a new IP keeps working.
async function pushPoolToNginx(pool) {
  const body = JSON.stringify({
    pool: pool.map(({ id, host, port }) => ({ id, host, port })),
  });
  for (let attempt = 1; attempt <= 5; attempt++) {
    try {
      const res = await safeFetch(NGINX_POOL_URL, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body,
      });
      if (res.ok) {
        log(`pool -> ${pool.map((p) => p.id).join(", ")}`);
        return true;
      }
      log(`nginx pool update rejected (HTTP ${res.status}), attempt ${attempt}/5`);
    } catch (err) {
      log(`nginx pool update failed: ${err.message}, attempt ${attempt}/5`);
    }
    await sleep(2000);
  }
  return false;
}

// ── Main cycle ────────────────────────────────────────────
async function runCycle() {
  if (inCycle) return;
  inCycle = true;

  try {
    const results = await Promise.all(
      activePool.map(async (i) => ({ id: i.id, cpu: await fetchCpu(i) }))
    );

    // Ignore instances that did not answer instead of counting them as 0% CPU
    const valid = results.filter((r) => r.cpu !== null);
    if (!valid.length) {
      log("no instance answered /metrics, skipping cycle");
      return;
    }

    const avg = valid.reduce((s, r) => s + r.cpu, 0) / valid.length;
    log(
      `CPU -> ${results.map((r) => `${r.id}=${r.cpu === null ? "n/a" : r.cpu.toFixed(1) + "%"}`).join(" | ")}` +
        `  avg=${avg.toFixed(1)}%  active=${activePool.length}`
    );

    // ── Scale up ──
    if (avg >= CPU_SCALE_UP_THRESHOLD && standbyPool.length > 0) {
      const required = avg >= FAST_SCALE_UP_CPU ? FAST_SCALE_UP_COOLDOWN_MS : SCALE_UP_COOLDOWN_MS;
      const since = Date.now() - lastScaleUpTime;
      if (since < required) {
        log(`scale-up cooldown (${Math.ceil((required - since) / 1000)}s left)`);
        return;
      }

      const target = standbyPool.shift();
      try {
        await startInstance(target);
        activePool.push(target);
        await pushPoolToNginx(activePool);
        belowSince = null;
        lastScaleUpTime = Date.now();
        log(`scaled UP -> ${target.id}`);
      } catch (err) {
        standbyPool.unshift(target);
        log(`scale-up failed: ${err.message}`);
      }
      return;
    }

    // ── Scale down ──
    if (avg < CPU_SCALE_DOWN_THRESHOLD && activePool.length > BASE_INSTANCES.length) {
      if (!belowSince) { belowSince = Date.now(); return; }
      if (Date.now() - belowSince < SCALE_DOWN_COOLDOWN_MS) return;

      const victim = [...activePool].reverse().find((i) => !BASE_IDS.has(i.id));
      if (!victim) { belowSince = null; return; }

      // Remove from Nginx first, let in-flight requests drain, then stop
      activePool = activePool.filter((i) => i.id !== victim.id);
      await pushPoolToNginx(activePool);
      await sleep(5000);

      try {
        await stopInstance(victim);
        standbyPool.push(victim);
        log(`scaled DOWN -> removed ${victim.id}`);
      } catch (err) {
        log(`scale-down failed: ${err.message}`);
      }
      belowSince = Date.now();
      return;
    }

    belowSince = null;
  } catch (err) {
    log(`cycle error: ${err.message}`);
  } finally {
    inCycle = false;
  }
}

// ── Startup ───────────────────────────────────────────────
async function main() {
  log(`starting (project=${COMPOSE_PROJECT}, up>=${CPU_SCALE_UP_THRESHOLD}%, down<${CPU_SCALE_DOWN_THRESHOLD}%)`);

  // Ensure standby instances are stopped so every run starts from the base pool
  for (const instance of STANDBY_INSTANCES) {
    try {
      const container = await getContainer(instance.id);
      const info = await container.inspect();
      if (info.State.Running) {
        log(`stopping standby ${instance.id}...`);
        await container.stop({ t: 5 });
      }
    } catch (err) {
      log(`could not check ${instance.id}: ${err.message}`);
    }
  }

  if (!(await pushPoolToNginx(activePool))) {
    log("WARNING: initial pool push failed; balancer will use its built-in base pool");
  }

  log("running...");
  while (true) {
    await runCycle();
    await sleep(POLL_INTERVAL_MS);
  }
}

process.on("SIGTERM", () => { log("SIGTERM, exiting"); process.exit(0); });
process.on("SIGINT",  () => { log("SIGINT, exiting");  process.exit(0); });

main().catch((err) => { console.error("[autoscaler] fatal:", err); process.exit(1); });

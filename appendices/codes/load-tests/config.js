/**
 * Shared configuration for every Exp_XX.js script.
 * Values come from environment variables (loaded from .env by run.ps1 / run.sh,
 * or passed manually with `k6 run -e KEY=VALUE`).
 */

// Target system label sent in the x-system-type header (e.g. system-a, system-b)
export const SYSTEM_TYPE = __ENV.SYSTEM_TYPE || 'system-a';

// Base URL of the API under test (no trailing slash)
export const BASE_URL = (__ENV.BASE_URL || 'http://localhost:3000').replace(/\/+$/, '');

// Tool label sent in the x-test-tool header
export const TEST_TOOL = __ENV.TEST_TOOL || 'k6';

// Builds the tagging headers used for every request.
// Must be called inside the default function (uses __VU).
export function baseHeaders({ experimentId, pattern, workload, group }) {
  return {
    'Content-Type':       'application/json',
    'x-system-type':      SYSTEM_TYPE,
    'x-traffic-pattern':  pattern,
    'x-workload-type':    workload,
    'x-endpoint-group':   group,
    'x-test-tool':        TEST_TOOL,
    'x-experiment-id':    experimentId,
    'x-concurrent-users': String(__VU),
  };
}

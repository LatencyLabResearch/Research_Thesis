/**
 * Exp_21 - Burst Load, All Endpoints, Combined
 * Users   : 100 -> 1000 sudden spike
 * Duration: 5 minutes
 * Pattern : Burst
 * Traffic Distribution: L1:30%, L2:30%, M1:15%, M2:15%, H1:5%, H2:5%
 *   [0.00,0.30) L1 | [0.30,0.60) L2 | [0.60,0.75) M1 | [0.75,0.90) M2 | [0.90,0.95) H1 | [0.95,1.00) H2
 *
 * Stage design mirrors the isolated burst experiments (Exp_13 - Exp_18).
 * At 1000 VUs the system is under extreme stress. Thresholds are relaxed
 * to capture behaviour, not to "pass" the test.
 */

import http from 'k6/http';
import { sleep, check } from 'k6';
import { BASE_URL, baseHeaders } from './config.js';

export const options = {
  vus: 100,
  stages: [
    { duration: '30s', target: 100  }, // pre-spike baseline
    { duration: '30s', target: 1000 }, // burst spike
    { duration: '4m',  target: 1000 }, // post-spike observation
  ],
  thresholds: {
    http_req_duration: ['p(95)<6000'],
    http_req_failed:   ['rate<0.2'],
  },
};

function headersFor(group) {
  return baseHeaders({
    experimentId: 'Exp-21',
    pattern: 'burst',
    workload: 'combined',
    group,
  });
}

export default function () {
  const roll = Math.random(); // uniform [0, 1)

  if (roll < 0.30) {
    // L1: GET /api/users/:id (30 %)
    const userId = Math.floor(Math.random() * 20) + 1;
    const headers = headersFor('lightweight');
    const res = http.get(`${BASE_URL}/api/users/${userId}`, { headers });
    check(res, {
      '[L1] status 200': (r) => r.status === 200,
    });

  } else if (roll < 0.60) {
    // L2: GET /api/orders/:id (30 %)
    const orderId = Math.floor(Math.random() * 200) + 1;
    const headers = headersFor('lightweight');
    const res = http.get(`${BASE_URL}/api/orders/${orderId}`, { headers });
    check(res, {
      '[L2] status 200': (r) => r.status === 200,
    });

  } else if (roll < 0.75) {
    // M1: POST /api/orders (15 %)
    const headers = headersFor('medium');
    const payload = JSON.stringify({
      user_id: Math.floor(Math.random() * 20) + 1, // 1-20
      product: `product-${Math.floor(Math.random() * 1000)}`,
      quantity: Math.floor(Math.random() * 10) + 1, // 1-10
      amount: Number((Math.random() * 100 + 1).toFixed(2)), // 1.00-100.99
    });
    const res = http.post(`${BASE_URL}/api/orders`, payload, { headers });
    check(res, {
      '[M1] status 201': (r) => r.status === 201,
    });

  } else if (roll < 0.90) {
    // M2: PATCH /api/orders/:id/status (15 %)
    const orderId = Math.floor(Math.random() * 200) + 1;
    const headers = headersFor('medium');
    const payload = JSON.stringify({ status: 'processing' });
    const res = http.patch(`${BASE_URL}/api/orders/${orderId}/status`, payload, { headers });
    check(res, {
      '[M2] status 200': (r) => r.status === 200,
    });

  } else if (roll < 0.95) {
    // H1: GET /api/reports/user-orders (5 %)
    const headers = headersFor('heavy');
    const res = http.get(`${BASE_URL}/api/reports/user-orders`, { headers });
    check(res, {
      '[H1] status 200': (r) => r.status === 200,
    });

  } else {
    // H2: GET /api/analytics/order-summary (5 %)
    const headers = headersFor('heavy');
    const res = http.get(`${BASE_URL}/api/analytics/order-summary`, { headers });
    check(res, {
      '[H2] status 200': (r) => r.status === 200,
    });
  }

  sleep(1);
}

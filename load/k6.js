// Load test for the gateway (docs/SCALING.md). Measures gateway overhead with the mock
// provider, so provider latency doesn't hide it.
//
//   docker run --rm -i --network host -e BASE_URL=http://127.0.0.1:8080 \
//     -e RATE=500 -e DURATION=60s grafana/k6 run - < load/k6.js
//
// Env: BASE_URL, GATEWAY_KEY (demo key by default), RATE (req/s), DURATION, STREAM_RATIO.
import http from "k6/http";
import { check } from "k6";
import { Trend } from "k6/metrics";

const BASE_URL = __ENV.BASE_URL || "http://127.0.0.1:8080";
const KEY = __ENV.GATEWAY_KEY || "ag-demo-key-change-me";
const RATE = Number(__ENV.RATE || 200);
const STREAM_RATIO = Number(__ENV.STREAM_RATIO || 0.2);

const overhead = new Trend("gateway_overhead_ms", true);

export const options = {
  scenarios: {
    steady: {
      executor: "constant-arrival-rate",
      rate: RATE,
      timeUnit: "1s",
      duration: __ENV.DURATION || "60s",
      preAllocatedVUs: Math.max(50, RATE),
      maxVUs: RATE * 4,
    },
  },
  thresholds: {
    http_req_failed: ["rate<0.001"],
    "http_req_duration{kind:chat}": ["p(99)<250"],
  },
};

const PROMPTS = [
  "Summarise this ticket: printer offline since Monday, email alice@example.com",
  "What is the capital of France?",
  "Please refactor this function to remove the duplicated branch",
  "Translate 'good morning' to Spanish",
];

export default function () {
  const stream = Math.random() < STREAM_RATIO;
  const body = JSON.stringify({
    model: "agentgate/auto",
    stream: stream,
    messages: [{ role: "user", content: PROMPTS[__ITER % PROMPTS.length] }],
  });
  const res = http.post(`${BASE_URL}/v1/chat/completions`, body, {
    headers: {
      Authorization: `Bearer ${KEY}`,
      "Content-Type": "application/json",
      "X-AgentGate-Run": `k6-${__VU}`,
    },
    tags: { kind: "chat" },
  });
  check(res, { "status 200": (r) => r.status === 200 });
  overhead.add(res.timings.duration);
}

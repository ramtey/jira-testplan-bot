// Calculator API load check (n37 phase 1). Run it through `testplan load-check`,
// never by hand: the wrapper checks the host, the caps, the time window, the
// kill switch and the approval token, then writes the plan this script reads.
//
// Endpoints (agent-calculator api-types):
//   GET  /v1/calculators/:calculatorId   no query at all, so the address and price
//                                        fields that make getCalculator call the
//                                        property (Spoke) and fees integrations are
//                                        never sent; every response must report
//                                        integrationInfo.*.status == "skipped"
//   POST /v1/calculations/preview        pure engine compute, writes nothing
//   POST /v1/calculations                creates a draft row; weight 0 unless the
//                                        wrapper was given --include-create
//
// Inputs (environment only; the wrapper runs k6 with a minimal environment):
//   LOAD_PLAN          path of plan.json (written by the wrapper)
//   LOAD_BEARER_TOKEN  the QA account's bearer token; never logged
//   LOAD_SUMMARY_DIR   where handleSummary writes k6-summary.json
//
// The caps are checked again here, so a hand-edited plan still cannot exceed
// them: 5 RPS, 10 VUs, 10 minutes. Raising a ceiling is a reviewed commit to
// this file and to src/app/load_check.py together.
import http from "k6/http";
import { check } from "k6";
import { Rate, Trend, Counter } from "k6/metrics";

const CEILING_RPS = 5;
const CEILING_VUS = 10;
const CEILING_DURATION_S = 600;
// Query keys that make getCalculator call an outside integration.
const INTEGRATION_TRIGGER_KEYS = [
  "street", "city", "state", "zip", "county", "unitNumber",
  "price", "downPayment", "downPaymentPercent", "transferTaxPayor",
];

const plan = JSON.parse(open(__ENV.LOAD_PLAN));

function seconds(d) {
  const m = /^(\d+)s$/.exec(String(d));
  if (!m) throw new Error(`stage duration must be whole seconds like "60s", got ${d}`);
  return Number(m[1]);
}

function hostOf(url) {
  const m = /^https?:\/\/([^/:?#]+)/i.exec(url);
  return m ? m[1].toLowerCase() : "";
}

function assertPlanSafe(p) {
  const host = hostOf(p.base_url);
  const loopback = host === "127.0.0.1" || host === "localhost";
  if (p.env === "local") {
    if (!loopback) throw new Error(`env local only runs against localhost, not ${host}`);
  } else {
    if (loopback || host.includes("prod")) throw new Error(`refused host ${host}`);
    const first = host.split(".")[0].split("-");
    if (!first.includes(p.env)) throw new Error(`host ${host} is not a ${p.env} host`);
    if (!["staging", "integ"].includes(p.env)) throw new Error(`refused env ${p.env}`);
  }
  if (p.max_vus > CEILING_VUS) throw new Error(`max_vus ${p.max_vus} > ${CEILING_VUS}`);
  if (p.pre_allocated_vus > p.max_vus) throw new Error("pre_allocated_vus > max_vus");
  let total = 0;
  for (const s of p.stages) {
    if (s.target > CEILING_RPS) throw new Error(`stage rate ${s.target} > ${CEILING_RPS} RPS`);
    total += seconds(s.duration);
  }
  if (p.start_rate > CEILING_RPS) throw new Error("start_rate over the ceiling");
  if (total > CEILING_DURATION_S) throw new Error(`run ${total}s > ${CEILING_DURATION_S}s`);
  for (const k of Object.keys(p.get_query || {})) {
    if (INTEGRATION_TRIGGER_KEYS.includes(k)) throw new Error(`query key ${k} would call an outside integration`);
  }
}
assertPlanSafe(plan);

const t = plan.thresholds;
const abort = (threshold, delay) => ({ threshold, abortOnFail: true, delayAbortEval: delay });
const endpoints = Object.keys(plan.weights).filter((k) => plan.weights[k] > 0);

const thresholds = {
  http_req_failed: [abort(`rate<${t.error_rate}`, t.delay_abort_eval)],
  // Longest run of consecutive 5xx answers one VU has seen.
  server_error_streak: [abort(`max<=${t.max_5xx_streak}`, "0s")],
  // Any "used" integration means the request reached Spoke or fees: stop at once.
  integration_used: [abort("rate==0", "0s")],
};
for (const e of endpoints) {
  thresholds[`http_req_duration{endpoint:${e}}`] = [abort(`p(95)<${t.p95_ms}`, t.delay_abort_eval)];
  thresholds[`http_reqs{endpoint:${e}}`] = ["count>=0"]; // per-endpoint counts in the summary
}

export const options = {
  scenarios: {
    load_check: {
      executor: "ramping-arrival-rate",
      startRate: plan.start_rate,
      timeUnit: "1s",
      preAllocatedVUs: plan.pre_allocated_vus,
      maxVUs: plan.max_vus,
      stages: plan.stages,
      gracefulStop: "10s",
    },
  },
  thresholds,
  summaryTrendStats: ["avg", "min", "med", "max", "p(90)", "p(95)", "p(99)", "count"],
  discardResponseBodies: false,
  noConnectionReuse: false,
  userAgent: "testplan-load-check/1 (n37)",
};

const serverErrorStreak = new Trend("server_error_streak");
const integrationUsed = new Rate("integration_used");
const http5xx = new Counter("http_5xx");
let streak = 0; // per VU

function headers(json) {
  const h = { Authorization: `Bearer ${__ENV.LOAD_BEARER_TOKEN}`, Accept: "application/json" };
  if (json) h["Content-Type"] = "application/json";
  return h;
}

function pick() {
  const total = endpoints.reduce((n, e) => n + plan.weights[e], 0);
  let r = Math.random() * total;
  for (const e of endpoints) {
    r -= plan.weights[e];
    if (r < 0) return e;
  }
  return endpoints[endpoints.length - 1];
}

function track(res) {
  if (res.status >= 500) {
    streak += 1;
    http5xx.add(1);
    serverErrorStreak.add(streak);
  } else {
    streak = 0;
  }
}

function getCalculator() {
  const url = `${plan.base_url}/v1/calculators/${encodeURIComponent(plan.calculator_id)}`;
  const res = http.get(url, {
    headers: headers(false),
    tags: { endpoint: "get_calculator", name: "GET /v1/calculators/:calculatorId" },
    timeout: plan.request_timeout,
  });
  track(res);
  let info = null;
  try { info = res.status === 200 ? res.json("integrationInfo") : null; } catch (_) { info = null; }
  const used = !!info && Object.values(info).some((v) => v && v.status === "used");
  integrationUsed.add(used);
  check(res, {
    "get_calculator 200": (r) => r.status === 200,
    "get_calculator integrations skipped": () => res.status !== 200 || !used,
  });
}

function preview() {
  const res = http.post(`${plan.base_url}/v1/calculations/preview`, JSON.stringify(plan.preview_body), {
    headers: headers(true),
    tags: { endpoint: "preview", name: "POST /v1/calculations/preview" },
    timeout: plan.request_timeout,
  });
  track(res);
  check(res, { "preview 200": (r) => r.status === 200 });
}

function create() {
  const res = http.post(`${plan.base_url}/v1/calculations`, JSON.stringify(plan.create_body), {
    headers: headers(true),
    tags: { endpoint: "create", name: "POST /v1/calculations" },
    timeout: plan.request_timeout,
  });
  track(res);
  check(res, { "create 201": (r) => r.status === 201 });
}

const CALLS = { get_calculator: getCalculator, preview, create };

export default function () {
  CALLS[pick()]();
}

export function handleSummary(data) {
  const out = {};
  out[`${__ENV.LOAD_SUMMARY_DIR}/k6-summary.json`] = JSON.stringify(data, null, 2);
  const reqs = data.metrics.http_reqs ? data.metrics.http_reqs.values.count : 0;
  out.stdout = `k6 finished: ${reqs} requests; summary written to k6-summary.json\n`;
  return out;
}

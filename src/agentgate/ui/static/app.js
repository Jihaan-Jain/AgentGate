// AgentGate trace UI. Trace content is untrusted: every value is rendered with text nodes
// (el() below); this file never assigns HTML strings to the DOM.
"use strict";

const KEY = "agentgate.adminKey";
const view = document.getElementById("view");
const errorBox = document.getElementById("error");

// el("td", {className: "num"}, "text", childNode) -> element; strings become text nodes.
function el(tag, props, ...children) {
  const node = document.createElement(tag);
  Object.assign(node, props || {});
  for (const child of children) {
    if (child === null || child === undefined) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

function showError(message) {
  errorBox.textContent = message;
  errorBox.hidden = !message;
}

async function api(path) {
  const resp = await fetch("/admin" + path, {
    headers: { Authorization: "Bearer " + (sessionStorage.getItem(KEY) || "") },
  });
  const body = await resp.json().catch(() => ({}));
  if (!resp.ok) throw new Error(resp.status + ": " + (body.detail || resp.statusText));
  return body;
}

const fmtCost = (usd) => "$" + Number(usd).toFixed(6);
const fmtTime = (iso) => new Date(iso).toLocaleString(undefined,
  { dateStyle: "medium", timeStyle: "medium" });
const fmtMs = (ms) => (ms === null || ms === undefined ? "-" : ms + " ms");
// Runs are scoped by gateway key (ADR-0013), so a run is addressed as key/run.
const runPath = (key, id) => encodeURIComponent(key) + "/" + encodeURIComponent(id);
const runLink = (key, id) => el("a", { href: "#/run/" + runPath(key, id) }, id);

function statusCell(status) {
  const cls = status === "ok" ? "status-ok"
    : ["policy_denied", "budget_exceeded", "rate_limited"].includes(status) ? "status-deny"
    : "status-err";
  return el("td", { className: "status " + cls }, status);
}

function bar(kind, value, max) {
  const fill = el("span");
  fill.style.width = (max > 0 ? Math.round((100 * (value || 0)) / max) : 0) + "%"; // CSSOM
  return el("div", { className: "bar " + kind, title: String(value) }, fill);
}

function badges(redactions) {
  return Object.entries(redactions).map(([type, count]) =>
    el("span", { className: "badge" }, type + " \u00d7" + count));
}

function secretBadges(secrets) {
  return Object.entries(secrets || {}).map(([type, count]) =>
    el("span", { className: "badge badge-warn", title: "Secret detected in the model output " +
      "(ADR-0017)" }, "output " + type + " \u00d7" + count));
}

function injectionBadge(rules) {
  if (!rules || !rules.length) return null;
  return el("span", { className: "badge badge-warn", title: "Prompt-injection rules: " +
    rules.join(", ") + " (heuristic; see ADR-0016)" }, "injection?");
}

// --- Runs list -------------------------------------------------------------------------
async function runsView() {
  const f = {
    status: el("select", {}, el("option", { value: "" }, "any status"),
      el("option", { value: "ok" }, "ok"), el("option", { value: "error" }, "error")),
    key: el("input", { placeholder: "gateway key id" }),
    since: el("input", { type: "datetime-local", title: "since" }),
    until: el("input", { type: "datetime-local", title: "until" }),
  };
  const tbody = el("tbody");
  const more = el("button", { type: "button", hidden: true, className: "more" }, "Load more");
  const diffBtn = el("button", { type: "button" }, "Diff selected (2)");
  const form = el("form", { className: "filters" }, f.status, f.key, f.since, f.until,
    el("button", { type: "submit" }, "Filter"), diffBtn);
  let cursor = null;

  function query() {
    const q = new URLSearchParams({ limit: "50" });
    if (f.status.value) q.set("status", f.status.value);
    if (f.key.value) q.set("key", f.key.value);
    if (f.since.value) q.set("since", new Date(f.since.value).toISOString());
    if (f.until.value) q.set("until", new Date(f.until.value).toISOString());
    if (cursor) q.set("cursor", cursor);
    return q;
  }

  async function load(reset) {
    if (reset) { cursor = null; tbody.replaceChildren(); }
    const page = await api("/runs?" + query());
    for (const r of page.runs) {
      tbody.append(el("tr", {},
        el("td", {}, el("input", { type: "checkbox", value: runPath(r.gateway_key_id, r.id) })),
        el("td", {}, runLink(r.gateway_key_id, r.id)), statusCell(r.status),
        el("td", {}, r.gateway_key_id),
        el("td", { className: "num" }, r.step_count),
        el("td", { className: "num" }, r.total_tokens),
        el("td", { className: "num" }, fmtCost(r.total_cost_usd)),
        el("td", { className: "num" }, fmtMs(r.duration_ms)),
        el("td", { className: "muted", title: r.started_at }, fmtTime(r.started_at))));
    }
    cursor = page.next_cursor;
    more.hidden = !cursor;
  }

  form.addEventListener("submit", (e) => { e.preventDefault(); load(true).catch(fail); });
  more.addEventListener("click", () => load(false).catch(fail));
  diffBtn.addEventListener("click", () => {
    const ids = [...tbody.querySelectorAll("input:checked")].map((c) => c.value);
    if (ids.length !== 2) return showError("Select exactly two runs to diff.");
    location.hash = "#/diff/" + ids.join("/");
  });

  const head = el("tr", {}, ...["", "Run", "Status", "Key", "Steps", "Tokens", "Cost",
    "Duration", "Started"].map((h, i) => el("th", { className: i >= 4 && i <= 7 ? "num" : "" },
    h)));
  view.replaceChildren(el("h2", {}, "Runs"), form,
    el("div", { className: "table-card" }, el("table", {}, el("thead", {}, head), tbody)), more);
  await load(true);
}

// --- Run timeline ----------------------------------------------------------------------
function details(step) {
  return el("div", {},
    step.error ? el("p", { className: "status-err" }, "Error: " + step.error) : null,
    step.injection.length ? el("p", { className: "status-err" },
      "Possible prompt injection (heuristic): " + step.injection.join(", ")) : null,
    step.route_rule ? el("p", { className: "muted" },
      `Requested ${step.model_requested} \u2192 ${step.model_alias || "-"}: ${step.route_rule}`) : null,
    el("strong", {}, "Prompt"), el("pre", {}, step.prompt),
    el("strong", {}, "Output"), el("pre", {}, step.output));
}

function replayNote(run) {
  const source = runPath(run.gateway_key_id, run.replay_of_run_id);
  return el("p", {}, `${run.replay_mode} replay of `,
    runLink(run.gateway_key_id, run.replay_of_run_id), " \u00b7 ",
    el("a", { href: `#/diff/${source}/${runPath(run.gateway_key_id, run.id)}` },
      "diff with source"));
}

async function runView(key, id) {
  const { run, steps } = await api("/runs/" + runPath(key, id));
  const maxCost = Math.max(0, ...steps.map((s) => s.cost_usd));
  const maxLatency = Math.max(0, ...steps.map((s) => s.latency_ms || 0));
  const tbody = el("tbody");
  for (const s of steps) {
    const row = el("tr", { className: "step", title: "Click for prompt and output" },
      el("td", { className: "num" }, s.seq), el("td", {}, s.model), statusCell(s.status),
      el("td", { className: "num" }, s.total_tokens),
      el("td", {}, bar("cost", s.cost_usd, maxCost), fmtCost(s.cost_usd)),
      el("td", {}, bar("latency", s.latency_ms, maxLatency), fmtMs(s.latency_ms)),
      el("td", {}, injectionBadge(s.injection), ...secretBadges(s.response_secrets),
        ...badges(s.redactions)));
    const extra = el("tr", { hidden: true }, el("td", { colSpan: 7 }, details(s)));
    row.addEventListener("click", () => { extra.hidden = !extra.hidden; });
    tbody.append(row, extra);
  }
  const head = el("tr", {}, ...["Seq", "Model", "Status", "Tokens", "Cost", "Latency",
    "Flags"].map((h) => el("th", {}, h)));
  view.replaceChildren(
    el("h2", {}, "Run ", run.id),
    run.replay_of_run_id ? replayNote(run) : null,
    el("p", { className: "muted" }, `${run.status} \u00b7 ${run.step_count} steps \u00b7 ` +
      `${run.total_tokens} tokens \u00b7 ${fmtCost(run.total_cost_usd)} \u00b7 ` +
      `${fmtMs(run.duration_ms)} \u00b7 key ${run.gateway_key_id}`),
    el("div", { className: "table-card" }, el("table", {}, el("thead", {}, head), tbody)));
}

// --- Diff ------------------------------------------------------------------------------
function side(step, changes) {
  if (!step) return el("td", { className: "muted changed" }, "(no step)");
  const field = (name, label, text) =>
    el("div", { className: changes.includes(name) ? "changed" : "" },
      el("strong", {}, label), el("pre", {}, text));
  return el("td", {},
    el("div", { className: changes.includes("model") ? "changed" : "" }, "Model: " + step.model),
    el("div", { className: changes.includes("status") ? "changed" : "" }, "Status: " + step.status),
    el("div", { className: "muted" }, `${step.total_tokens} tokens \u00b7 ` +
      `${fmtCost(step.cost_usd)} \u00b7 ${fmtMs(step.latency_ms)}`),
    field("prompt", "Prompt", step.prompt), field("output", "Output", step.output));
}

function deltas(d) {
  if (d.tokens_delta === null) return "";
  const sign = (n, digits) => (n > 0 ? "+" : "") + (digits ? n.toFixed(digits) : n);
  return `\u0394 tokens ${sign(d.tokens_delta)}, cost ${sign(d.cost_delta_usd, 6)}, ` +
    `latency ${d.latency_delta_ms === null ? "-" : sign(d.latency_delta_ms) + " ms"}`;
}

async function diffView(leftKey, left, rightKey, right) {
  const d = await api(`/runs/${runPath(leftKey, left)}/diff/${runPath(rightKey, right)}`);
  const tbody = el("tbody");
  for (const p of d.steps) {
    tbody.append(el("tr", { className: p.first_divergence ? "first-div" : "" },
      el("td", {}, "Step " + (p.position + 1),
        el("div", { className: "muted" }, p.changes.join(", ") || "same"),
        el("div", { className: "muted" }, deltas(p))),
      side(p.left, p.changes), side(p.right, p.changes)));
  }
  const summary = d.first_divergence === null ? "Runs are identical."
    : `First divergence at step ${d.first_divergence + 1}. ${d.matched} matched steps; ` +
      `${d.left_steps} vs ${d.right_steps} steps.`;
  view.replaceChildren(
    el("h2", {}, "Diff"),
    el("p", {}, summary),
    el("table", { className: "diff" }, el("thead", {}, el("tr", {}, el("th", {}, ""),
      el("th", {}, runLink(d.left_key_id, d.left_run_id)), el("th", {}, runLink(d.right_key_id, d.right_run_id)))), tbody));
}

// --- Dashboard -------------------------------------------------------------------------
const SVG_NS = "http://www.w3.org/2000/svg";
// svg("rect", {x: 1}) -> SVG element; attribute values and text are set as data, never markup.
function svg(tag, attrs, ...children) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [name, value] of Object.entries(attrs || {})) node.setAttribute(name, String(value));
  for (const child of children) node.append(child instanceof Node ? child : String(child));
  return node;
}

const fmtInt = (n) => Number(n).toLocaleString();
const fmtUsd = (usd) => "$" + (usd >= 1 ? usd.toFixed(2) : usd >= 0.01 ? usd.toFixed(4)
  : usd.toFixed(6));
const fmtPct = (part, whole) => (whole ? ((100 * part) / whole).toFixed(1) + "%" : "-");
const fmtUpTo = (ms) => (ms === null ? "-" : "\u2264 " + fmtInt(ms) + " ms");
// Buckets are UTC prefixes of an ISO time: "2026-12-23T07" (hour) or "2026-12-23" (day).
const bucketDate = (start) => new Date(start + (start.length === 10 ? "T00:00:00Z" : ":00:00Z"));
function bucketLabel(start, unit, long) {
  const opts = unit === "day" ? { month: "short", day: "numeric" }
    : long ? { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }
    : { hour: "2-digit", minute: "2-digit" };
  return bucketDate(start).toLocaleString(undefined, opts);
}

const OUTCOMES = [["ok", "Succeeded"], ["blocked", "Blocked (policy, budget, limits)"],
  ["errors", "Failed"]];
const RANGES = [["24h", "24 hours"], ["7d", "7 days"], ["30d", "30 days"]];

function tile(label, value, note) {
  return el("div", { className: "tile" }, el("div", { className: "tile-label" }, label),
    el("div", { className: "tile-value" }, value),
    note ? el("div", { className: "tile-note" }, note) : null);
}

function niceMax(n) {
  const step = 10 ** Math.floor(Math.log10(n));
  return Math.ceil(n / step) * step;
}

// Stacked bars of requests per bucket, one stack per time bucket, status-colored by outcome.
function volumeChart(stats) {
  const W = 760, H = 300, L = 44, R = 6, T = 8, B = 26;
  const plotW = W - L - R, plotH = H - T - B;
  const buckets = stats.series;
  const top = niceMax(Math.max(1, ...buckets.map((b) => b.ok + b.blocked + b.errors)));
  const y = (v) => T + plotH - (v / top) * plotH;
  const slot = plotW / buckets.length;
  const gap = slot > 6 ? 2 : 1;
  const barW = Math.max(1, slot - gap);
  const chart = svg("svg", { viewBox: `0 0 ${W} ${H}`, class: "chart", role: "img",
    "aria-label": `Requests per ${stats.bucket}, by outcome` });
  for (const t of top >= 2 ? [0, top / 2, top] : [0, top]) {
    chart.append(svg("line", { x1: L, x2: W - R, y1: y(t), y2: y(t), class: t ? "grid" : "axis" }),
      svg("text", { x: L - 8, y: y(t) + 4, "text-anchor": "end" }, fmtInt(t)));
  }
  const tip = el("div", { className: "tooltip", hidden: true });
  const wrap = el("div", { className: "chart-wrap" }, chart, tip);
  buckets.forEach((b, i) => {
    const x = L + i * slot + gap / 2;
    const group = svg("g", { class: "bucket", tabindex: "0" });
    group.append(svg("rect", { x: L + i * slot, y: T, width: slot, height: plotH, class: "hit" }));
    let base = 0;
    for (const [kind] of OUTCOMES) {
      if (!b[kind]) continue;
      const lower = y(base) - (base ? 2 : 0); // 2px surface gap between stacked segments
      const upper = y(base + b[kind]);
      group.append(svg("rect", { x, y: upper, width: barW, height: Math.max(1, lower - upper),
        rx: Math.min(2, barW / 2), class: "seg seg-" + kind }));
      base += b[kind];
    }
    const show = () => {
      tip.replaceChildren(el("div", { className: "when" }, bucketLabel(b.start, stats.bucket, true)),
        ...OUTCOMES.map(([kind, label]) => el("div", { className: "row k-" + kind },
          el("strong", {}, fmtInt(b[kind])), label)),
        el("div", { className: "row" }, el("strong", {}, fmtUsd(b.cost_usd)), "cost"));
      tip.style.left = Math.min(88, Math.max(12, (100 * (x + barW / 2)) / W)) + "%"; // CSSOM
      tip.hidden = false;
    };
    const hide = () => { tip.hidden = true; };
    group.addEventListener("pointerenter", show);
    group.addEventListener("focus", show);
    group.addEventListener("pointerleave", hide);
    group.addEventListener("blur", hide);
    chart.append(group);
  });
  const ticks = buckets.length > 1 ? [0, Math.floor((buckets.length - 1) / 2), buckets.length - 1]
    : [0];
  for (const i of ticks) {
    chart.append(svg("text", { x: L + (i + 0.5) * slot, y: H - 6,
      "text-anchor": i === 0 ? "start" : i === buckets.length - 1 ? "end" : "middle" },
    bucketLabel(buckets[i].start, stats.bucket, stats.range !== "24h")));
  }
  return wrap;
}

// The same numbers as the chart, for readers who can't use the chart.
function seriesTable(stats) {
  const rows = stats.series.filter((b) => b.ok + b.blocked + b.errors > 0);
  return el("details", {}, el("summary", {}, "Show as table"),
    el("table", {}, el("thead", {}, el("tr", {},
      ...["Time", "Succeeded", "Blocked", "Failed", "Cost"].map((h, i) =>
        el("th", { className: i ? "num" : "" }, h)))),
    el("tbody", {}, ...rows.map((b) => el("tr", {},
      el("td", {}, bucketLabel(b.start, stats.bucket, true)),
      el("td", { className: "num" }, fmtInt(b.ok)), el("td", { className: "num" }, fmtInt(b.blocked)),
      el("td", { className: "num" }, fmtInt(b.errors)),
      el("td", { className: "num" }, fmtUsd(b.cost_usd)))))));
}

function breakdownTable(title, rows, nameLabel, onPick, withLatency) {
  const maxCost = Math.max(0, ...rows.map((r) => r.cost_usd));
  const head = [nameLabel, "Requests", "Failed", "Blocked", "Tokens", "Cost"]
    .concat(withLatency ? ["p95 latency"] : []);
  const body = rows.map((r) => el("tr", {},
    el("td", {}, onPick ? el("button", { type: "button", className: "link",
      title: "Show only this key", onclick: () => onPick(r.name) }, r.name) : r.name),
    el("td", { className: "num" }, fmtInt(r.requests)),
    el("td", { className: "num" }, r.errors ? fmtInt(r.errors) + " \u00b7 " +
      fmtPct(r.errors, r.requests) : "0"),
    el("td", { className: "num" }, fmtInt(r.blocked)),
    el("td", { className: "num" }, fmtInt(r.tokens)),
    el("td", { className: "num" }, fmtUsd(r.cost_usd), bar("cost", r.cost_usd, maxCost)),
    withLatency ? el("td", { className: "num" }, fmtUpTo(r.p95_ms)) : null));
  return el("div", { className: "card" }, el("div", { className: "card-head" }, el("h3", {}, title)),
    rows.length ? el("div", { className: "table-card" }, el("table", {}, el("thead", {},
      el("tr", {}, ...head.map((h, i) => el("th", { className: i ? "num" : "" }, h)))),
    el("tbody", {}, ...body)))
      : el("p", { className: "muted" }, "No requests in this range."));
}

function safetyCard(stats) {
  const kv = (label, value) => el("div", { className: "kv" }, el("span", {}, label),
    el("strong", {}, fmtInt(value)));
  const types = Object.entries(stats.redactions);
  const rules = Object.entries(stats.injection_rules);
  return el("div", { className: "card" },
    el("div", { className: "card-head" }, el("h3", {}, "Safety")),
    kv("PII and secrets redacted from requests", stats.totals.redactions),
    kv("Secrets found in model output", stats.totals.output_secrets),
    kv("Prompt-injection flags", stats.totals.injection_flags),
    types.length ? el("div", { className: "section-label" }, "Redacted, by type") : null,
    ...types.map(([type, n]) => kv(type, n)),
    rules.length ? el("div", { className: "section-label" }, "Injection rules matched") : null,
    ...rules.map(([rule, n]) => kv(rule, n)));
}

function dashboard(stats, pickKey) {
  const t = stats.totals;
  const unit = stats.bucket === "day" ? "day" : "hour";
  return [
    el("div", { className: "tiles" },
      tile("Requests", fmtInt(t.requests), `${fmtInt(t.ok)} succeeded`),
      tile("Success rate", fmtPct(t.ok, t.requests),
        `${fmtInt(t.errors)} failed \u00b7 ${fmtInt(t.blocked)} blocked`),
      tile("Spend", fmtUsd(t.cost_usd), `${fmtInt(t.tokens)} tokens`),
      tile("Latency p50", fmtUpTo(t.p50_ms), "p95 " + fmtUpTo(t.p95_ms)),
      tile("Redactions", fmtInt(t.redactions), `${fmtInt(t.injection_flags)} injection flags`)),
    el("div", { className: "grid-2" },
      el("div", { className: "card" },
        el("div", { className: "card-head" }, el("h3", {}, `Requests per ${unit}`),
          el("div", { className: "legend" }, ...OUTCOMES.map(([kind, label]) =>
            el("span", { className: "k-" + kind }, label)))),
        t.requests ? volumeChart(stats) : el("p", { className: "muted" }, "No requests yet."),
        t.requests ? seriesTable(stats) : null),
      safetyCard(stats)),
    breakdownTable("By model", stats.by_model, "Model", null, true),
    breakdownTable("By gateway key", stats.by_key, "Key", pickKey, false),
  ];
}

async function dashboardView() {
  let range = sessionStorage.getItem("agentgate.range") || "24h";
  const key = el("input", { placeholder: "all gateway keys", title: "Gateway key id" });
  const buttons = RANGES.map(([value, label]) => el("button", { type: "button", value }, label));
  const body = el("div", { className: "dash" });
  const note = el("span", { className: "muted" });

  async function load() {
    for (const b of buttons) b.setAttribute("aria-pressed", String(b.value === range));
    body.classList.add("loading"); // keep the old frame visible while refetching
    const q = new URLSearchParams({ range });
    if (key.value) q.set("key", key.value);
    try {
      const stats = await api("/stats?" + q);
      body.replaceChildren(...dashboard(stats, (name) => { key.value = name; load(); }));
      note.textContent = "Updated " + new Date().toLocaleTimeString();
    } finally {
      body.classList.remove("loading");
    }
  }
  for (const b of buttons) {
    b.addEventListener("click", () => {
      range = b.value;
      sessionStorage.setItem("agentgate.range", range);
      load().catch(fail);
    });
  }
  const form = el("form", { className: "filters" }, el("div", { className: "segmented",
    role: "group", ariaLabel: "Time range" }, ...buttons), key,
  el("button", { type: "submit" }, "Apply"), note);
  form.addEventListener("submit", (e) => { e.preventDefault(); load().catch(fail); });
  view.replaceChildren(el("h2", {}, "Dashboard"), form, body);
  await load();
}

// --- Router ----------------------------------------------------------------------------
function fail(err) { showError(err.message); }

function route() {
  showError("");
  const parts = location.hash.replace(/^#\/?/, "").split("/").map(decodeURIComponent);
  const name = parts[0] === "run" || parts[0] === "diff" || parts[0] === "runs" ? "runs"
    : "dashboard";
  for (const link of document.querySelectorAll("nav a")) {
    link.classList.toggle("active", link.dataset.page === name);
  }
  if (!sessionStorage.getItem(KEY)) {
    view.replaceChildren(el("div", { className: "empty" },
      el("h2", {}, "Enter the admin key"),
      el("p", {}, "Paste the admin key in the box at the top right to load traces. " +
        "The demo key is in config/agentgate.yaml.")));
    return;
  }
  const page = parts[0] === "run" ? runView(parts[1], parts[2])
    : parts[0] === "diff" ? diffView(parts[1], parts[2], parts[3], parts[4])
    : parts[0] === "runs" ? runsView()
    : dashboardView();
  page.catch(fail);
}

document.getElementById("key-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const input = document.getElementById("admin-key");
  sessionStorage.setItem(KEY, input.value);
  input.value = "";
  route();
});
window.addEventListener("hashchange", route);
route();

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
  const more = el("button", { type: "button", hidden: true }, "Load more");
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
        el("td", { className: "muted" }, r.started_at)));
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
    "Duration", "Started"].map((h) => el("th", {}, h)));
  view.replaceChildren(el("h2", {}, "Runs"), form,
    el("table", {}, el("thead", {}, head), tbody), more);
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
    el("table", {}, el("thead", {}, head), tbody));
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

// --- Router ----------------------------------------------------------------------------
function fail(err) { showError(err.message); }

function route() {
  showError("");
  const parts = location.hash.replace(/^#\/?/, "").split("/").map(decodeURIComponent);
  const page = parts[0] === "run" ? runView(parts[1], parts[2])
    : parts[0] === "diff" ? diffView(parts[1], parts[2], parts[3], parts[4])
    : runsView();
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

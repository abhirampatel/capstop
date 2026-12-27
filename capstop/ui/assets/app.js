// Capstop local dashboard (/ui). Talks only to the frozen dashboard API v2
// (docs/dashboard-api.md). All API strings are rendered as text nodes, never HTML.
import {
  DASH, formatUsd, formatPct, meterFraction, formatTime, shiftPeriod, periodTitle, idText,
  buildBudgetsWrite, checkWebhook, errorCopy, errorField, listQuery, ceilingValue, AGENT_ID_MAX,
} from "./format.js";
import {
  licenseView, licensePostError, hasFeature, teamError, buildTeamWrite, LOCKED, CLIENTS_LOCKED, clientError, FEATURES,
} from "./license.js";

const POLL_MS = 5000;
const FETCH_TIMEOUT_MS = 10000;
const $ = (id) => document.getElementById(id);

// ---------- token (memory only) ----------
let token = null;
let embedded = false;
{
  const meta = document.querySelector('meta[name="capstop-token"]');
  const v = meta ? (meta.getAttribute("content") || "").trim() : "";
  if (meta) meta.remove();
  if (v) { token = v; embedded = true; }
}
// The design allowed sessionStorage; this build keeps the pasted token in memory only.
try { sessionStorage.removeItem("capstop.dashboardToken"); } catch (_) { /* ignore */ }

// ---------- state ----------
const S = {
  status: null, budgets: null, month: null, cfg: null,
  currentPeriod: null, viewPeriod: null,
  filterAgent: null,
  lists: {
    agents: { rows: null, cursors: [null], idx: 0, next: null, limit: 100 },
    runs: { rows: null, cursors: [null], idx: 0, next: null, limit: 100 },
    alerts: { rows: null, cursors: [null], idx: 0, next: null, limit: 100 },
    teams: { rows: null, cursors: [null], idx: 0, next: null, limit: 100 },
    clients: { rows: null, cursors: [null], idx: 0, next: null, limit: 100 },
  },
  license: null, teamsLocked: null, teamEdit: null, clientsLocked: null, clientEdit: null, clientPeriod: null, tokenClientId: null,
  loadedOnce: false, inflight: false, stopped: false,
  dlgOpen: false, opener: null,
  dirty: { budgets: false, alerts: false, team: false }, saving: { budgets: false, alerts: false, team: false, client: false, license: false },
};

// ---------- DOM helper: strings always become text nodes ----------
function el(tag, attrs, ...kids) {
  const n = document.createElement(tag);
  if (attrs) for (const [k, v] of Object.entries(attrs)) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") n.className = v;
    else if (k === "text") n.textContent = v;
    else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
    else n.setAttribute(k, v === true ? "" : String(v));
  }
  for (const c of kids.flat()) {
    if (c === null || c === undefined || c === false) continue;
    n.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return n;
}

// ---------- API ----------
async function api(method, path, body) {
  const write = method !== "GET";
  const headers = { "Accept": "application/json", "Authorization": "Bearer " + token };
  if (write) headers["Content-Type"] = "application/json";
  let res;
  try {
    res = await fetch(path, {
      method, headers,
      body: write ? JSON.stringify(body) : undefined,
      credentials: "omit", cache: "no-store", redirect: "error", mode: "same-origin",
      signal: AbortSignal.timeout(FETCH_TIMEOUT_MS),
      // The page is served with Referrer-Policy: no-referrer. The Fetch spec serializes
      // Origin as `null` for same-origin writes under that policy (Chromium sends the real
      // origin anyway), and the CSRF check refuses `null`. Writes therefore use a
      // same-origin-only policy so every browser sends the real Origin (and a same-origin Referer).
      referrerPolicy: write ? "same-origin" : "no-referrer",
    });
  } catch (_) {
    return { ok: false, network: true, path: method + " " + path.split("?")[0] };
  }
  let data = null;
  try { data = await res.json(); } catch (_) { data = null; }
  if (res.ok) return { ok: true, status: res.status, data };
  const error = data && data.error && typeof data.error === "object" ? data.error : { type: "http_" + res.status };
  return { ok: false, status: res.status, error, retryAfter: res.headers.get("Retry-After"), path: method + " " + path.split("?")[0] };
}

// ---------- views ----------
function setView(v) {
  $("app").hidden = v !== "app";
  $("paste").hidden = v !== "paste";
  $("err-403").hidden = v !== "403";
  $("err-net").hidden = v !== "net";
}
function setRemote(on) {
  $("remote-banner").hidden = !on;
  document.body.classList.toggle("remote", on);
  $("foot-mode").textContent = on ? "Opened with --allow-remote · no accounts" : "Loopback only · no accounts";
  $("btn-forget").hidden = !on || !token;
}
function isRemote() {
  return !embedded || !!(S.status && S.status.allow_remote === true);
}

function forbidden() {
  stopPolling();
  clearLicense();
  if (!embedded) {
    token = null;
    showPaste(true);
  } else {
    if (S.dlgOpen) $("dlg").close();
    setView("403");
  }
}

function showPaste(rejected) {
  stopPolling();
  S.loadedOnce = false;
  setRemote(true);
  setView("paste");
  const err = $("token-err");
  if (rejected) { err.textContent = TOKEN_403; err.hidden = false; } else err.hidden = true;
  $("f-token").focus();
}
const TOKEN_403 = "The token was rejected (403 forbidden). A missing or wrong dashboard token does not change state. Check capstop.token and try again.";

// ---------- rendering ----------
function meter(spent, cap, over, label) {
  const f = meterFraction(spent, cap);
  if (f === null) return null;
  const fill = el("span", { class: "fill" });
  fill.style.width = (f * 100).toFixed(3) + "%";
  return el("div", {
    class: "meter" + (over ? " over" : ""), role: "meter",
    "aria-valuemin": 0, "aria-valuemax": 100, "aria-valuenow": Math.round(f * 1000) / 10,
    "aria-label": label + " " + formatUsd(spent) + " of " + formatUsd(cap) + (over ? ", over cap" : ""),
  }, fill, el("span", { class: "cap" }));
}

function renderStatus() {
  const st = S.status;
  $("proc").textContent = st ? `${st.host}:${st.port}  ·  ${st.timezone}` : DASH;
  $("providers").replaceChildren(...((st && st.providers) || []).map((p) => el("span", { text: String(p) })));
  setRemote(isRemote());
}

function tz() {
  return (S.status && S.status.timezone) || (S.budgets && S.budgets.timezone) || null;
}

function renderMonth() {
  const m = S.month, b = S.budgets, st = S.status;
  const sec = $("sec-month");
  if (!m || !b) return;
  sec.removeAttribute("aria-busy");
  sec.classList.toggle("over", !!m.over_cap);
  $("m-period").textContent = m.period;
  $("h-month").textContent = periodTitle(m.period);
  $("m-next").disabled = !!S.currentPeriod && m.period >= S.currentPeriod;
  const capNull = m.cap_usd === null || m.cap_usd === undefined;
  const amt = el("div", { class: "amt" }, el("span", { class: "spent", text: formatUsd(m.spent_usd) }),
    el("small", { text: capNull ? "No monthly cap" : "of " + formatUsd(m.cap_usd) }),
    m.over_cap ? el("span", { class: "badge", text: "402" }) : null,
    m.over_cap ? el("span", { class: "vh", text: "Over cap" }) : null);
  const pct = capNull ? null : formatPct(m.spent_usd, m.cap_usd);
  const zeroCap = !capNull && Number(m.cap_usd) === 0;
  const kids = [amt];
  if (!capNull) {
    kids.push(meter(m.spent_usd, m.cap_usd, m.over_cap, "Month spend"));
    kids.push(el("div", { class: "pct", text: pct ?? (zeroCap ? "Cap is $0.00: blocks all spend" : "") }));
  }
  kids.push(el("div", { class: "sub", text: (m.updated ? "Updated " + formatTime(m.updated, m.timezone) : "Updated " + DASH + " (no reservations yet)") + " · " + m.timezone }));

  // Global: spend and cap come from GET /api/status (v2).
  const gSpent = st && typeof st.global_spent_usd === "number" ? st.global_spent_usd : null;
  const gCap = st && typeof st.global_cap_usd === "number" ? st.global_cap_usd : b.global_cap_usd;
  const gAt = gSpent !== null && Number(gCap) > 0 && gSpent >= Number(gCap);
  const global = el("div", { class: "g" }, el("h3", { text: "Global cap" }),
    gSpent !== null
      ? el("p", { class: gAt ? "over" : null, id: "global-figures" }, formatUsd(gSpent) + " of " + formatUsd(gCap), gAt ? el("span", { class: "badge", text: "  At cap" }) : null)
      : el("p", { id: "global-figures", text: formatUsd(gCap) }),
    gSpent !== null ? meter(gSpent, gCap, gAt, "Global spend") : null,
    el("p", { class: "note", text: gSpent !== null
      ? "Process-wide, not reset on month rollover." + (formatPct(gSpent, gCap) ? " " + formatPct(gSpent, gCap) + " used." : "")
      : "Process-wide, not reset on month rollover. Global spend was not returned by GET /api/status." }));
  kids.push(el("div", { class: "caps" },
    el("div", null, el("h3", { text: "Default run cap" }), el("p", { id: "drc-figure", text: formatUsd(b.default_run_cap_usd) })),
    global));
  $("month-body").replaceChildren(...kids.filter(Boolean));
}

function stateCell(over) {
  return el("td", null, el("span", { class: "st", text: over ? "402" : DASH }), over ? el("span", { class: "vh", text: " over cap" }) : null);
}
function table(caption, cols, rows) {
  return el("table", null, el("caption", { class: "vh", text: caption }),
    el("thead", null, el("tr", null, cols.map(([label, num]) => el("th", { scope: "col", class: num ? "num" : null, text: label })))),
    el("tbody", null, rows));
}

function renderAgents() {
  const L = S.lists.agents;
  if (!L.rows) return;
  $("sec-agents").removeAttribute("aria-busy");
  const z = tz();
  const body = !L.rows.length
    ? [el("p", { class: "empty-msg" }, L.idx ? "No more agents." : "No agents yet. Agents appear when a call sends an ", L.idx ? null : el("span", { class: "codepath", text: "X-Agent-Id" }), L.idx ? null : ", or when you add an agent cap in Edit budgets.")]
    : [table("Agents", [["agent_id"], ["spent", 1], ["cap", 1], ["calls", 1], ["state"], ["updated"], [""]],
      L.rows.map((a) => el("tr", { class: a.over_cap ? "over" : null, "data-agent-row": a.agent_id },
        el("td", { class: "mono id", text: idText(a.agent_id) }),
        el("td", { class: "num", text: formatUsd(a.spent_usd) }),
        el("td", { class: "num", text: formatUsd(a.cap_usd) }),
        el("td", { class: "num", text: String(a.calls) }),
        stateCell(a.over_cap),
        el("td", { class: "mono", text: formatTime(a.updated, z) }),
        el("td", null, el("button", { class: "link", type: "button", "aria-label": "Show runs for agent " + idText(a.agent_id), onclick: () => setFilter(a.agent_id) }, "Runs")))))];
  $("agents-body").replaceChildren(...body);
  renderPager("agents");
}

function renderRuns() {
  const L = S.lists.runs;
  $("run-filter").hidden = S.filterAgent === null;
  $("filter-id").textContent = S.filterAgent ?? "";
  if (!L.rows) return;
  $("sec-runs").removeAttribute("aria-busy");
  const z = tz();
  let body;
  if (!L.rows.length) {
    body = [S.filterAgent !== null
      ? el("p", { class: "empty-msg" }, "No runs for agent ", el("span", { class: "codepath", text: S.filterAgent }), L.idx ? " on this page." : ".")
      : el("p", { class: "empty-msg" }, L.idx ? "No more runs." : "No runs yet. Calls that pass through this process with an ", L.idx ? null : el("span", { class: "codepath", text: "X-Run-Id" }), L.idx ? null : " will show up here.")];
  } else {
    body = [table("Runs", [["run_id"], ["agent"], ["provider"], ["spent", 1], ["cap", 1], ["calls", 1], ["state"], ["updated"]],
      L.rows.map((r) => el("tr", { class: r.over_cap ? "over" : null, "data-run-row": r.run_id },
        el("td", { class: "mono id", text: idText(r.run_id) }),
        el("td", { class: "mono id", text: idText(r.agent_id) }),
        el("td", { class: "mono", text: idText(r.provider) }),
        el("td", { class: "num", text: formatUsd(r.spent_usd) }),
        el("td", { class: "num", text: formatUsd(r.cap_usd) }),
        el("td", { class: "num", text: String(r.calls) }),
        stateCell(r.over_cap),
        el("td", { class: "mono", text: formatTime(r.updated, z) })))),
    el("p", { class: "hint", text: "Newest updated first. Rows that change between pages can repeat or move; Refresh starts again from the first page." })];
  }
  $("runs-body").replaceChildren(...body);
  renderPager("runs");
}

function renderAlerts() {
  const L = S.lists.alerts;
  if (!L.rows) return;
  $("sec-alerts").removeAttribute("aria-busy");
  const z = tz();
  const body = !L.rows.length
    ? [el("p", { class: "empty-msg", text: L.idx ? "No more alerts." : "No alerts have fired." })]
    : [table("Recent alerts", [["fired_at"], ["scope"], ["scope_id"], ["period"], ["threshold", 1], ["spent", 1], ["cap", 1]],
      L.rows.map((a) => el("tr", null,
        el("td", { class: "mono", text: formatTime(a.fired_at, z) }),
        el("td", { class: "mono", text: idText(a.scope) }),
        el("td", { class: "mono id", text: idText(a.scope_id) }),
        el("td", { class: "mono id", text: idText(a.period) }),
        el("td", { class: "num", text: Number.isFinite(Number(a.threshold)) ? Math.round(Number(a.threshold)) + "%" : DASH }),
        el("td", { class: "num", text: formatUsd(a.spent_usd) }),
        el("td", { class: "num", text: formatUsd(a.cap_usd) })))),
    el("p", { class: "hint", text: "At most one row per (scope, scope_id, period, threshold). Newest first." })];
  $("alerts-body").replaceChildren(...body);
  renderPager("alerts");
}

function renderPager(name) {
  const L = S.lists[name];
  const nav = $(name + "-pager");
  nav.hidden = L.idx === 0 && !L.next;
  nav.querySelector('[data-pg="prev"]').disabled = L.idx === 0;
  nav.querySelector('[data-pg="next"]').disabled = !L.next;
  nav.querySelector(".pg-info").textContent = "Page " + (L.idx + 1) + (L.next ? "" : " (last)");
}

function isForbidden(r) {
  return !!r && r.status === 403 && !(r.error && r.error.type === "license_required");
}

// ---------- slice 3: license panel ----------
// On any 403 forbidden the license view is wiped, so no license field stays in the DOM
// behind the token / 403 screen (a missing-token GET /api/license carries no fields either).
function clearLicense() {
  S.license = null;
  $("license-body").replaceChildren();
  $("sec-license").setAttribute("aria-busy", "true");
  $("f-license").value = "";
  $("lic-ok").hidden = true;
}

let LIC_NOTE = null;
function renderLicense() {
  const lic = S.license;
  if (!lic) return;
  $("sec-license").removeAttribute("aria-busy");
  const v = licenseView(lic, tz());
  const kids = [
    el("div", { class: "plan", id: "lic-plan" }, v.plan, el("span", { class: "status" + (v.off ? " off" : ""), id: "lic-status", text: v.status })),
    v.expires ? el("div", { class: "lic-meta", text: v.expires }) : null,
    ...v.lines.map((t) => el("p", { class: "lead", text: t })),
    el("div", { class: "feats", "aria-label": "Features" }, v.features.map((f) => el("span", { class: f.on ? null : "off", "data-feature": f.name, text: f.label }))),
    v.instances ? el("p", { class: "lic-meta", text: v.instances }) : null,
    v.kid ? el("p", { class: "lic-meta" }, "Key id ", el("span", { class: "mono", text: v.kid })) : null,
    v.source ? el("p", { class: "lic-meta", text: v.source }) : null,
  ];
  $("license-body").replaceChildren(...kids.filter(Boolean));
  const envManaged = v.envManaged;
  $("f-license").disabled = envManaged || S.saving.license;
  $("btn-install").disabled = envManaged || S.saving.license;
  if (!LIC_NOTE) LIC_NOTE = $("lic-note").textContent;
  $("lic-note").textContent = LIC_NOTE;
  if (envManaged) {
    $("lic-note").textContent = "This process reads its license from CAPSTOP_LICENSE (environment). Change it there and restart; pasting a key here is refused (409).";
  }
}

$("form-license").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (S.saving.license) return;
  const input = $("f-license");
  const err = $("f-license-err");
  err.hidden = true; $("lic-ok").hidden = true;
  input.removeAttribute("aria-invalid");
  // Take the key out of the DOM before anything else happens. It lives only in this
  // local for the duration of one request and is never rendered, logged or stored.
  let key = input.value.trim();
  input.value = "";
  if (!key) { err.textContent = "Paste a license key first."; err.hidden = false; input.focus(); return; }
  S.saving.license = true;
  $("btn-install").disabled = true; input.disabled = true;
  $("lic-ok").textContent = "Checking…"; $("lic-ok").hidden = false;
  let r = await api("POST", "/api/license", { license: key });
  key = null;
  S.saving.license = false;
  input.disabled = false; $("btn-install").disabled = false;
  $("lic-ok").hidden = true; $("lic-ok").textContent = "";
  if (r.ok) {
    S.license = r.data;
    renderLicense();
    $("lic-ok").textContent = "License installed. Status: " + licenseView(r.data, tz()).status + ".";
    $("lic-ok").hidden = false;
    for (const n of ["teams", "clients"]) resetList(n);
    r = null;
    loadAll();
    return;
  }
  if (r.status === 403 && r.error && r.error.type === "forbidden" && !embedded) { forbidden(); return; }
  err.textContent = licensePostError(r.network ? { type: "network" } : r.error, r.status, r.retryAfter);
  err.hidden = false;
  input.setAttribute("aria-invalid", "true");
  r = null;
  renderLicense();
  input.focus();
});

// ---------- slice 3: team budgets ----------
function renderTeams() {
  const locked = S.teamsLocked;
  $("sec-teams").removeAttribute("aria-busy");
  $("teams-locked").hidden = !locked;
  $("teams-active").hidden = !!locked;
  if (locked) {
    $("teams-locked-copy").textContent = LOCKED;
    const apiLine = $("teams-locked-api");
    apiLine.hidden = !!locked.local;
    apiLine.textContent = locked.local ? "" : "403 license_required / " + (FEATURES.includes(locked.feature) ? locked.feature : "team_budgets");
    return;
  }
  const L = S.lists.teams;
  if (!L.rows) return;
  $("max-team").textContent = S.status && typeof S.status.max_global_cap_usd === "number" ? "max " + formatUsd(S.status.max_global_cap_usd) : "";
  const z = tz();
  const body = !L.rows.length
    ? [el("p", { class: "empty-msg", text: L.idx ? "No more teams." : "No teams yet. Add one below." })]
    : [table("Teams", [["team_id"], ["agents"], ["spent", 1], ["cap", 1], ["this month", 1], ["calls", 1], ["state"], ["updated"], [""]],
      L.rows.map((t) => el("tr", { class: t.over_cap ? "over" : null, "data-team-row": t.team_id },
        el("td", { class: "mono id", text: idText(t.team_id) }),
        el("td", { class: "mono id", text: Array.isArray(t.agent_ids) && t.agent_ids.length ? t.agent_ids.join(", ") : DASH }),
        el("td", { class: "num", text: formatUsd(t.spent_usd) }),
        el("td", { class: "num", text: formatUsd(t.cap_usd) }),
        el("td", { class: "num", text: formatUsd(t.month_spent_usd) }),
        el("td", { class: "num", text: String(t.calls) }),
        stateCell(t.over_cap),
        el("td", { class: "mono", text: formatTime(t.updated, z) }),
        el("td", null, el("button", { class: "link", type: "button", "aria-label": "Edit team " + idText(t.team_id), onclick: () => editTeam(t) }, "Edit"))))),
    el("p", { class: "hint", text: "spent is the enforced team spend (never rolls over); this month is display only. Newest updated first." })];
  $("teams-body").replaceChildren(...body);
  renderPager("teams");
}

function editTeam(t) {
  S.teamEdit = t;
  clearTeamErrors();
  $("t-id").value = t.team_id;
  $("t-id").readOnly = true;
  $("t-cap").value = t.cap_usd === null || t.cap_usd === undefined ? "" : String(t.cap_usd);
  $("t-agents").value = (t.agent_ids || []).join(", ");
  $("team-form-title").textContent = "Edit team " + t.team_id;
  $("team-saving").textContent = "";
  $("t-cap").focus();
}
function newTeam() {
  S.teamEdit = null;
  clearTeamErrors();
  $("t-id").readOnly = false;
  $("t-id").value = ""; $("t-cap").value = ""; $("t-agents").value = "";
  $("team-form-title").textContent = "Add or edit a team";
  $("team-saving").textContent = "";
  $("t-id").focus();
}
$("btn-new-team").addEventListener("click", newTeam);
function clearTeamErrors() {
  for (const id of ["t-id", "t-cap", "t-agents"]) { $(id).removeAttribute("aria-invalid"); $(id + "-err").hidden = true; }
  $("team-err").hidden = true;
}
const TEAM_FIELD = { team_id: "t-id", cap_usd: "t-cap", agent_ids: "t-agents" };
function teamFieldErr(field, err) {
  const id = TEAM_FIELD[field];
  if (!id) { $("team-err").textContent = teamError(err); $("team-err").hidden = false; return; }
  $(id).setAttribute("aria-invalid", "true");
  $(id + "-err").textContent = teamError(err); $(id + "-err").hidden = false;
}

$("form-team").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (S.saving.team) return;
  clearTeamErrors();
  const id = $("t-id").value.trim();
  const existing = S.teamEdit && S.teamEdit.team_id === id ? S.teamEdit
    : (S.lists.teams.rows || []).find((t) => t.team_id === id) || null;
  const { body, errors } = buildTeamWrite(id, existing, { cap_usd: $("t-cap").value, agent_ids: $("t-agents").value }, S.status);
  if (errors.length) { for (const er of errors) teamFieldErr(er.field, er); return; }
  if (!Object.keys(body).length) { $("team-saving").textContent = "Nothing changed."; return; }
  S.saving.team = true;
  $("btn-save-team").disabled = true;
  $("team-saving").textContent = "Saving…";
  const r = await api("PUT", "/api/teams/" + encodeURIComponent(id), body);
  S.saving.team = false;
  $("btn-save-team").disabled = false;
  if (r.ok) {
    S.teamEdit = r.data;
    $("t-cap").value = String(r.data.cap_usd);
    $("t-agents").value = (r.data.agent_ids || []).join(", ");
    $("t-id").readOnly = true;
    $("team-saving").textContent = "Saved.";
    resetList("teams");
    loadAll();
    return;
  }
  $("team-saving").textContent = "";
  if (r.network) { teamFieldErr(null, { type: "network" }); return; }
  if (isForbidden(r) && !embedded) { forbidden(); return; }
  const t = r.error && r.error.type;
  if (t === "license_required") { S.teamsLocked = r.error; teamFieldErr(null, r.error); return; }
  if (t === "cap_above_ceiling" || t === "invalid_cap") teamFieldErr("cap_usd", r.error);
  else if (t === "agent_in_other_team") teamFieldErr("agent_ids", r.error);
  else teamFieldErr(null, r.error);
});

// ---------- loading ----------
function listPath(name) {
  const L = S.lists[name];
  const q = listQuery({ limit: L.limit, cursor: L.cursors[L.idx], agent_id: name === "runs" ? S.filterAgent : null });
  if (name === "clients" && S.clientPeriod) return "/api/clients" + (q ? q + "&" : "?") + "period=" + encodeURIComponent(S.clientPeriod);
  return "/api/" + name + q;
}

async function loadList(name) {
  const r = await api("GET", listPath(name));
  const L = S.lists[name];
  if (r.ok) {
    L.rows = Array.isArray(r.data && r.data[name]) ? r.data[name] : [];
    L.next = r.data && typeof r.data.next_cursor === "string" && r.data.next_cursor ? r.data.next_cursor : null;
    return r;
  }
  if (r.status === 400 && L.idx > 0) {
    // Stale or mismatched cursor (400 invalid_request): restart from the first page.
    L.cursors = [null]; L.idx = 0;
    return loadList(name);
  }
  return r;
}

// One read set at a time. A request made while one is in flight (a click on a filter,
// pager or Refresh during a poll) is not dropped: it runs once the current one ends.
let current = null;
let queued = null;
function loadAll() {
  if (S.stopped || !token) return Promise.resolve();
  if (current) {
    if (!queued) queued = current.then(() => { queued = null; return loadAll(); });
    return queued;
  }
  current = loadOnce().finally(() => { current = null; });
  return current;
}

async function loadOnce() {
  S.inflight = true;
  try {
    const monthPath = "/api/month" + (S.viewPeriod ? "?period=" + encodeURIComponent(S.viewPeriod) : "");
    const wantCfg = S.dlgOpen && !S.dirty.alerts && !S.saving.alerts;
    const [st, bu, mo, ag, ru, al, cf, li] = await Promise.all([
      api("GET", "/api/status"), api("GET", "/api/budgets"), api("GET", monthPath),
      loadList("agents"), loadList("runs"), loadList("alerts"),
      wantCfg ? api("GET", "/api/alerts/config") : Promise.resolve(null),
      api("GET", "/api/license"),
    ]);
    if (li.ok) S.license = li.data;
    // Teams are only requested when the license says team_budgets is active; a 403
    // license_required from the server (e.g. the license changed) still shows the locked state.
    let te = null;
    if (S.license && hasFeature(S.license, "team_budgets")) {
      te = await loadList("teams");
      if (te.ok) S.teamsLocked = null;
      else if (te.status === 403 && te.error && te.error.type === "license_required") S.teamsLocked = te.error;
    } else {
      S.teamsLocked = { type: "license_required", feature: "team_budgets", local: true };
    }
    if (te && isForbidden(te)) { forbidden(); return; }
    let cl = null;
    if (S.license && hasFeature(S.license, "client_budgets")) {
      if (!S.clientPeriod && mo.ok && mo.data && mo.data.period) S.clientPeriod = mo.data.period;
      cl = await loadList("clients");
      if (cl.ok) S.clientsLocked = null;
      else if (cl.status === 403 && cl.error && cl.error.type === "license_required") S.clientsLocked = cl.error;
    } else {
      S.clientsLocked = { type: "license_required", feature: "client_budgets", local: true };
    }
    if (cl && isForbidden(cl)) { forbidden(); return; }
    const all = [st, bu, mo, ag, ru, al, cf, li].filter(Boolean);
    if (all.some(isForbidden)) { forbidden(); return; }
    const net = all.find((r) => r.network);
    if (st.ok) S.status = st.data;
    if (bu.ok) S.budgets = bu.data;
    if (mo.ok) {
      S.month = mo.data;
      if (!S.viewPeriod) { S.viewPeriod = mo.data.period; S.currentPeriod = mo.data.period; }
    }
    if (cf && cf.ok && !S.dirty.alerts && !S.saving.alerts) { S.cfg = cf.data; fillAlerts(); }
    if (net && !S.loadedOnce) { setView("net"); return; }
    $("net-banner").hidden = !net;
    if (net) $("net-path").textContent = net.path;
    if (st.ok && bu.ok && mo.ok) S.loadedOnce = true;
    setView("app");
    renderStatus(); renderMonth(); renderAgents(); renderRuns(); renderAlerts();
    renderLicense(); renderTeams(); renderClients();
    if (S.dlgOpen && !S.dirty.budgets && !S.saving.budgets && bu.ok) fillBudgets();
  } finally {
    S.inflight = false;
  }
}

let timer = null;
function startPolling() {
  S.stopped = false;
  if (timer) clearInterval(timer);
  timer = setInterval(() => { if (document.visibilityState === "visible") loadAll(); }, POLL_MS);
}
function stopPolling() {
  S.stopped = true;
  if (timer) clearInterval(timer);
  timer = null;
}
document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible" && !S.stopped) loadAll(); });
window.addEventListener("focus", () => { if (!S.stopped) loadAll(); });

// ---------- controls ----------
function resetList(name) { const L = S.lists[name]; L.cursors = [null]; L.idx = 0; L.next = null; }
function setFilter(agentId) {
  S.filterAgent = agentId;
  resetList("runs");
  loadAll().then(() => $("h-runs").focus());
}
$("filter-clear").addEventListener("click", () => setFilter(null));
$("runs-limit").addEventListener("change", (e) => { S.lists.runs.limit = Number(e.target.value); resetList("runs"); loadAll(); });
for (const name of ["agents", "runs", "alerts", "teams", "clients"]) {
  $(name + "-pager").addEventListener("click", (e) => {
    const b = e.target.closest("[data-pg]");
    if (!b || b.disabled) return;
    const L = S.lists[name];
    if (b.dataset.pg === "next" && L.next) { L.cursors = L.cursors.slice(0, L.idx + 1).concat([L.next]); L.idx += 1; }
    else if (b.dataset.pg === "prev" && L.idx > 0) L.idx -= 1;
    loadAll();
  });
}
$("btn-refresh").addEventListener("click", () => { for (const n of ["agents", "runs", "alerts", "teams", "clients"]) resetList(n); loadAll(); });
$("btn-retry").addEventListener("click", () => loadAll());
$("btn-retry-net").addEventListener("click", () => loadAll());
$("btn-retry-403").addEventListener("click", () => { S.stopped = false; startPolling(); loadAll(); });
$("m-prev").addEventListener("click", () => { if (S.viewPeriod) { S.viewPeriod = shiftPeriod(S.viewPeriod, -1); loadAll(); } });
$("m-next").addEventListener("click", () => { if (S.viewPeriod) { S.viewPeriod = shiftPeriod(S.viewPeriod, 1); loadAll(); } });

// forget token button (remote mode only), inserted next to the other actions
{
  const b = el("button", { class: "btn ghost", type: "button", id: "btn-forget", hidden: true }, "Forget token");
  b.addEventListener("click", () => { token = null; clearSession(); showPaste(false); });
  document.querySelector(".actions").append(b);
}
function clearSession() { try { sessionStorage.removeItem("capstop.dashboardToken"); } catch (_) { /* ignore */ } }

// ---------- paste token ----------
$("form-token").addEventListener("submit", async (e) => {
  e.preventDefault();
  const v = $("f-token").value.trim();
  const err = $("token-err");
  if (!v) { err.textContent = "Paste the dashboard token first."; err.hidden = false; return; }
  $("btn-use-token").disabled = true;
  token = v;
  const r = await api("GET", "/api/status");
  $("btn-use-token").disabled = false;
  if (r.ok) {
    $("f-token").value = "";
    err.hidden = true;
    S.status = r.data;
    startPolling();
    await loadAll();
    return;
  }
  token = null;
  err.textContent = r.network ? errorCopy({ type: "network" }) : TOKEN_403;
  err.hidden = false;
  $("f-token").focus();
});
$("btn-clear-token").addEventListener("click", () => {
  token = null; clearSession();
  $("f-token").value = "";
  $("token-err").hidden = true;
});

// ---------- edit dialog ----------
const dlg = $("dlg");
function setMax() {
  const label = (field) => { const v = ceilingValue(field, S.status); return v === null ? "" : "max " + formatUsd(v); };
  $("max-drc").textContent = label("default_run_cap_usd");
  $("max-gc").textContent = label("global_cap_usd");
  $("max-mc").textContent = label("month_cap_usd");
  $("max-ag").textContent = label("agent");
}
function capText(v) { return v === null || v === undefined ? "" : String(v); }
function agentRow(id, cap, isNew) {
  return el("div", { class: "row", "data-row-agent": id },
    el("span", { text: id }),
    el("input", { type: "text", inputmode: "decimal", value: capText(cap), "data-agent": id, "data-new": isNew ? "1" : null, "aria-label": "Cap for " + id }));
}
function fillBudgets() {
  const b = S.budgets;
  if (!b) return;
  $("f-tz").value = b.timezone || "";
  $("f-drc").value = capText(b.default_run_cap_usd);
  $("f-gc").value = capText(b.global_cap_usd);
  const mc = b.month ? b.month.cap_usd : null;
  $("f-mc-none").checked = mc === null || mc === undefined;
  $("f-mc").value = capText(mc);
  $("f-mc").disabled = $("f-mc-none").checked;
  $("f-agents").replaceChildren(...(b.agents || []).map((a) => agentRow(a.agent_id, a.cap_usd, false)));
  setMax();
  clearErrors("budgets");
  S.dirty.budgets = false;
}
function fillAlerts() {
  const c = S.cfg;
  if (!c) return;
  $("f-hook").value = c.webhook_url || "";
  $("f-desk").checked = !!c.desktop;
  clearErrors("alerts");
  S.dirty.alerts = false;
}
function clearErrors(form) {
  const root = form === "budgets" ? $("form-budgets") : $("form-alerts");
  root.querySelectorAll(".err,.form-err").forEach((n) => { n.hidden = true; n.textContent = ""; });
  root.querySelectorAll("[aria-invalid]").forEach((n) => n.removeAttribute("aria-invalid"));
}
function fieldError(inputId, msg) {
  const input = $(inputId);
  const box = $(inputId + "-err");
  input.setAttribute("aria-invalid", "true");
  box.textContent = msg; box.hidden = false;
}
function formError(id, msg) { $(id).textContent = msg; $(id).hidden = false; }

const FIELD_INPUT = { timezone: "f-tz", default_run_cap_usd: "f-drc", global_cap_usd: "f-gc", month_cap_usd: "f-mc", webhook_url: "f-hook" };

function showFieldErr(target, err) {
  const msg = errorCopy(err);
  if (target && FIELD_INPUT[target.field]) { fieldError(FIELD_INPUT[target.field], msg); return true; }
  if (target && target.field === "agent_cap_usd") {
    const inp = target.agent_id !== null && target.agent_id !== undefined
      ? [...$("f-agents").querySelectorAll("input[data-agent]")].find((i) => i.dataset.agent === target.agent_id) : null;
    if (inp) inp.setAttribute("aria-invalid", "true");
    $("f-ag-err").textContent = (target.agent_id ? target.agent_id + ": " : "") + msg;
    $("f-ag-err").hidden = false;
    return true;
  }
  return false;
}

async function openDlg(which, opener) {
  S.opener = opener;
  const [bu, cf] = await Promise.all([api("GET", "/api/budgets"), api("GET", "/api/alerts/config")]);
  if ((bu.status === 403) || (cf.status === 403)) { forbidden(); return; }
  if (bu.ok) S.budgets = bu.data;
  if (cf.ok) S.cfg = cf.data;
  fillBudgets(); fillAlerts();
  if (!bu.ok) formError("bud-err", errorCopy(bu.network ? { type: "network" } : bu.error));
  if (!cf.ok) formError("al-err", errorCopy(cf.network ? { type: "network" } : cf.error));
  $("discard").hidden = true;
  S.dlgOpen = true;
  if (!dlg.open) dlg.showModal();
  $(which === "alerts" ? "f-hook" : "f-tz").focus();
}
function tryClose() {
  if (S.dirty.budgets || S.dirty.alerts) { $("discard").hidden = false; $("discard-no").focus(); return; }
  dlg.close();
}
dlg.addEventListener("cancel", (e) => { e.preventDefault(); tryClose(); });
dlg.addEventListener("close", () => {
  S.dlgOpen = false; S.dirty.budgets = false; S.dirty.alerts = false;
  $("discard").hidden = true;
  if (S.opener && S.opener.focus) S.opener.focus();
});
$("dlg-close").addEventListener("click", tryClose);
$("discard-yes").addEventListener("click", () => { S.dirty.budgets = S.dirty.alerts = false; dlg.close(); });
$("discard-no").addEventListener("click", () => { $("discard").hidden = true; $("dlg-close").focus(); });
$("btn-budgets").addEventListener("click", (e) => openDlg("budgets", e.currentTarget));
$("btn-alerts").addEventListener("click", (e) => openDlg("alerts", e.currentTarget));
$("form-budgets").addEventListener("input", () => { S.dirty.budgets = true; });
$("form-alerts").addEventListener("input", () => { S.dirty.alerts = true; });
$("f-mc-none").addEventListener("change", (e) => {
  $("f-mc").disabled = e.target.checked;
  if (e.target.checked) $("f-mc").value = "";
});
$("f-add").addEventListener("click", () => {
  const id = $("f-new-id").value.trim();
  const errBox = $("f-ag-err");
  errBox.hidden = true;
  if (!id || id.length > AGENT_ID_MAX) { errBox.textContent = errorCopy({ type: "invalid_agent_id" }); errBox.hidden = false; $("f-new-id").focus(); return; }
  const existing = [...$("f-agents").querySelectorAll("input[data-agent]")].find((i) => i.dataset.agent === id);
  if (existing) { existing.value = $("f-new-cap").value.trim(); existing.focus(); }
  else $("f-agents").append(agentRow(id, $("f-new-cap").value.trim(), true));
  $("f-new-id").value = ""; $("f-new-cap").value = "";
  S.dirty.budgets = true;
});

function setFormBusy(form, busy) {
  const root = form === "budgets" ? $("form-budgets") : $("form-alerts");
  root.querySelectorAll("input,button").forEach((n) => {
    if (busy) { n.dataset.wasDisabled = n.disabled ? "1" : ""; n.disabled = true; }
    else { n.disabled = n.dataset.wasDisabled === "1"; delete n.dataset.wasDisabled; }
  });
  S.saving[form] = busy;
}

$("form-budgets").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (S.saving.budgets || !S.budgets) return;
  clearErrors("budgets");
  const form = {
    timezone: $("f-tz").value,
    default_run_cap_usd: $("f-drc").value,
    global_cap_usd: $("f-gc").value,
    month_cap_usd: $("f-mc").value,
    no_month_cap: $("f-mc-none").checked,
    agents: [...$("f-agents").querySelectorAll("input[data-agent]")].map((i) => ({ agent_id: i.dataset.agent, cap_usd: i.value })),
  };
  const { body, errors } = buildBudgetsWrite(S.budgets, form, S.status);
  if (errors.length) {
    for (const er of errors) {
      const field = er.field === "agent_id" ? "agent_cap_usd" : er.field;
      showFieldErr({ field, agent_id: er.agent_id }, { type: er.type, scope: er.scope, ceiling_usd: er.ceiling_usd });
    }
    return;
  }
  if (!Object.keys(body).length) { $("bud-saving").textContent = "Nothing changed."; return; }
  setFormBusy("budgets", true);
  $("bud-saving").textContent = "Saving…";
  const r = await api("PUT", "/api/budgets", body);
  setFormBusy("budgets", false);
  $("f-mc").disabled = $("f-mc-none").checked;
  if (r.ok) {
    S.budgets = r.data;
    fillBudgets();
    $("bud-saving").textContent = "Saved.";
    for (const n of ["agents", "runs", "alerts"]) resetList(n);
    loadAll();
    return;
  }
  $("bud-saving").textContent = "";
  if (r.network) { formError("bud-err", errorCopy({ type: "network" })); return; }
  if (r.status === 403 && !embedded) { forbidden(); return; }
  if (!showFieldErr(errorField(r.error, body), r.error)) formError("bud-err", errorCopy(r.error));
});

$("form-alerts").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (S.saving.alerts) return;
  clearErrors("alerts");
  const hook = checkWebhook($("f-hook").value);
  if (!hook.ok) { fieldError("f-hook", errorCopy({ type: hook.error })); return; }
  const body = { webhook_url: hook.value, desktop: $("f-desk").checked };
  setFormBusy("alerts", true);
  $("al-saving").textContent = "Saving…";
  const r = await api("PUT", "/api/alerts/config", body);
  setFormBusy("alerts", false);
  if (r.ok) { S.cfg = r.data; fillAlerts(); $("al-saving").textContent = "Saved."; loadAll(); return; }
  $("al-saving").textContent = "";
  if (r.network) { formError("al-err", errorCopy({ type: "network" })); return; }
  if (r.status === 403 && !embedded) { forbidden(); return; }
  if (!showFieldErr(errorField(r.error, body), r.error)) formError("al-err", errorCopy(r.error));
});

// ---------- boot ----------
if (!token) {
  showPaste(false);
} else {
  setRemote(isRemote());
  setView("app");
  startPolling();
  loadAll();
}

// ---------- Agency: clients & rebill CSV ----------
function clientBar(spent, cap) {
  const pct = cap > 0 ? Math.min(100, (spent / cap) * 100) : (spent > 0 ? 100 : 0);
  const fill = el("div", { class: "cbar-fill" + (pct >= 100 ? " over" : "") });
  fill.style.width = pct.toFixed(3) + "%";
  return el("div", { class: "cbar-wrap" },
    el("div", { class: "cbar" }, fill),
    el("span", { class: "mono num", text: formatUsd(spent) + " / " + formatUsd(cap) }));
}

function renderClients() {
  const locked = S.clientsLocked;
  $("sec-clients").removeAttribute("aria-busy");
  $("clients-locked").hidden = !locked;
  $("clients-active").hidden = !!locked;
  $("clients-period-wrap").hidden = !!locked;
  if (locked) {
    $("clients-locked-copy").textContent = CLIENTS_LOCKED;
    const apiLine = $("clients-locked-api");
    apiLine.hidden = !!locked.local;
    apiLine.textContent = locked.local ? "" : "403 license_required / " + (FEATURES.includes(locked.feature) ? locked.feature : "client_budgets");
    return;
  }
  if (S.clientPeriod && $("clients-period").value !== S.clientPeriod) $("clients-period").value = S.clientPeriod;
  const L = S.lists.clients;
  if (!L.rows) return;
  $("max-client").textContent = S.status && typeof S.status.max_global_cap_usd === "number" ? "max " + formatUsd(S.status.max_global_cap_usd) : "";
  const canExport = hasFeature(S.license, "rebill_export");
  const body = !L.rows.length
    ? [el("p", { class: "empty-msg", text: L.idx ? "No more clients." : "No clients yet. Add one below." })]
    : [table("Clients", [["client_id"], ["name"], ["monthly spend"], ["calls", 1], ["state"], ["token"], ["actions"]],
      L.rows.map((c) => el("tr", { class: c.over_cap ? "over" : null, "data-client-row": c.client_id },
        el("td", { class: "mono id", text: idText(c.client_id) }),
        el("td", { text: c.name || DASH }),
        el("td", null, clientBar(c.spent_usd, c.cap_usd)),
        el("td", { class: "num", text: String(c.calls) }),
        stateCell(c.over_cap),
        el("td", { class: "mono", text: (c.has_token ? "Active" : "None") + (c.require_token ? " (req)" : "") }),
        el("td", { class: "act-cell" },
          el("button", { class: "link", type: "button", "data-client-edit": c.client_id, onclick: () => editClient(c) }, "Edit"),
          " ",
          el("button", { class: "link", type: "button", "data-client-token": c.client_id, onclick: () => openClientToken(c.client_id) }, "Token"),
          canExport ? " " : null,
          canExport ? el("button", { class: "link", type: "button", "data-client-export": c.client_id, onclick: () => exportClientCsv(c.client_id) }, "Export CSV") : null))))];
  $("clients-body").replaceChildren(...body);
  renderPager("clients");
}

$("clients-period").addEventListener("change", (e) => {
  const v = e.target.value;
  if (/^\d{4}-\d{2}$/.test(v)) { S.clientPeriod = v; resetList("clients"); loadAll(); }
});

function clearClientErrors() {
  for (const id of ["c-id", "c-name", "c-cap"]) { $(id).removeAttribute("aria-invalid"); $(id + "-err").hidden = true; }
  $("client-err").hidden = true;
}
function editClient(c) {
  S.clientEdit = c;
  clearClientErrors();
  $("c-id").value = c.client_id;
  $("c-id").readOnly = true;
  $("c-name").value = c.name || "";
  $("c-cap").value = String(c.cap_usd);
  $("c-req-tok").checked = !!c.require_token;
  $("client-form-title").textContent = "Edit client " + c.client_id;
  $("client-saving").textContent = "";
  $("c-cap").focus();
}
function newClient() {
  S.clientEdit = null;
  clearClientErrors();
  $("c-id").readOnly = false;
  $("c-id").value = ""; $("c-name").value = ""; $("c-cap").value = ""; $("c-req-tok").checked = false;
  $("client-form-title").textContent = "Add or edit a client";
  $("client-saving").textContent = "";
  $("c-id").focus();
}
$("btn-new-client").addEventListener("click", newClient);

$("form-client").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (S.saving.client) return;
  clearClientErrors();
  const id = $("c-id").value.trim();
  if (!/^[A-Za-z0-9._-]{1,64}$/.test(id)) {
    $("c-id").setAttribute("aria-invalid", "true");
    $("c-id-err").textContent = clientError({ type: "invalid_client_id" });
    $("c-id-err").hidden = false;
    return;
  }
  const capVal = Number($("c-cap").value.trim());
  if ($("c-cap").value.trim() === "" || !Number.isFinite(capVal) || capVal < 0) {
    $("c-cap").setAttribute("aria-invalid", "true");
    $("c-cap-err").textContent = clientError({ type: "invalid_cap" });
    $("c-cap-err").hidden = false;
    return;
  }
  S.saving.client = true;
  $("btn-save-client").disabled = true;
  $("client-saving").textContent = "Saving\u2026";
  const r = await api("PUT", "/api/clients/" + encodeURIComponent(id), {
    name: $("c-name").value,
    cap_usd: capVal,
    require_token: $("c-req-tok").checked,
  });
  S.saving.client = false;
  $("btn-save-client").disabled = false;
  if (r.ok) {
    S.clientEdit = r.data;
    $("c-id").readOnly = true;
    $("client-saving").textContent = "Saved.";
    resetList("clients");
    loadAll();
    return;
  }
  $("client-saving").textContent = "";
  if (r.network) { $("client-err").textContent = clientError({ type: "network" }); $("client-err").hidden = false; return; }
  if (isForbidden(r) && !embedded) { forbidden(); return; }
  $("client-err").textContent = clientError(r.error);
  $("client-err").hidden = false;
});

const ctDlg = $("dlg-client-token");
function openClientToken(clientId) {
  S.tokenClientId = clientId;
  $("ct-client-id").textContent = clientId;
  $("ct-token-val").value = "";
  $("ct-reveal").hidden = true;
  $("ct-err").hidden = true;
  ctDlg.showModal();
}
function closeClientToken() {
  $("ct-token-val").value = "";
  $("ct-reveal").hidden = true;
  $("ct-err").hidden = true;
  ctDlg.close();
}
$("btn-ct-close").addEventListener("click", closeClientToken);
ctDlg.addEventListener("close", () => { $("ct-token-val").value = ""; $("ct-reveal").hidden = true; });
$("btn-ct-copy").addEventListener("click", () => {
  const v = $("ct-token-val").value;
  if (v && navigator.clipboard) navigator.clipboard.writeText(v).catch(() => {});
});
$("btn-ct-rotate").addEventListener("click", async () => {
  const id = S.tokenClientId;
  if (!id) return;
  $("ct-err").hidden = true;
  const r = await api("POST", "/api/clients/" + encodeURIComponent(id) + "/token", {});
  if (r.ok && r.data && r.data.token) {
    $("ct-token-val").value = r.data.token;
    $("ct-reveal").hidden = false;
    loadAll();
    return;
  }
  $("ct-err").textContent = clientError(r.network ? { type: "network" } : r.error);
  $("ct-err").hidden = false;
});
$("btn-ct-revoke").addEventListener("click", async () => {
  const id = S.tokenClientId;
  if (!id) return;
  $("ct-err").hidden = true;
  const r = await api("DELETE", "/api/clients/" + encodeURIComponent(id) + "/token", {});
  if (r.ok) {
    $("ct-token-val").value = "";
    $("ct-reveal").hidden = true;
    loadAll();
    return;
  }
  $("ct-err").textContent = clientError(r.network ? { type: "network" } : r.error);
  $("ct-err").hidden = false;
});

async function exportClientCsv(clientId) {
  const per = S.clientPeriod || S.viewPeriod || "";
  const url = "/api/clients/" + encodeURIComponent(clientId) + "/export.csv" + (per ? "?period=" + encodeURIComponent(per) : "");
  const res = await fetch(url, {
    method: "GET",
    headers: { "Authorization": "Bearer " + token },
    credentials: "omit", cache: "no-store", mode: "same-origin", referrerPolicy: "no-referrer",
  });
  if (!res.ok) return;
  const blob = await res.blob();
  const cd = res.headers.get("Content-Disposition") || "";
  const m = /filename="([^"]+)"/.exec(cd);
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = m ? m[1] : ("capstop-" + clientId + ".csv");
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
}

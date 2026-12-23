// Pure formatting and validation helpers for the Capstop dashboard.
// No DOM, no network: unit-tested with `node --test tests/ui/unit`.
// Rules: design/slice2/DASHBOARD.md §7 and docs/dashboard-api.md v2.

export const DASH = "\u2014";

// USD: "$" + at least 2 and at most 9 fraction digits, trailing zeros trimmed
// after the second. Never rounds a small spend down to $0.00.
export function formatUsd(n) {
  if (n === null || n === undefined || n === "") return DASH;
  const v = Number(n);
  if (!Number.isFinite(v)) return DASH;
  const neg = v < 0;
  let s = Math.abs(v).toFixed(9).replace(/0+$/, "");
  if (s.endsWith(".")) s += "00";
  else {
    const frac = s.length - s.indexOf(".") - 1;
    if (frac < 2) s += "0".repeat(2 - frac);
  }
  return (neg ? "-$" : "$") + s;
}

// Share of cap as text. null when there is no cap or the cap is 0 (never divide by 0).
export function formatPct(spent, cap) {
  if (cap === null || cap === undefined) return null;
  const c = Number(cap), s = Number(spent);
  if (!Number.isFinite(c) || c === 0 || !Number.isFinite(s)) return null;
  const p = (s / c) * 100;
  const r = Math.round(p * 10) / 10;
  if (r === 0 && s > 0) return "<0.1%";
  return (Number.isInteger(r) ? String(r) : r.toFixed(1)) + "%";
}

// Meter fill 0..1, capped at the hairline. null = no meter (no cap, or cap 0).
export function meterFraction(spent, cap) {
  if (cap === null || cap === undefined) return null;
  const c = Number(cap), s = Number(spent);
  if (!Number.isFinite(c) || c <= 0 || !Number.isFinite(s)) return null;
  return Math.max(0, Math.min(s / c, 1));
}

const ZONE_SHORT = { "Asia/Calcutta": "IST", "Asia/Kolkata": "IST", "UTC": "UTC", "Etc/UTC": "UTC" };
const DT_OPTS = { day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit", hour12: false };

function zoneLabel(zone, d) {
  if (ZONE_SHORT[zone]) return ZONE_SHORT[zone];
  try {
    const part = new Intl.DateTimeFormat("en-US", { timeZone: zone, timeZoneName: "short" })
      .formatToParts(d).find((p) => p.type === "timeZoneName");
    if (part && part.value) return part.value;
  } catch (_) { /* fall through */ }
  return zone;
}

// ISO-8601 UTC -> "10 Nov 2026, 07:22 IST" in the configured zone.
// Unknown zone -> the UTC instant with a "UTC" label. null -> em dash.
export function formatTime(iso, zone) {
  if (!iso) return DASH;
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso);
  if (zone) {
    try {
      const base = new Intl.DateTimeFormat("en-GB", { ...DT_OPTS, timeZone: zone }).format(d);
      return base + " " + zoneLabel(zone, d);
    } catch (_) { /* invalid zone for this browser */ }
  }
  return new Intl.DateTimeFormat("en-GB", { ...DT_OPTS, timeZone: "UTC" }).format(d) + " UTC";
}

export function isPeriod(p) {
  return typeof p === "string" && /^\d{4}-(0[1-9]|1[0-2])$/.test(p);
}

export function shiftPeriod(period, delta) {
  const [y, m] = period.split("-").map(Number);
  const d = new Date(Date.UTC(y, m - 1 + delta, 1));
  return `${d.getUTCFullYear()}-${String(d.getUTCMonth() + 1).padStart(2, "0")}`;
}

export function periodTitle(period) {
  if (!isPeriod(period)) return "This month";
  const [y, m] = period.split("-").map(Number);
  return new Date(Date.UTC(y, m - 1, 1)).toLocaleString("en-GB", { month: "long", year: "numeric", timeZone: "UTC" });
}

export function idText(v) {
  return v === null || v === undefined ? DASH : String(v);
}

// ---- form parsing ----

// Parse a cap field. "" -> {empty:true}. Accepts an optional leading "$".
// Returns {ok:true,value} | {ok:false,error:"invalid_cap"}.
export function parseCap(raw) {
  const s = String(raw ?? "").trim().replace(/^\$/, "").trim();
  if (s === "") return { ok: true, empty: true, value: null };
  if (!/^(\d+(\.\d*)?|\.\d+)$/.test(s)) return { ok: false, error: "invalid_cap" };
  const v = Number(s);
  if (!Number.isFinite(v) || v < 0) return { ok: false, error: "invalid_cap" };
  return { ok: true, empty: false, value: v };
}

// Which Status ceiling bounds a BudgetsWrite field (API v2 "Ceilings (H7)").
export const CEILING_FOR = {
  default_run_cap_usd: "max_cap_usd",
  global_cap_usd: "max_global_cap_usd",
  month_cap_usd: "max_global_cap_usd",
  agent: "max_global_cap_usd",
};

export const SCOPE_FOR = { default_run_cap_usd: "run", global_cap_usd: "global", month_cap_usd: "month", agent: "agent" };

export function ceilingValue(field, status) {
  const key = CEILING_FOR[field];
  if (!key || !status) return null;
  const v = status[key];
  return typeof v === "number" && Number.isFinite(v) ? v : null;
}

export const AGENT_ID_MAX = 200;

// Build a partial BudgetsWrite from the original Budgets and the form values.
// form = {timezone, default_run_cap_usd, global_cap_usd, month_cap_usd, no_month_cap, agents:[{agent_id,cap_usd}]}
// Returns {body, errors:[{field, agent_id?, type, ceiling_usd?}]}. Only changed fields are sent.
export function buildBudgetsWrite(orig, form, status) {
  const body = {};
  const errors = [];
  const tz = String(form.timezone ?? "").trim();
  if (!tz) errors.push({ field: "timezone", type: "invalid_timezone" });
  else if (tz !== orig.timezone) body.timezone = tz;

  const check = (field, raw, origVal, agentId) => {
    const p = parseCap(raw);
    if (!p.ok) { errors.push({ field, agent_id: agentId, type: "invalid_cap" }); return undefined; }
    if (p.empty) {
      if (field === "month_cap_usd") return null;
      errors.push({ field, agent_id: agentId, type: "invalid_cap" });
      return undefined;
    }
    const key = agentId !== undefined ? "agent" : field;
    const max = ceilingValue(key, status);
    if (max !== null && p.value > max) {
      errors.push({ field, agent_id: agentId, type: "cap_above_ceiling", scope: SCOPE_FOR[key], ceiling_usd: max });
      return undefined;
    }
    return p.value;
  };

  for (const f of ["default_run_cap_usd", "global_cap_usd"]) {
    const v = check(f, form[f], orig[f]);
    if (v !== undefined && v !== orig[f]) body[f] = v;
  }
  const origMonth = orig.month ? orig.month.cap_usd : null;
  const mv = form.no_month_cap ? null : check("month_cap_usd", form.month_cap_usd, origMonth);
  if (mv !== undefined && mv !== origMonth) body.month_cap_usd = mv;

  const origAgents = new Map((orig.agents || []).map((a) => [a.agent_id, a.cap_usd]));
  const changed = [];
  const seen = new Set();
  for (const a of form.agents || []) {
    const id = String(a.agent_id ?? "");
    if (!id.trim() || id.length > AGENT_ID_MAX) {
      errors.push({ field: "agent_id", agent_id: id, type: "invalid_agent_id" });
      continue;
    }
    if (seen.has(id)) continue;
    seen.add(id);
    const v = check("agent_cap_usd", a.cap_usd, origAgents.get(id), id);
    if (v === undefined || v === null) continue;
    if (!origAgents.has(id) || origAgents.get(id) !== v) changed.push({ agent_id: id, cap_usd: v });
  }
  if (changed.length) body.agents = changed;
  return { body, errors };
}

// Light client check; the server applies the full H3 rules.
export function checkWebhook(raw) {
  const s = String(raw ?? "").trim();
  if (s === "") return { ok: true, value: null };
  if (/^https:\/\/[^\s/@]+/i.test(s)) return { ok: true, value: s };
  if (/^http:\/\/(127\.0\.0\.1|\[::1\])(:\d+)?(\/|$)/i.test(s)) return { ok: true, value: s };
  return { ok: false, error: "invalid_webhook_url" };
}

// ---- error copy (driven by error.type only; DASHBOARD.md §4, API v2) ----

const SCOPE_WORD = { run: "run", global: "global", month: "month", agent: "agent" };

export function errorCopy(err) {
  const type = err && err.type;
  switch (type) {
    case "invalid_request": return "The request was malformed. Check the fields and try again.";
    case "invalid_timezone": return "Unknown IANA timezone. UTC is allowed.";
    case "invalid_cap": return "Caps must be finite numbers \u2265 0.";
    case "cap_above_ceiling": {
      const scope = SCOPE_WORD[err.scope];
      const amt = typeof err.ceiling_usd === "number" && Number.isFinite(err.ceiling_usd)
        ? " (" + formatUsd(err.ceiling_usd) + ")" : "";
      return "This cap is above the operator ceiling" + (scope ? " for the " + scope + " scope" : "") + amt +
        ". 0 = block all spend, not unlimited.";
    }
    case "invalid_agent_id": return "agent_id must be 1 to 200 characters.";
    case "invalid_webhook_url": return "Webhook URL must be https: or http://127.0.0.1 (no file:, no link-local or metadata IPs).";
    case "forbidden": return "This request was rejected. The dashboard token is missing or wrong, or a write failed the Origin / Referer check. Caps were not changed.";
    case "unsupported_media_type": return "The request was not sent as JSON (415). Nothing was changed.";
    case "run_not_found": return "No run with this id.";
    case "agent_not_found": return "No agent with this id.";
    case "network": return "Couldn\u2019t reach the Capstop process.";
    default: return "The request failed" + (type ? " (" + String(type) + ")" : "") + ". Nothing was changed.";
  }
}

// Map a cap_above_ceiling / invalid_cap error body to the form field it points at.
export function errorField(err, sentBody) {
  if (!err) return null;
  if (err.type === "invalid_timezone") return { field: "timezone" };
  if (err.type === "invalid_webhook_url") return { field: "webhook_url" };
  if (err.type === "cap_above_ceiling") {
    if (err.scope === "run") return { field: "default_run_cap_usd" };
    if (err.scope === "global") return { field: "global_cap_usd" };
    if (err.scope === "month") return { field: "month_cap_usd" };
    if (err.scope === "agent") return { field: "agent_cap_usd", agent_id: err.agent_id ?? null };
  }
  if (err.type === "invalid_cap" && sentBody) {
    const caps = ["default_run_cap_usd", "global_cap_usd", "month_cap_usd"].filter((k) => k in sentBody);
    if (caps.length === 1 && !sentBody.agents) return { field: caps[0] };
  }
  return null;
}

// Build a list query string. cursor is opaque: passed back exactly as received.
export function listQuery({ limit, cursor, agent_id } = {}) {
  const q = new URLSearchParams();
  if (agent_id !== null && agent_id !== undefined) q.set("agent_id", agent_id);
  if (limit) q.set("limit", String(limit));
  if (cursor) q.set("cursor", cursor);
  const s = q.toString();
  return s ? "?" + s : "";
}

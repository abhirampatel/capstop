// Pure helpers for the slice 3 License and Team budgets panels (SPEC-slice3.md,
// "Slice 3 API contract (frozen)"). No DOM, no network; unit-tested with node --test.
//
// Key rule: nothing here ever takes the pasted license key as input, so no copy
// produced here can contain it. Only enum values the contract defines are turned
// into text; any other server string is dropped.
import { formatTime, formatUsd, parseCap } from "./format.js";

export const STATUSES = ["none", "valid", "expiring", "expired", "invalid"];
export const FEATURES = ["multi_instance", "team_budgets", "signed_webhooks", "client_budgets", "rebill_export"];
export const PLANS = { free: "Free", pro: "Pro", team: "Team", agency: "Agency" };
export const REASONS = {
  not_installed: "No license is installed.",
  expired: "The license has expired.",
  bad_signature: "The signature does not match (bad_signature).",
  unknown_kid: "It was signed with a key this build does not know (unknown_kid).",
  wrong_aud: "It was not issued for Capstop (wrong_aud).",
  bad_version: "Its format version is not supported (bad_version).",
  future_issued_at: "Its issue date is in the future (future_issued_at).",
  clock: "The system clock is earlier than a time this process has already seen (clock).",
  malformed: "It is not a well-formed Capstop license key (malformed).",
  verifier_error: "The license could not be checked (verifier_error).",
};
const SAFE_ID = /^[A-Za-z0-9._-]{1,64}$/;
export const FREE_OK = "Free features are unaffected.";

export function isActive(lic) {
  return !!lic && (lic.status === "valid" || lic.status === "expiring");
}
export function hasFeature(lic, f) {
  return isActive(lic) && Array.isArray(lic.features) && lic.features.includes(f);
}

// License -> plain view model. Only contract enums and numbers/timestamps are used.
export function licenseView(lic, zone) {
  const status = STATUSES.includes(lic && lic.status) ? lic.status : "invalid";
  const plan = PLANS[lic && lic.plan] || "Free";
  const exp = lic && typeof lic.expires_at === "string" && !Number.isNaN(Date.parse(lic.expires_at))
    ? formatTime(lic.expires_at, zone) : null;
  const lines = [];
  if (status === "none") {
    lines.push("No license is installed. This process is on the free plan.");
    lines.push(FREE_OK + " Paid features are not active.");
  } else if (status === "valid") {
    lines.push("When this license expires, paid features turn off. " + FREE_OK);
  } else if (status === "expiring") {
    lines.push(exp ? "This license expires on " + exp + "." : "This license expires soon.");
    lines.push("When it expires, paid features turn off. " + FREE_OK);
  } else if (status === "expired") {
    lines.push(exp ? "This license expired on " + exp + "." : "This license has expired.");
    lines.push("Paid features are off. " + FREE_OK);
  } else {
    const why = REASONS[lic && lic.reason];
    lines.push("This license is not valid." + (why && lic.reason !== "not_installed" ? " " + why : ""));
    lines.push("Paid features are off. " + FREE_OK);
  }
  const listed = Array.isArray(lic && lic.features) ? lic.features : [];
  const features = FEATURES.map((f) => {
    const on = isActive(lic) && listed.includes(f);
    const max = Number.isInteger(lic && lic.max_instances) ? lic.max_instances : null;
    let label = f;
    if (f === "multi_instance" && on && max !== null) label += " · up to " + max;
    return { name: f, on, label: on ? label : f + " · " + (listed.includes(f) ? "off" : "not in this license") };
  });
  const inUse = Number.isInteger(lic && lic.instances_in_use) ? lic.instances_in_use : null;
  const max = Number.isInteger(lic && lic.max_instances) ? lic.max_instances : null;
  return {
    status,
    plan,
    off: !isActive(lic),
    expires: (status === "valid") && exp ? "Expires " + exp : null,
    lines,
    features,
    instances: inUse !== null && max !== null ? "Instances in use: " + inUse + " of " + max : null,
    kid: lic && typeof lic.kid === "string" && SAFE_ID.test(lic.kid) ? lic.kid : null,
    source: lic && lic.source === "env" ? "Installed from CAPSTOP_LICENSE (environment)."
      : lic && lic.source === "file" ? "Installed from the license file." : null,
    envManaged: !!lic && lic.source === "env",
  };
}

// Copy for POST /api/license errors. Never echoes request data.
// `retryAfter` is the Retry-After header as received (the contract does not promise one).
export function licensePostError(err, status, retryAfter) {
  const type = err && err.type;
  switch (type) {
    case "rate_limited": {
      const secs = retryAfterSeconds(retryAfter);
      return "Too many failed attempts (429). Wait " +
        (secs === null ? "a minute" : secs + (secs === 1 ? " second" : " seconds")) +
        " and try again. The key was not installed and nothing was changed.";
    }
    case "license_invalid": {
      const why = REASONS[err.reason];
      return "The key was not installed. " + (why || "It is not a valid license.") +
        " The installed license and plan are unchanged.";
    }
    case "license_managed_by_env":
      return "This process reads its license from CAPSTOP_LICENSE (environment), so a pasted key is refused (409). Nothing was changed.";
    case "payload_too_large":
      return "The pasted text is too large (413; the limit is 16 KiB). Nothing was changed.";
    case "unsupported_media_type":
      return "The request was not sent as JSON (415). Nothing was changed.";
    case "invalid_request":
      return "The request was malformed (400). Nothing was changed.";
    case "forbidden":
      return "This request was rejected (403 forbidden). The dashboard token is missing or wrong, or the write failed the Origin / Referer check. Nothing was changed.";
    case "misdirected_request":
      return "This address is not one the process accepts (421 misdirected_request). Open the dashboard at its loopback address. Nothing was changed.";
    case "network":
      return "Couldn\u2019t reach the Capstop process. Nothing was changed.";
    default:
      return "The key was not installed (" + (Number.isInteger(status) ? status + " " : "") + (ERR_TYPE.test(String(type || "")) ? type : "error") + "). Nothing was changed.";
  }
}

// Error types are short snake_case names. Anything else (a server echoing request data,
// for example the pasted key) is never turned into text.
const ERR_TYPE = /^[a-z][a-z0-9_]{0,47}$/;

// Retry-After as delta-seconds only (1..3600). An HTTP-date or anything else is ignored.
export function retryAfterSeconds(v) {
  if (typeof v !== "string" || !/^\d{1,4}$/.test(v.trim())) return null;
  const n = Number(v.trim());
  return n >= 1 && n <= 3600 ? n : null;
}

export const LOCKED = "Team budgets is a paid feature. It is not active on this license. " + FREE_OK;

// Copy for team errors.
export function teamError(err) {
  const type = err && err.type;
  switch (type) {
    case "license_required": return LOCKED;
    case "invalid_cap": return "Caps must be finite numbers \u2265 0. 0 = block all spend.";
    case "cap_above_ceiling": {
      const amt = typeof err.ceiling_usd === "number" ? " (" + formatUsd(err.ceiling_usd) + ")" : "";
      return "This cap is above the operator ceiling for the team scope" + amt + ". 0 = block all spend, not unlimited.";
    }
    case "agent_in_other_team":
      return "Agent " + safeText(err.agent_id) + " is already in team " + safeText(err.team_id) + ". An agent belongs to at most one team. Nothing was changed.";
    case "invalid_request": return "The request was malformed: team_id must be 1\u201364 of A-Z a-z 0-9 . _ -, a new team needs a cap, and agent ids must be unique, at most 200 characters, at most 1,000 per team.";
    case "invalid_team_id": return "team_id must be 1\u201364 characters from A-Z a-z 0-9 . _ -";
    case "new_team_needs_cap": return "A new team needs a cap.";
    case "too_many_agents": return "A team can have at most 1,000 agent ids.";
    case "agent_id_too_long": return "Each agent id can be at most 200 characters.";
    case "duplicate_agent": return "Each agent id can appear only once.";
    case "team_not_found": return "No team with this id.";
    case "forbidden": return "This request was rejected (403 forbidden). Caps were not changed.";
    case "unsupported_media_type": return "The request was not sent as JSON (415). Nothing was changed.";
    case "network": return "Couldn\u2019t reach the Capstop process.";
    default: return "The request failed (" + (SAFE_ID.test(String(type || "")) ? type : "error") + "). Nothing was changed.";
  }
}
function safeText(v) {
  return typeof v === "string" ? v : "\u2014";
}

export const TEAM_ID = /^[A-Za-z0-9._-]{1,64}$/;

export function parseAgentIds(raw) {
  return String(raw ?? "").split(/[\s,]+/).map((s) => s.trim()).filter(Boolean);
}

// Build a TeamWrite. existing = Team or null (new). Only changed fields are sent.
// Returns {body, errors:[{field,type,ceiling_usd?}]}.
export function buildTeamWrite(teamId, existing, form, status) {
  const errors = [];
  const body = {};
  if (!TEAM_ID.test(teamId)) errors.push({ field: "team_id", type: "invalid_team_id" });
  const cap = parseCap(form.cap_usd);
  if (!cap.ok) errors.push({ field: "cap_usd", type: "invalid_cap" });
  else if (cap.empty) {
    if (!existing) errors.push({ field: "cap_usd", type: "new_team_needs_cap" });
  } else {
    const max = status && typeof status.max_global_cap_usd === "number" ? status.max_global_cap_usd : null;
    if (max !== null && cap.value > max) errors.push({ field: "cap_usd", type: "cap_above_ceiling", scope: "team", ceiling_usd: max });
    else if (!existing || existing.cap_usd !== cap.value) body.cap_usd = cap.value;
  }
  const ids = parseAgentIds(form.agent_ids);
  if (ids.length > 1000) errors.push({ field: "agent_ids", type: "too_many_agents" });
  else if (ids.some((a) => a.length > 200)) errors.push({ field: "agent_ids", type: "agent_id_too_long" });
  else if (new Set(ids).size !== ids.length) errors.push({ field: "agent_ids", type: "duplicate_agent" });
  else {
    const prev = existing && Array.isArray(existing.agent_ids) ? existing.agent_ids : null;
    if (!prev || prev.length !== ids.length || prev.some((a, i) => a !== ids[i])) body.agent_ids = ids;
  }
  return { body, errors };
}

export const CLIENTS_LOCKED = "Agency clients and rebill CSV export require an Agency license (client_budgets / rebill_export). " + FREE_OK;

export function clientError(err) {
  const type = err && err.type;
  switch (type) {
    case "license_required": return CLIENTS_LOCKED;
    case "invalid_client_id": return "client_id must be 1\u201364 characters from A-Z a-z 0-9 . _ -";
    case "invalid_cap": return "Caps must be finite numbers \u2265 0. 0 = block all spend.";
    case "cap_above_ceiling": {
      const amt = typeof err.ceiling_usd === "number" ? " (" + formatUsd(err.ceiling_usd) + ")" : "";
      return "This cap is above the operator ceiling" + amt + ".";
    }
    case "client_not_found": return "No client with this id.";
    case "invalid_date_range": return "Invalid period or date range.";
    case "forbidden": return "This request was rejected (403 forbidden). Nothing was changed.";
    case "network": return "Couldn\u2019t reach the Capstop process.";
    default: return "The request failed (" + (SAFE_ID.test(String(type || "")) ? type : "error") + "). Nothing was changed.";
  }
}

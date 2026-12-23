// Unit tests for capstop/ui/assets/format.js. Run: node --test "tests/ui/unit/*.test.mjs"
import test from "node:test";
import assert from "node:assert/strict";
import * as F from "../../../capstop/ui/assets/format.js";

test("formatUsd: design §7 examples", () => {
  assert.equal(F.formatUsd(1), "$1.00");
  assert.equal(F.formatUsd(0.00045), "$0.00045");
  assert.equal(F.formatUsd(12.408501), "$12.408501");
  assert.equal(F.formatUsd(100), "$100.00");
  assert.equal(F.formatUsd(0.1), "$0.10");
  assert.equal(F.formatUsd(0), "$0.00");
});
test("formatUsd: never rounds small spend to $0.00, max 9 digits", () => {
  assert.equal(F.formatUsd(0.000000001), "$0.000000001");
  assert.equal(F.formatUsd(1.00045), "$1.00045");
  assert.equal(F.formatUsd(50.0012), "$50.0012");
  assert.equal(F.formatUsd(0.0000000004), "$0.00");
});
test("formatUsd: null/invalid -> em dash", () => {
  assert.equal(F.formatUsd(null), F.DASH);
  assert.equal(F.formatUsd(undefined), F.DASH);
  assert.equal(F.formatUsd("abc"), F.DASH);
  assert.equal(F.formatUsd(Infinity), F.DASH);
});
test("formatPct", () => {
  assert.equal(F.formatPct(12.4, 50), "24.8%");
  assert.equal(F.formatPct(50, 50), "100%");
  assert.equal(F.formatPct(50.0012, 50), "100%");
  assert.equal(F.formatPct(14.604951, 50), "29.2%");
  assert.equal(F.formatPct(0.00001, 50), "<0.1%");
  assert.equal(F.formatPct(0, 50), "0%");
  assert.equal(F.formatPct(1, null), null);
  assert.equal(F.formatPct(1, 0), null, "cap 0 never divides");
});
test("meterFraction: capped at the hairline, none without cap", () => {
  assert.equal(F.meterFraction(25, 50), 0.5);
  assert.equal(F.meterFraction(60, 50), 1);
  assert.equal(F.meterFraction(1, null), null);
  assert.equal(F.meterFraction(1, 0), null);
});
test("formatTime: configured zone with IST label; UTC fallback; null dash", () => {
  assert.equal(F.formatTime("2026-11-10T01:52:18Z", "Asia/Calcutta"), "10 Nov 2026, 07:22 IST");
  assert.equal(F.formatTime("2026-11-10T01:52:18Z", "UTC"), "10 Nov 2026, 01:52 UTC");
  assert.equal(F.formatTime("2026-11-10T01:52:18Z", "Not/AZone"), "10 Nov 2026, 01:52 UTC");
  assert.match(F.formatTime("2026-11-10T01:52:18Z", "America/New_York"), /^9 Nov 2026, 20:52 EST$/);
  assert.equal(F.formatTime(null, "UTC"), F.DASH);
});
test("periods", () => {
  assert.equal(F.shiftPeriod("2026-11", 1), "2026-12");
  assert.equal(F.shiftPeriod("2026-12", 1), "2027-01");
  assert.equal(F.shiftPeriod("2026-01", -1), "2025-12");
  assert.equal(F.periodTitle("2026-11"), "November 2026");
  assert.equal(F.isPeriod("2026-13"), false);
});
test("idText: null agent is an em dash, not 'null'", () => {
  assert.equal(F.idText(null), F.DASH);
  assert.equal(F.idText("nightly-42"), "nightly-42");
});
test("parseCap", () => {
  assert.deepEqual(F.parseCap("5"), { ok: true, empty: false, value: 5 });
  assert.deepEqual(F.parseCap(" $1.50 "), { ok: true, empty: false, value: 1.5 });
  assert.deepEqual(F.parseCap(".5"), { ok: true, empty: false, value: 0.5 });
  assert.equal(F.parseCap("").empty, true);
  for (const bad of ["-1", "abc", "1e3", "Infinity", "NaN", "1,000", "0x10"]) assert.equal(F.parseCap(bad).ok, false, bad);
  assert.equal(F.parseCap("0").value, 0, "0 is a valid cap (blocks all spend)");
});
const STATUS = { max_cap_usd: 10, max_global_cap_usd: 1000 };
const ORIG = { timezone: "Asia/Calcutta", default_run_cap_usd: 1, global_cap_usd: 100, month: { cap_usd: 50 },
  agents: [{ agent_id: "nightly", cap_usd: 20 }, { agent_id: "research", cap_usd: 10 }] };
const FORM = (o = {}) => ({ timezone: "Asia/Calcutta", default_run_cap_usd: "1", global_cap_usd: "100", month_cap_usd: "50",
  no_month_cap: false, agents: [{ agent_id: "nightly", cap_usd: "20" }, { agent_id: "research", cap_usd: "10" }], ...o });
test("buildBudgetsWrite: partial, only changed fields", () => {
  assert.deepEqual(F.buildBudgetsWrite(ORIG, FORM(), STATUS), { body: {}, errors: [] });
  assert.deepEqual(F.buildBudgetsWrite(ORIG, FORM({ month_cap_usd: "5" }), STATUS).body, { month_cap_usd: 5 });
  const r = F.buildBudgetsWrite(ORIG, FORM({ agents: [{ agent_id: "nightly", cap_usd: "25" }, { agent_id: "research", cap_usd: "10" }, { agent_id: "new", cap_usd: "3" }] }), STATUS);
  assert.deepEqual(r.body, { agents: [{ agent_id: "nightly", cap_usd: 25 }, { agent_id: "new", cap_usd: 3 }] });
});
test("buildBudgetsWrite: no monthly cap / empty month sends null", () => {
  assert.deepEqual(F.buildBudgetsWrite(ORIG, FORM({ no_month_cap: true }), STATUS).body, { month_cap_usd: null });
  assert.deepEqual(F.buildBudgetsWrite(ORIG, FORM({ month_cap_usd: "" }), STATUS).body, { month_cap_usd: null });
});
test("buildBudgetsWrite: ceilings per API v2 (run -> max_cap_usd; global/month/agent -> max_global_cap_usd)", () => {
  const e1 = F.buildBudgetsWrite(ORIG, FORM({ default_run_cap_usd: "10.01" }), STATUS).errors;
  assert.deepEqual(e1, [{ field: "default_run_cap_usd", agent_id: undefined, type: "cap_above_ceiling", scope: "run", ceiling_usd: 10 }]);
  assert.equal(F.buildBudgetsWrite(ORIG, FORM({ default_run_cap_usd: "10" }), STATUS).errors.length, 0, "exactly at ceiling ok");
  assert.equal(F.buildBudgetsWrite(ORIG, FORM({ month_cap_usd: "999" }), STATUS).errors.length, 0, "month uses global ceiling");
  assert.equal(F.buildBudgetsWrite(ORIG, FORM({ month_cap_usd: "1000.01" }), STATUS).errors[0].type, "cap_above_ceiling");
  assert.equal(F.buildBudgetsWrite(ORIG, FORM({ global_cap_usd: "1000.01" }), STATUS).errors[0].field, "global_cap_usd");
  const ag = F.buildBudgetsWrite(ORIG, FORM({ agents: [{ agent_id: "nightly", cap_usd: "1000.01" }] }), STATUS).errors[0];
  assert.equal(ag.agent_id, "nightly");
  assert.equal(ag.scope, "agent");
  assert.equal(F.buildBudgetsWrite(ORIG, FORM({ month_cap_usd: "1000.01" }), STATUS).errors[0].scope, "month");
  assert.equal(F.buildBudgetsWrite(ORIG, FORM({ global_cap_usd: "5000" }), {}).errors.length, 0, "no ceiling known -> server decides");
});
test("buildBudgetsWrite: invalid input never produces a body field", () => {
  const r = F.buildBudgetsWrite(ORIG, FORM({ global_cap_usd: "-1", timezone: " " }), STATUS);
  assert.deepEqual(r.errors.map((e) => e.type).sort(), ["invalid_cap", "invalid_timezone"]);
  assert.deepEqual(F.buildBudgetsWrite(ORIG, FORM({ agents: [{ agent_id: "x".repeat(201), cap_usd: "1" }] }), STATUS).errors[0].type, "invalid_agent_id");
});
test("checkWebhook", () => {
  assert.deepEqual(F.checkWebhook(""), { ok: true, value: null });
  assert.equal(F.checkWebhook("https://hooks.example/x").ok, true);
  assert.equal(F.checkWebhook("http://127.0.0.1:9090/h").ok, true);
  assert.equal(F.checkWebhook("http://[::1]:9/").ok, true);
  for (const bad of ["file:///etc/passwd", "http://localhost/", "http://example.com/", "ftp://x", "http://127.0.0.1.evil.example/"]) {
    assert.equal(F.checkWebhook(bad).ok, false, bad);
  }
});
test("errorCopy: keyed by error.type; cap_above_ceiling (not cap_above_max)", () => {
  const c = F.errorCopy({ type: "cap_above_ceiling", scope: "global", ceiling: "max_global_cap_usd", ceiling_usd: 500 });
  assert.equal(c, "This cap is above the operator ceiling for the global scope ($500.00). 0 = block all spend, not unlimited.");
  assert.match(F.errorCopy({ type: "forbidden" }), /Caps were not changed/);
  assert.match(F.errorCopy({ type: "unsupported_media_type" }), /415/);
  assert.match(F.errorCopy({ type: "cap_above_max" }), /request failed \(cap_above_max\)/, "old v1 key has no special copy");
  assert.match(F.errorCopy({ type: "<b>x</b>" }), /<b>x<\/b>/, "copy is plain text; the caller renders it with textContent");
});
test("errorField maps v2 error bodies to fields", () => {
  assert.deepEqual(F.errorField({ type: "cap_above_ceiling", scope: "run" }), { field: "default_run_cap_usd" });
  assert.deepEqual(F.errorField({ type: "cap_above_ceiling", scope: "agent", agent_id: "a" }), { field: "agent_cap_usd", agent_id: "a" });
  assert.deepEqual(F.errorField({ type: "invalid_timezone" }), { field: "timezone" });
  assert.deepEqual(F.errorField({ type: "invalid_cap" }, { global_cap_usd: -1 }), { field: "global_cap_usd" });
  assert.equal(F.errorField({ type: "invalid_cap" }, { global_cap_usd: 1, month_cap_usd: 2 }), null);
});
test("listQuery: cursor passed back verbatim (opaque), encoded only for the URL", () => {
  assert.equal(F.listQuery({ limit: 100 }), "?limit=100");
  const c = "eyJvIjoxMDB9+/=";
  const q = new URLSearchParams(F.listQuery({ limit: 25, cursor: c, agent_id: "night ly" }).slice(1));
  assert.equal(q.get("cursor"), c);
  assert.equal(q.get("agent_id"), "night ly");
  assert.equal(F.listQuery({}), "");
});

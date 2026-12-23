// Unit tests for capstop/ui/assets/license.js. Run: node --test "tests/ui/unit/*.test.mjs"
import test from "node:test";
import assert from "node:assert/strict";
import * as L from "../../../capstop/ui/assets/license.js";

const KEY = "capstop1.eyJ2IjoxLCJraWQiOiJ0ZXN0LTIwMjYifQ.c2lnbmF0dXJlc2lnbmF0dXJlc2lnbmF0dXJl";
const base = { status: "none", reason: "not_installed", plan: "free", features: [], kid: null, expires_at: null,
  days_left: null, max_instances: 1, instances_in_use: 1, source: null };

test("licenseView: each status", () => {
  assert.equal(L.licenseView(base, "UTC").status, "none");
  assert.equal(L.licenseView(base, "UTC").plan, "Free");
  const valid = { ...base, status: "valid", reason: null, plan: "team", features: ["team_budgets"], kid: "test-2026",
    expires_at: "2027-01-01T00:00:00Z", days_left: 52, max_instances: 10, source: "file" };
  const v = L.licenseView(valid, "UTC");
  assert.equal(v.plan, "Team"); assert.equal(v.off, false); assert.match(v.expires, /^Expires /);
  assert.match(L.licenseView({ ...valid, status: "expiring" }, "UTC").lines[0], /expires on/);
  const ex = L.licenseView({ ...valid, status: "expired", reason: "expired", plan: "free" }, "UTC");
  assert.equal(ex.off, true); assert.equal(ex.plan, "Free");
  assert.ok(ex.features.every((f) => !f.on));
  assert.match(L.licenseView({ ...base, status: "invalid", reason: "bad_signature" }, "UTC").lines[0], /not valid/);
  assert.equal(L.licenseView({ ...valid, source: "env" }, "UTC").envManaged, true);
});

test("licenseView: a server that echoes the key never gets it into the view", () => {
  const evil = { ...base, status: KEY, reason: KEY, plan: KEY, features: [KEY, "team_budgets"], kid: KEY,
    expires_at: KEY, source: KEY, license: KEY };
  assert.ok(!JSON.stringify(L.licenseView(evil, "UTC")).includes("capstop1."));
});

test("licensePostError: rate_limited without and with Retry-After", () => {
  const a = L.licensePostError({ type: "rate_limited" }, 429, null);
  assert.match(a, /Too many failed attempts \(429\)\. Wait a minute and try again\./);
  assert.match(L.licensePostError({ type: "rate_limited" }, 429, "30"), /Wait 30 seconds and try again/);
  assert.match(L.licensePostError({ type: "rate_limited" }, 429, "1"), /Wait 1 second and/);
  for (const bad of ["Wed, 21 Oct 2026 07:28:00 GMT", "-5", "0", "99999", "30; " + KEY, KEY]) {
    const m = L.licensePostError({ type: "rate_limited" }, 429, bad);
    assert.match(m, /Wait a minute/, bad);
    assert.ok(!m.includes("capstop1."));
  }
});

test("retryAfterSeconds: delta-seconds only", () => {
  assert.equal(L.retryAfterSeconds("60"), 60);
  assert.equal(L.retryAfterSeconds(" 5 "), 5);
  assert.equal(L.retryAfterSeconds(null), null);
  assert.equal(L.retryAfterSeconds("1.5"), null);
});

test("licensePostError: every contract error, and none echoes the key", () => {
  const cases = [
    [{ type: "license_invalid", reason: "expired" }, 400, /has expired/],
    [{ type: "license_invalid", reason: "malformed" }, 400, /not installed/],
    [{ type: "license_managed_by_env" }, 409, /CAPSTOP_LICENSE/],
    [{ type: "payload_too_large" }, 413, /16 KiB/],
    [{ type: "unsupported_media_type" }, 415, /JSON \(415\)/],
    [{ type: "invalid_request" }, 400, /malformed \(400\)/],
    [{ type: "forbidden" }, 403, /403 forbidden/],
    [{ type: "misdirected_request" }, 421, /421/],
    [{ type: "rate_limited" }, 429, /429/],
    [{ type: "network" }, undefined, /reach/],
  ];
  for (const [err, st, re] of cases) {
    const echoed = { ...err, detail: KEY, license: KEY, ...(err.reason ? {} : { reason: KEY }) };
    const m = L.licensePostError(echoed, st, KEY);
    assert.match(m, re);
    assert.ok(!m.includes("capstop1.") && !m.includes(KEY.split(".")[2]), m);
  }
  // unknown types: a snake_case name is shown, anything else is not
  assert.match(L.licensePostError({ type: "teapot" }, 418), /\(418 teapot\)/);
  assert.match(L.licensePostError({ type: KEY }, 400), /\(400 error\)/);
  assert.match(L.licensePostError({ type: "Capstop1-x" }, 400), /\(400 error\)/);
  assert.match(L.licensePostError({ type: "license_invalid", reason: KEY }, 400), /not a valid license/);
});

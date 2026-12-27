import test from "node:test";
import assert from "node:assert/strict";
import * as L from "../../../capstop/ui/assets/license.js";

test("Agency plan and features in licenseView", () => {
  const lic = {
    status: "valid", reason: null, plan: "agency",
    features: ["client_budgets", "rebill_export"],
    kid: "release-1", expires_at: "2028-01-01T00:00:00Z",
    days_left: 365, max_instances: 1, instances_in_use: 1, source: "file",
  };
  const v = L.licenseView(lic, "UTC");
  assert.equal(v.plan, "Agency");
  assert.equal(L.hasFeature(lic, "client_budgets"), true);
  assert.equal(L.hasFeature(lic, "rebill_export"), true);
  assert.match(L.clientError({ type: "license_required" }), /Agency license/);
  assert.match(L.clientError({ type: "invalid_client_id" }), /client_id/);
  assert.match(L.clientError({ type: "cap_above_ceiling", ceiling_usd: 1000 }), /ceiling/);
});

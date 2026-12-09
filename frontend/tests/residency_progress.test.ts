import assert from "node:assert/strict";
import { it } from "node:test";
import type { Residency } from "../src/api/residency.ts";
import { residencyView } from "../src/components/residencyView.ts";

const pending: Residency = { ok: true, occupancyStatus: "confirmed", credentialStatus: "pending_issuance" };

it("keeps a saved application distinct from transaction finality and issuance", () => {
  assert.equal(residencyView(pending).badge, "等待签发");
  for (const [stage, badge] of [
    ["awaiting_issuer", "等待签发方"], ["issuer_claimed", "签发方已领取"],
    ["awaiting_finality", "等待链上确认"], ["registration_rejected", "登记未通过"],
  ] as const) {
    assert.equal(residencyView({ ...pending, issuanceStage: stage }).badge, badge);
  }
  const stopped = residencyView({ ...pending, issuanceStage: "awaiting_finality", issuerTrackingEnabled: false });
  assert.equal(stopped.badge, "签发服务待配置");
  assert.match(stopped.title, /交易已提交/);
  assert.match(stopped.body, /管理员/);
  const missingReceipt = residencyView({ ...pending, issuanceStage: "record_unverified", issuerTrackingEnabled: false });
  assert.equal(missingReceipt.badge, "待核对原回执");
  assert.equal(residencyView({ ...pending, credentialStatus: "issued" }).badge, "已签发");
});

it("distinguishes an unconfirmed move-in, a missing request and a revoked credential", () => {
  assert.equal(residencyView({ ...pending, credentialStatus: "not_started", occupancyStatus: "not_confirmed" }).badge, "待确认入住");
  assert.equal(residencyView({ ...pending, credentialStatus: "not_started" }).badge, "待申请");
  assert.equal(residencyView({ ...pending, credentialStatus: "revoked" }).badge, "已撤销");
});

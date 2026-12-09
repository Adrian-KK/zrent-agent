import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { TESTNET_GENESIS, type ConcordiumWallet } from "../src/wallet/concordium.ts";
import {
  accountVerificationKey, addPreparedCredential, claimSigningError, metadataResource, validatePrepared, walletProof, requireClaimWallet,
  type PreparedClaim, type WalletIssueResult,
} from "../src/wallet/credentialClaim.ts";

const account = "3bybdfgUt9QXP35kotmTnhb7wzQA255SepqqzUm4qmCFo1iGpK";
const holder = "did:ccd:testnet:pkc:" + "1".repeat(64);
const cid = "wc_" + "1".repeat(32);
const expiry = "2027-01-02T01:02:03.000Z";
const claim: PreparedClaim = {
  kind: "income", walletAccount: account, claimId: cid, expiresAt: expiry,
  registry: { index: "13235", subindex: "0" },
  challenge: ["ZRent Testnet | Authorize income credential delivery", "Wallet: " + account, "Claim: " + cid,
    "Expires: " + expiry, "Nonce: " + "a".repeat(64)].join("\n"),
  metadataUrl: 'data:,{"title":"Income"}',
  credential: {$schema:"https://json-schema.org/draft/2020-12/schema",type:["VerifiableCredential","ConcordiumVerifiableCredential","SimulatedMonthlyIncome"],
    issuer:"did:ccd:testnet:sci:13235:0/issuer", issuanceDate:"2026-12-08T00:00:00.000Z", credentialSubject:{attributes:{monthlyIncome:22500}},
    credentialSchema: {type:"SimulatedMonthlyIncome",id:'data:,{"$ref":"#/$defs/Income"}'}},
};
const signature: WalletIssueResult = {proof:{type:"Ed25519Signature2020",proofPurpose:"assertionMethod",
  verificationMethod:claim.credential.issuer,proofValue:"d".repeat(128)}, randomness:{monthlyIncome:"f".repeat(64)}};
function wallet(add: ConcordiumWallet["addWeb3IdCredential"], network = TESTNET_GENESIS): ConcordiumWallet {
  return {addWeb3IdCredential:add, connect:async()=>account, getMostRecentlySelectedAccount:async()=>account,
    getSelectedChain:async()=>network, grpcTransport:{} as NonNullable<ConcordiumWallet["grpcTransport"]>,
    signMessage:async()=>({}),requestVerifiablePresentation:async()=>({})};
}

describe("Wallet credential delivery", () => {
  it("preserves wallet signing rejection categories without disclosing provider payloads", () => {
    for (const [reason, expected] of [
      [new Error("Another prompt is already open"), "wallet_prompt_pending"],
      ["Site is not whitelisted", "wallet_connection_required"],
      [{message: "The message port closed before a response was received."}, "wallet_connection_lost"],
      ["User rejected signing", "wallet_cancelled"],
      [null, "wallet_sign_failed"],
      ["arbitrary provider diagnostic", "wallet_sign_failed"],
    ] as const) {
      assert.equal(claimSigningError(reason).message, expected);
    }
  });
  it("preserves authoritative raw JSON schema including fragments and rejects non-JSON data resources", () => {
    validatePrepared(claim,"income",account);
    assert.equal(metadataResource("data:application/json;base64,e30="),true);
    for (const invalid of ["data:text/html,<script>alert(1)</script>","http://issuer.test/metadata","https://user:pass@issuer.test","javascript:alert(1)","data:,[]"]) {
      assert.equal(metadataResource(invalid),false);
    }
    assert.throws(()=>validatePrepared({...claim,challenge:"other"},"income",account));
    assert.throws(()=>validatePrepared({...claim,credential:{...claim.credential,issuer:claim.credential.issuer.replace("13235","13236")}},"income",account));
    validatePrepared({...claim,registry:{index:"13236",subindex:"0"},
      credential:{...claim.credential,issuer:claim.credential.issuer.replace("13235","13236")}},"income",account);
  });
  it("checks Testnet and wallet account before calling the provider", async () => {
    let calls = 0;
    const w = wallet(async()=>{calls++; return holder},"mainnet");
    await assert.rejects(requireClaimWallet(w),/testnet_required/);
    await assert.rejects(addPreparedCredential(w,claim,async()=>signature),/testnet_required/);
    w.getSelectedChain=async()=>TESTNET_GENESIS;
    w.getMostRecentlySelectedAccount=async()=>"another-account";
    await assert.rejects(addPreparedCredential(w,claim,async()=>signature),/wallet_changed/);
    assert.equal(calls,0);
  });
  it("uses the claim's same-site lookup when the wallet RPC fails or stalls", async (t) => {
    const {ConcordiumGRPCClient} = await import("@concordium/web-sdk/grpc");
    const verifyKey = "a".repeat(64);
    const walletRpc = t.mock.method(ConcordiumGRPCClient.prototype, "getAccountInfo", async () => { throw Error("offline"); });
    const fallback = t.mock.fn(async () => verifyKey);
    const provider = wallet(async () => holder);
    assert.equal(await accountVerificationKey(provider, account, fallback), verifyKey);
    walletRpc.mock.mockImplementation(() => new Promise(() => {}));
    assert.equal(await accountVerificationKey(provider, account, fallback), verifyKey);
    assert.equal(fallback.mock.callCount(), 2);
    delete provider.grpcTransport;
    await assert.rejects(accountVerificationKey(provider, account, async () => { throw Error("wallet_account_lookup_failed"); }), /wallet_account_lookup_failed/);
  });
  it("returns once the browser wallet has saved the matching DID and issues once across repeated callbacks",async()=>{
    let calls = 0;
    const w = wallet(async (credential,metadata,callback)=>{
      assert.equal(credential.credentialSubject.attributes.monthlyIncome,22500n);
      assert.equal(credential.credentialSchema.id,claim.credential.credentialSchema.id);
      assert.deepEqual(metadata,{url:claim.metadataUrl});
      assert.deepEqual(await Promise.all([callback(holder),callback(holder)]),[signature,signature]);
      return holder;
    });
    await addPreparedCredential(w,claim,async(did)=>{calls++; assert.equal(did,holder); return signature;});
    assert.equal(calls,1);
  });
  it("never acknowledges a mismatched DID, cancelled prompt or unresolved issuance",async()=>{
    await assert.rejects(addPreparedCredential(wallet(async()=>{throw Error("User rejected")}),claim,async()=>signature),/rejected/);
    await assert.rejects(addPreparedCredential(wallet(async(_c,_m,cb)=>{await cb(holder); return holder+"a";}),claim,async()=>signature),/wallet_save_unconfirmed/);
    await assert.rejects(addPreparedCredential(wallet(async(_c,_m,cb)=>{await cb(holder.replace("testnet","mainnet"));return holder;}),claim,async()=>signature),/invalid_holder/);
    assert.throws(()=>walletProof({status:"reconciliation_required"},claim.credential),/reconciliation_required/);
    assert.throws(()=>walletProof({...signature,proof:{...signature.proof,verificationMethod:holder.replace("testnet","mainnet")}},claim.credential),/issuer_reply_incomplete/);
    assert.deepEqual(walletProof({...signature,status:"submitted"},claim.credential),signature);
    const publicKeyProof = {...signature,proof:{...signature.proof,verificationMethod:holder}};
    assert.deepEqual(walletProof(publicKeyProof,claim.credential),publicKeyProof);
  });
});

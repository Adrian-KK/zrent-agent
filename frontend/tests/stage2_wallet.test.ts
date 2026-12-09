import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { describe, it } from "node:test";
import {
  ACCOUNT_TRANSACTION_TYPE_TRANSFER_WITH_MEMO,
  buildProofStatements,
  buildTransferWithMemoPayload,
  encodeCborTextMemoHex,
  requestWalletProof,
  sendPaymentTransfer,
} from "../src/wallet/concordium.ts";
import type { ProofRequest } from "../src/api/requests.ts";

describe("Concordium S2 wallet adapter", () => {
  it("encodes payment memo as RFC 8949 CBOR text string matching backend verification", () => {
    const paymentId = "pay_demo_b02_001";
    const memo = "zrent-" + createHash("sha256").update(paymentId, "ascii").digest("hex");
    assert.equal(memo.length, 70);

    const cborHex = encodeCborTextMemoHex(memo);
    const expectedHex = "7846" + Buffer.from(memo, "ascii").toString("hex");
    assert.equal(cborHex, expectedHex);
  });

  it("builds TransferWithMemo payload compatible with both SDK objects and JSON serialization", () => {
    const recipient = "3bybdfgUt9QXP35kotmTnhb7wzQA255SepqqzUm4qmCFo1iGpK";
    const memo = "zrent-" + "a".repeat(64);
    const payload = buildTransferWithMemoPayload({
      amountMicroCcd: 6_900_000,
      recipient,
      memo,
    });

    assert.equal(payload.amount.microCcdAmount, 6_900_000n);
    assert.equal(payload.toAddress.address, recipient);
    assert.equal(payload.memo.data[0], 0x78);
    assert.equal(payload.memo.data[1], 0x46);

    const serialized = JSON.parse(JSON.stringify(payload));
    assert.deepEqual(serialized, {
      amount: "6900000",
      toAddress: recipient,
      memo: "0048" + "7846" + Buffer.from(memo, "ascii").toString("hex"),
    });
  });

  it("builds AttributeInRange and AttributeInSet statements with dynamic registrySubindex", () => {
    const incomeReq: ProofRequest = {
      ok: true,
      requestId: "req_inc",
      proofRequestId: "prf_1",
      challenge: "ab".repeat(32),
      registryIndex: 13139,
      registrySubindex: 0,
      credentialType: "SimulatedMonthlyIncome",
      network: "testnet",
      statement: { type: "AttributeInRange", attributeTag: "monthlyIncome", lower: 20700, upper: 10000000 },
      expiresAt: "2026-12-05T12:00:00Z",
    };
    const incomeStmts = buildProofStatements(incomeReq) as Array<{
      idQualifier: { type: string; issuers: Array<{ index: bigint; subindex: bigint }> };
      statement: Array<Record<string, unknown>>;
    }>;
    assert.equal(incomeStmts[0].idQualifier.issuers[0].index, 13139n);
    assert.equal(incomeStmts[0].idQualifier.issuers[0].subindex, 0n);
    assert.equal(incomeStmts[0].statement[0].lower, 20700n);

    const parkingReq: ProofRequest = {
      ok: true,
      requestId: "req_park",
      proofRequestId: "prf_2",
      challenge: "cd".repeat(32),
      registryIndex: 13234,
      registrySubindex: 3,
      credentialType: "Residence",
      network: "testnet",
      statement: { type: "AttributeInSet", attributeTag: "buildingId", set: ["B01", "B02", "B03", "B04"] },
      expiresAt: "2026-12-05T12:00:00Z",
    };
    const parkingStmts = buildProofStatements(parkingReq) as Array<{
      idQualifier: { type: string; issuers: Array<{ index: bigint; subindex: bigint }> };
      statement: Array<Record<string, unknown>>;
    }>;
    assert.equal(parkingStmts[0].idQualifier.issuers[0].index, 13234n);
    assert.equal(parkingStmts[0].idQualifier.issuers[0].subindex, 3n);
    assert.deepEqual(parkingStmts[0].statement[0], {
      type: "AttributeInSet",
      attributeTag: "buildingId",
      set: ["B01", "B02", "B03", "B04"],
    });
  });

  it("handles wallet proof and TransferWithMemo submission and cancellation cleanly", async () => {
    const payer = "3bVnEBZy27w7d35kVLVzSL7AumNAeyePjUdCfQrnoUTbunKEx5";
    const recipient = "3bybdfgUt9QXP35kotmTnhb7wzQA255SepqqzUm4qmCFo1iGpK";
    const fakeTx = "ef".repeat(32);
    const testnetGenesis = "4221332d34e1694168c2a0c0b3fd0f273809612cb13d000d5c2e00e85f50f796";
    let capturedType: number | null = null;

    (globalThis as unknown as { window: Record<string, unknown> }).window = {
      concordium: {
        connect: async () => payer,
        getSelectedChain: async () => testnetGenesis,
        requestVerifiablePresentation: async (_c: string, stmts: unknown[]) => ({
          verifiableCredential: stmts.length,
        }),
        sendTransaction: async (account: string, type: number) => {
          assert.equal(account, payer);
          capturedType = type;
          return fakeTx;
        },
      },
    };

    const proofRes = await requestWalletProof({
      ok: true,
      requestId: "req_rev",
      proofRequestId: "prf_3",
      challenge: "11".repeat(32),
      registryIndex: 13234,
      registrySubindex: 0,
      credentialType: "Residence",
      network: "testnet",
      statement: { type: "AttributeInSet", attributeTag: "buildingId", set: ["B01", "B02"] },
      expiresAt: "2026-12-05T12:00:00Z",
    });
    assert.equal(proofRes.kind, "presentation");

    const payRes = await sendPaymentTransfer({
      amountMicroCcd: 6_900_000,
      recipient,
      memo: "zrent-" + "b".repeat(64),
    });
    assert.equal(capturedType, ACCOUNT_TRANSACTION_TYPE_TRANSFER_WITH_MEMO);
    assert.deepEqual(payRes, { kind: "submitted", transactionHash: fakeTx, payerAddress: payer });

    const connector = window.concordium!;
    capturedType = null;
    for (const genesis of [undefined, "00".repeat(32)]) {
      connector.getSelectedChain = async () => genesis;
      const blocked = await sendPaymentTransfer({ amountMicroCcd: 6_900_000, recipient, memo: "wrong-network" });
      assert.equal(blocked.kind, "testnet_required");
      assert.equal(capturedType, null);
    }

    // Simulate user rejecting transfer in wallet
    (globalThis as unknown as { window: Record<string, unknown> }).window = {
      concordium: {
        connect: async () => payer,
        getSelectedChain: async () => testnetGenesis,
        requestVerifiablePresentation: async () => ({}),
        sendTransaction: async () => {
          throw new Error("Transaction was rejected by user");
        },
      },
    };
    const cancelRes = await sendPaymentTransfer({
      amountMicroCcd: 6_900_000,
      recipient,
      memo: "zrent-" + "b".repeat(64),
    });
    assert.deepEqual(cancelRes, { kind: "cancelled" });
  });
});

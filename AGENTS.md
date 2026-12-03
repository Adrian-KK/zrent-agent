# AGENTS.md — ZRent Agent AI Coding Blueprint & Technical Specification

> **Audience**: Development-time coding AI agents (Antigravity, OpenCode, Claude Code, Codex, Cursor, Copilot) and engineers working on `Adrian-KK/zrent-agent`.  
> **Runtime Isolation Warning**: ZRent's production tenant-facing OpenCode runtime MUST disable workspace instruction auto-discovery so this file is NEVER injected into end-user renter conversations.  
> **Last Synced**: 2026-11-28 (Phase 01/02 remain the execution baseline; Phase 03 adds source-grounded implementation details and proposed booking/access extensions).  
> **Ground Truth Policy**: Never assume planned modules exist until verified in the repository tree, and never mark a feature complete based on documentation alone.

---

## 1. Project Mission & Hackathon Context

- **Product**: **ZRent Agent** — a privacy-preserving rental verification assistant built for the **Concordium Trusted Agents Hackathon** (Encode Club).
- **Core Problem**: Renters repeatedly hand over sensitive raw documents (payslips, bank statements, leases, exact unit addresses) across apartment hunting, residential parking permits, and resident reviews. ZRent uses a platform-operated accountable AI agent plus **Concordium Web3 ID zero-knowledge proofs** so renters prove eligibility without exposing raw income or exact unit identity unnecessarily.
- **Target Schedule (GMT+8)**: Feature freeze **2026-12-05 evening**; target submission **2026-12-09 daytime**; official lock **2026-12-10 07:59 GMT+8** (`2026-12-09 23:59 UTC`).
- **Judging Priorities**: (1) Depth of Concordium integration (Identity/ZK, Agent Registry/Badge, optional payments), (2) Credible path to mainnet & real users, (3) Working end-to-end demo (<= 3 min video + CCDExplorer testnet links), (4) Real problem solved. Testnet transaction count is NOT scored.

---

## 2. Repository Ground Truth (Implemented vs. Planned)

### Currently Exists & Runnable
- `demo/rooms.json` — Single source of truth for the `zrent-harbor` pilot community (Battery Park City, NYC): 34 units across 18 buildings (`A01`–`D04` apartments x2 units + `E01`–`E02` villas) and 5 parking zones (`A`–`E`). Monthly income threshold = `3 * monthlyRent`.
- `demo/verification-examples.json` — Phase 1 income pre-check contract examples (`b02` pass, `c03` `proof_not_obtained`).
- `demo/README.md` — Data modeling, NYC pricing rationale, acceptance cases.
- `experiments/wallet-trial/trial.py` — Working Python stdlib HTTP prototype (`http://127.0.0.1:8773`) calling Concordium testnet verifier (`https://web3id-verifier.testnet.concordium.com/v0/verify`).
- `experiments/wallet-trial/trial.html` — Single-page HTML/JS wallet prototype calling `window.concordium.requestVerifiablePresentation`.
- `experiments/wallet-trial/test_policy.py` — 6 passing `unittest` policy tests covering replay protection, move-in gating, and receipt isolation.

Run existing prototype & tests from repo root:
```sh
python -B experiments/wallet-trial/test_policy.py
python -B experiments/wallet-trial/trial.py
```

### Planned & Not Yet Implemented
- `frontend/` (React + TypeScript + Vite + CSS Modules + Concordium Browser Wallet)
- Dedicated OpenCode Agent Runtime customization (`C1`–`C5`, TypeScript)
- `backend/` (Python + FastAPI + SQLite; default choice — only switch to TS backend if decided within the initial 2-hour kickoff check)
- Live testnet Agent Registry (`CIS-8004`) / Agent Card / backend-enforced Badge verification
- Live in-app `Residence` credential issuance & revocation after property move-in confirmation

---

## 3. Target System Architecture

```text
Renter Browser (React + Vite + Concordium Browser Wallet)
   │
   ├── Direct UI actions (local income trial, Consent confirmation, wallet presentation, property portal)
   │        │
   └── Chat / Task entry ──► OpenCode Dedicated Runtime (TypeScript, C1–C5)
                                 │  • Custom ZRent startup & default Agent/model/prompt
                                 │  • Built-in rental tools only (dev tools disabled)
                                 │  • Task pause/resume across wallet & property waits
                                 │  • Strict input validation & output redaction
                                 ▼
                      FastAPI Business Service (Python + SQLite)
                         ├── business/  (catalog, policy snapshot, requests, consent, lease, parking, review, idempotency)
                         ├── db/ & audit/ (SQLite transactions, operationId dedup, redacted audit trail)
                         ├── trust/     (Concordium Agent Registry, Agent Card, backend-enforced Badge check)
                         ├── zk/        (challenge lifecycle, statement builder, two-layer crypto+business verifier)
                         └── issuer/    (testnet SimulatedMonthlyIncome & live Residence credential issuance/revocation)
```

### Target Directory Layout
```text
frontend/src/
  pages/          # Listings, Chat, Consent/Proof confirmation, Property move-in, Parking, Reviews
  components/     # Shared request status, wallet trigger, redacted audit timeline drawer
  wallet/         # Concordium Browser Wallet connector & presentation submission
  api/            # Typed REST client for FastAPI endpoints
backend/app/
  api/            # HTTP routers, session binding, auth middleware
  business/       # catalog, verification, consent, lease, resident, review, policy_card
  trust/          # Agent Registry / Agent Card / Badge verification (mandatory backend gate)
  zk/             # Range/Set/Dual-condition builders, challenge store, two-layer verifier
  issuer/         # Credential issuance adapter, tx tracking, revocation/expiry status
  db/             # SQLite schema, transactions, idempotency constraints
  audit/          # Minimal redacted audit events
# Dedicated OpenCode runtime lives in its tracked framework branch/package (C1–C5)
demo/             # Existing shared catalog & contract fixtures (keep as sole room data source)
experiments/      # Existing wallet prototype (keep as reference)
```

---

## 4. Non-Negotiable Invariants (AI Agents MUST Enforce)

1. **Zero-Leak Privacy Boundary**:
   - Exact trial income entered for listing filtering stays in browser memory only.
   - Raw ZK presentations go directly from frontend to `POST /api/requests/{id}/presentation` and the Concordium verifier. They MUST NEVER enter LLM prompts, tool outputs returned to the model, chat summaries, titles, normal logs, or public reviews.
   - Stable credential identifiers and wallet addresses MUST NOT appear in public reviews.
   - Reject arbitrary repeated threshold changes on the same renter to prevent binary-search income probing.
2. **Server Authority & Identity Binding**:
   - Never trust model-supplied `userId`, `agentId`, `sessionId`, income thresholds, trusted issuer DIDs, or network configs.
   - Always resolve caller identity from trusted runtime/session context (`User -> Conversation -> OpenCode sessionId -> AgentProfile -> Concordium Registry Identity`). Never use a shared global `current_user` variable.
3. **Three Independent Authorization Layers**:
   - (a) Runtime tool permission + backend-enforced Concordium Agent Badge check (never an optional model tool; block on revoked badge or card hash mismatch, retryable on transient RPC error);
   - (b) Explicit per-request renter `Consent` bound to `action`, `target`, content version, and expiry;
   - (c) Concordium wallet confirmation producing the ZK presentation.
   - None of these three may substitute for another. Property move-in/issuance endpoints MUST NOT be accessible to the renter agent.
4. **Strict Business Lifecycle Isolation**:
   - `Income Pre-check` passed != lease signed or moved in.
   - `Residence` credential is issued ONLY after independent property lease + move-in confirmation.
   - `Parking` and `Resident Review` are independent after valid move-in: each requires its own `requestId`, `Consent`, `challenge`, `ProofRequest`, and `VerificationReceipt`. Never accept a parking receipt to publish a review (or vice versa).
   - `Resident Review` MUST lock a confirmed draft text version (`ReviewDraft`) BEFORE generating the challenge and verify version match on publish.
   - `Exclusive Parking` (conditional feature) MUST prove zone membership + exclusive entitlement from ONE single valid `Residence` credential — never stitch two credentials.
5. **Two-Layer ZK Verification**:
   - Layer 1 (Crypto): Concordium testnet verifier validates proof & credential validity.
   - Layer 2 (Business): Backend verifies `challenge` match, non-expiry, single-use consumption (anti-replay), request ownership, network, trusted issuer DID, credential type, and exact `statement` match (attribute, threshold/range, allowed set).
   - Distinguish `proof_not_obtained`, `user_cancelled`, `expired`, `verification_failed`, and `service_error` — never report generic wallet errors as "income insufficient".
6. **Idempotency & Pause/Resume**:
   - Separate `toolCallId` (one LLM call), `operationId` (logical business operation, deduplicated in SQLite), and `requestId` (business verification request).
   - On unknown backend/issuance outcome (timeout/dropped response), query the existing operation/tx before ever retrying creation or issuance.
   - Model turns MUST end after returning a confirmation link/action; never busy-loop the LLM waiting for wallet signing or property approval.

---

## 5. Canonical Data Model & State Machines

### Core Entities
- `ConversationBinding`: `userId`, `conversationId`, `runtimeSessionId`, `agentProfileId`, `status`
- `AgentProfile`: `agentProfileId`, `operator`, `registryId`, `agentCardHash`, `badgeStatus`, `serviceAuthRef`
- `AgentTask`: `taskId`, `conversationId`, `taskType`, `selectedRoomId`, `requestId`, `waitReason` (`waiting_user` | `waiting_wallet` | `waiting_property` | `none`), `resumeCondition`
- `VerificationRequest`: `requestId`, `action` (`income_precheck` | `parking_general` | `parking_exclusive` | `resident_review`), `target`, `userId`, `sessionId`, `agentProfileId`, `policySnapshot`, `status`, `createdAt`
- `PolicySnapshot`: frozen `ruleVersion`, `scope`, `requirement`, `evidenceSpec` (attribute, threshold or allowed set ref, trusted issuers ref)
- `Consent`: `consentId`, `requestId`, `userId`, `purpose`, `target`, `contentVersion`, `confirmedAt`, `expiresAt`
- `ProofRequest`: `proofRequestId`, `requestId`, `challenge` (32-byte hex, single-use, 600s TTL), `statement`, `trustedIssuers`, `network`, `expiresAt`, `consumedAt`
- `VerificationReceipt`: `receiptId`, `requestId`, `result`, `ruleRef`, `verifiedAt` (minimal receipt only; NO raw proof)
- `Lease` / `Occupancy` / `CredentialIssue`: independent property confirmation, restricted holder binding, issuance tx hash, wallet delivery status, `validUntil`, `revokedAt`
- `ReviewDraft` / `Review`: `communityId`, `body`, `draftVersion`, `requestId`, `verifiedAt`, `validUntil`, `publishedAt`
- `AuditEvent`: `eventId`, `traceId`, `requestId`, `operationId`, `actorType`, `eventType`, `ruleVersion`, `outcome`, `createdAt` (redacted)

### Primary State Transitions
- **VerificationRequest**: `draft -> awaiting_proof -> verifying -> verified` (terminal/error branches: `proof_not_obtained`, `cancelled`, `expired`, `failed`, `service_error`)
- **Occupancy & Issuance**: `lease_active -> move_in_confirmed -> issuing -> credential_active -> expired | revoked`

---

## 6. Canonical REST API Contract (Phase 02 Baseline)

| Method & Path | Purpose & Rules |
| :--- | :--- |
| `GET /api/rooms` | Paginated listing read from `demo/rooms.json`. |
| `GET /api/rooms/{id}` | Room detail and public income/parking rules. |
| `POST /api/requests` | Create request draft (`action`, `target`) & freeze `PolicySnapshot`. Server sets user, agent, threshold, trusted issuers. Supports `operationId` idempotency. |
| `POST /api/requests/{id}/consent` | Record explicit renter consent and activate single-use `ProofRequest` challenge. |
| `GET /api/requests/{id}/proof-request` | Read-only fetch of active challenge & statement; refreshing MUST NOT regenerate challenge or silently extend consent. |
| `POST /api/requests/{id}/presentation` | Submit wallet presentation directly to verification module for two-layer validation & transactional receipt write. |
| `GET /api/requests/{id}` | Return minimal status, receipt summary, `waitReason`, and next step (safe for both UI and Agent). |
| Property endpoints (restricted auth) | Confirm lease/move-in, trigger testnet `Residence` issuance, inspect issuance tx/wallet delivery, revoke/expire credential. |
| Review endpoints | Create/update confirmed `ReviewDraft` version, bind to independent `resident_review` request, publish only the exact confirmed version upon verification. |

---

## 7. OpenCode Dedicated Runtime Specification (Work Packages C1–C5)

- **C1 (Startup & Default Agent)**: Dedicated ZRent launch command & app assembly fixing default Agent, model, and prompt version. Opens directly into rental workflow — no workspace/repo picker, terminal, or code editor UX.
- **C2 (Built-in Tools & Restrictions)**: Register tools in ZRent startup code (initial set: `search_rooms`, `get_room`, `create_income_check_draft`, `get_request_status`; then add residence issuance progress, parking request, review draft). Disable Shell, file editing, Code Mode, generic HTTP fetch, arbitrary plugin installation, and workspace instruction/skill auto-discovery.
- **C3 (Session & Task Pause/Resume)**: Bind `AgentTask` to runtime `sessionId`. Return confirmation link and end turn; resume cleanly after wallet signing or property confirmation by re-reading fresh backend state (never trust chat summaries as live `Consent` or eligibility).
- **C4 (Context & Execution Boundary)**: Inject trusted identity & active task in runtime assembly; validate inputs before execution; whitelist-redact outputs before returning to model or writing events (covering any post-execution hooks).
- **C5 (Packaging & Regression)**: Reproducible startup command + `.env.example`; verify clean-machine launch, rejected dev-tool calls, 2-renter concurrency isolation, pause/resume, and zero secret/proof leakage.

---

## 8. Concordium Testnet & Acceptance Test Reference

- **Verifier Endpoint**: `https://web3id-verifier.testnet.concordium.com/v0/verify`
- **Existing Testnet Credential Registries (from prototype)**:
  - Income (`SimulatedMonthlyIncome`): registry `13117` (`did:ccd:testnet:sci:13117:0/credentialEntry/<64-hex>`)
  - Residence (`Residence`): registry `13130` (`did:ccd:testnet:sci:13130:0/credentialEntry/<64-hex>`)
- **Mandatory Acceptance Scenarios**:
  1. **Income Positive (`B02`)**: `$22,500` simulated income credential vs `B02` threshold `$20,700` -> `verified`.
  2. **Income Negative (`C03`)**: Browser trial changed to `$36,000`, same `$22,500` wallet credential vs `C03` threshold `$33,600` -> `proof_not_obtained` (browser trial or chat input MUST NOT alter backend threshold).
  3. **Move-in & Live Issuance**: Pre-check pass does NOT grant move-in; property confirmation triggers real testnet `Residence` issuance delivered to wallet; track tx hash & handle unknown-result recovery without duplicate issuance.
  4. **General Parking**: `B02` resident proves `buildingId in zone_B` -> `verified`; `zone_A` -> `proof_not_obtained`; pre-move-in -> blocked.
  5. **Resident Review**: Confirmed draft version bound to independent `resident_review` request proving `buildingId in 18-building COMMUNITY set` -> publishes exact confirmed version with `verifiedAt` badge. Modifying draft text requires re-consent & new proof. Parking receipt rejected for review.
  6. **Trust & Security**: Revoked/mismatched Agent Badge blocks acceptance; unauthenticated/cross-renter requests rejected; dev tools rejected; retries with same `operationId` do not duplicate records.

---

## 9. Scope Guardrails for AI Agents (Do NOT Over-Engineer During Hackathon)

- **MUST BUILD (Core)**: C1–C5 OpenCode runtime, React UI + wallet, FastAPI + SQLite + REST APIs, backend-enforced Agent Registry/Badge, two-layer ZK verification, property move-in + live `Residence` issuance, general parking, 18-building resident review, redacted audit records.
- **CONDITIONAL (Only after core passes & freezes on Dec 5)**: (1) Exclusive parking dual-condition (only if early real-wallet check passes), (2) Second-city comparison rule card (rule selection demo only), (3) Polished audit timeline UI, (4) Toggleable payment / sponsored-tx extension (must not alter core state machine).
- **EXPLICITLY DEFERRED (DO NOT IMPLEMENT NOW)**: Full pruning of unused OpenCode dependencies, rewriting core execution loops, custom Chinese tokenizers/compaction algorithms, full multi-pane developer debugger/replay engine, external legal MCP integrations (CourtListener/Beida Fabao/CoCounsel), general legal conflict DSL engine, multi-community marketplace, cross-chain, escrow, Protocol-Level Locks.

---

## 10. Source-of-Truth Documentation Map

Phase 03 is a design supplement, not implementation evidence. Its OpenCode reference is 2.4.1 commit `59af60fbf44b6144e1c2e1051e7f8fd576c8d8d9` under `packages/core`, not legacy `packages/opencode`. Do not assume the source is vendored or builds. Preserve core scope; facility delivery scope still requires team scheduling. For the proposed extension: tools prepare cancellation/rescheduling drafts; only authenticated user confirmation authorizes mutations; separate proof/business/calendar status; enforce output validation/redaction after `execute.after`; SQLite owns capacity and atomic resource changes; Calendar is an asynchronous projection; access requires independently verified holder/account binding. Explicitly loaded business skills must not re-enable workspace discovery.

| File | Role |
| :--- | :--- |
| `AGENTS.md` (this file) | AI-first technical blueprint, hard invariants, API & schema contract |
| `README.md` | Human landing page, product overview, tested progress, roles & sprint schedule |
| `PROJECT_BLUEPRINT.md` | Architecture summary, decision log, backlog (`B01`–`B08`), document index |
| `docs/plans/INDEX.md` | Active & archived implementation plans |
| `docs/plans/phase01-progressive-rental-flow.md` | Business state machines, parking/review rules, foundational product baseline |
| `docs/plans/phase02-opencode-dedicated-agent.md` | 2026-11-27 OpenCode dedicated agent execution plan, C1–C5, schedule & fallback rules |
| [Archived phase03-zrent-agent-framework-draft.md](https://github.com/Adrian-KK/zrent-agent/blob/1e0c7035b90ad7f641ddf027cc44d9ec468c18ed/docs/plans/phase03-zrent-agent-framework-draft.md) | Source-grounded OpenCode integration, task lifecycle, calendar, booking, access and acceptance design |
| [Archived phase03-tool-api-contracts.md](https://github.com/Adrian-KK/zrent-agent/blob/1e0c7035b90ad7f641ddf027cc44d9ec468c18ed/docs/plans/phase03-tool-api-contracts.md) | Proposed 14-tool inputs, REST endpoints, business objects, state and error contracts; not yet implemented |
| `demo/README.md` | Catalog fields (`demo/rooms.json`), pricing basis, Phase 1 examples |

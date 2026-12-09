# ZRent Agent

ZRent is a rental assistant that helps people prove income eligibility and residency with Concordium zero-knowledge proofs. Renters can apply for a home and access resident services while keeping their exact income and unit details private.

[Open the testnet demo](https://zrent-hjasdxdbf3cagph9.japaneast-01.azurewebsites.net/) · [Testnet walkthrough and transaction receipts](docs/testnet-demo.md) · [Run locally](#run-locally)

![ZRent Harbor rental assistant in English, with options to pre-check income, browse homes and track a request](docs/evidence/web-ui/zrent-welcome-desktop.png)

## What you can do

1. **Find a home and check income eligibility.** Start with the assistant, confirm the property's rule and use a Concordium Browser Wallet to prove that your income meets the threshold. The demo income credential uses synthetic data.
2. **Pay the first month's rent and confirm move-in.** Sign a testnet CCD transfer in your wallet. ZRent checks the finalized transaction against the payment request. Once move-in is confirmed, claim a Residence credential.
3. **Use resident services.** Prove zone eligibility for parking, publish an optional verified-resident review, or prove residence when booking a facility. The public review displays the confirmed text and verification status while hiding the author's identity.

Wallet proofs go directly to the verification service. The assistant receives the decision and next action. FastAPI applies request-specific consent and verification rules, and SQLite records business state. The OpenCode runtime exposes a restricted set of rental tools. A Concordium Agent Registry check is supported when a registry profile is configured.

## Repository

| Directory | Purpose |
| --- | --- |
| [frontend](frontend/) | React and TypeScript web workspace, browser wallet and terminal client |
| [backend](backend/) | FastAPI, SQLite, request and consent lifecycle, proof verification, payments and resident services |
| [agent](agent/) | Rental tools, scoped agent runtime and [pinned OpenCode overlay](agent/vendor/README.md) |
| [issuer-service](issuer-service/) | [Private testnet credential issuer bridge](issuer-service/README.md) |
| [demo](demo/) | Synthetic ZRent Harbor listings and example proof decisions |

## Run locally

Use Python 3.12 and Node.js 22.18 or later. Run the backend and frontend in separate terminals. The backend reads local configuration from [`backend/.env.example`](backend/.env.example) when copied to `backend/.env`. For a basic local startup, the defaults are enough.

```bash
# API, from the repository root
cd backend
python -m pip install -r requirements.txt
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

```bash
# Web, from the repository root in a second terminal
cd frontend
npm ci
npm run dev
```

Open [the local web app](http://127.0.0.1:5173/) or [the API docs](http://127.0.0.1:8000/docs). Chat requires the [OpenCode runtime and a configured model provider](agent/vendor/README.md). Live proof and payment flows require a Testnet wallet with the relevant credential or test CCD. Issuing credentials requires an authorized [issuer service](issuer-service/README.md).

## Tests

The automated suites cover the app with local fixtures. Use a fresh local environment and the repository paths listed below. Python tests use temporary databases for their fixtures. Set `ZRENT_DB_PATH` to a disposable file before importing the application in an existing checkout.

```bash
# Back end and issuer, from backend/
python -m pip install -r ../issuer-service/requirements.txt
python -m pytest tests ../issuer-service

# From frontend/
node --test tests/*.test.ts cli/test/*.test.mjs
npm run build

# From agent/
node --test tests/*.test.ts
```

The hosted application is a Testnet prototype. The recorded walkthrough separates on-chain registration and payment receipts from app-level proof, booking and review results. [Testnet evidence](docs/testnet-demo.md)

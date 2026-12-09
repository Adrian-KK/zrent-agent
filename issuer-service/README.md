# Concordium Testnet Issuer Bridge

This private service adapts the official [Concordium Web3 ID issuer](https://github.com/Concordium/concordium-web3id/tree/cd2eba92588cb53f4953428a104afff9f69d137a/services/web3id-issuer) for ZRent's wallet claim flow. It serves two credential types, `SimulatedMonthlyIncome` with `monthlyIncome` and `Residence` with `buildingId`. The receiving wallet stores the signed credential. The bridge persists issuance receipts to support retries and reconciliation.

1. Configure an authorized Testnet issuer and registry for each credential type. Use separate loopback issuer endpoints. The [recorded demo](../docs/testnet-demo.md) used registries `13363:0` for income and `13364:0` for Residence.
2. Provide each registry's issuer URL, address, schema URL and metadata URL through the corresponding `ZRENT_INCOME_*` or `ZRENT_RESIDENCE_*` settings. `ZRENT_WALLET_INCOME_REGISTRY_INDEX` selects the issuer for new income claims. Verify the configured issuer public keys against the contracts.
3. Set `ZRENT_ISSUER_BRIDGE_TOKEN`, a persistent Fernet `ZRENT_ISSUER_BRIDGE_RECOVERY_KEY` and a private SQLite `ZRENT_ISSUER_BRIDGE_DB` path. Run the bridge on a private network. Use an HTTPS service endpoint for a remote API and configure the same bridge token in both environments.
4. In FastAPI, configure `ZRENT_ISSUER_BRIDGE_URL`, `ZRENT_ISSUER_BRIDGE_TOKEN` and the matching registry indices. Check `/health`, then validate issuance by saving a credential in a Testnet wallet and confirming the registration receipt.

```bash
# From the repository root, after setting the issuer environment
python -m pip install -r issuer-service/requirements.txt
python -m uvicorn bridge:app --app-dir issuer-service --host 127.0.0.1 --port 8100
```

For a new Testnet deployment, `python issuer-service/prepare_registry.py <local-output-directory>` prepares registry setup material. Store its private outputs in an operator-controlled location outside the checkout and use the public outputs to configure the Testnet contracts. Use the app's synthetic credentials only for testing.

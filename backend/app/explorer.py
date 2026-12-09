"""Public transaction links for the Concordium testnet."""
import re


def testnet_transaction_url(transaction_hash: str | None) -> str | None:
    if not transaction_hash or not re.fullmatch(r"[0-9a-fA-F]{64}", transaction_hash):
        return None
    return f"https://ccdexplorer.io/testnet/transaction/{transaction_hash.lower()}"

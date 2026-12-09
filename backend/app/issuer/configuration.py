"""Configuration shared by the public claim and income proof endpoints."""
import base64
import json
from urllib.parse import unquote, urlsplit


def metadata_ref(value):
    if not value or len(value) > 48000:
        return False
    try:
        uri = urlsplit(value)
    except ValueError:
        return False
    if uri.scheme == "https":
        return bool(uri.hostname) and not uri.username and not uri.password
    if uri.scheme != "data":
        return False
    header, _, body = value.partition(",")
    if header not in {"data:", "data:application/json", "data:application/json;base64"}:
        return False
    try:
        raw = base64.b64decode(body, validate=True) if header.endswith(";base64") else unquote(body)
        return isinstance(json.loads(raw), dict)
    except (ValueError, UnicodeError, RecursionError):
        return False


def wallet_issuer_configured(cfg, kind):
    base = cfg.zrent_issuer_bridge_url
    residence = (cfg.zrent_residence_registry_index, cfg.zrent_residence_registry_subindex)
    income = (cfg.zrent_wallet_income_registry_index, 0)
    return bool((kind == "income" or residence[0] is not None) and income != residence
                and cfg.zrent_concordium_network == "testnet" and base and not base.username
                and not base.password and not base.query and not base.fragment
                and (base.scheme == "https" or base.host in {"127.0.0.1", "[::1]", "localhost"})
                and cfg.zrent_issuer_bridge_token and len(cfg.zrent_issuer_bridge_token.get_secret_value()) >= 32
                and metadata_ref(getattr(cfg, "zrent_" + kind + "_schema_url"))
                and metadata_ref(getattr(cfg, "zrent_" + kind + "_metadata_url")))

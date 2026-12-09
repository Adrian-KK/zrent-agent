"""Create local Ed25519 keys and public setup files for two new Testnet registries."""
import argparse
import json
import os
from pathlib import Path
import sys

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app.issuer.credential_resources import FIELDS, public_url, schema


def json_text(value):
    return json.dumps(value, separators=(",", ":"))


def resource(value):
    # These compact JSON URLs keep CIS-4 events within the chain's log limit.
    return "data:," + json_text(value)


def write_key(path, value):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="ascii") as stream:
        stream.write(json_text(value) + "\n")


def prepare(output, refresh_public=False):
    private = output / "private"
    public = output / "public"
    if not refresh_public:
        output.mkdir(mode=0o700)
        private.mkdir(mode=0o700)
        public.mkdir()
    issuer_metadata = {"name": "ZRent Testnet"}
    for kind in FIELDS:
        credential_schema = schema(kind)
        name = credential_schema["name"]
        setup_file = public / (kind + "-registry.json")
        if refresh_public:
            verify_key = json.loads(setup_file.read_text(encoding="utf-8"))["issuerPublicKey"]
        else:
            signing = Ed25519PrivateKey.generate()
            verify_key = signing.public_key().public_bytes_raw().hex()
            write_key(private / (kind + "-issuer.json"),
                      {"signKey": signing.private_bytes_raw().hex(), "verifyKey": verify_key})
        manifest = {"network": "testnet", "credentialType": name, "issuerPublicKey": verify_key,
                    "issuerMetadataUrl": resource(issuer_metadata),
                    "credentialSchemaUrl": public_url(kind, "schema"),
                    "credentialMetadataUrl": public_url(kind, "metadata")}
        # Count the holder key, both URL records, and the length-prefixed credential type.
        # The schema-only init event is smaller than this registration event.
        event_size = 1 + 32 + 3 + len(manifest["credentialSchemaUrl"].encode()) + 1 + len(name.encode()) \
                     + 3 + len(manifest["credentialMetadataUrl"].encode())
        if event_size > 512 or 4 + len(manifest["issuerMetadataUrl"].encode()) > 512:
            raise ValueError("CIS-4 metadata exceed the Testnet registry's 512-byte log limit.")
        setup_file.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        (public / (kind + "-schema.json")).write_text(json.dumps(credential_schema, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="A new local directory outside any web or deployment directory")
    parser.add_argument("--refresh-public", action="store_true", help="Rebuild public metadata while keeping the existing keys")
    args = parser.parse_args()
    try:
        prepare(args.output, args.refresh_public)
    except FileExistsError:
        parser.exit(1, "Output exists. Keeping the previous signing keys.\n")
    print("Prepared private issuer files and public setup files for two Testnet registries.")

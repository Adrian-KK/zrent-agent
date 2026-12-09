"""Versioned public documents read by the Concordium Web3 ID wallet."""
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import JSONResponse
from starlette.routing import Route, Router


PUBLIC_ORIGIN = "https://zrent-hjasdxdbf3cagph9.japaneast-01.azurewebsites.net"
PREFIX = "/api/credential-resources/v1/"
FIELDS = {
    "income": ("SimulatedMonthlyIncome", "monthlyIncome", "integer", "Monthly income (USD)",
               "Simulated monthly income for the ZRent Testnet demo."),
    "residence": ("Residence", "buildingId", "string", "Building",
                  "Confirmed occupancy in a ZRent Harbor building on Testnet."),
}


def public_url(kind, document):
    return f"{PUBLIC_ORIGIN}{PREFIX}{kind}-{document}.json"


def schema(kind):
    name, field, data_type, title, description = FIELDS[kind]
    attributes = {"type": "object", "required": [field],
                  "properties": {field: {"title": title, "type": data_type}}}
    subject = {"type": "object", "required": ["id", "attributes"], "properties": {
        "id": {"title": "Credential holder", "type": "string"}, "attributes": attributes}}
    return {"$id": public_url(kind, "schema"), "$schema": "http://json-schema.org/draft-07/schema#",
            "name": name, "description": description, "type": "object",
            "properties": {"credentialSubject": subject}, "required": ["credentialSubject"]}


def metadata(kind):
    return {"title": "ZRent " + kind.title(), "logo": {"url": PUBLIC_ORIGIN + "/zrent-logo.webp"},
            "backgroundColor": "#203B32"}


class PublicCredentialResources:
    """Allow wallet preflights on these four public JSON documents only."""
    def __init__(self, app):
        self.app = app
        self.documents = {
            f"{PREFIX}{kind}-{name}.json": build(kind)
            for kind in FIELDS for name, build in (("schema", schema), ("metadata", metadata))
        }
        self.public = CORSMiddleware(
            Router([Route(path, self.document, methods=["GET"]) for path in self.documents]),
            allow_origins=["*"], allow_methods=["GET", "HEAD"], allow_headers=["Access-Control-Allow-Origin"],
        )

    async def document(self, request):
        return JSONResponse(self.documents[request.url.path], headers={"Cache-Control": "public, max-age=86400"})

    async def __call__(self, scope, receive, send):
        target = self.public if scope["type"] == "http" and scope["path"] in self.documents else self.app
        await target(scope, receive, send)

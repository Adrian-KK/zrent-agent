"""Single-renter, loopback-only acceptance experiment using pre-issued test credentials."""
import json
import re
import secrets
import time
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ORIGIN = "http://127.0.0.1:8773"
CATALOG = json.loads((ROOT.parents[1] / "demo" / "rooms.json").read_text(encoding="utf-8"))
ROOMS = {room["id"]: room["minimumMonthlyIncome"] for room in CATALOG["rooms"]}
ZONES = {zone["id"]: zone["eligibleBuildingIds"] for zone in CATALOG["parkingZones"]}
COMMUNITY = [building for buildings in ZONES.values() for building in buildings]
REVIEW_TEXT = "模拟住户体验：公共区域照明充足。"
INCOME, RESIDENCE = 13117, 13130

def policy(action, target):
    if action == "rent" and target in ROOMS:
        return INCOME, "SimulatedMonthlyIncome", dict(type="AttributeInRange",
            attributeTag="monthlyIncome", lower=ROOMS[target], upper=1000000)
    if action == "parking" and target in ZONES:
        return RESIDENCE, "Residence", dict(type="AttributeInSet",
            attributeTag="buildingId", set=ZONES[target])
    if action == "review" and target in ("示范社区", CATALOG["community"]["id"]):
        return RESIDENCE, "Residence", dict(type="AttributeInSet",
            attributeTag="buildingId", set=COMMUNITY)
    raise ValueError("未知业务或目标")

class Trial:
    def __init__(self):
        self.rent = set()
        self.moved = False
        self.parking = set()
        self.reviews = []
        self.pending = {}
        self.audit = []

    def start(self, action, target):
        registry, kind, statement = policy(action, target)
        if action != "rent" and not self.moved:
            raise ValueError("本次模拟尚未确认入住")
        challenge = secrets.token_hex(32)
        self.pending[challenge] = (action, target, registry, kind, statement, time.monotonic())
        return dict(challenge=challenge, registry=registry, statement=statement)

    def move(self):
        if "B02" not in self.rent:
            raise ValueError("本次 B02 租约尚缺收入预检")
        self.moved = True  # Operator explicitly confirms the fixture's independent lease.

    def finish(self, challenge, result):
        record = self.pending.get(challenge)
        if not record or time.monotonic() - record[-1] > 600:
            raise ValueError("请求已使用、过期或不存在")
        action, target, registry, kind, statement, _ = record
        rows = result.get("credentialStatements", [])
        if result.get("challenge") != challenge or len(rows) != 1:
            raise ValueError("挑战值或凭证数量不匹配")
        row = rows[0]
        if not re.fullmatch(rf"did:ccd:testnet:sci:{registry}:0/credentialEntry/[0-9a-fA-F]{{64}}", row.get("id", "")):
            raise ValueError("签发登记不匹配")
        if kind not in row.get("type", []) or row.get("statement") != [statement]:
            raise ValueError("凭证类型或证明条件不匹配")
        del self.pending[challenge]
        if action == "rent":
            self.rent.add(target)
        elif action == "parking":
            self.parking.add(target)
        else:
            self.reviews.append(dict(community=target, badge="已验证在住", text=REVIEW_TEXT))
        self.audit.append(dict(action=action, target=target, block=result["block"]))

    def state(self):
        return dict(rent=sorted(self.rent), moved=self.moved, parking=sorted(self.parking),
                    reviews=self.reviews, audit=self.audit)

trial = Trial()
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, code, content, mime="application/json"):
        data = content if isinstance(content, bytes) else json.dumps(content, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/":
            self.reply(200, (ROOT / "trial.html").read_bytes(), "text/html")
        elif self.path == "/catalog":
            self.reply(200, CATALOG)
        elif self.path == "/state":
            self.reply(200, trial.state())
        else:
            self.reply(404, {})

    def do_POST(self):
        if self.headers.get("Origin") != ORIGIN or self.headers.get("Host") != "127.0.0.1:8773":
            return self.reply(403, {})
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size < 250000:
                raise ValueError("请求长度无效")
            body = json.loads(self.rfile.read(size))
            if self.path == "/start":
                return self.reply(200, trial.start(body["action"], body["target"]))
            if self.path == "/move":
                trial.move()
            elif self.path == "/finish":
                challenge = body["challenge"]
                proof = body["proof"]
                if challenge not in trial.pending or proof.get("presentationContext") != challenge:
                    raise ValueError("找不到匹配的本次请求")
                endpoint = "https://web3id-verifier.testnet.concordium.com/v0/verify"
                req = urllib.request.Request(endpoint, data=json.dumps(proof).encode(),
                                             headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=20) as resp:
                    result = json.load(resp)
                trial.finish(challenge, result)
            else:
                return self.reply(404, {})
            snapshot = dict(testedAt=datetime.now(timezone.utc).isoformat(), **trial.state())
            (ROOT / "live-result.json").write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf8")
            self.reply(200, trial.state())
        except (ValueError, KeyError, OSError) as exc:
            self.reply(400, {"error": str(exc)})

if __name__ == "__main__":
    HTTPServer(("127.0.0.1", 8773), Handler).serve_forever()

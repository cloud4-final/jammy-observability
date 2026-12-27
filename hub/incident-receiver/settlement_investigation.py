"""Read OpenMetadata lineage for an incident with a verified B1 settlement reference."""

import base64
import http.client
import json
import re


SETTLEMENT_ID = re.compile(r"sha256:([0-9a-f]{64})")
SEAL_FQN = re.compile(r"jammy_settlement_lineage\.seal_[0-9a-f]{32}")
PREFIX = "jammy_settlement_lineage.settlement_"
EVIDENCE_ID = "openmetadata-settlement-upstream-seals"
RESPONSE_LIMIT = 512 * 1024


def settlement_reference(evidence_dir, incident):
    # The evidence mount is controlled by the operator. Never take a lookup ID from alert labels.
    path = evidence_dir / "settlement-links" / (incident["id"] + ".json")
    try:
        with path.open("rb") as file:
            payload = file.read(2049)
        if len(payload) > 2048:
            return None
        reference = json.loads(payload)
        if (reference["incident"] != incident or reference["source"] != "b1-settlement"
                or reference["reason"] not in {"settlement", "seal"}):
            return None
        value = reference["settlement_id"]
        return value if isinstance(value, str) and SETTLEMENT_ID.fullmatch(value) else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


class OpenMetadataLineage:
    def __init__(self, port, email, password_file):
        if not 1 <= port <= 65535 or not email or not password_file:
            raise ValueError("Configure the approved loopback catalog and lineage reader")
        self.port = port
        self.email = email
        self.password_file = password_file

    def post(self, path, payload, token=None):
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=4)
        try:
            connection.request("POST", path, json.dumps(payload).encode(), headers)
            response = connection.getresponse()
            if response.status != 200:
                raise ValueError("Catalog request failed")
            body = response.read(RESPONSE_LIMIT + 1)
            if len(body) > RESPONSE_LIMIT:
                raise ValueError("Catalog response exceeded its limit")
            return json.loads(body)
        finally:
            connection.close()

    def __call__(self, settlement_id):
        match = SETTLEMENT_ID.fullmatch(settlement_id)
        if not match:
            raise ValueError("Expected the verified B1 settlement ID")
        with self.password_file.open("rb") as file:
            password = file.read(1025).strip()
        if not 0 < len(password) <= 1024:
            raise ValueError("Lineage reader password file unavailable")
        token = self.post("/api/v1/users/login", {
            "email": self.email, "password": base64.b64encode(password).decode("ascii"),
        })["accessToken"]
        if not isinstance(token, str) or not 0 < len(token) <= 8192:
            raise ValueError("Invalid lineage reader session")
        root = PREFIX + match[1]
        response = self.post("/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "get_entity_lineage", "arguments": {"entityType": "container", "fqn": root,
                                                        "upstreamDepth": 1, "downstreamDepth": 0},
        }}, token)
        result = response["result"]
        if response.get("id") != 1 or result.get("isError"):
            raise ValueError("Lineage lookup failed")
        payload = json.loads(result["content"][0]["text"])
        upstream = payload["upstream"]
        if payload["root"] != root or not isinstance(upstream, list) or not 1 <= len(upstream) <= 256:
            raise ValueError("Lineage root or upstream count did not match")
        seals = set()
        for edge in upstream:
            source = edge["fromFQN"]
            if (edge["source"] != "OpenLineage" or edge["toFQN"] != root
                    or not isinstance(source, str) or not SEAL_FQN.fullmatch(source) or source in seals):
                raise ValueError("Lineage returned an unverified or duplicate seal")
            seals.add(source)
        return len(seals)

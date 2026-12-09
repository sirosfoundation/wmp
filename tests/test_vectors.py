#!/usr/bin/env python3
"""Checks on vectors/*.json that the per-language harnesses do not make.

Run: python3 -m pip install jsonschema referencing && python3 tests/test_vectors.py

The harnesses of go-wmp and wmp-js load vector files by name, so a new file
that nobody lists is silently never run. This test keeps vectors/manifest.json
and the directory in step, validates every vector against vector-schema.json,
and checks that error codes are ones WMP Core Section 3.8 defines and that
transport-http vectors only use variables an earlier step bound.
"""
import base64
import hashlib
import json
import pathlib
import re
import unittest

from jsonschema import Draft202012Validator
from referencing import Registry, Resource

ROOT = pathlib.Path(__file__).resolve().parent.parent
VECTORS = ROOT / "vectors"
NOT_VECTORS = {"vector-schema.json", "manifest.json"}

MANIFEST = json.loads((VECTORS / "manifest.json").read_text())
SCHEMA = json.loads((VECTORS / "vector-schema.json").read_text())
ERROR_SCHEMA = json.loads((ROOT / "schema" / "wmp-error.json").read_text())
REGISTRY = Registry().with_resources(
    [(ERROR_SCHEMA["$id"], Resource.from_contents(ERROR_SCHEMA)),
     ("../schema/wmp-error.json", Resource.from_contents(ERROR_SCHEMA))]
)
CORE = (ROOT / "spec" / "wmp-core.md").read_text()
# Section 3.8 table rows: "| -31005 | ..."
CORE_CODES = {int(c) for c in re.findall(r"^\| (-3\d{4}) \|", CORE, re.M)}
VAR = re.compile(r"\{\{(\w+)\}\}")


def load(name):
    return json.loads((VECTORS / name).read_text())


def all_vectors():
    for entry in MANIFEST["files"]:
        for v in load(entry["file"]):
            yield entry, v


def walk(node):
    yield node
    if isinstance(node, dict):
        for x in node.values():
            yield from walk(x)
    elif isinstance(node, list):
        for x in node:
            yield from walk(x)


class Manifest(unittest.TestCase):
    def test_every_vector_file_is_listed_and_exists(self):
        listed = {e["file"] for e in MANIFEST["files"]}
        on_disk = {p.name for p in VECTORS.glob("*.json")} - NOT_VECTORS
        self.assertEqual(listed - on_disk, set(), "listed but missing")
        self.assertEqual(on_disk - listed, set(), "not listed in manifest.json: no harness will run it")

    def test_kinds_are_known(self):
        for e in MANIFEST["files"]:
            self.assertIn(e["kind"], {"rpc", "interop", "transport-http"}, e["file"])

    def test_ids_unique(self):
        ids = [v["id"] for _, v in all_vectors()]
        self.assertEqual(len(ids), len(set(ids)))

    def test_core_error_table_parsed(self):
        self.assertIn(-31005, CORE_CODES)
        self.assertIn(-31019, CORE_CODES)


class Schema(unittest.TestCase):
    def test_every_vector_matches_schema(self):
        validator = Draft202012Validator(SCHEMA, registry=REGISTRY)
        for entry, v in all_vectors():
            errs = [e.message for e in validator.iter_errors(v)]
            self.assertEqual(errs, [], f"{entry['file']}:{v.get('id')}")

    def test_kind_matches_file(self):
        for entry, v in all_vectors():
            self.assertEqual(v.get("kind", entry["kind"]), entry["kind"], v["id"])


class ErrorCodes(unittest.TestCase):
    def test_codes_defined_by_core(self):
        std = {-32700, -32600, -32601, -32602, -32603}
        for entry, v in all_vectors():
            for n in walk(v):
                if isinstance(n, dict) and isinstance(n.get("error"), dict) and "code" in n["error"]:
                    self.assertIn(n["error"]["code"], CORE_CODES | std, f"{v['id']}: {n['error']['code']}")
                if isinstance(n, dict) and n.get("method") == "wmp.flow.error":
                    code = n["params"]["code"]
                    self.assertIn(code, CORE_CODES | std, f"{v['id']}: {code}")


class TransportVectors(unittest.TestCase):
    def test_steps_well_formed(self):
        for entry, v in all_vectors():
            if entry["kind"] != "transport-http":
                continue
            bound, open_conns, labels = set(), set(), set()
            for i, step in enumerate(v["input"]):
                where = f"{v['id']} step {i}"
                kinds = [k for k in ("request", "emit", "close") if k in step]
                self.assertEqual(len(kinds), 1, where)
                # variables used here must have been bound by an earlier step
                used = {m for n in walk({k: val for k, val in step.items() if k not in ("expect", "deliver")})
                        if isinstance(n, str) for m in VAR.findall(n)}
                for n in walk(step.get("expect")):
                    if isinstance(n, str):
                        used |= set(VAR.findall(n))
                for n in walk(step.get("deliver")):
                    if isinstance(n, str):
                        used |= set(VAR.findall(n))
                self.assertLessEqual(used - bound, set(), f"{where}: unbound variable")
                for n in walk([step.get("expect"), step.get("deliver")]):
                    if isinstance(n, dict) and isinstance(n.get("capture"), str):
                        bound.add(n["capture"])
                if "request" in step and "conn" in step and step.get("expect", {}).get("status") == 200:
                    open_conns.add(step["conn"])
                if "close" in step:
                    self.assertIn(step["close"], open_conns, f"{where}: closes a connection that is not open")
                    open_conns.discard(step["close"])
                for conn in step.get("deliver", {}):
                    self.assertIn(conn, open_conns, f"{where}: delivers to a connection that is not open")
                if "label" in step:
                    labels.add(step["label"])
                if "same_response_as" in step:
                    self.assertIn(step["same_response_as"], labels, where)
                for n in walk([step.get("expect"), step.get("deliver")]):
                    if isinstance(n, dict) and "absent" in n:
                        self.assertTrue(all(isinstance(x, str) and x.startswith("/") for x in n["absent"]), where)
                if "emit" in step:
                    self.assertTrue(step["emit"], where)


class CredentialNotificationVectors(unittest.TestCase):
    """The credential_notification vectors (OpenID4x 3.4) match their schemas."""

    @staticmethod
    def schema(name):
        doc = json.loads((ROOT / "schema" / "methods" / name).read_text())
        return Draft202012Validator(doc, registry=REGISTRY)

    def test_vectors_match_schemas(self):
        params = self.schema("credential-notification-params.json")
        doc = json.loads((ROOT / "schema" / "methods" / "credential-notification-result.json").read_text())
        reg = REGISTRY.with_resource(doc["$id"], Resource.from_contents(doc))
        result = Draft202012Validator({"$ref": doc["$id"] + "#/$defs/result"}, registry=reg)
        error_data = Draft202012Validator({"$ref": doc["$id"] + "#/$defs/errorData"}, registry=reg)
        sign = self.schema("sign-client-auth-result.json")
        seen = 0
        for _, v in all_vectors():
            if not v["id"].startswith("flow-credential-notification-"):
                continue
            seen += 1
            msg = v["input"]
            p = msg.get("params", {})
            if msg.get("method") == "wmp.flow.start" and p.get("flow_type") == "credential_notification":
                if "expected_error" not in v or v["expected_error"]["error"]["code"] != -32602:
                    self.assertEqual(list(params.iter_errors(p["params"])), [], v["id"])
                else:
                    self.assertNotEqual(list(params.iter_errors(p["params"])), [], v["id"])
            if msg.get("method") == "wmp.flow.complete" and "status" in p["result"]:
                self.assertEqual(list(result.iter_errors(p["result"])), [], v["id"])
            elif msg.get("method") == "wmp.flow.complete":
                # the issuance completion that gives the wallet what it notifies with
                completion = json.loads((ROOT / "schema" / "methods" / "flow-complete.json").read_text())
                result_schema = completion["properties"]["params"]["properties"]["result"]
                self.assertEqual(list(Draft202012Validator(result_schema).iter_errors(p["result"])), [], v["id"])
                bad = json.loads(json.dumps(p["result"]))
                bad["notification_endpoint"] = ""
                self.assertNotEqual(list(Draft202012Validator(result_schema).iter_errors(bad)), [], v["id"])
                self.assertTrue(p["result"]["credentials"][0]["notification_id"], v["id"])
                self.assertTrue(p["result"]["notification_endpoint"].startswith("https://"), v["id"])
                ids = [c["notification_id"] for c in p["result"]["credentials"]]
                # one id per Credential Response (3.1.4): a batch from one response shares it
                if v["id"].endswith("-two-responses"):
                    self.assertEqual(len(set(ids)), 2, v["id"])
            if msg.get("method") == "wmp.flow.error":
                self.assertEqual(list(error_data.iter_errors(p["data"])), [], v["id"])
            if p.get("params", {}).get("action") == "sign_client_auth":
                self.assertEqual(list(sign.iter_errors({"dpop_proof": "x"})), [], v["id"])
                self.assertEqual({"action", "parent_flow_id", "htm", "htu", "ath", "dpop_nonce"},
                                 set(p["params"]), v["id"])
        self.assertGreaterEqual(seen, 13)
class IssuerEntitlementVectors(unittest.TestCase):
    """The issuer-entitlement vectors (OpenID4x 7.8, 3.1.6) match their schema."""

    def test_vectors_match_schema(self):
        doc = json.loads((ROOT / "schema" / "methods" / "issuer-entitlement.json").read_text())
        payload = Draft202012Validator(doc, registry=REGISTRY)
        reg = REGISTRY.with_resource(doc["$id"], Resource.from_contents(doc))
        untrusted = Draft202012Validator({"$ref": doc["$id"] + "#/$defs/refusalData"}, registry=reg)
        not_entitled = Draft202012Validator({"$ref": doc["$id"] + "#/$defs/notEntitledData"}, registry=reg)
        seen = 0
        for _, v in all_vectors():
            if not v["id"].startswith(("flow-vci-issuer-entitlement-", "flow-vci-refused-")):
                continue
            seen += 1
            p = v["input"]["params"]
            if v["input"]["method"] == "wmp.flow.progress":
                self.assertEqual(list(payload.iter_errors(p["payload"])), [], v["id"])
            elif p["code"] == -31020:
                self.assertEqual(p["message"], "Issuer not entitled", v["id"])
                self.assertEqual(list(not_entitled.iter_errors(p["data"])), [], v["id"])
                # the refusal repeats a decision that is valid as progress too
                as_progress = {"issuer_entitlement_evaluated": True, **p["data"]}
                self.assertEqual(list(payload.iter_errors(as_progress)), [], v["id"])
            else:
                self.assertEqual(p["code"], -31006, v["id"])
                self.assertEqual(list(untrusted.iter_errors(p["data"])), [], v["id"])
        self.assertEqual(seen, 4)


# NIST curves (FIPS 186-5 / SEC 2): p, a, b, n, Gx, Gy, coordinate length.
CURVES = {
    "P-256": (2**256 - 2**224 + 2**192 + 2**96 - 1, -3,
              0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B,
              0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551,
              0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296,
              0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5, 32),
    "P-384": (2**384 - 2**128 - 2**96 + 2**32 - 1, -3,
              0xB3312FA7E23EE7E4988E056BE3F82D19181D9C6EFE8141120314088F5013875AC656398D8A2ED19D2A85C8EDD3EC2AEF,
              0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFC7634D81F4372DDF581A0DB248B0A77AECEC196ACCC52973,
              0xAA87CA22BE8B05378EB1C71EF320AD746E1D3B628BA79B9859F741E082542A385502F25DBF55296C3A545E3872760AB7,
              0x3617DE4A96262C6F5D9E98BF9292DC29F8F41DBD289A147CE9DA3113B5F0B8C00A60B1CE1D7E819D7A431D7C90EA0E5F, 48),
    "P-521": (2**521 - 1, -3,
              0x0051953EB9618E1C9A1F929A21A0B68540EEA2DA725B99B315F3B8B489918EF109E156193951EC7E937B1652C0BD3BB1BF073573DF883D2C34F1EF451FD46B503F00,
              0x01fffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffa51868783bf2f966b7fcc0148f709a5d03bb5c9b8899c47aebb6fb71e91386409,
              0x00C6858E06B70404E9CD9E3ECB662395B4429C648139053FB521F828AF606B4D3DBAA14B5E77EFE75928FE1DC127A2FFA8DE3348B3C1856A429BF97E7E31C2E5BD66,
              0x011839296A789A3BC0045C8A5FB42C7D1BD998F54449579B446817AFBD17273E662C97EE72995EF42640C550B9013FAD0761353C7086A272C24088BE94769FD16650, 66),
}
ALG_CURVE_HASH = {"ES256": ("P-256", "sha256"), "ES384": ("P-384", "sha384"), "ES512": ("P-521", "sha512")}


def b64d(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def jwk_point(jwk):
    """The (curve, x, y) of an EC JWK; fails unless the point is on the named curve."""
    p, a, b, _, _, _, size = CURVES[jwk["crv"]]
    xb, yb = b64d(jwk["x"]), b64d(jwk["y"])
    assert len(xb) == size and len(yb) == size, "coordinate length"
    x, y = int.from_bytes(xb, "big"), int.from_bytes(yb, "big")
    assert (y * y - (x * x * x + a * x + b)) % p == 0, "point not on curve"
    return jwk["crv"], (x, y)


def _add(crv, P, Q):
    p, a = CURVES[crv][0], CURVES[crv][1]
    if P is None:
        return Q
    if Q is None:
        return P
    if P[0] == Q[0] and (P[1] + Q[1]) % p == 0:
        return None
    if P == Q:
        m = (3 * P[0] * P[0] + a) * pow(2 * P[1], -1, p) % p
    else:
        m = (Q[1] - P[1]) * pow(Q[0] - P[0], -1, p) % p
    x = (m * m - P[0] - Q[0]) % p
    return x, (m * (P[0] - x) - P[1]) % p


def _mul(crv, k, P):
    R = None
    while k:
        if k & 1:
            R = _add(crv, R, P)
        P = _add(crv, P, P)
        k >>= 1
    return R


def jws_verifies(compact, jwk):
    """ECDSA verification (FIPS 186-5) of a compact JWS with raw R||S (RFC 7518 Section 3.4)."""
    header = json.loads(b64d(compact.split(".")[0]))
    crv, hname = ALG_CURVE_HASH[header["alg"]]
    if jwk["crv"] != crv:
        return False
    _, Q = jwk_point(jwk)
    _, _, _, n, gx, gy, size = CURVES[crv]
    signing_input, sig = compact.rsplit(".", 1)
    raw = b64d(sig)
    if len(raw) != 2 * size:
        return False
    r, s = int.from_bytes(raw[:size], "big"), int.from_bytes(raw[size:], "big")
    if not (0 < r < n and 0 < s < n):
        return False
    e = int.from_bytes(hashlib.new(hname, signing_input.encode()).digest(), "big")
    w = pow(s, -1, n)
    R = _add(crv, _mul(crv, e * w % n, (gx, gy)), _mul(crv, r * w % n, Q))
    return R is not None and R[0] % n == r


class AlgorithmVectors(unittest.TestCase):
    """ES384 / P-384 vectors (openid4x 3.1.5, 3.1.5.1) carry real keys and signatures."""

    def vector(self, vid):
        return next(v for _, v in all_vectors() if v["id"] == vid)

    def test_response_encryption_jwks_are_on_their_curve(self):
        seen = set()
        for _, v in all_vectors():
            for n in walk(v):
                if isinstance(n, dict) and isinstance(n.get("credential_response_encryption_jwk"), dict):
                    jwk = n["credential_response_encryption_jwk"]
                    self.assertNotIn("d", jwk, v["id"])
                    seen.add(jwk_point(jwk)[0])
        self.assertEqual(seen, {"P-256", "P-384"})

    def test_p384_key_is_on_a_listed_curve(self):
        start = self.vector("flow-sign-generate-proof-response-encryption-p384")
        listed = start["input"]["params"]["params"]["credential_response_encryption"]["crv_values_supported"]
        jwk = self.vector("flow-sign-result-credential-response-key-p384")["input"]["params"]["result"][
            "credential_response_encryption_jwk"]
        self.assertIn(jwk["crv"], listed)
        self.assertEqual(jwk_point(jwk)[0], "P-384")

    def test_es384_proof_uses_a_listed_algorithm_and_verifies(self):
        start = self.vector("flow-sign-generate-proof-es384-only")
        listed = start["input"]["params"]["params"]["proof_types_supported"]["jwt"]["proof_signing_alg_values_supported"]
        proof = self.vector("flow-sign-result-proof-es384")["input"]["params"]["result"]["proof_jwt"]
        header = json.loads(b64d(proof.split(".")[0]))
        payload = json.loads(b64d(proof.split(".")[1]))
        self.assertEqual(header["alg"], "ES384")
        self.assertIn(header["alg"], listed)
        self.assertEqual(payload["nonce"], start["input"]["params"]["params"]["nonce"])
        self.assertEqual(payload["aud"], start["input"]["params"]["params"]["audience"])
        self.assertTrue(jws_verifies(proof, header["jwk"]))
        tampered = proof[:-4] + ("AAAA" if not proof.endswith("AAAA") else "BBBB")
        self.assertFalse(jws_verifies(tampered, header["jwk"]))

    def test_unsupported_algorithm_refusal(self):
        p = self.vector("flow-sign-unsupported-algorithm")["input"]["params"]
        self.assertEqual((p["code"], p["data"]), (-31006, {"reason": "unsupported_algorithm"}))

    def test_mldsa_proof_uses_a_listed_algorithm(self):
        start = self.vector("flow-sign-generate-proof-mldsa-listed")
        listed = start["input"]["params"]["params"]["proof_types_supported"]["jwt"]["proof_signing_alg_values_supported"]
        proof = self.vector("flow-sign-result-proof-mldsa")["input"]["params"]["result"]["proof_jwt"]
        header = json.loads(b64d(proof.split(".")[0]))
        self.assertEqual(header["alg"], "ML-DSA-65")
        self.assertIn(header["alg"], listed)
        self.assertEqual(header["kid"], "Suiu29qbfuaBaR4Ats-c6XQBePB_OpAxAwcTR_0KXVM")
        self.assertEqual(len(b64d(proof.rsplit(".", 1)[1])), 3309)  # FIPS 204 Table 2
        # The known answer: the vector's proof JWT is RFC 9964 Appendix A.1's
        # ML-DSA-65 example JWS, byte for byte.
        self.assertEqual(hashlib.sha256(proof.encode()).hexdigest(), "bb1a49c32f37f5f750e73fcc6fd7cbd8cf683e8b0270b1420c02e2e63e66bc01")


if __name__ == "__main__":
    unittest.main()

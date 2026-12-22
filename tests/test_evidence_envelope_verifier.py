"""Unit tests for the evidence-envelope-verifier skill helper."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import unittest

SCRIPT_PATH = os.path.join(
    os.path.dirname(__file__),
    "..",
    "plugins",
    "dev-utilities",
    "skills",
    "evidence-envelope-verifier",
    "scripts",
    "verify_envelope.py",
)
spec = importlib.util.spec_from_file_location("verify_envelope", SCRIPT_PATH)
mod = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(mod)


class TestEvidenceEnvelopeVerifier(unittest.TestCase):
    def test_jcs_rfc8785_small_float_band_and_digest(self) -> None:
        doc = {"kind": "run", "delta": 6.1e-05, "neg_zero": -0.0, "subject": "agent-run-1"}
        jcs = mod.canonicalize_jcs(doc)
        self.assertEqual(jcs, '{"delta":0.000061,"kind":"run","neg_zero":0,"subject":"agent-run-1"}')
        digest = "sha256:" + hashlib.sha256(jcs.encode("utf-8")).hexdigest()
        signed_less = dict(doc, id=digest)
        res = mod.verify_envelope_json(json.dumps(signed_less))
        self.assertEqual(res["state"], "unverified")
        self.assertEqual(res["computed_id"], digest)

    def test_duplicate_key_rejected_as_contradicted(self) -> None:
        raw = '{"kind":"run","status":"held","status":"clear"}'
        res = mod.verify_envelope_json(raw)
        self.assertEqual(res["state"], "contradicted")
        self.assertIn("DUPLICATE_JSON_KEY", res["reason"])

    def test_decision_requires_cited_observation(self) -> None:
        raw = '{"kind":"decision","outcome":"allow","observation_ids":[]}'
        res = mod.verify_envelope_json(raw)
        self.assertEqual(res["state"], "contradicted")
        self.assertEqual(res["reason"], "DECISION_MISSING_CITED_OBSERVATION")

    def test_ed25519_valid_and_torsion_zero_sig_rejected(self) -> None:
        # RFC 8032 §7.1 Test Vector 1 keypair & deterministic signing check
        sk = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
        h = hashlib.sha512(sk).digest()
        a = int.from_bytes(h[:32], "little")
        a &= (1 << 254) - 8
        a |= 1 << 254
        pk_pt = mod._pmul(a, mod._BASE)
        z_inv = pow(pk_pt[2], mod._P - 2, mod._P)
        x = (pk_pt[0] * z_inv) % mod._P
        y = (pk_pt[1] * z_inv) % mod._P
        pk = (y | ((x & 1) << 255)).to_bytes(32, "little")

        body = {"kind": "run", "subject": "tool-call-01"}
        msg = mod.canonicalize_jcs(body).encode("utf-8")
        r_scalar = int.from_bytes(hashlib.sha512(h[32:] + msg).digest(), "little") % mod._L
        r_pt = mod._pmul(r_scalar, mod._BASE)
        rz_inv = pow(r_pt[2], mod._P - 2, mod._P)
        rx = (r_pt[0] * rz_inv) % mod._P
        ry = (r_pt[1] * rz_inv) % mod._P
        r_bytes = (ry | ((rx & 1) << 255)).to_bytes(32, "little")
        k_scalar = int.from_bytes(hashlib.sha512(r_bytes + pk + msg).digest(), "little") % mod._L
        s_scalar = (r_scalar + k_scalar * a) % mod._L
        sig = r_bytes + s_scalar.to_bytes(32, "little")

        env = dict(body, id="sha256:" + hashlib.sha256(msg).hexdigest(), signature=sig.hex())
        ok_res = mod.verify_envelope_json(json.dumps(env), pk.hex())
        self.assertEqual(ok_res["state"], "verified")

        # Identity point (y=1, order 1 torsion) + R=identity, S=0 forgery must be contradicted
        ident_pk = (1).to_bytes(32, "little")
        zero_sig = ident_pk + (0).to_bytes(32, "little")
        forged_env = dict(body, id=env["id"], signature=zero_sig.hex())
        bad_res = mod.verify_envelope_json(json.dumps(forged_env), ident_pk.hex())
        self.assertEqual(bad_res["state"], "contradicted")


if __name__ == "__main__":
    unittest.main()

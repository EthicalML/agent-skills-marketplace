#!/usr/bin/env python3
"""Offline stdlib RFC 8785 JCS SHA-256 and strict non-torsion RFC 8032 Ed25519 envelope verifier."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from typing import Any, Dict, List, Optional, Tuple


class EnvelopeError(ValueError):
    """Raised when an envelope violates strict JSON, JCS, or structural rules."""


def strict_json_loads(raw: str) -> Any:
    def no_dup_pairs(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise EnvelopeError(f"DUPLICATE_JSON_KEY:{k}")
            out[k] = v
        return out

    def bad_const(tok: str) -> Any:
        raise EnvelopeError(f"NON_FINITE_JSON_CONSTANT:{tok}")

    try:
        return json.loads(raw, object_pairs_hook=no_dup_pairs, parse_constant=bad_const)
    except EnvelopeError:
        raise
    except Exception as exc:
        raise EnvelopeError(f"INVALID_JSON:{exc}") from exc


def _utf16_sort_key(s: str) -> List[int]:
    b = s.encode("utf-16-be")
    return [(b[i] << 8) | b[i + 1] for i in range(0, len(b), 2)]


def format_rfc8785_number(val: float) -> str:
    if not math.isfinite(val):
        raise EnvelopeError("NON_FINITE_FLOAT")
    if val == 0.0:
        return "0"
    if float(val).is_integer() and abs(val) < 1e21:
        return str(int(val))
    sign = "-" if val < 0 else ""
    s_sci = repr(abs(val))
    if "e" not in s_sci and "E" not in s_sci:
        return sign + s_sci
    mantissa, exp_str = s_sci.lower().split("e")
    exp = int(exp_str)
    digits = mantissa.replace(".", "")
    k = len(digits)
    n = exp + 1
    if 0 < n <= 21:
        if k <= n:
            return sign + digits + ("0" * (n - k))
        return sign + digits[:n] + "." + digits[n:]
    if -5 <= n <= 0:
        return sign + "0." + ("0" * (-n)) + digits
    exp_sign = "+" if exp >= 0 else "-"
    body = digits if k == 1 else (digits[0] + "." + digits[1:])
    return f"{sign}{body}e{exp_sign}{abs(exp)}"


def canonicalize_jcs(obj: Any) -> str:
    if obj is None:
        return "null"
    if obj is True:
        return "true"
    if obj is False:
        return "false"
    if isinstance(obj, int):
        return str(obj)
    if isinstance(obj, float):
        return format_rfc8785_number(obj)
    if isinstance(obj, str):
        return json.dumps(obj, ensure_ascii=False)
    if isinstance(obj, list):
        return "[" + ",".join(canonicalize_jcs(x) for x in obj) + "]"
    if isinstance(obj, dict):
        items = sorted(obj.items(), key=lambda kv: _utf16_sort_key(str(kv[0])))
        return "{" + ",".join(f"{json.dumps(str(k), ensure_ascii=False)}:{canonicalize_jcs(v)}" for k, v in items) + "}"
    raise EnvelopeError(f"UNSUPPORTED_TYPE:{type(obj).__name__}")


# Pure-stdlib RFC 8032 Ed25519 strict non-torsion verifier
_P = (1 << 255) - 19
_L = (1 << 252) + 27742317777372353535851937790883648493
_D = (-121665 * pow(121666, _P - 2, _P)) % _P
_I = pow(2, (_P - 1) // 4, _P)
_BY = (4 * pow(5, _P - 2, _P)) % _P
_BX = 15112221349535400772501151409588531511454012693041857206046113283949847762202
_BASE = (_BX, _BY, 1, (_BX * _BY) % _P)
_IDENT = (0, 1, 1, 0)


def _padd(p1: Tuple[int, int, int, int], p2: Tuple[int, int, int, int]) -> Tuple[int, int, int, int]:
    x1, y1, z1, t1 = p1
    x2, y2, z2, t2 = p2
    a = ((y1 - x1) * (y2 - x2)) % _P
    b = ((y1 + x1) * (y2 + x2)) % _P
    c = (2 * _D * t1 * t2) % _P
    d = (2 * z1 * z2) % _P
    e = (b - a) % _P
    f = (d - c) % _P
    g = (d + c) % _P
    h = (b + a) % _P
    return ((e * f) % _P, (g * h) % _P, (f * g) % _P, (e * h) % _P)


def _pmul(s: int, pt: Tuple[int, int, int, int]) -> Tuple[int, int, int, int]:
    res = _IDENT
    cur = pt
    while s > 0:
        if s & 1:
            res = _padd(res, cur)
        cur = _padd(cur, cur)
        s >>= 1
    return res


def _peq(p1: Tuple[int, int, int, int], p2: Tuple[int, int, int, int]) -> bool:
    return (p1[0] * p2[2] - p2[0] * p1[2]) % _P == 0 and (p1[1] * p2[2] - p2[1] * p1[2]) % _P == 0


def _pdecode(raw: bytes) -> Optional[Tuple[int, int, int, int]]:
    if len(raw) != 32:
        return None
    n = int.from_bytes(raw, "little")
    y = n & ((1 << 255) - 1)
    x_sign = (n >> 255) & 1
    if y >= _P:
        return None
    y2 = (y * y) % _P
    u = (y2 - 1) % _P
    v = (_D * y2 + 1) % _P
    x2 = (u * pow(v, _P - 2, _P)) % _P
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P != 0:
        x = (x * _I) % _P
    if (x * x - x2) % _P != 0:
        return None
    if x == 0 and x_sign == 1:
        return None
    if (x & 1) != x_sign:
        x = _P - x
    return (x, y, 1, (x * y) % _P)


def verify_ed25519_strict(pubkey: bytes, msg: bytes, sig: bytes) -> bool:
    if len(pubkey) != 32 or len(sig) != 64:
        return False
    a_pt = _pdecode(pubkey)
    r_pt = _pdecode(sig[:32])
    if a_pt is None or r_pt is None:
        return False
    if _peq(_pmul(8, a_pt), _IDENT):
        return False
    s_int = int.from_bytes(sig[32:], "little")
    if s_int >= _L:
        return False
    k_int = int.from_bytes(hashlib.sha512(sig[:32] + pubkey + msg).digest(), "little") % _L
    lhs = _pmul(8, _pmul(s_int, _BASE))
    rhs = _pmul(8, _padd(r_pt, _pmul(k_int, a_pt)))
    return _peq(lhs, rhs)


def verify_envelope_json(raw_json: str, pubkey_hex: Optional[str] = None) -> Dict[str, Any]:
    try:
        doc = strict_json_loads(raw_json)
    except EnvelopeError as exc:
        return {"state": "contradicted", "reason": str(exc)}
    if not isinstance(doc, dict):
        return {"state": "contradicted", "reason": "ENVELOPE_NOT_OBJECT"}

    kind = doc.get("kind", "run")
    if kind == "decision":
        refs = doc.get("observation_ids") or doc.get("observations") or []
        if not isinstance(refs, list) or len(refs) == 0:
            return {"state": "contradicted", "reason": "DECISION_MISSING_CITED_OBSERVATION"}

    declared_id = doc.get("id")
    inline_sig = doc.get("signature")
    body = {k: v for k, v in doc.items() if k not in ("id", "signature")}
    try:
        jcs_bytes = canonicalize_jcs(body).encode("utf-8")
    except EnvelopeError as exc:
        return {"state": "contradicted", "reason": str(exc)}

    computed_id = "sha256:" + hashlib.sha256(jcs_bytes).hexdigest()
    if declared_id is not None and declared_id != computed_id:
        return {"state": "contradicted", "reason": "DIGEST_MISMATCH", "computed_id": computed_id, "declared_id": declared_id}

    if not inline_sig or not pubkey_hex:
        return {"state": "unverified", "reason": "UNSIGNED_OR_UNPINNED_KEY", "computed_id": computed_id, "kind": kind}

    try:
        sig_bytes = bytes.fromhex(str(inline_sig).removeprefix("ed25519:"))
        pk_bytes = bytes.fromhex(pubkey_hex)
    except ValueError:
        return {"state": "contradicted", "reason": "MALFORMED_HEX_SIGNATURE_OR_KEY", "computed_id": computed_id}

    if not verify_ed25519_strict(pk_bytes, jcs_bytes, sig_bytes):
        return {"state": "contradicted", "reason": "INVALID_OR_TORSION_ED25519_SIGNATURE", "computed_id": computed_id}

    return {"state": "verified", "computed_id": computed_id, "kind": kind}


def main() -> int:
    ap = argparse.ArgumentParser(description="Verify RFC 8785 JCS SHA-256 and Ed25519 evidence envelopes offline.")
    ap.add_argument("envelope", help="Path to JSON envelope file")
    ap.add_argument("--pubkey-hex", default=None, help="Pinned 32-byte Ed25519 public key in hex")
    args = ap.parse_args()
    with open(args.envelope, "r", encoding="utf-8") as fh:
        res = verify_envelope_json(fh.read(), args.pubkey_hex)
    print(json.dumps(res, indent=2))
    return 0 if res["state"] in ("verified", "unverified") else 1


if __name__ == "__main__":
    sys.exit(main())

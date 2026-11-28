"""Versioned, authenticated envelopes. No credentials belong in public metadata."""

import base64
import hashlib
import json
import os
import time

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, x25519
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF


def encoded(value):
    return base64.urlsafe_b64encode(value).decode("ascii")


def decoded(value):
    return base64.b64decode(value, altchars=b"-_", validate=True)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def public(key):
    return encoded(key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw))


def private(key):
    return key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())


def binding(batch, run, sha, slot, attempt):
    return {"version": 1, "batch": str(batch), "run": str(run), "sha": str(sha),
            "slot": int(slot), "attempt": int(attempt)}


def seal(recipient, payload, context):
    sender = x25519.X25519PrivateKey.generate()
    aad = canonical(context)
    shared = sender.exchange(x25519.X25519PublicKey.from_public_bytes(decoded(recipient)))
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b"sheet-execution-v1" + aad).derive(shared)
    nonce = os.urandom(12)
    return {"context": context, "sender": public(sender), "nonce": encoded(nonce),
            "ciphertext": encoded(AESGCM(key).encrypt(nonce, canonical(payload), aad))}


def unseal(key, envelope, context):
    if envelope["context"] != context:
        raise ValueError("加密消息与当前批次或机器不匹配")
    aad = canonical(context)
    shared = key.exchange(x25519.X25519PublicKey.from_public_bytes(decoded(envelope["sender"])))
    derived = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b"sheet-execution-v1" + aad).derive(shared)
    data = AESGCM(derived).decrypt(decoded(envelope["nonce"]), decoded(envelope["ciphertext"]), aad)
    return json.loads(data)


def signed(envelope, key):
    return {"envelope": envelope, "signature": encoded(key.sign(canonical(envelope)))}


def verify(value, verification_key):
    ed25519.Ed25519PublicKey.from_public_bytes(decoded(verification_key)).verify(
        decoded(value["signature"]), canonical(value["envelope"]))
    return value["envelope"]


def validate_ticket(ticket, expected, now=None):
    if ticket.get("context") != expected:
        raise ValueError("Runner 公钥身份不匹配")
    now = time.time() if now is None else now
    if not now < ticket.get("expires_at", 0) <= now + 1800:
        raise ValueError("Runner 公钥已过期或有效期异常")
    for name in ("encryption_key", "verification_key"):
        if len(decoded(ticket[name])) != 32:
            raise ValueError("Runner 公钥格式错误")


def credential_digest(payload):
    return hashlib.sha256(canonical(payload)).hexdigest()

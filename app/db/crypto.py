"""Field-level encryption for sensitive memory values (S2/S3).

AES-256-GCM with a key from MEMORY_ENCRYPTION_KEY (base64, 32 bytes).
Generate one with:  python -m app.tools.genkey
"""
from __future__ import annotations

import base64
import json
import os
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

PREFIX = "enc:v1:"


class FieldCipher:
    def __init__(self, key_b64: str) -> None:
        key = base64.b64decode(key_b64)
        if len(key) != 32:
            raise ValueError("MEMORY_ENCRYPTION_KEY must decode to 32 bytes")
        self._aead = AESGCM(key)

    @staticmethod
    def generate_key() -> str:
        return base64.b64encode(os.urandom(32)).decode()

    def encrypt(self, value: Any) -> str:
        nonce = os.urandom(12)
        plaintext = json.dumps(value, default=str).encode()
        blob = nonce + self._aead.encrypt(nonce, plaintext, None)
        return PREFIX + base64.b64encode(blob).decode()

    def decrypt(self, token: Any) -> Any:
        if not isinstance(token, str) or not token.startswith(PREFIX):
            return token  # not encrypted (e.g. older or non-sensitive value)
        blob = base64.b64decode(token[len(PREFIX):])
        return json.loads(self._aead.decrypt(blob[:12], blob[12:], None))

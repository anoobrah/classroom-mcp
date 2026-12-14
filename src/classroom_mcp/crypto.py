"""Sealed (encrypted + signed + expiring) blobs. Lets the server keep no database:
client ids, sign-in states, codes and tokens are all sealed values."""
from __future__ import annotations

import json
import time
from typing import Any

from cryptography.fernet import Fernet, InvalidToken


class Sealer:
    def __init__(self, key: str):
        self._f = Fernet(key.encode())

    def seal(self, payload: dict[str, Any], ttl_seconds: int | None) -> str:
        body = dict(payload)
        if ttl_seconds is not None:
            body["_exp"] = int(time.time()) + ttl_seconds
        return self._f.encrypt(json.dumps(body, separators=(",", ":")).encode()).decode()

    def unseal(self, token: str, kind: str) -> dict[str, Any] | None:
        """Return the payload if the token is genuine, unexpired and of the right kind."""
        try:
            data = json.loads(self._f.decrypt(token.encode()))
        except (InvalidToken, ValueError, TypeError):
            return None
        if data.get("kind") != kind:
            return None
        exp = data.get("_exp")
        if exp is not None and exp < time.time():
            return None
        return data

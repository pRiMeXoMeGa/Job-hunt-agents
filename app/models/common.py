"""Small shared helpers for domain models."""
from __future__ import annotations

import secrets
from datetime import datetime, timezone


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_id(prefix: str) -> str:
    """Short, sortable-enough, URL-safe id like ``mem_5f2a9c1b7e``."""
    return f"{prefix}_{secrets.token_hex(5)}"

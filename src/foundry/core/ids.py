"""Opaque identifiers and stable content hashes.

Ported unchanged from SignalFoundry ``core/ids.py``.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4


def new_id(prefix: str) -> str:
    """Return a sortable-enough UTC-prefixed opaque identifier."""

    clean = prefix.strip().lower().replace("_", "-")
    if not clean or not clean.replace("-", "").isalnum():
        raise ValueError("identifier prefix must be alphanumeric")
    stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    return f"{clean}_{stamp}_{uuid4().hex[:10]}"


def canonical_json(value: Any) -> str:
    """Serialize JSON-compatible content deterministically."""

    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def content_hash(value: Any) -> str:
    """Return a SHA-256 hash for canonical JSON-compatible content."""

    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()

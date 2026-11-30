"""Owner-signed, single-use retry authorization for a sealed session.

A session that seals ``completed`` cannot run again: ``cycle_runs`` pins one
run per (session, attempt) and the first attempt is spent. The one sanctioned
second attempt is an owner-signed grant file — an SSH signature
(``ssh-keygen -Y``) over a canonical JSON payload naming the sealed run, the
paper account and an expiry — that ``ProgressStore.authorize_retry`` consumes
exactly once inside the same transaction that creates the next run.

The signature is verified against a local ``allowed_signers`` file under the
``foundry-retry`` namespace and the ``owner`` identity. Grant bytes never
reach a seat; verification and consumption are harness-only.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

from foundry.core.ids import content_hash

#: Summary reasons a sealed run may legitimately authorize a second attempt.
RETRYABLE_REASONS = frozenset({"no_orders"})

#: The ssh-keygen signature namespace and allowed_signers identity for grants.
SIGNATURE_NAMESPACE = "foundry-retry"
SIGNER_IDENTITY = "owner"

_PAYLOAD_FIELDS = ("session_date", "parent_run_id", "account_id", "expires_at", "nonce")


class RetryTokenError(ValueError):
    """The retry grant is malformed, unverifiable or outside its window."""


@dataclass(frozen=True, slots=True)
class RetryGrant:
    """A parsed grant file: the signed payload facts plus verification state."""

    session: date
    parent_run_id: str
    account_id: str
    expires_at: datetime
    nonce: str
    token_hash: str
    payload: str
    signature: str


def canonical_payload(payload: dict) -> str:
    """The exact signed bytes for a grant payload: sorted keys, tight separators."""

    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise RetryTokenError(reason)


def _text(name: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RetryTokenError(f"grant {name} must be a nonblank string")
    return value


def load_grant(path: Path) -> RetryGrant:
    """Parse a ``{"payload": {...}, "signature": "<armored>"}`` grant file.

    ``token_hash`` commits to the canonical payload and the signature bytes, so
    two encodings of the same grant share one authorization record. Any
    malformed field refuses the whole grant.
    """

    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise RetryTokenError(f"cannot read retry token {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise RetryTokenError(f"retry token {path} is not JSON: {exc}") from exc
    if not isinstance(raw, dict) or set(raw) != {"payload", "signature"}:
        raise RetryTokenError('retry token must be {"payload": {...}, "signature": "..."}')
    payload, signature = raw["payload"], raw["signature"]
    if not isinstance(payload, dict) or set(payload) != set(_PAYLOAD_FIELDS):
        raise RetryTokenError(f"grant payload must contain exactly {_PAYLOAD_FIELDS}")
    signature = _text("signature", signature)
    session = _parse_session(payload["session_date"])
    expires_at = _parse_expiry(payload["expires_at"])
    canonical = canonical_payload(payload)
    return RetryGrant(
        session=session,
        parent_run_id=_text("parent_run_id", payload["parent_run_id"]),
        account_id=_text("account_id", payload["account_id"]),
        expires_at=expires_at,
        nonce=_text("nonce", payload["nonce"]),
        token_hash=content_hash(canonical + "\n" + signature),
        payload=canonical,
        signature=signature,
    )


def _parse_session(value: Any) -> date:
    text = _text("session_date", value)
    try:
        session = date.fromisoformat(text)
    except ValueError:
        raise RetryTokenError(f"grant session_date {text!r} is not an ISO date") from None
    if isinstance(session, datetime):
        raise RetryTokenError("grant session_date must be a date, not a datetime")
    return session


def _parse_expiry(value: Any) -> datetime:
    text = _text("expires_at", value)
    try:
        expires = datetime.fromisoformat(text)
    except ValueError:
        raise RetryTokenError(f"grant expires_at {text!r} is not an ISO datetime") from None
    if expires.tzinfo is None or expires.utcoffset() is None:
        raise RetryTokenError("grant expires_at must be timezone-aware")
    return expires


def verify_grant(
    grant: RetryGrant,
    *,
    allowed_signers: Path,
    now: datetime,
    session: date,
    account_id: str,
    executor_deadline: datetime,
) -> None:
    """Fail closed on any reason a grant must not authorize a second attempt.

    Checks the grant's own pins (session, account, expiry), the hard executor
    window boundary the caller computed, then the SSH signature itself via
    ``ssh-keygen -Y verify`` under the ``foundry-retry`` namespace.
    """

    if not isinstance(grant, RetryGrant):
        raise RetryTokenError("grant must be a RetryGrant")
    _require(
        grant.session == session,
        f"grant session {grant.session} does not match session {session}",
    )
    _require(
        grant.account_id == account_id,
        "grant account does not match the bound paper account",
    )
    if now.tzinfo is None or now.utcoffset() is None:
        raise RetryTokenError("now must be timezone-aware")
    if executor_deadline.tzinfo is None or executor_deadline.utcoffset() is None:
        raise RetryTokenError("executor_deadline must be timezone-aware")
    _require(
        grant.expires_at > now,
        f"grant expired at {grant.expires_at.isoformat()}",
    )
    _require(
        now < executor_deadline,
        f"executor deadline {executor_deadline.isoformat()} has passed",
    )
    allowed_signers = Path(allowed_signers)
    _require(
        allowed_signers.is_file(),
        f"allowed signers file {allowed_signers} does not exist",
    )
    # The message to verify goes over stdin: ``ssh-keygen -Y verify`` reads it
    # there (a trailing file argument is not portable). Only the signature needs
    # a file on disk.
    sig_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".sig", delete=False, encoding="utf-8"
        ) as handle:
            handle.write(grant.signature)
            sig_path = Path(handle.name)
        result = subprocess.run(
            [
                "ssh-keygen",
                "-Y",
                "verify",
                "-f",
                str(allowed_signers),
                "-I",
                SIGNER_IDENTITY,
                "-n",
                SIGNATURE_NAMESPACE,
                "-s",
                str(sig_path),
            ],
            input=grant.payload.encode("utf-8"),
            capture_output=True,
        )
    except OSError as exc:
        raise RetryTokenError(f"ssh-keygen verify could not run: {exc}") from exc
    finally:
        if sig_path is not None:
            sig_path.unlink(missing_ok=True)
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip().splitlines()
        raise RetryTokenError(
            "grant signature failed ssh-keygen verification"
            + (f": {detail[-1]}" if detail else "")
        )


def sign_payload(payload: dict, *, key: Path, out: Path) -> None:
    """Mint a grant file: sign the canonical payload, write the JSON token.

    Ops/test convenience — the signer side of ``load_grant``. The signature is
    produced by ``ssh-keygen -Y sign`` under the ``foundry-retry`` namespace
    over the canonical payload bytes.
    """

    key = Path(key)
    if not key.is_file():
        raise FileNotFoundError(f"signing key {key} does not exist")
    canonical = canonical_payload(payload)
    payload_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".payload", delete=False, encoding="utf-8"
        ) as handle:
            handle.write(canonical)
            payload_path = Path(handle.name)
        result = subprocess.run(
            [
                "ssh-keygen",
                "-Y",
                "sign",
                "-f",
                str(key),
                "-n",
                SIGNATURE_NAMESPACE,
                str(payload_path),
            ],
            capture_output=True,
        )
        if result.returncode != 0:
            raise RuntimeError(
                "ssh-keygen -Y sign failed: "
                + result.stderr.decode("utf-8", "replace").strip()
            )
        signature = payload_path.with_suffix(payload_path.suffix + ".sig").read_text(
            encoding="utf-8"
        )
    finally:
        if payload_path is not None:
            payload_path.unlink(missing_ok=True)
            payload_path.with_suffix(payload_path.suffix + ".sig").unlink(missing_ok=True)
    out = Path(out)
    out.write_text(
        json.dumps({"payload": payload, "signature": signature}, indent=2) + "\n",
        encoding="utf-8",
    )


__all__ = [
    "RETRYABLE_REASONS",
    "SIGNATURE_NAMESPACE",
    "SIGNER_IDENTITY",
    "RetryGrant",
    "RetryTokenError",
    "canonical_payload",
    "load_grant",
    "sign_payload",
    "verify_grant",
]

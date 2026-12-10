"""Owner-signed, single-use retry grants: sign, verify, consume and seal."""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from foundry.core.ids import content_hash
from foundry.ops.progress import ProgressError, ProgressStore
from foundry.ops.retry import (
    RETRYABLE_REASONS,
    RetryTokenError,
    canonical_payload,
    load_grant,
    sign_payload,
    verify_grant,
)

pytestmark = pytest.mark.skipif(
    shutil.which("ssh-keygen") is None, reason="needs ssh-keygen (OpenSSH) on PATH"
)

ET = ZoneInfo("America/New_York")
SESSION = date(2026, 11, 20)  # a MARKET_CALENDAR regular session
STRATEGY_ID = "foundry_live"
STRATEGY_HASH = "a" * 64
CUTOFF = date(2026, 11, 19)
ACCOUNT = "paper-001"
NONCE = "20261120-retry-0001"
#: Inside the session's execution window; the deadline mirrors the Executor's.
NOW = datetime(2026, 11, 20, 9, 40, tzinfo=ET)
EXPIRES = datetime(2026, 11, 20, 10, 0, tzinfo=ET)
DEADLINE = datetime(2026, 11, 20, 10, 5, tzinfo=ET)

PARENT_RUN_ID = "run_20261120073000_parent1"


@pytest.fixture(scope="module")
def owner_key(tmp_path_factory) -> Path:
    """A real Ed25519 keypair; ssh-keygen is on macOS and Linux CI."""

    directory = tmp_path_factory.mktemp("retry_keys")
    key = directory / "owner_key"
    subprocess.run(
        ["ssh-keygen", "-t", "ed25519", "-f", str(key), "-N", "", "-q"],
        check=True,
        capture_output=True,
    )
    return key


@pytest.fixture(scope="module")
def signers(owner_key: Path) -> Path:
    """``owner <pubkey>`` — the identity ``-I owner`` must match."""

    path = owner_key.parent / "allowed_signers"
    path.write_text(
        f"owner {owner_key.with_suffix('.pub').read_text(encoding='utf-8')}",
        encoding="utf-8",
    )
    return path


def _payload(
    *,
    session: date = SESSION,
    parent_run_id: str = PARENT_RUN_ID,
    account_id: str = ACCOUNT,
    expires_at: datetime = EXPIRES,
    nonce: str = NONCE,
) -> dict:
    return {
        "session_date": session.isoformat(),
        "parent_run_id": parent_run_id,
        "account_id": account_id,
        "expires_at": expires_at.isoformat(),
        "nonce": nonce,
    }


def _mint(tmp_path: Path, key: Path, payload: dict | None = None, name: str = "grant.json"):
    token = tmp_path / name
    sign_payload(_payload() if payload is None else payload, key=key, out=token)
    return token


def _verify(grant, *, signers: Path, now: datetime = NOW, session: date = SESSION,
            account_id: str = ACCOUNT, deadline: datetime = DEADLINE) -> None:
    verify_grant(
        grant,
        allowed_signers=signers,
        now=now,
        session=session,
        account_id=account_id,
        executor_deadline=deadline,
    )


# ------------------------------------------------------------------- grant io


def test_signed_grant_loads_and_verifies(tmp_path, owner_key, signers) -> None:
    grant = load_grant(_mint(tmp_path, owner_key))
    assert grant.session == SESSION
    assert grant.parent_run_id == PARENT_RUN_ID
    assert grant.account_id == ACCOUNT
    assert grant.expires_at == EXPIRES
    assert grant.nonce == NONCE
    assert grant.payload == canonical_payload(_payload())
    assert grant.token_hash == content_hash(grant.payload + "\n" + grant.signature)
    assert grant.signature.startswith("-----BEGIN SSH SIGNATURE-----")
    assert "no_orders" in RETRYABLE_REASONS
    _verify(grant, signers=signers)


def test_unsigned_or_tampered_payload_is_refused(tmp_path, owner_key, signers) -> None:
    token = _mint(tmp_path, owner_key)
    raw = json.loads(token.read_text(encoding="utf-8"))
    raw["payload"]["account_id"] = "paper-999"  # edited after signing
    token.write_text(json.dumps(raw), encoding="utf-8")
    grant = load_grant(token)
    assert grant.account_id == "paper-999"  # the tamper is visible
    with pytest.raises(RetryTokenError, match="account"):
        _verify(grant, signers=signers)
    # Even a grant whose pins match fails if the signature is not over the payload.
    raw["payload"]["account_id"] = ACCOUNT
    raw["payload"]["nonce"] = "edited-nonce"
    token.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(RetryTokenError, match="signature"):
        _verify(load_grant(token), signers=signers)


def test_expired_grant_is_refused(tmp_path, owner_key, signers) -> None:
    token = _mint(tmp_path, owner_key, _payload(expires_at=NOW - timedelta(seconds=1)))
    with pytest.raises(RetryTokenError, match="expired"):
        _verify(load_grant(token), signers=signers)


def test_grant_at_or_after_the_executor_deadline_is_refused(
    tmp_path, owner_key, signers
) -> None:
    # The grant must outlive the deadline so the deadline check is what fires.
    token = _mint(
        tmp_path, owner_key, _payload(expires_at=DEADLINE + timedelta(minutes=30))
    )
    grant = load_grant(token)
    with pytest.raises(RetryTokenError, match="deadline"):
        _verify(grant, signers=signers, now=DEADLINE)
    with pytest.raises(RetryTokenError, match="deadline"):
        _verify(grant, signers=signers, now=DEADLINE + timedelta(minutes=1))


def test_grant_for_a_different_session_or_account_is_refused(
    tmp_path, owner_key, signers
) -> None:
    grant = load_grant(_mint(tmp_path, owner_key))
    with pytest.raises(RetryTokenError, match="session"):
        _verify(grant, signers=signers, session=date(2026, 11, 23))
    with pytest.raises(RetryTokenError, match="account"):
        _verify(grant, signers=signers, account_id="paper-999")


def test_wrong_or_missing_signers_is_refused(tmp_path, owner_key, signers) -> None:
    other = tmp_path / "intruder_key"
    subprocess.run(
        ["ssh-keygen", "-t", "ed25519", "-f", str(other), "-N", "", "-q"],
        check=True,
        capture_output=True,
    )
    wrong_signers = tmp_path / "wrong_signers"
    wrong_signers.write_text(
        f"owner {other.with_suffix('.pub').read_text(encoding='utf-8')}",
        encoding="utf-8",
    )
    grant = load_grant(_mint(tmp_path, owner_key))
    with pytest.raises(RetryTokenError, match="signature"):
        _verify(grant, signers=wrong_signers)
    with pytest.raises(RetryTokenError, match="does not exist"):
        _verify(grant, signers=tmp_path / "absent_signers")


def test_malformed_token_files_are_refused(tmp_path) -> None:
    bad = tmp_path / "grant.json"
    bad.write_text("not json", encoding="utf-8")
    with pytest.raises(RetryTokenError):
        load_grant(bad)
    bad.write_text(json.dumps({"payload": _payload()}), encoding="utf-8")
    with pytest.raises(RetryTokenError):
        load_grant(bad)
    bad.write_text(
        json.dumps(
            {
                "payload": {**_payload(), "expires_at": "2026-11-20T10:00:00"},
                "signature": "x",
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(RetryTokenError, match="timezone-aware"):
        load_grant(bad)


# ------------------------------------------------------------- store contract


def _parent(tmp_path) -> tuple[ProgressStore, str]:
    store = ProgressStore(tmp_path / "cycle.sqlite")
    stamp = store.get_or_create_run(
        session=SESSION,
        strategy_id=STRATEGY_ID,
        strategy_hash=STRATEGY_HASH,
        data_cutoff=CUTOFF,
    )
    store.save_summary(stamp.run_id, {"status": "completed", "reason": "no_orders"})
    return store, stamp.run_id


def _authorize(store: ProgressStore, parent_run_id: str, token_hash: str):
    return store.authorize_retry(
        session=SESSION,
        attempt=2,
        parent_run_id=parent_run_id,
        account_id=ACCOUNT,
        token_hash=token_hash,
        expires_at=EXPIRES,
        nonce=NONCE,
        payload=canonical_payload(_payload()),
        signature="-----BEGIN SSH SIGNATURE-----\nfake\n-----END SSH SIGNATURE-----\n",
        now=NOW,
        strategy_id=STRATEGY_ID,
        strategy_hash=STRATEGY_HASH,
        data_cutoff=CUTOFF,
    )


def test_authorize_retry_mints_attempt_two_and_seals_the_parent(tmp_path) -> None:
    store, parent_run_id = _parent(tmp_path)
    stamp = _authorize(store, parent_run_id, content_hash("grant-a"))
    assert stamp.run_id != parent_run_id
    assert stamp.cycle_date == SESSION
    assert stamp.strategy_hash == STRATEGY_HASH
    assert store.latest_attempt(SESSION) == 2
    assert store.attempt_runs(SESSION) == ((parent_run_id, 1), (stamp.run_id, 2))
    # The sealed parent run is untouched: summary, state and pin all stand.
    assert store.summary(parent_run_id) == {"status": "completed", "reason": "no_orders"}
    # A resume of attempt two returns the same run — the crash-recovery path.
    again = store.get_or_create_run(
        session=SESSION,
        attempt=2,
        strategy_id=STRATEGY_ID,
        strategy_hash=STRATEGY_HASH,
        data_cutoff=CUTOFF,
    )
    assert again == stamp


def test_a_grant_token_is_single_use(tmp_path) -> None:
    store, parent_run_id = _parent(tmp_path)
    token_hash = content_hash("grant-b")
    _authorize(store, parent_run_id, token_hash)
    with pytest.raises(ProgressError, match="already consumed"):
        _authorize(store, parent_run_id, token_hash)
    # The failed second spend minted nothing.
    assert store.latest_attempt(SESSION) == 2


def test_retry_requires_the_real_parent_and_next_attempt(tmp_path) -> None:
    store, parent_run_id = _parent(tmp_path)
    with pytest.raises(ProgressError, match="unknown"):
        _authorize(store, "run_nonexistent", content_hash("grant-c"))
    with pytest.raises(ProgressError, match="attempt"):
        store.authorize_retry(
            session=SESSION,
            attempt=3,  # would skip attempt two
            parent_run_id=parent_run_id,
            account_id=ACCOUNT,
            token_hash=content_hash("grant-d"),
            expires_at=EXPIRES,
            nonce=NONCE,
            payload="{}",
            signature="sig",
            now=NOW,
            strategy_id=STRATEGY_ID,
            strategy_hash=STRATEGY_HASH,
            data_cutoff=CUTOFF,
        )
    assert store.latest_attempt(SESSION) == 1


def test_first_attempt_rules_do_not_regress(tmp_path) -> None:
    store, parent_run_id = _parent(tmp_path)
    # Attempt one on the same session still resumes the same run.
    resumed = store.get_or_create_run(
        session=SESSION,
        strategy_id=STRATEGY_ID,
        strategy_hash=STRATEGY_HASH,
        data_cutoff=CUTOFF,
    )
    assert resumed.run_id == parent_run_id
    # Changed pins are still refused.
    with pytest.raises(ProgressError, match="pinned"):
        store.get_or_create_run(
            session=SESSION,
            strategy_id=STRATEGY_ID,
            strategy_hash="b" * 64,
            data_cutoff=CUTOFF,
        )
    # A session with any run still refuses a deliberate-skip record.
    with pytest.raises(ProgressError, match="already has a run"):
        store.record_skip(session=SESSION, reason="market_holiday_skip", now=NOW)


# ------------------------------------------------------------------ migration


def test_v1_store_migrates_to_attempt_keying(tmp_path) -> None:
    path = tmp_path / "cycle.sqlite"
    setup = sqlite3.connect(path)
    setup.executescript(
        f"""
        CREATE TABLE cycle_runs (
            run_id        TEXT PRIMARY KEY,
            session       TEXT NOT NULL UNIQUE,
            strategy_id   TEXT NOT NULL,
            strategy_hash TEXT NOT NULL,
            data_cutoff   TEXT NOT NULL,
            created_at    TEXT NOT NULL
        );
        CREATE TABLE cycle_progress (
            run_id      TEXT NOT NULL REFERENCES cycle_runs (run_id),
            stage       TEXT NOT NULL,
            status      TEXT NOT NULL,
            artifact_id TEXT,
            reason      TEXT,
            updated_at  TEXT NOT NULL,
            PRIMARY KEY (run_id, stage)
        );
        CREATE TABLE cycle_summaries (
            run_id  TEXT PRIMARY KEY REFERENCES cycle_runs (run_id),
            summary TEXT NOT NULL
        );
        CREATE TABLE cycle_skips (
            session     TEXT PRIMARY KEY,
            reason      TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        );
        INSERT INTO cycle_runs VALUES (
            'run_legacy', '2026-11-20', 'foundry_live', '{STRATEGY_HASH}', '2026-11-19',
            '2026-11-20T12:30:00+00:00');
        INSERT INTO cycle_progress VALUES (
            'run_legacy', 'S8', 'done', 'art_legacy', NULL,
            '2026-11-20T20:00:00+00:00');
        """
    )
    setup.close()

    store = ProgressStore(path)
    resumed = store.get_or_create_run(
        session=SESSION,
        strategy_id=STRATEGY_ID,
        strategy_hash=STRATEGY_HASH,
        data_cutoff=CUTOFF,
    )
    assert resumed.run_id == "run_legacy"  # history preserved as attempt one
    assert store.latest_attempt(SESSION) == 1
    # Foreign keys still point at the new table: progress writes keep working.
    assert store.started("run_legacy", "S1", now=NOW) is True
    state = store.state("run_legacy")
    assert state["S8"].status == "done" and state["S1"].status == "started"
    # A retry attempt can be authorized on the migrated store.
    stamp = _authorize(store, "run_legacy", content_hash("grant-e"))
    assert store.latest_attempt(SESSION) == 2
    assert store.attempt_runs(SESSION) == (("run_legacy", 1), (stamp.run_id, 2))

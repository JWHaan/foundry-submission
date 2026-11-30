"""Artifact store: write-once JSON files plus a SQLite index (ARTIFACTS.md section 7).

Layout::

    <root>/artifacts/<cycle_date>/<run_id>/<stage>_<artifact_type>.json
    <root>/artifacts/<cycle_date>/<run_id>/raw/<stage>_<artifact_type>_<attempt>.txt
    <root>/index.sqlite

- Each artifact type has one slot per run. Writing a slot twice with the same
  content is a no-op; different content raises ``ArtifactConflictError``.
  Re-running a stage means a new ``run_id``.
- Files are written atomically (temp file, then rename), then indexed.
- The file is the source of truth; the index is for queries. Every read
  re-hashes the payload and envelope against the index, and ``verify_all``
  checks the whole store. Any mismatch raises ``ArtifactIntegrityError``.
- The store *receives* payloads; it never produces them. Agent payloads arrive
  through ``ingest.ingest_agent_output``, which validates first.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from foundry.artifacts import reasoning
from foundry.artifacts.contracts import AGENT_CONTRACTS
from foundry.artifacts.envelope import (
    AgentCall,
    InputRef,
    RunStamp,
    StoredArtifact,
    artifact_id_for,
    build_envelope,
    envelope_sha256_of,
    payload_json_of,
    payload_sha256_of,
)
from foundry.artifacts.records import RECORD_ADAPTERS, record_to_json
from foundry.artifacts.types import ARTIFACT_SPEC, ArtifactType, Stage
from foundry.core.ids import canonical_json

#: Agent seats whose artifacts must carry an agent call block. ``execution_report``
#: is excluded: under Transport B it is written by a script with no model.
_AGENT_CALL_REQUIRED = frozenset(
    {ArtifactType.RESEARCHER_REVIEW, ArtifactType.PM_DECISION, ArtifactType.RISK_REVIEW}
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS artifacts (
    artifact_id     TEXT PRIMARY KEY,
    artifact_type   TEXT NOT NULL,
    run_id          TEXT NOT NULL,
    cycle_date      TEXT NOT NULL,
    stage           TEXT NOT NULL,
    producer        TEXT NOT NULL,
    strategy_hash   TEXT NOT NULL,
    payload_sha256  TEXT NOT NULL,
    envelope_sha256 TEXT NOT NULL,
    outcome         TEXT,
    model           TEXT,
    attempts        INTEGER,
    tokens_in       INTEGER,
    tokens_out      INTEGER,
    cost_credits    REAL,
    created_at      TEXT NOT NULL,
    path            TEXT NOT NULL UNIQUE,
    UNIQUE (run_id, artifact_type)
);
CREATE INDEX IF NOT EXISTS artifacts_run ON artifacts (run_id, stage);
"""


class ArtifactConflictError(Exception):
    """The run's slot for this artifact type already holds different content."""


class ArtifactIntegrityError(Exception):
    """A stored file no longer matches its hashes or its index row."""


class ArtifactStore:
    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)
        (self.root / "artifacts").mkdir(parents=True, exist_ok=True)
        self._db = self.root / "index.sqlite"
        with self._connect() as conn:
            conn.executescript(_SCHEMA)
            conn.executescript(reasoning.SCHEMA)

    # ------------------------------------------------------------- writes

    def put_model(
        self,
        artifact_type: ArtifactType,
        model: BaseModel,
        *,
        run: RunStamp,
        inputs: tuple[InputRef, ...] = (),
        agent_call: AgentCall | None = None,
        created_at: datetime | None = None,
    ) -> StoredArtifact:
        """Store an agent contract payload that has already been validated."""

        expected = AGENT_CONTRACTS.get(artifact_type.value)
        if expected is None or not isinstance(model, expected):
            raise TypeError(f"{artifact_type} needs a {expected.__name__ if expected else '?'}")
        if artifact_type in _AGENT_CALL_REQUIRED and agent_call is None:
            raise ValueError(f"{artifact_type} is agent-written and needs an agent_call block")
        return self._put(artifact_type, payload_json_of(model), run, inputs, agent_call, created_at)

    def put_record(
        self,
        artifact_type: ArtifactType,
        record: Any,
        *,
        run: RunStamp,
        inputs: tuple[InputRef, ...] = (),
        created_at: datetime | None = None,
    ) -> StoredArtifact:
        """Store a code-written record (a ``foundry.domain``-style dataclass)."""

        if artifact_type not in RECORD_ADAPTERS:
            raise TypeError(f"{artifact_type} is not a record type")
        payload = record_to_json(record, artifact_type)
        return self._put(artifact_type, payload, run, inputs, None, created_at)

    def write_raw(self, run: RunStamp, artifact_type: ArtifactType, attempt: int, text: str) -> str:
        """Keep an invalid agent response for audit. Returns its path relative to root."""

        stage, _ = ARTIFACT_SPEC[artifact_type]
        path = self._run_dir(run) / "raw" / f"{stage.value}_{artifact_type.value}_{attempt}.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            self._atomic_write(path, text)
        return str(path.relative_to(self.root))

    def write_transcript(
        self, run: RunStamp, artifact_type: ArtifactType, events: Sequence[dict[str, Any]]
    ) -> tuple[str, str]:
        """Archive a session transcript as JSONL (one canonical event per line).

        Returns ``(path relative to root, sha256 of the file bytes)``. Write-once
        like raw files: identical content is a no-op and an archived transcript is
        never altered. A later session for the same run and type is archived beside
        the first under the next free numbered path (``..._2.jsonl``, ``..._3.jsonl``).
        """

        stage, _ = ARTIFACT_SPEC[artifact_type]
        folder = self._run_dir(run) / "transcripts"
        name = f"{stage.value}_{artifact_type.value}"
        text = "".join(canonical_json(event) + "\n" for event in events)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{name}.jsonl"
        number = 1
        while path.exists() and path.read_text(encoding="utf-8") != text:
            number += 1
            path = folder / f"{name}_{number}.jsonl"
        if not path.exists():
            self._atomic_write(path, text)
        sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
        return str(path.relative_to(self.root)), sha

    def _put(
        self,
        artifact_type: ArtifactType,
        payload: dict[str, Any],
        run: RunStamp,
        inputs: tuple[InputRef, ...],
        agent_call: AgentCall | None,
        created_at: datetime | None,
    ) -> StoredArtifact:
        for ref in inputs:
            stored = self.get(ref.artifact_id)
            if stored.envelope.payload_sha256 != ref.sha256:
                raise ArtifactIntegrityError(f"input {ref.artifact_id} hash does not match")
        envelope = build_envelope(
            artifact_type=artifact_type,
            payload_json=payload,
            run=run,
            inputs=inputs,
            agent_call=agent_call,
            created_at=created_at,
        )
        artifact = StoredArtifact(envelope=envelope, payload=payload)
        path = self._slot(run, artifact_type)

        if path.exists():
            existing = self._load_file(path)
            if _same_content(existing, artifact):
                return existing
            raise ArtifactConflictError(
                f"{run.run_id} already has a different {artifact_type.value}; "
                "artifacts are immutable, use a new run_id"
            )

        path.parent.mkdir(parents=True, exist_ok=True)
        self._atomic_write(path, artifact.model_dump_json())
        self._index(artifact, path)
        return artifact

    # -------------------------------------------------------------- reads

    def get(self, artifact_id: str) -> StoredArtifact:
        """Load and verify one artifact."""

        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM artifacts WHERE artifact_id = ?", (artifact_id,)
            ).fetchone()
        if row is None:
            raise FileNotFoundError(f"artifact {artifact_id} is not in the index")
        return self._verified(row)

    def list_run(self, run_id: str) -> list[StoredArtifact]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM artifacts WHERE run_id = ? ORDER BY stage, created_at",
                (run_id,),
            ).fetchall()
        return [self._verified(row) for row in rows]

    def find_inputs(self, artifact: StoredArtifact) -> list[StoredArtifact]:
        return [self.get(ref.artifact_id) for ref in artifact.envelope.inputs]

    def rows(self, run_id: str | None = None) -> list[dict[str, Any]]:
        """Index rows as dicts, e.g. for per-seat cost and outcome reports."""

        sql, args = "SELECT * FROM artifacts", ()
        if run_id is not None:
            sql, args = sql + " WHERE run_id = ?", (run_id,)
        with self._connect() as conn:
            return [dict(row) for row in conn.execute(sql + " ORDER BY created_at", args)]

    def reasoning(
        self,
        *,
        run_id: str | None = None,
        seat: str | None = None,
        subject: str | None = None,
        symbol: str | None = None,
        cycle_date: str | None = None,
    ) -> list[dict[str, Any]]:
        """Reasoning ledger rows, oldest first, filtered by any combination of fields.

        This is what the dashboard's decision view reads: one row per decision with
        its codes, confidence, evidence, note and rationale.
        """

        filters = {
            "run_id": run_id,
            "seat": seat,
            "subject": subject,
            "symbol": symbol,
            "cycle_date": cycle_date,
        }
        where = [f"{k} = ?" for k, v in filters.items() if v is not None]
        args = tuple(v for v in filters.values() if v is not None)
        sql = "SELECT * FROM reasoning"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY cycle_date, run_id, stage, artifact_id, seq"
        with self._connect() as conn:
            return [reasoning.decode_row(dict(r)) for r in conn.execute(sql, args)]

    def rebuild_reasoning(self) -> int:
        """Regenerate the reasoning ledger from the verified artifact files."""

        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM artifacts").fetchall()
        artifacts = [self._verified(row) for row in rows]
        with self._connect() as conn:
            conn.execute("DELETE FROM reasoning")
            count = 0
            for art in artifacts:
                count += self._insert_reasoning(conn, art)
        return count

    def _insert_reasoning(self, conn: sqlite3.Connection, artifact: StoredArtifact) -> int:
        symbols = reasoning.intent_symbols(self.find_inputs(artifact))
        transcript = self._load_transcript(artifact)
        rows = reasoning.rows_for(artifact, symbols, transcript_events=transcript)
        if rows:
            marks = ", ".join("?" for _ in reasoning.COLUMNS)
            conn.executemany(f"INSERT INTO reasoning VALUES ({marks})", rows)
        return len(rows)

    def _load_transcript(self, artifact: StoredArtifact) -> list[dict[str, Any]] | None:
        """Decoded transcript events for an artifact, or ``None`` if it has none.

        The archived transcript is hashed into the agent call; a byte mismatch
        means the file was tampered with, so it is an integrity failure.
        """

        call = artifact.envelope.agent_call
        if call is None or call.transcript_ref is None:
            return None
        path = self.root / call.transcript_ref
        if not path.exists():
            raise ArtifactIntegrityError(
                f"{artifact.envelope.artifact_id}: transcript missing at {call.transcript_ref}"
            )
        text = path.read_text(encoding="utf-8")
        sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if sha != call.transcript_sha256:
            raise ArtifactIntegrityError(
                f"{artifact.envelope.artifact_id}: transcript does not match transcript_sha256"
            )
        return [json.loads(line) for line in text.splitlines() if line]

    def verify_all(self) -> int:
        """Startup check: every indexed file verifies and every file is indexed.

        Returns the number of artifacts checked. Refuse to run on any error.
        """

        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM artifacts").fetchall()
        indexed = set()
        for row in rows:
            self._verified(row)
            indexed.add(row["path"])
        on_disk = {
            str(p.relative_to(self.root))
            for p in (self.root / "artifacts").rglob("*.json")
            if "raw" not in p.parent.name
        }
        unindexed = sorted(on_disk - indexed)
        if unindexed:
            raise ArtifactIntegrityError(f"files not in the index: {unindexed}")
        return len(rows)

    # ----------------------------------------------------------- internals

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self._db)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _run_dir(self, run: RunStamp) -> Path:
        return self.root / "artifacts" / run.cycle_date.isoformat() / run.run_id

    def _slot(self, run: RunStamp, artifact_type: ArtifactType) -> Path:
        stage: Stage = ARTIFACT_SPEC[artifact_type][0]
        return self._run_dir(run) / f"{stage.value}_{artifact_type.value}.json"

    @staticmethod
    def _atomic_write(path: Path, text: str) -> None:
        fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    @staticmethod
    def _load_file(path: Path) -> StoredArtifact:
        return StoredArtifact.model_validate(json.loads(path.read_text(encoding="utf-8")))

    def _verified(self, row: sqlite3.Row) -> StoredArtifact:
        path = self.root / row["path"]
        if not path.exists():
            raise ArtifactIntegrityError(f"{row['artifact_id']}: file missing at {row['path']}")
        artifact = self._load_file(path)
        env = artifact.envelope
        payload_hash = payload_sha256_of(artifact.payload)
        problems = []
        if payload_hash != env.payload_sha256:
            problems.append("payload does not match payload_sha256")
        if payload_hash != row["payload_sha256"]:
            problems.append("payload does not match the index")
        if envelope_sha256_of(env) != row["envelope_sha256"]:
            problems.append("envelope does not match the index")
        expected_id = artifact_id_for(
            run_id=env.run_id,
            artifact_type=env.artifact_type,
            stage=env.stage,
            payload_sha256=payload_hash,
        )
        if expected_id != env.artifact_id or env.artifact_id != row["artifact_id"]:
            problems.append("artifact_id does not match its content")
        if problems:
            raise ArtifactIntegrityError(f"{row['artifact_id']}: " + "; ".join(problems))
        return artifact

    def _index(self, artifact: StoredArtifact, path: Path) -> None:
        env = artifact.envelope
        call = env.agent_call
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO artifacts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    env.artifact_id,
                    env.artifact_type.value,
                    env.run_id,
                    env.cycle_date.isoformat(),
                    env.stage.value,
                    env.producer.value,
                    env.strategy_hash,
                    env.payload_sha256,
                    envelope_sha256_of(env),
                    call.outcome.value if call else None,
                    call.model if call else None,
                    call.attempts if call else None,
                    call.tokens_in if call else None,
                    call.tokens_out if call else None,
                    call.cost_credits if call else None,
                    env.created_at.isoformat(),
                    str(path.relative_to(self.root)),
                ),
            )
            self._insert_reasoning(conn, artifact)


def _same_content(a: StoredArtifact, b: StoredArtifact) -> bool:
    """Identical apart from the write timestamp."""

    if a.payload != b.payload:
        return False
    ea = a.envelope.model_dump(mode="json", exclude={"created_at"})
    eb = b.envelope.model_dump(mode="json", exclude={"created_at"})
    return ea == eb


__all__ = ["ArtifactConflictError", "ArtifactIntegrityError", "ArtifactStore"]

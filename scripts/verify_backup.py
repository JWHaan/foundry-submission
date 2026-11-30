"""Verify a backup snapshot written by ``infra/bin/backup.sh``.

    .venv/bin/python scripts/verify_backup.py /var/backups/foundry/20261120T033000Z

Runs ``PRAGMA integrity_check`` on every copied database, extracts the tar
archives and replays ``ArtifactStore.verify_all`` against the artifact store,
checks that ``execution.sqlite`` still travels with its ``.identity`` pin and
that the pin matches the ``execution_identity`` row (the same rule
``ExecutionStore`` enforces on open), parses ``strategy_state.json`` with the
keys ``LiveRuntimeControls`` refuses to start without, and parses
``reports/*.json`` and ``ops/*.jsonl`` line-per-record. Each check is named;
any failure exits non-zero.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import tarfile
import tempfile
from collections.abc import Callable
from pathlib import Path

from foundry.artifacts.store import ArtifactStore
from foundry.cloud.execution_store import ExecutionStore

#: Keys ``LiveRuntimeControls._state`` (src/foundry/ops/runtime.py) requires.
STRATEGY_STATE_KEYS = frozenset(
    {"frozen_file", "strategy_id", "strategy_hash", "status", "transitions"}
)

ARCHIVES = ("artifacts", "reports", "ops")


def _integrity_check(db: Path) -> str:
    conn = sqlite3.connect(str(db))
    try:
        rows = [row[0] for row in conn.execute("PRAGMA integrity_check")]
    finally:
        conn.close()
    if rows != ["ok"]:
        raise ValueError(f"integrity_check: {rows[:3]}")
    return "integrity_check ok"


def _execution_pairs(*roots: Path) -> str:
    """Every ``execution.sqlite`` needs its ``.identity`` pin, and vice versa.

    The pin file does not match the ``*.sqlite`` glob, so a database copied
    without it would silently fail ``ExecutionStore``'s generation check on
    restore; a pin without its database means the DB disappeared.
    """
    problems: list[str] = []
    pairs = 0
    for root in roots:
        if not root.is_dir():
            continue
        for db in sorted(root.rglob("execution.sqlite")):
            pairs += 1
            pin = ExecutionStore.identity_path(db)
            if not pin.exists():
                problems.append(f"{db}: identity pin missing")
                continue
            try:
                expected = pin.read_text(encoding="ascii")
                conn = sqlite3.connect(str(db))
                try:
                    rows = conn.execute("SELECT id FROM execution_identity").fetchall()
                finally:
                    conn.close()
            except (OSError, UnicodeError, sqlite3.Error) as exc:
                problems.append(f"{db}: identity unreadable: {exc}")
                continue
            if len(expected) != 32 or rows != [(expected,)]:
                problems.append(f"{db}: pin does not match execution_identity")
        for pin in sorted(root.rglob("*.identity")):
            if not pin.with_name(pin.name.removesuffix(".identity")).exists():
                problems.append(f"{pin}: database missing")
    if problems:
        raise ValueError("; ".join(problems))
    return f"{pairs} execution.sqlite pair(s)"


def _verify_artifacts(root: Path) -> str:
    if not root.is_dir():
        raise ValueError("archive has no artifacts/ directory")
    # ArtifactStore(root) fabricates an empty index.sqlite when none exists, so
    # verify_all() would return 0 on a wiped archive and look like success.
    if not (root / "index.sqlite").exists():
        raise ValueError("archive has no index.sqlite")
    verified = ArtifactStore(root).verify_all()
    dbs = [p for p in root.rglob("*.sqlite") if not p.name.startswith("._")]
    for db in dbs:
        _integrity_check(db)
    return f"{verified} artifacts verified, {len(dbs)} embedded db(s) ok"


def _data_files(root: Path, pattern: str) -> list[Path]:
    """Matching files, minus ``._*`` AppleDouble entries bsdtar can embed."""
    if not root.is_dir():
        return []
    return sorted(p for p in root.rglob(pattern) if not p.name.startswith("._"))


def _verify_reports(root: Path) -> str:
    files = _data_files(root, "*.json")
    for path in files:
        json.loads(path.read_text(encoding="utf-8"))
    return f"{len(files)} report(s) parse"


def _verify_ops(root: Path) -> str:
    files = _data_files(root, "*.jsonl")
    lines = 0
    for path in files:
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                json.loads(line)
                lines += 1
    return f"{lines} jsonl records parse"


def _verify_strategy_state(snapshot: Path) -> str:
    path = snapshot / "strategy_state.json"
    if not path.exists():
        raise ValueError("strategy_state.json missing from snapshot")
    state = json.loads(path.read_text(encoding="utf-8"))
    missing = sorted(STRATEGY_STATE_KEYS - state.keys())
    if missing:
        raise ValueError(f"missing keys: {missing}")
    return "required keys present"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("snapshot", type=Path, help="backup snapshot directory to verify")
    args = ap.parse_args()
    snapshot: Path = args.snapshot
    if not snapshot.is_dir():
        print(f"FAIL snapshot — {snapshot} is not a directory")
        return 1

    passed = 0
    failures: list[str] = []

    def check(name: str, fn: Callable[[], str]) -> None:
        nonlocal passed
        try:
            detail = fn()
        except Exception as exc:
            failures.append(name)
            print(f"FAIL {name} — {exc}")
        else:
            passed += 1
            print(f"PASS {name} — {detail}")

    databases = sorted(snapshot.glob("*.sqlite")) + sorted(snapshot.glob("*.db"))
    if not databases:
        failures.append("databases")
        print("FAIL databases — no *.sqlite or *.db files in snapshot")
    for db in databases:
        check(f"sqlite:{db.name}", lambda db=db: _integrity_check(db))

    with tempfile.TemporaryDirectory(prefix="foundry-verify-") as tmp:
        extracted = Path(tmp)
        archive_errors: dict[str, str] = {}
        for name in ARCHIVES:
            tgz = snapshot / f"{name}.tgz"
            if not tgz.exists():
                continue
            try:
                with tarfile.open(tgz) as tf:
                    tf.extractall(extracted, filter="data")
            except (OSError, tarfile.TarError) as exc:
                archive_errors[name] = str(exc)

        def _archive(name: str, verify: Callable[[Path], str]) -> Callable[[], str]:
            def run() -> str:
                # Every archive the backup contract promises is required; a
                # missing one is a failure, not a skip.
                if not (snapshot / f"{name}.tgz").exists():
                    raise ValueError(f"{name}.tgz missing")
                if name in archive_errors:
                    raise ValueError(f"{name}.tgz unreadable: {archive_errors[name]}")
                return verify(extracted / name)

            return run

        def _artifacts() -> str:
            # The artifact store is required state; its archive missing is a failure.
            if "artifacts" in archive_errors:
                raise ValueError(f"artifacts.tgz unreadable: {archive_errors['artifacts']}")
            if not (snapshot / "artifacts.tgz").exists():
                raise ValueError("artifacts.tgz missing")
            return _verify_artifacts(extracted / "artifacts")

        check("artifacts:verify_all", _artifacts)
        check("execution:identity", lambda: _execution_pairs(snapshot, extracted / "artifacts"))
        check("reports:json", _archive("reports", _verify_reports))
        check("ops:jsonl", _archive("ops", _verify_ops))
        check("strategy_state", lambda: _verify_strategy_state(snapshot))

    total = passed + len(failures)
    print(f"[verify_backup] {passed}/{total} checks passed")
    if failures:
        print(f"[verify_backup] failed: {', '.join(failures)}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

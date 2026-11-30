"""Spike 1 verification gates. Gate 2: artifact and contract acceptance.

The gate runs the stub S1..S8 harness twice, into two fresh stores, and checks
what the artifact layer produced: ingest outcomes, referential (L2) validation,
OrderIntent determinism, payload hashes, store integrity and id formats. It
reads only the artifact layer. It never touches a broker, the cloud or a session.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from foundry.artifacts.envelope import StoredArtifact
from foundry.artifacts.store import ArtifactStore
from foundry.artifacts.stub import SCENARIOS, Scenario, StubRun, run_stub_cycle
from foundry.artifacts.types import ArtifactType, Outcome
from foundry.artifacts.validate import AGENT_ARTIFACT_TYPES
from foundry.core.ids import content_hash

GATE_NAME = "Gate 2: artifact and contract acceptance"

#: Agent outputs that the stub documents as degraded. stub.py's ``researcher_malformed``
#: scenario answers with prose and then invalid JSON, so the researcher review must end
#: as ``defaulted`` (keep-all). No other scenario documents a default.
_DOCUMENTED_DEFAULTS: dict[Scenario, frozenset[ArtifactType]] = {
    "researcher_malformed": frozenset({ArtifactType.RESEARCHER_REVIEW}),
}
#: Scenarios whose stub answers are meant to be valid on the first attempt.
_VALID_SCENARIOS: tuple[Scenario, ...] = ("clean", "kill_switch")
_SEATS = (ArtifactType.RESEARCHER_REVIEW, ArtifactType.PM_DECISION, ArtifactType.RISK_REVIEW)
_INTENT_FIELDS = ("intent_id", "symbol", "side", "delta_qty", "reference_price")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_INTENT_ID = re.compile(r"intent_[0-9a-f]{24}")


@dataclass(frozen=True, slots=True)
class GateResult:
    name: str
    passed: bool
    checks: tuple[tuple[str, bool, str], ...]  # (check name, passed, detail)

    def as_json(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "passed": self.passed,
            "checks": [
                {"name": check, "passed": ok, "detail": detail} for check, ok, detail in self.checks
            ],
        }


@dataclass(frozen=True, slots=True)
class _Cycle:
    store: ArtifactStore
    runs: dict[Scenario, StubRun]
    artifacts: dict[Scenario, tuple[StoredArtifact, ...]]


def _order_key(art: StoredArtifact) -> tuple[str, str]:
    return (art.envelope.stage.value, art.envelope.artifact_type.value)


def _run_store(root: Path) -> _Cycle:
    store = ArtifactStore(root)
    runs: dict[Scenario, StubRun] = {}
    artifacts: dict[Scenario, tuple[StoredArtifact, ...]] = {}
    for scenario in SCENARIOS:
        run = run_stub_cycle(store, scenario)
        runs[scenario] = run
        rows = store.list_run(run.run.run_id)
        artifacts[scenario] = tuple(sorted(rows, key=_order_key))
    return _Cycle(store=store, runs=runs, artifacts=artifacts)


def _one(arts: Sequence[StoredArtifact], atype: ArtifactType) -> StoredArtifact:
    found = [a for a in arts if a.envelope.artifact_type == atype]
    if len(found) != 1:
        raise LookupError(f"expected one {atype.value}, found {len(found)}")
    return found[0]


def _agent_rows(arts: Sequence[StoredArtifact]) -> list[StoredArtifact]:
    return [a for a in arts if a.envelope.artifact_type in AGENT_ARTIFACT_TYPES]


def _outcome(art: StoredArtifact) -> Outcome:
    call = art.envelope.agent_call
    if call is None:
        raise ValueError(f"{art.envelope.artifact_type.value} has no agent_call block")
    return call.outcome


def _expected_agent_types(run: StubRun) -> frozenset[ArtifactType]:
    # The Executor runs only when the gate approves at least one order.
    expected = set(_SEATS)
    if run.approved is not None and run.approved.orders:
        expected.add(ArtifactType.EXECUTION_REPORT)
    return frozenset(expected)


def _describe(art: StoredArtifact, scenario: Scenario) -> str:
    env = art.envelope
    outcome = _outcome(art)
    attempts = env.agent_call.attempts if env.agent_call else 0
    note = " [documented default]" if outcome is Outcome.DEFAULTED else ""
    return (
        f"{env.stage.value} {env.artifact_type.value}={outcome.value} "
        f"({attempts} attempt{'s' if attempts != 1 else ''}){note}"
    )


# ------------------------------------------------------------------ checks


def _check_ingest(a: _Cycle, b: _Cycle) -> tuple[bool, str]:
    problems: list[str] = []
    for label, cyc in (("a", a), ("b", b)):
        for scenario in SCENARIOS:
            agent = _agent_rows(cyc.artifacts[scenario])
            present = {art.envelope.artifact_type for art in agent}
            expected = _expected_agent_types(cyc.runs[scenario])
            if present != expected:
                found = sorted(t.value for t in present)
                problems.append(f"{label}/{scenario}: agent types {found}")
            for art in agent:
                atype = art.envelope.artifact_type
                want = (
                    Outcome.DEFAULTED
                    if atype in _DOCUMENTED_DEFAULTS.get(scenario, frozenset())
                    else Outcome.VALID
                )
                got = _outcome(art)
                if got is not want:
                    problems.append(
                        f"{label}/{scenario} {atype.value}: got {got.value}, want {want.value}"
                    )
    summary = []
    for scenario in SCENARIOS:
        parts = [_describe(art, scenario) for art in _agent_rows(a.artifacts[scenario])]
        summary.append(f"{scenario}: " + ", ".join(parts))
    detail = "; ".join(summary)
    if problems:
        return False, detail + " | MISMATCH: " + "; ".join(problems)
    return True, (
        detail + " | stores a and b agree; no schema or malformed failure outside the default"
    )


def _check_l2(a: _Cycle, b: _Cycle) -> tuple[bool, str]:
    problems: list[str] = []
    for label, cyc in (("a", a), ("b", b)):
        for scenario in _VALID_SCENARIOS:
            for seat in _SEATS:
                art = _one(cyc.artifacts[scenario], seat)
                if _outcome(art) is not Outcome.VALID:
                    problems.append(
                        f"{label}/{scenario} {seat.value}: {_outcome(art).value}, want valid"
                    )
    clean = _one(a.artifacts["clean"], ArtifactType.RESEARCHER_REVIEW)
    decisions = clean.payload["decisions"]
    vetoes = [d["symbol"] for d in decisions if d["decision"] == "veto"]
    evidence = [ref for d in decisions if d["decision"] == "veto" for ref in d["evidence_refs"]]
    if vetoes != ["TSLA"] or not evidence:
        problems.append(f"clean researcher vetoes {vetoes} with evidence {evidence}, want TSLA")
    detail = (
        "clean and kill_switch researcher/pm/risk all outcome=valid (attempt 1, so L1 and L2 "
        f"passed); clean researcher veto {vetoes} cites {evidence}, bound to TSLA in the pack"
    )
    if problems:
        return False, "; ".join(problems)
    return True, detail


def _intent_rows(art: StoredArtifact) -> tuple[tuple[Any, ...], ...]:
    return tuple(tuple(i[f] for f in _INTENT_FIELDS) for i in art.payload["intents"])


def _check_intents(a: _Cycle, b: _Cycle) -> tuple[bool, str]:
    problems: list[str] = []
    counts: list[str] = []
    for scenario in SCENARIOS:
        rows_a = _intent_rows(_one(a.artifacts[scenario], ArtifactType.ORDER_PLAN))
        rows_b = _intent_rows(_one(b.artifacts[scenario], ArtifactType.ORDER_PLAN))
        if not rows_a:
            problems.append(f"{scenario}: order plan has no intents")
        if rows_a != rows_b:
            problems.append(f"{scenario}: intents differ between a and b")
        counts.append(f"{scenario} {len(rows_a)}")
    if problems:
        return False, "; ".join(problems)
    fields = ", ".join(_INTENT_FIELDS)
    return True, (
        f"ORDER_PLAN intents identical in a and b on ({fields}); intent counts: "
        + ", ".join(counts)
    )


#: Audit stamps that are wall-clock or random by design, per artifact type. These two
#: records say *when* the RiskEngine decided and *when* the broker was read; every
#: other field of them, and every other artifact, must hash identically.
_STAMPED_FIELDS: dict[ArtifactType, frozenset[str]] = {
    ArtifactType.APPROVED_LIST: frozenset({"evaluated_at", "decision_id"}),
    ArtifactType.BROKER_RESULTS: frozenset({"received_at"}),
}


def _without(value: Any, drop: frozenset[str]) -> Any:
    if isinstance(value, dict):
        return {k: _without(v, drop) for k, v in value.items() if k not in drop}
    if isinstance(value, list):
        return [_without(v, drop) for v in value]
    return value


def _comparable_hash(artifact: StoredArtifact) -> str:
    drop = _STAMPED_FIELDS.get(artifact.envelope.artifact_type)
    if drop is None:
        return artifact.envelope.payload_sha256
    return content_hash(_without(artifact.payload, drop))


def _hash_sequence(arts: Sequence[StoredArtifact]) -> tuple[tuple[str, str, str], ...]:
    return tuple(
        (a.envelope.stage.value, a.envelope.artifact_type.value, _comparable_hash(a)) for a in arts
    )


def _check_hashes(a: _Cycle, b: _Cycle) -> tuple[bool, str]:
    problems: list[str] = []
    counts: list[str] = []
    for scenario in SCENARIOS:
        seq_a = _hash_sequence(a.artifacts[scenario])
        seq_b = _hash_sequence(b.artifacts[scenario])
        if not seq_a:
            problems.append(f"{scenario}: no artifacts")
        for row_a, row_b in zip(seq_a, seq_b, strict=False):
            if row_a != row_b:
                problems.append(f"{scenario} {row_a[0]} {row_a[1]}: payload_sha256 differs")
        if len(seq_a) != len(seq_b):
            problems.append(f"{scenario}: artifact count {len(seq_a)} vs {len(seq_b)}")
        counts.append(f"{scenario} {len(seq_a)}/{len(seq_b)}")
    if problems:
        return False, "; ".join(problems)
    return True, (
        "compared (stage, type, payload_sha256) per scenario, counts a/b: "
        + ", ".join(counts)
        + ". approved_list and broker_results are compared with only their audit stamps "
        "removed (engine evaluated_at/decision_id; broker received_at); all other stages "
        "use the stored payload_sha256 unchanged. envelope_sha256 and artifact_id are not "
        "compared: both embed the random run_id, "
        "and envelope_sha256 also embeds created_at (wall clock)."
    )


def _check_verify(a: _Cycle, b: _Cycle) -> tuple[bool, str]:
    problems: list[str] = []
    parts: list[str] = []
    for label, cyc in (("a", a), ("b", b)):
        verified = cyc.store.verify_all()
        indexed = len(cyc.store.rows())
        read_back = sum(len(arts) for arts in cyc.artifacts.values())
        parts.append(f"{label}: verify_all={verified}, indexed={indexed}, read_back={read_back}")
        if verified == 0 or not (verified == indexed == read_back):
            problems.append(f"store {label} counts disagree")
    if problems:
        return False, "; ".join(problems) + " | " + "; ".join(parts)
    return True, "; ".join(parts)


def _check_formats(a: _Cycle, b: _Cycle) -> tuple[bool, str]:
    bad: list[str] = []
    n_hashes = 0
    n_intents = 0
    for label, cyc in (("a", a), ("b", b)):
        for arts in cyc.artifacts.values():
            for art in arts:
                env = art.envelope
                hashes = [env.payload_sha256, *(ref.sha256 for ref in env.inputs)]
                if env.agent_call is not None:
                    hashes.append(env.agent_call.context_pack_sha256)
                n_hashes += len(hashes)
                bad.extend(
                    f"{label} {env.artifact_type.value}: {h!r}"
                    for h in hashes
                    if not _SHA256.fullmatch(h)
                )
                if env.artifact_type is ArtifactType.ORDER_PLAN:
                    ids = [i["intent_id"] for i in art.payload["intents"]]
                    n_intents += len(ids)
                    bad.extend(
                        f"{label} intent id {i!r}" for i in ids if not _INTENT_ID.fullmatch(i)
                    )
                    if len(set(ids)) != len(ids):
                        bad.append(f"{label} duplicate intent ids in one plan")
    if bad:
        return False, f"{len(bad)} malformed: " + "; ".join(bad[:5])
    return True, (
        f"{n_hashes} sha256 values (payload, inputs, context pack) and {n_intents} intent ids "
        "all well-formed in both stores"
    )


_Check = Callable[[_Cycle, _Cycle], tuple[bool, str]]

_CHECKS: tuple[tuple[str, _Check], ...] = (
    ("ingest_no_schema_errors", _check_ingest),
    ("l2_referential_validation", _check_l2),
    ("order_intents_deterministic", _check_intents),
    ("artifact_hashes_deterministic", _check_hashes),
    ("store_verify_all", _check_verify),
    ("intent_hash_format", _check_formats),
)


def _guard(name: str, fn: _Check, a: _Cycle, b: _Cycle) -> tuple[str, bool, str]:
    try:
        ok, detail = fn(a, b)
    except Exception as exc:  # a crashing check is a failed check, never a raise
        return (name, False, f"exception: {type(exc).__name__}: {exc}")
    return (name, bool(ok), detail)


def contract_gate(workdir: Path) -> GateResult:
    """Run the stub cycle into ``workdir/a`` and ``workdir/b`` and check the artifacts."""

    try:
        a = _run_store(workdir / "a")
        b = _run_store(workdir / "b")
    except Exception as exc:  # setup failure: report it against every check
        message = f"cycle setup failed: {type(exc).__name__}: {exc}"
        checks = tuple((name, False, message) for name, _ in _CHECKS)
    else:
        checks = tuple(_guard(name, fn, a, b) for name, fn in _CHECKS)
    return GateResult(
        name=GATE_NAME,
        passed=all(ok for _, ok, _ in checks),
        checks=checks,
    )


def render(results: Sequence[GateResult]) -> str:
    """Plain-text audit report: one block per gate, PASS or FAIL per check, overall verdict."""

    lines: list[str] = []
    for gate in results:
        lines.append(f"== {gate.name}: {'PASS' if gate.passed else 'FAIL'}")
        for check, ok, detail in gate.checks:
            lines.append(f"  [{'PASS' if ok else 'FAIL'}] {check}: {detail}")
        lines.append("")
    passed = sum(1 for gate in results if gate.passed)
    overall = "PASS" if results and passed == len(results) else "FAIL"
    lines.append(f"OVERALL: {overall} ({passed}/{len(results)} gates passed)")
    return "\n".join(lines) + "\n"


__all__ = ["GATE_NAME", "GateResult", "contract_gate", "render"]

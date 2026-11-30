"""Progress store durability, run identity and cycle-lock tests."""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime

import pytest

from foundry.artifacts.types import Stage
from foundry.ops.progress import ProgressError, ProgressStore, StageProgress

SESSION = date(2026, 11, 20)
STRATEGY_ID = "foundry_live"
STRATEGY_HASH = "a" * 64
CUTOFF = date(2026, 11, 19)
NOW = datetime(2026, 11, 20, 7, 20, tzinfo=UTC)


def _store(tmp_path, name: str = "progress.sqlite") -> ProgressStore:
    return ProgressStore(tmp_path / name)


def _stamp() -> dict[str, object]:
    return {
        "session": SESSION,
        "strategy_id": STRATEGY_ID,
        "strategy_hash": STRATEGY_HASH,
        "data_cutoff": CUTOFF,
    }


# ---------------------------------------------------------------- run identity


def test_same_session_resumes_same_run(tmp_path) -> None:
    store = _store(tmp_path)
    first = store.get_or_create_run(**_stamp())
    again = store.get_or_create_run(**_stamp())
    assert first.run_id == again.run_id
    assert first.cycle_date == SESSION


def test_new_session_gets_a_new_run(tmp_path) -> None:
    store = _store(tmp_path)
    fri = store.get_or_create_run(**_stamp())
    mon = store.get_or_create_run(
        session=date(2026, 11, 23),
        strategy_id=STRATEGY_ID,
        strategy_hash=STRATEGY_HASH,
        data_cutoff=date(2026, 11, 20),
    )
    assert fri.run_id != mon.run_id


@pytest.mark.parametrize("field", ["strategy_id", "strategy_hash", "data_cutoff"])
def test_resume_with_a_changed_pin_is_refused(tmp_path, field: str) -> None:
    store = _store(tmp_path)
    store.get_or_create_run(**_stamp())
    changed = _stamp()
    changed[field] = {
        "strategy_id": "other",
        "strategy_hash": "b" * 64,
        "data_cutoff": date(2026, 11, 18),
    }[field]
    with pytest.raises(ProgressError, match="pinned"):
        store.get_or_create_run(**changed)


def test_get_or_create_run_rejects_bad_inputs(tmp_path) -> None:
    store = _store(tmp_path)
    with pytest.raises(ValueError):
        store.get_or_create_run(
            session=SESSION,  # type: ignore[arg-type]
            strategy_id=STRATEGY_ID,
            strategy_hash="tooshort",
            data_cutoff=CUTOFF,
        )


# ----------------------------------------------------------------- durability


def test_progress_survives_reopening_the_store(tmp_path) -> None:
    path = tmp_path / "progress.sqlite"
    store = ProgressStore(path)
    run = store.get_or_create_run(**_stamp())
    assert store.started(run.run_id, Stage.S1, now=NOW)
    store.done(run.run_id, Stage.S1, "art_s1", now=NOW, reason=None)

    reopened = ProgressStore(path)
    state = reopened.state(run.run_id)
    assert state["S1"] == StageProgress("S1", "done", "art_s1", None, NOW)
    assert reopened.get_or_create_run(**_stamp()).run_id == run.run_id


# -------------------------------------------------------------------- started


def test_started_returns_false_for_an_existing_claim(tmp_path) -> None:
    store = _store(tmp_path)
    run = store.get_or_create_run(**_stamp())
    assert store.started(run.run_id, Stage.S7, now=NOW)
    assert not store.started(run.run_id, Stage.S7, now=NOW)
    assert store.state(run.run_id)["S7"].status == "started"


def test_concurrent_started_has_exactly_one_winner(tmp_path) -> None:
    store = _store(tmp_path)
    run = store.get_or_create_run(**_stamp())
    with ThreadPoolExecutor(max_workers=8) as pool:
        wins = list(pool.map(lambda _: store.started(run.run_id, Stage.S2, now=NOW), range(8)))
    assert wins.count(True) == 1
    assert store.state(run.run_id)["S2"].status == "started"


def test_started_requires_a_known_run_and_valid_stage(tmp_path) -> None:
    store = _store(tmp_path)
    with pytest.raises(ProgressError, match="unknown run_id"):
        store.started("run_nope", Stage.S1, now=NOW)
    run = store.get_or_create_run(**_stamp())
    with pytest.raises(ValueError):
        store.started(run.run_id, "S9", now=NOW)


# ------------------------------------------------------- done / failed policy


def test_done_requires_started(tmp_path) -> None:
    store = _store(tmp_path)
    run = store.get_or_create_run(**_stamp())
    with pytest.raises(ProgressError, match="never started"):
        store.done(run.run_id, Stage.S3, "art_s3", now=NOW)


def test_done_is_idempotent_for_the_same_completion(tmp_path) -> None:
    store = _store(tmp_path)
    run = store.get_or_create_run(**_stamp())
    assert store.started(run.run_id, Stage.S6, now=NOW)
    store.done(run.run_id, Stage.S6, "art_s6", now=NOW, reason="approved")
    store.done(run.run_id, Stage.S6, "art_s6", now=NOW, reason="approved")
    assert store.state(run.run_id)["S6"].status == "done"


def test_done_never_overwrites_a_different_completion(tmp_path) -> None:
    store = _store(tmp_path)
    run = store.get_or_create_run(**_stamp())
    assert store.started(run.run_id, Stage.S4, now=NOW)
    store.done(run.run_id, Stage.S4, "art_first", now=NOW)
    with pytest.raises(ProgressError, match="never overwrite done"):
        store.done(run.run_id, Stage.S4, "art_second", now=NOW)


def test_failed_after_done_is_refused(tmp_path) -> None:
    store = _store(tmp_path)
    run = store.get_or_create_run(**_stamp())
    assert store.started(run.run_id, Stage.S2, now=NOW)
    store.done(run.run_id, Stage.S2, "art_s2", now=NOW)
    with pytest.raises(ProgressError, match="never overwrite done"):
        store.failed(run.run_id, Stage.S2, "late_failure", now=NOW)


def test_s7_started_cannot_be_reset_by_a_restart(tmp_path) -> None:
    """A restart cannot reclaim S7 but can record its eventual completion."""
    store = _store(tmp_path)
    run = store.get_or_create_run(**_stamp())
    assert store.started(run.run_id, Stage.S7, now=NOW)
    # The "restart": fresh store instance over the same file.
    resumed = ProgressStore(store.path)
    assert not resumed.started(run.run_id, Stage.S7, now=NOW)
    state = resumed.state(run.run_id)
    assert state["S7"].status == "started"
    resumed.done(run.run_id, Stage.S7, "art_s7", now=NOW)
    assert resumed.state(run.run_id)["S7"].status == "done"


def test_failed_can_be_updated_then_done(tmp_path) -> None:
    store = _store(tmp_path)
    run = store.get_or_create_run(**_stamp())
    assert store.started(run.run_id, Stage.S5, now=NOW)
    store.failed(run.run_id, Stage.S5, "seat_timeout", now=NOW)
    store.failed(run.run_id, Stage.S5, "seat_timeout_retry", now=NOW)
    assert store.state(run.run_id)["S5"].status == "failed"
    store.done(run.run_id, Stage.S5, "art_s5", now=NOW)
    assert store.state(run.run_id)["S5"].status == "done"


# ------------------------------------------------------------------- summaries


def test_summary_round_trip_and_none_for_unknown_run(tmp_path) -> None:
    store = _store(tmp_path)
    run = store.get_or_create_run(**_stamp())
    store.save_summary(run.run_id, {"stop": None, "stages": {"S1": "done"}, "scale": 0.5})
    assert store.summary(run.run_id) == {
        "stop": None,
        "stages": {"S1": "done"},
        "scale": 0.5,
    }
    assert store.summary("run_unknown") is None


def test_summary_can_be_updated(tmp_path) -> None:
    store = _store(tmp_path)
    run = store.get_or_create_run(**_stamp())
    store.save_summary(run.run_id, {"stop": None})
    store.save_summary(run.run_id, {"stop": "veto_halt"})
    assert store.summary(run.run_id) == {"stop": "veto_halt"}


def test_save_summary_requires_a_dict_and_a_known_run(tmp_path) -> None:
    store = _store(tmp_path)
    with pytest.raises(ProgressError, match="unknown run_id"):
        store.save_summary("run_nope", {})
    run = store.get_or_create_run(**_stamp())
    with pytest.raises(TypeError):
        store.save_summary(run.run_id, ["not", "a", "dict"])  # type: ignore[arg-type]


# ------------------------------------------------------------------ cycle lock


def test_exclusive_lock_blocks_a_second_holder(tmp_path) -> None:
    store = _store(tmp_path)
    with store.exclusive(), pytest.raises(RuntimeError, match="lock"), store.exclusive():
        pass  # pragma: no cover


def test_exclusive_lock_is_released_on_exit(tmp_path) -> None:
    store = _store(tmp_path)
    with store.exclusive():
        pass
    with store.exclusive():
        pass  # the first holder left; a new cycle takes over


def test_exclusive_lock_is_released_when_the_holder_process_dies(tmp_path) -> None:
    """A crashed holder must not wedge the next cycle: flock dies with the fd."""
    import subprocess
    import sys
    import textwrap

    path = str(tmp_path / "lock.sqlite")
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            textwrap.dedent(
                f"""
                import time
                from foundry.ops.progress import ProgressStore
                store = ProgressStore({path!r})
                with store.exclusive():
                    print("held", flush=True)
                    time.sleep(60)
                """
            ),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "held"
        holder.kill()
        holder.wait(timeout=10)
        # The killed holder's lock is gone; a new cycle takes it.
        store = ProgressStore(path)
        with store.exclusive():
            pass
    finally:
        if holder.poll() is None:
            holder.kill()


def test_progress_rows_are_keyed_by_run(tmp_path) -> None:
    store = _store(tmp_path)
    fri = store.get_or_create_run(**_stamp())
    mon = store.get_or_create_run(
        session=date(2026, 11, 23),
        strategy_id=STRATEGY_ID,
        strategy_hash=STRATEGY_HASH,
        data_cutoff=date(2026, 11, 20),
    )
    store.started(fri.run_id, Stage.S1, now=NOW)
    assert store.state(mon.run_id) == {}
    assert set(store.state(fri.run_id)) == {"S1"}


def test_naive_now_is_rejected(tmp_path) -> None:
    store = _store(tmp_path)
    run = store.get_or_create_run(**_stamp())
    with pytest.raises(ValueError):
        store.started(run.run_id, Stage.S1, now=datetime(2026, 11, 20, 7, 20))
    with pytest.raises(ValueError, match="timezone-aware"):
        store.done(run.run_id, Stage.S1, None, now=datetime.now(UTC).replace(tzinfo=None))


def test_stage_accepts_plain_strings(tmp_path) -> None:
    store = _store(tmp_path)
    run = store.get_or_create_run(**_stamp())
    assert store.started(run.run_id, "S8", now=NOW)
    assert store.state(run.run_id)["S8"].status == "started"


def test_schema_uses_a_composite_primary_key(tmp_path) -> None:
    store = _store(tmp_path)
    with sqlite3.connect(store.path) as conn:
        pk = conn.execute("PRAGMA table_info(cycle_progress)").fetchall()
    columns = {row[1]: row[5] for row in pk}
    assert columns["run_id"] > 0 and columns["stage"] > 0

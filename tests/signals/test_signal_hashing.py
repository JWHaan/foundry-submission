from __future__ import annotations

from foundry.signals import canonical_signal_json, signal_hash


def test_hash_is_sha256_and_stable() -> None:
    signal = {"op": "add", "args": [{"field": "close"}, {"const": 2}]}

    assert len(signal_hash(signal)) == 64
    assert signal_hash(signal) == signal_hash(signal)


def test_commutative_arguments_have_same_canonical_hash() -> None:
    left = {"op": "mul", "args": [{"field": "close"}, {"const": 2}]}
    right = {"op": "mul", "args": [{"const": 2.0}, {"field": "close"}]}

    assert canonical_signal_json(left) == canonical_signal_json(right)
    assert signal_hash(left) == signal_hash(right)


def test_non_commutative_arguments_do_not_collapse() -> None:
    left = {"op": "sub", "args": [{"field": "close"}, {"const": 2}]}
    right = {"op": "sub", "args": [{"const": 2}, {"field": "close"}]}

    assert signal_hash(left) != signal_hash(right)


def test_time_series_shorthand_and_uniform_ast_hash_identically() -> None:
    shorthand = {"op": "ts_mean", "field": "volume", "window": 20}
    uniform = {"op": "ts_mean", "args": [{"field": "volume"}], "window": 20}

    assert signal_hash(shorthand) == signal_hash(uniform)

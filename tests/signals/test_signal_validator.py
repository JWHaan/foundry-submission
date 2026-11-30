from __future__ import annotations

from foundry.signals import SignalLimits, SignalValidator, validate_signal


def test_default_limits_accept_boundary_windows() -> None:
    assert validate_signal({"op": "ts_mean", "field": "close", "window": 2}).ok
    assert validate_signal({"op": "ts_mean", "field": "close", "window": 252}).ok


def test_rejects_window_outside_policy() -> None:
    result = validate_signal({"op": "ts_mean", "field": "close", "window": 253})

    assert not result.ok
    assert {issue.code for issue in result.issues} == {"invalid_window"}


def test_rejects_depth_and_node_count_limits() -> None:
    signal: dict[str, object] = {"field": "close"}
    for _ in range(4):
        signal = {"op": "neg", "args": [signal]}

    result = SignalValidator(SignalLimits(max_depth=3, max_nodes=4)).validate(signal)

    assert not result.ok
    assert {issue.code for issue in result.issues} == {"max_depth", "max_nodes"}


def test_rejects_policy_specific_field_even_when_schema_allows_it() -> None:
    limits = SignalLimits(allowed_fields=frozenset({"close"}))
    result = validate_signal({"field": "volume"}, limits)

    assert not result.ok
    assert result.issues[0].code == "field_not_allowed"


def test_rejects_excessive_constants_and_parameters() -> None:
    signal = {
        "op": "add",
        "args": [
            {"op": "mul", "args": [{"field": "close"}, {"const": 2}]},
            {"const": 3},
        ],
    }
    result = validate_signal(
        signal,
        SignalLimits(max_constants=1, max_parameters=1),
    )

    assert not result.ok
    assert {issue.code for issue in result.issues} == {"max_constants", "max_parameters"}


def test_rejects_model_shape_that_treats_fields_as_operators_and_windows_as_strings() -> None:
    result = validate_signal(
        {
            "op": "ts_rank",
            "args": [{"op": "volume"}],
            "window": "100",
        }
    )

    assert not result.ok
    assert any("Input should be" in issue.message for issue in result.issues)

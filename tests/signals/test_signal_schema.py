from __future__ import annotations

import pytest
from pydantic import ValidationError

from foundry.signals import SignalNode, parse_signal


def test_parses_field_constant_and_operator_nodes() -> None:
    node = parse_signal(
        {
            "op": "add",
            "args": [{"field": "close"}, {"const": 2}],
        }
    )

    assert isinstance(node, SignalNode)
    assert node.op == "add"
    assert node.args[0].field == "close"
    assert node.args[1].const == 2.0


def test_time_series_field_shorthand_is_normalized() -> None:
    node = parse_signal({"op": "ts_mean", "field": "volume", "window": 20})

    assert node.field is None
    assert node.args[0].field == "volume"
    assert node.window == 20


@pytest.mark.parametrize(
    "value",
    [
        {"field": "adj_close"},
        {"op": "mystery", "args": [{"field": "close"}]},
        {"op": "add", "args": [{"field": "close"}]},
        {"op": "rank", "args": [{"field": "close"}], "window": 5},
        {"op": "clip", "args": [{"field": "close"}], "lower": 2, "upper": 1},
        {"field": "close", "unexpected": True},
        {"const": float("inf")},
    ],
)
def test_schema_rejects_unknown_or_malformed_nodes(value: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        parse_signal(value)


def test_non_object_signal_is_rejected() -> None:
    with pytest.raises(TypeError):
        parse_signal([{"field": "close"}])  # type: ignore[arg-type]

"""Configurable structural limits for the constrained signal AST."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from .ast import FieldName, SignalNode, signal_depth, signal_parameter_count, walk_nodes
from .schema import parse_signal


@dataclass(frozen=True, slots=True)
class SignalLimits:
    """Hard limits applied after schema validation."""

    max_depth: int = 8
    max_nodes: int = 40
    min_window: int = 2
    max_window: int = 252
    allowed_fields: frozenset[FieldName] = frozenset({"open", "high", "low", "close", "volume"})
    max_constants: int = 8
    max_parameters: int = 16

    def __post_init__(self) -> None:
        if self.max_depth < 1 or self.max_nodes < 1:
            raise ValueError("depth and node limits must be positive")
        if self.min_window < 1 or self.max_window < self.min_window:
            raise ValueError("invalid window limits")
        if self.max_constants < 0 or self.max_parameters < 0:
            raise ValueError("parameter limits cannot be negative")


@dataclass(frozen=True, slots=True)
class ValidationIssue:
    code: str
    message: str
    path: str = "$"


@dataclass(frozen=True, slots=True)
class SignalValidationResult:
    ok: bool
    node: SignalNode | None
    issues: tuple[ValidationIssue, ...]
    node_count: int = 0
    depth: int = 0
    parameter_count: int = 0


class SignalValidationError(ValueError):
    """Raised when invalid DSL is passed to a deterministic execution boundary."""

    def __init__(self, result: SignalValidationResult) -> None:
        self.result = result
        detail = "; ".join(f"{issue.path}: {issue.message}" for issue in result.issues)
        super().__init__(detail or "invalid signal")


class SignalValidator:
    def __init__(self, limits: SignalLimits | None = None) -> None:
        self.limits = limits or SignalLimits()

    def validate(self, value: SignalNode | dict[str, Any]) -> SignalValidationResult:
        issues: list[ValidationIssue] = []
        try:
            node = parse_signal(value)
        except (TypeError, ValidationError, RecursionError) as exc:
            if isinstance(exc, ValidationError):
                for error in exc.errors(include_url=False):
                    path = "$" + "".join(f"[{part!r}]" for part in error["loc"])
                    issues.append(
                        ValidationIssue(code=str(error["type"]), message=error["msg"], path=path)
                    )
            else:
                issues.append(ValidationIssue(code="invalid_schema", message=str(exc)))
            return SignalValidationResult(ok=False, node=None, issues=tuple(issues))

        nodes = list(walk_nodes(node))
        depth = signal_depth(node)
        parameter_count = signal_parameter_count(node)
        constants = sum(child.const is not None for child in nodes)

        if depth > self.limits.max_depth:
            issues.append(
                ValidationIssue(
                    code="max_depth",
                    message=f"signal depth {depth} exceeds limit {self.limits.max_depth}",
                )
            )
        if len(nodes) > self.limits.max_nodes:
            issues.append(
                ValidationIssue(
                    code="max_nodes",
                    message=f"signal node count {len(nodes)} exceeds limit {self.limits.max_nodes}",
                )
            )
        if constants > self.limits.max_constants:
            issues.append(
                ValidationIssue(
                    code="max_constants",
                    message=f"constant count {constants} exceeds limit {self.limits.max_constants}",
                )
            )
        if parameter_count > self.limits.max_parameters:
            issues.append(
                ValidationIssue(
                    code="max_parameters",
                    message=(
                        f"parameter count {parameter_count} exceeds limit "
                        f"{self.limits.max_parameters}"
                    ),
                )
            )

        for child in nodes:
            if child.field is not None and child.field not in self.limits.allowed_fields:
                issues.append(
                    ValidationIssue(
                        code="field_not_allowed",
                        message=f"field '{child.field}' is not allowed by this policy",
                    )
                )
            if child.window is not None and not (
                self.limits.min_window <= child.window <= self.limits.max_window
            ):
                issues.append(
                    ValidationIssue(
                        code="invalid_window",
                        message=(
                            f"window {child.window} is outside "
                            f"[{self.limits.min_window}, {self.limits.max_window}]"
                        ),
                    )
                )

        return SignalValidationResult(
            ok=not issues,
            node=node,
            issues=tuple(issues),
            node_count=len(nodes),
            depth=depth,
            parameter_count=parameter_count,
        )

    def require_valid(self, value: SignalNode | dict[str, Any]) -> SignalNode:
        result = self.validate(value)
        if not result.ok or result.node is None:
            raise SignalValidationError(result)
        return result.node


def validate_signal(
    value: SignalNode | dict[str, Any], limits: SignalLimits | None = None
) -> SignalValidationResult:
    return SignalValidator(limits).validate(value)

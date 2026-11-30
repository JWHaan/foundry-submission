"""Chronological train/validation partitioning."""

from __future__ import annotations

from dataclasses import dataclass

import pandas as pd


@dataclass(frozen=True, slots=True)
class ChronologicalSplit:
    train_sessions: tuple[pd.Timestamp, ...]
    validation_sessions: tuple[pd.Timestamp, ...]

    def __post_init__(self) -> None:
        if not self.train_sessions or not self.validation_sessions:
            raise ValueError("train and validation partitions must both be non-empty")
        if max(self.train_sessions) >= min(self.validation_sessions):
            raise ValueError("train must end before validation begins")

    @property
    def train_start(self) -> pd.Timestamp:
        return self.train_sessions[0]

    @property
    def train_end(self) -> pd.Timestamp:
        return self.train_sessions[-1]

    @property
    def validation_start(self) -> pd.Timestamp:
        return self.validation_sessions[0]

    @property
    def validation_end(self) -> pd.Timestamp:
        return self.validation_sessions[-1]


def chronological_split(
    sessions: tuple[pd.Timestamp, ...] | list[pd.Timestamp] | pd.Index,
    *,
    train_fraction: float = 0.70,
    min_train_sessions: int = 2,
    min_validation_sessions: int = 2,
) -> ChronologicalSplit:
    if not 0 < train_fraction < 1:
        raise ValueError("train fraction must be in (0, 1)")
    ordered = tuple(sorted(set(pd.Timestamp(session) for session in sessions)))
    if len(ordered) < min_train_sessions + min_validation_sessions:
        raise ValueError("not enough sessions for requested chronological split")
    split_index = round(len(ordered) * train_fraction)
    split_index = max(min_train_sessions, split_index)
    split_index = min(len(ordered) - min_validation_sessions, split_index)
    return ChronologicalSplit(
        train_sessions=ordered[:split_index], validation_sessions=ordered[split_index:]
    )

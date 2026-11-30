"""Explicit signal, execution, and return chronology."""

from __future__ import annotations

from dataclasses import dataclass

import pandas as pd


@dataclass(frozen=True, slots=True)
class TimelinePoint:
    """One causal daily decision: a signal session followed by execution."""

    feature_session: pd.Timestamp
    signal_session: pd.Timestamp
    decision_session: pd.Timestamp
    execution_session: pd.Timestamp
    return_start: pd.Timestamp
    return_end: pd.Timestamp


@dataclass(frozen=True, slots=True)
class BacktestTimeline:
    sessions: tuple[pd.Timestamp, ...]

    def __post_init__(self) -> None:
        if not self.sessions:
            raise ValueError("timeline requires at least one session")
        normalized = tuple(pd.Timestamp(session) for session in self.sessions)
        if normalized != tuple(sorted(set(normalized))):
            raise ValueError("timeline sessions must be unique and strictly increasing")

    @classmethod
    def from_frame(cls, frame: pd.DataFrame, time_column: str | None = None) -> BacktestTimeline:
        column = time_column or ("timestamp" if "timestamp" in frame.columns else "date")
        if column not in frame.columns:
            raise ValueError("market frame requires a date or timestamp column")
        sessions = tuple(sorted(pd.Timestamp(value) for value in frame[column].dropna().unique()))
        return cls(sessions=sessions)

    def execution_session(
        self, signal_session: pd.Timestamp | str, lag_sessions: int = 1
    ) -> pd.Timestamp | None:
        if lag_sessions < 1:
            raise ValueError("execution lag must be at least one completed session")
        signal = pd.Timestamp(signal_session)
        try:
            index = self.sessions.index(signal)
        except ValueError as exc:
            raise KeyError(f"unknown signal session: {signal}") from exc
        execution_index = index + lag_sessions
        if execution_index >= len(self.sessions):
            return None
        return self.sessions[execution_index]

    def points(self, lag_sessions: int = 1) -> tuple[TimelinePoint, ...]:
        points: list[TimelinePoint] = []
        for signal_session in self.sessions:
            execution_session = self.execution_session(signal_session, lag_sessions)
            if execution_session is None:
                continue
            points.append(
                TimelinePoint(
                    feature_session=signal_session,
                    signal_session=signal_session,
                    decision_session=signal_session,
                    execution_session=execution_session,
                    return_start=execution_session,
                    return_end=execution_session,
                )
            )
        return tuple(points)

    def lag_weights(self, target_weights: pd.DataFrame, lag_sessions: int = 1) -> pd.DataFrame:
        if lag_sessions < 1:
            raise ValueError("execution lag must be at least one completed session")
        aligned = target_weights.reindex(pd.Index(self.sessions, name=target_weights.index.name))
        return aligned.shift(lag_sessions).fillna(0.0)

    def rebalance_sessions(self, rebalance: str) -> tuple[pd.Timestamp, ...]:
        """Sessions where the portfolio may be re-targeted.

        ``daily`` re-targets every session; ``weekly`` and ``monthly`` re-target
        on the first session of each ISO week / calendar month respectively.
        The first session of the panel is always a rebalance session. Between
        rebalance sessions the engine holds the previous targets.
        """
        if rebalance == "daily":
            return self.sessions
        if rebalance not in ("weekly", "monthly"):
            raise ValueError("rebalance must be daily, weekly, or monthly")
        sessions = self.sessions

        def is_boundary(current: pd.Timestamp, previous: pd.Timestamp) -> bool:
            if rebalance == "weekly":
                return current.isocalendar()[:2] != previous.isocalendar()[:2]
            return (current.year, current.month) != (previous.year, previous.month)

        return tuple(
            session
            for index, session in enumerate(sessions)
            if index == 0 or is_boundary(session, sessions[index - 1])
        )

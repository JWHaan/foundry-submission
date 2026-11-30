"""Scripted direct broker observations with no execution or network capability."""

from collections.abc import Callable, Sequence
from datetime import date

from foundry.broker.reconcile import BrokerView
from foundry.cloud.execution_contract import PaperAccountContext
from foundry.domain.order import BrokerOrderResult, BrokerPosition


class FakeBrokerReader:
    def __init__(
        self,
        snapshots: Sequence[BrokerView],
        *,
        expected_account: PaperAccountContext,
        source: Callable[[], BrokerView] | None = None,
    ) -> None:
        if not snapshots:
            raise ValueError("at least one broker snapshot is required")
        self.snapshots = tuple(snapshots)
        self.expected_account = expected_account
        self.source = source
        self.index = 0
        self.calls: list[str] = []

    def advance(self) -> None:
        if self.index + 1 >= len(self.snapshots):
            raise IndexError("broker script exhausted")
        self.index += 1

    def _view(self) -> BrokerView:
        return self.source() if self.source is not None else self.snapshots[self.index]

    def account(self) -> PaperAccountContext:
        self.calls.append("account")
        return self._view().account

    def _checked(self) -> BrokerView:
        if self.account() != self.expected_account:
            raise ValueError("unexpected broker account")
        view = self._view()
        if view.account != self.expected_account:
            raise ValueError("broker account changed during read")
        return view

    def positions(self) -> tuple[BrokerPosition, ...]:
        view = self._checked()
        self.calls.append("positions")
        return view.positions

    def orders(self, session: date) -> tuple[BrokerOrderResult, ...]:
        if type(session) is not date:
            raise TypeError("orders requires a session date")
        view = self._checked()
        self.calls.append(f"orders:{session}")
        return view.orders

    def cash(self) -> float:
        view = self._checked()
        self.calls.append("cash")
        return view.cash

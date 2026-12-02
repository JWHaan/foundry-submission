"""Account-bound SQLite execution ledger: broker facts, never agent claims."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from foundry.artifacts.records import ApprovedList, BlockReason
from foundry.cloud.execution_contract import PaperAccountContext
from foundry.core.enums import BrokerOrderStatus, OrderSide
from foundry.core.errors import PersistenceError
from foundry.core.ids import canonical_json, content_hash
from foundry.core.money import (
    NOTIONAL_TOLERANCE_DECIMAL,
    QUANTITY_TOLERANCE_DECIMAL,
    canonical_decimal_text,
    exact_decimal,
    quantized_decimal_text,
)
from foundry.domain.order import (
    BrokerOrderResult,
    BrokerPosition,
    OrderIntent,
    PaperOrder,
)

EVENT_APPROVALS = "approvals"
EVENT_BLOCKS = "blocks"
EVENT_CONFIRMATIONS = "confirmations"
EVENT_CANCELS = "cancels"
#: Broker fees, which paper order rows do not report: inferred from the cash delta at S8.
EVENT_FEES = "fees"
#: Non-trade cash adjustments (short borrow fees, financing, interest): inferred from
#: the cash delta on a day with no new fill. One event per ET date.
EVENT_FINANCING = "financing"

_SCHEMA_VERSION = "2"
#: Broker-visible cash/notional comparisons may differ by recomputed fractional cents,
#: never by binary representation. The tolerance itself is an exact Decimal.
_NOTIONAL_TOLERANCE = NOTIONAL_TOLERANCE_DECIMAL

_SCHEMA = """
CREATE TABLE IF NOT EXISTS ledger_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS intents (
    intent_id TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    run_id TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS approvals (
    intent_id TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    run_id TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS submissions (
    intent_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    claimed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS broker_orders (
    observation_id INTEGER PRIMARY KEY AUTOINCREMENT,
    intent_id TEXT NOT NULL,
    broker_order_id TEXT,
    payload TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    observed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS broker_orders_by_id ON broker_orders(broker_order_id);
CREATE INDEX IF NOT EXISTS broker_orders_by_intent ON broker_orders(intent_id);
CREATE TABLE IF NOT EXISTS fills (
    fill_id INTEGER PRIMARY KEY AUTOINCREMENT,
    broker_order_id TEXT NOT NULL,
    intent_id TEXT NOT NULL,
    cumulative_quantity TEXT NOT NULL,
    cumulative_notional TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    sha256 TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS fills_by_order ON fills(broker_order_id);
CREATE TABLE IF NOT EXISTS positions_snapshot (
    snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT,
    is_baseline INTEGER NOT NULL CHECK (is_baseline IN (0, 1)),
    positions TEXT NOT NULL,
    cash TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    run_id TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS positions_one_baseline
    ON positions_snapshot(is_baseline) WHERE is_baseline = 1;
CREATE TABLE IF NOT EXISTS nav_daily (
    session TEXT PRIMARY KEY,
    nav TEXT NOT NULL,
    observed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ledger_events (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    intent_id TEXT,
    payload TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    occurred_at TEXT NOT NULL
);
"""


class LedgerConflictError(ValueError):
    """An append-only key was reused with different content."""


def _name(value: object, name: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{name} must be a nonblank, unpadded string")
    if any(not char.isprintable() for char in value):
        raise ValueError(f"{name} contains control characters")
    return value


def _finite(value: object, name: str) -> float:
    """Validate a legacy order-model number without changing its public float type."""

    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"{name} must be a finite number")
    try:
        exact_decimal(value, name)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be finite") from exc
    return float(value) + 0.0


def _decimal_value(value: object, name: str) -> Decimal:
    try:
        return exact_decimal(value, name)
    except TypeError as exc:
        raise ValueError(f"{name} must be a finite decimal number") from exc


#: Event IDs join broker order ids with ``+``/``@``/``:``; an id containing one
#: could collide with a different id set — reject the characters at the model edge.
_EVENT_ID_DELIMITERS = "+@:"


def _order_id(value: object, name: str) -> str:
    order_id = _name(value, name)
    if any(char in order_id for char in _EVENT_ID_DELIMITERS):
        raise ValueError(f"{name} contains an event-id delimiter")
    return order_id


def _aware(value: object, name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be a timezone-aware datetime")
    return value


def _to_text(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def _from_text(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _encode(payload: Any) -> str:
    try:
        json.dumps(payload, allow_nan=False)
        return canonical_json(payload)
    except (TypeError, ValueError) as exc:
        raise ValueError("payload must be JSON-serialisable") from exc


@dataclass(frozen=True, slots=True)
class Submission:
    intent_id: str
    run_id: str
    claimed_at: datetime

    def __post_init__(self) -> None:
        _name(self.intent_id, "intent_id")
        _name(self.run_id, "run_id")
        _aware(self.claimed_at, "claimed_at")


@dataclass(frozen=True, slots=True)
class FillRecord:
    broker_order_id: str
    intent_id: str
    cumulative_quantity: Decimal
    cumulative_notional: Decimal
    observed_at: datetime

    def __post_init__(self) -> None:
        _name(self.broker_order_id, "broker_order_id")
        _name(self.intent_id, "intent_id")
        quantity = _decimal_value(self.cumulative_quantity, "cumulative_quantity")
        notional = _decimal_value(self.cumulative_notional, "cumulative_notional")
        if quantity <= 0 or notional <= 0:
            raise ValueError("cumulative fill quantity and notional must be positive")
        _aware(self.observed_at, "observed_at")
        object.__setattr__(self, "cumulative_quantity", quantity)
        object.__setattr__(self, "cumulative_notional", notional)


@dataclass(frozen=True, slots=True)
class FeeCover:
    """The cumulative fill one fee event is attributed to for a single order.

    Paper order rows report only cumulative fill state, so the durable identity of
    "which fill this fee paid" is the cumulative watermark observed when the fee
    was inferred: ``(cumulative_quantity, cumulative_notional)``. A further fee on
    the same order must cover a strictly larger watermark — recording the same fee
    twice hits the same ``event_id`` and is a no-op, while a different fee covering
    fill already paid for is a conflict, never a silent double charge.
    """

    broker_order_id: str
    cumulative_quantity: Decimal
    cumulative_notional: Decimal

    def __post_init__(self) -> None:
        _name(self.broker_order_id, "broker_order_id")
        quantity = _decimal_value(self.cumulative_quantity, "cumulative_quantity")
        notional = _decimal_value(self.cumulative_notional, "cumulative_notional")
        if quantity <= 0 or notional <= 0:
            raise ValueError("covered fill quantity and notional must be positive")
        object.__setattr__(self, "cumulative_quantity", quantity)
        object.__setattr__(self, "cumulative_notional", notional)


@dataclass(frozen=True, slots=True)
class FeeRecord:
    """Fees charged on one or more fills, recorded once as their own ledger event.

    Moomoo's paper order rows carry no fee field, so S8 infers the amount from the
    broker cash delta (see ``broker.reconcile.infer_fee``) and records it here; the
    ledger then projects cash net of every recorded fee.

    One order may carry several fee events: a marketable limit order filled in
    parts is charged per execution. ``covers`` binds each listed order to the
    cumulative fill the fee paid, so a fee for a later partial fill is a new
    event. A record without ``covers`` predates fill attribution and keeps the
    original one-fee-per-order exclusivity, so older ledgers stay valid.
    """

    broker_order_ids: tuple[str, ...]
    amount: Decimal
    observed_at: datetime
    source: str = "cash_delta"
    covers: tuple[FeeCover, ...] = ()

    def __post_init__(self) -> None:
        ids = tuple(self.broker_order_ids)
        if not ids or len(set(ids)) != len(ids):
            raise ValueError("fee record needs distinct broker order ids")
        for order_id in ids:
            _order_id(order_id, "broker_order_id")
        object.__setattr__(self, "broker_order_ids", tuple(sorted(ids)))
        amount = _decimal_value(self.amount, "fee amount")
        if amount <= 0:
            raise ValueError("fee amount must be positive")
        # Same canonical value the event identity and payload both hash/serialize.
        object.__setattr__(self, "amount", amount)
        _aware(self.observed_at, "observed_at")
        _name(self.source, "source")
        for cover in self.covers:
            if not isinstance(cover, FeeCover):
                raise TypeError("fee covers must be FeeCover records")
        covers = tuple(sorted(self.covers, key=lambda cover: cover.broker_order_id))
        if covers and tuple(cover.broker_order_id for cover in covers) != tuple(sorted(ids)):
            raise ValueError("fee covers must name each broker order id exactly once")
        object.__setattr__(self, "covers", covers)

    @property
    def event_id(self) -> str:
        if not self.covers:
            return "fee:" + "+".join(self.broker_order_ids)
        # Watermarks are broker-recomputed decimal observations; quantising to six
        # decimals before hashing keeps documented sub-micro jitter (342.56 vs
        # 342.56000001) from minting a spurious event — and a spurious second fee
        # charge — while real fill growth at shares/cent precision still yields a
        # distinct identity. The quantisation is explicit Decimal arithmetic.
        return "fee:" + "+".join(
            f"{cover.broker_order_id}@{quantized_decimal_text(cover.cumulative_quantity)}:"
            f"{quantized_decimal_text(cover.cumulative_notional)}"
            for cover in self.covers
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class FinancingRecord:
    """A non-trade cash adjustment the broker booked outside any order.

    Moomoo charges short financing (and may credit interest) straight to cash; no
    order row reports it, so the reconciler infers it from the cash delta on a day
    with no new fill (``broker.reconcile.infer_financing``) and records it here. The
    ledger then projects cash net of every recorded adjustment. ``amount`` is the
    cash the broker took (positive) or credited (negative). One event per ET date:
    a later, different inference on the same date conflicts and stays a break.
    """

    as_of: date
    amount: Decimal
    observed_at: datetime
    short_notional: Decimal
    days: int
    source: str = "cash_delta"

    def __post_init__(self) -> None:
        if type(self.as_of) is not date:
            raise TypeError("financing as_of must be a date")
        amount = _decimal_value(self.amount, "financing amount")
        if amount == 0:
            raise ValueError("financing amount must be non-zero")
        object.__setattr__(self, "amount", amount)
        _aware(self.observed_at, "observed_at")
        notional = _decimal_value(self.short_notional, "short_notional")
        if notional < 0:
            raise ValueError("short_notional must be non-negative")
        object.__setattr__(self, "short_notional", notional)
        if type(self.days) is not int or self.days < 1:
            raise ValueError("financing days must be a positive integer")
        _name(self.source, "source")

    @property
    def event_id(self) -> str:
        return f"financing:{self.as_of.isoformat()}"

    def payload(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of.isoformat(),
            "amount": canonical_decimal_text(self.amount, "financing amount"),
            "short_notional": canonical_decimal_text(self.short_notional, "short_notional"),
            "days": self.days,
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class LedgerView:
    account: PaperAccountContext
    intents: tuple[OrderIntent, ...]
    approved_orders: tuple[PaperOrder, ...]
    submissions: tuple[Submission, ...]
    broker_orders: tuple[BrokerOrderResult, ...]
    fills: tuple[FillRecord, ...]
    positions: tuple[BrokerPosition, ...]
    cash: Decimal
    snapshot_at: datetime
    fees: tuple[FeeRecord, ...] = ()
    financing: tuple[FinancingRecord, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "cash", _decimal_value(self.cash, "ledger cash"))


def _position_payload(position: BrokerPosition) -> dict[str, Any]:
    return {
        "symbol": position.symbol,
        "quantity": position.quantity,
        "market_price": position.market_price,
    }


def snapshot_digest(positions: Sequence[BrokerPosition], cash: object) -> str:
    """Digest the authoritative snapshot facts shared with broker reconciliation."""

    amount = canonical_decimal_text(_decimal_value(cash, "cash"), "cash")
    ordered = sorted(positions, key=lambda position: position.symbol)
    return content_hash({"cash": amount, "positions": [_position_payload(p) for p in ordered]})


def _intent_payload(intent: OrderIntent) -> dict[str, Any]:
    return {
        "intent_id": intent.intent_id,
        "strategy_id": intent.strategy_id,
        "symbol": intent.symbol,
        "side": intent.side.value,
        "target_qty": intent.target_qty,
        "current_qty": intent.current_qty,
        "delta_qty": intent.delta_qty,
        "reference_price": intent.reference_price,
        "decision_timestamp": _to_text(intent.decision_timestamp),
        "planned_execution_date": intent.planned_execution_date.isoformat(),
        "reason": intent.reason,
    }


def _paper_order_payload(order: PaperOrder) -> dict[str, Any]:
    return {
        "intent_id": order.intent_id,
        "strategy_id": order.strategy_id,
        "symbol": order.symbol,
        "side": order.side.value,
        "quantity": order.quantity,
        "reference_price": order.reference_price,
        "order_type": order.order_type,
        "remark": order.remark,
    }


def _broker_order_payload(result: BrokerOrderResult) -> dict[str, Any]:
    return {
        "intent_id": result.intent_id,
        "status": result.status.value,
        "broker_order_id": result.broker_order_id,
        "filled_quantity": result.filled_quantity,
        "average_fill_price": result.average_fill_price,
        "message": result.message,
        "raw_metadata": result.raw_metadata,
        "received_at": _to_text(result.received_at),
    }


def _fill_digest(fill: FillRecord) -> str:
    return content_hash(
        {
            "broker_order_id": fill.broker_order_id,
            "intent_id": fill.intent_id,
            "cumulative_quantity": canonical_decimal_text(
                fill.cumulative_quantity, "cumulative_quantity"
            ),
            "cumulative_notional": canonical_decimal_text(
                fill.cumulative_notional, "cumulative_notional"
            ),
            "observed_at": _to_text(fill.observed_at),
        }
    )


def _verified_json(raw: str, sha256: str, name: str) -> Any:
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise PersistenceError(f"ledger {name} row holds invalid JSON") from exc
    if content_hash(payload) != sha256:
        raise PersistenceError(f"ledger {name} row failed its content hash")
    return payload


def _intent_from_payload(payload: dict[str, Any]) -> OrderIntent:
    try:
        if type(payload["planned_execution_date"]) is not str:
            raise TypeError("planned execution date must be text")
        return OrderIntent(
            intent_id=payload["intent_id"],
            strategy_id=payload["strategy_id"],
            symbol=payload["symbol"],
            side=OrderSide(payload["side"]),
            target_qty=payload["target_qty"],
            current_qty=payload["current_qty"],
            delta_qty=payload["delta_qty"],
            reference_price=payload["reference_price"],
            decision_timestamp=datetime.fromisoformat(payload["decision_timestamp"]),
            planned_execution_date=date.fromisoformat(payload["planned_execution_date"]),
            reason=payload["reason"],
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise PersistenceError("ledger intent row is invalid") from exc


def _paper_order_from_payload(payload: dict[str, Any]) -> PaperOrder:
    try:
        return PaperOrder(
            intent_id=payload["intent_id"],
            strategy_id=payload["strategy_id"],
            symbol=payload["symbol"],
            side=OrderSide(payload["side"]),
            quantity=payload["quantity"],
            reference_price=payload["reference_price"],
            order_type=payload["order_type"],
            remark=payload["remark"],
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise PersistenceError("ledger approval row is invalid") from exc


def _broker_order_from_payload(payload: dict[str, Any]) -> BrokerOrderResult:
    try:
        raw_metadata = payload.get("raw_metadata", {})
        if not isinstance(raw_metadata, dict):
            raise TypeError("raw metadata must be an object")
        return BrokerOrderResult(
            intent_id=payload["intent_id"],
            status=BrokerOrderStatus(payload["status"]),
            broker_order_id=payload.get("broker_order_id"),
            filled_quantity=payload.get("filled_quantity"),
            average_fill_price=payload.get("average_fill_price"),
            message=payload.get("message", ""),
            raw_metadata=raw_metadata,
            received_at=datetime.fromisoformat(payload["received_at"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise PersistenceError("ledger broker-order row is invalid") from exc


def _table_exists(db: sqlite3.Connection, name: str) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
        ).fetchone()
        is not None
    )


def _stored_schema_version(db: sqlite3.Connection) -> str | None:
    if not _table_exists(db, "ledger_meta"):
        return None
    row = db.execute("SELECT value FROM ledger_meta WHERE key = 'schema_version'").fetchone()
    return row[0] if row is not None else None


def _decode_positions(raw: str) -> tuple[BrokerPosition, ...]:
    try:
        loaded = json.loads(raw)
        if not isinstance(loaded, list):
            raise TypeError("positions must be a list")
        return tuple(
            BrokerPosition(
                symbol=item["symbol"],
                quantity=item["quantity"],
                market_price=item["market_price"],
            )
            for item in loaded
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise PersistenceError("ledger positions payload is invalid") from exc


def _migrate_v1_fills(db: sqlite3.Connection) -> None:
    rows = db.execute(
        "SELECT fill_id, broker_order_id, intent_id, cumulative_quantity, cumulative_notional, "
        "observed_at FROM fills ORDER BY fill_id"
    ).fetchall()
    db.execute("ALTER TABLE fills RENAME TO fills_v1")
    db.execute(
        "CREATE TABLE fills ("
        "fill_id INTEGER PRIMARY KEY AUTOINCREMENT, broker_order_id TEXT NOT NULL, "
        "intent_id TEXT NOT NULL, cumulative_quantity TEXT NOT NULL, "
        "cumulative_notional TEXT NOT NULL, observed_at TEXT NOT NULL, sha256 TEXT NOT NULL)"
    )
    for row in rows:
        try:
            fill = FillRecord(
                broker_order_id=row["broker_order_id"],
                intent_id=row["intent_id"],
                cumulative_quantity=row["cumulative_quantity"],
                cumulative_notional=row["cumulative_notional"],
                observed_at=_from_text(row["observed_at"]),
            )
            quantity = canonical_decimal_text(fill.cumulative_quantity, "cumulative_quantity")
            notional = canonical_decimal_text(fill.cumulative_notional, "cumulative_notional")
        except (TypeError, ValueError) as exc:
            raise PersistenceError("ledger v1 fill rows cannot be migrated exactly") from exc
        db.execute(
            "INSERT INTO fills (fill_id, broker_order_id, intent_id, cumulative_quantity, "
            "cumulative_notional, observed_at, sha256) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                row["fill_id"],
                row["broker_order_id"],
                row["intent_id"],
                quantity,
                notional,
                row["observed_at"],
                _fill_digest(fill),
            ),
        )
    db.execute("DROP TABLE fills_v1")
    db.execute("CREATE INDEX IF NOT EXISTS fills_by_order ON fills(broker_order_id)")


def _migrate_v1_positions(db: sqlite3.Connection) -> None:
    rows = db.execute(
        "SELECT snapshot_id, is_baseline, positions, cash, observed_at, run_id "
        "FROM positions_snapshot ORDER BY snapshot_id"
    ).fetchall()
    db.execute("ALTER TABLE positions_snapshot RENAME TO positions_snapshot_v1")
    db.execute(
        "CREATE TABLE positions_snapshot ("
        "snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "is_baseline INTEGER NOT NULL CHECK (is_baseline IN (0, 1)), positions TEXT NOT NULL, "
        "cash TEXT NOT NULL, sha256 TEXT NOT NULL, observed_at TEXT NOT NULL, run_id TEXT NOT NULL)"
    )
    for row in rows:
        positions = _decode_positions(row["positions"])
        cash = canonical_decimal_text(row["cash"], "cash")
        db.execute(
            "INSERT INTO positions_snapshot "
            "(snapshot_id, is_baseline, positions, cash, sha256, observed_at, run_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                row["snapshot_id"],
                row["is_baseline"],
                row["positions"],
                cash,
                snapshot_digest(positions, cash),
                row["observed_at"],
                row["run_id"],
            ),
        )
    db.execute("DROP TABLE positions_snapshot_v1")
    db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS positions_one_baseline "
        "ON positions_snapshot(is_baseline) WHERE is_baseline = 1"
    )


def _migrate_v1_navs(db: sqlite3.Connection) -> None:
    rows = db.execute("SELECT session, nav, observed_at FROM nav_daily ORDER BY session").fetchall()
    db.execute("ALTER TABLE nav_daily RENAME TO nav_daily_v1")
    db.execute(
        "CREATE TABLE nav_daily ("
        "session TEXT PRIMARY KEY, nav TEXT NOT NULL, observed_at TEXT NOT NULL)"
    )
    for row in rows:
        db.execute(
            "INSERT INTO nav_daily (session, nav, observed_at) VALUES (?, ?, ?)",
            (row["session"], canonical_decimal_text(row["nav"], "nav"), row["observed_at"]),
        )
    db.execute("DROP TABLE nav_daily_v1")


def _migrate_v1_precision(db: sqlite3.Connection) -> None:
    if _table_exists(db, "fills"):
        _migrate_v1_fills(db)
    if _table_exists(db, "positions_snapshot"):
        _migrate_v1_positions(db)
    if _table_exists(db, "nav_daily"):
        _migrate_v1_navs(db)
    db.execute("UPDATE ledger_meta SET value = ? WHERE key = 'schema_version'", (_SCHEMA_VERSION,))


class LedgerStore:
    """One SQLite file per verified paper account; writes are append-only and atomic."""

    def __init__(self, path: str | Path, *, account: PaperAccountContext) -> None:
        if not isinstance(account, PaperAccountContext):
            raise TypeError("ledger requires a PaperAccountContext")
        self._account = account
        self._path = Path(path)
        if not self._path.is_absolute() or self._path.name == ":memory:":
            raise ValueError("ledger requires an absolute, persistent SQLite file path")
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._connection() as db:
            version = _stored_schema_version(db)
            if version == "1":
                db.execute("BEGIN IMMEDIATE")
                try:
                    _migrate_v1_precision(db)
                except BaseException:
                    if db.in_transaction:
                        db.execute("ROLLBACK")
                    raise
                else:
                    db.execute("COMMIT")
            elif version not in (None, _SCHEMA_VERSION):
                raise PersistenceError(f"unsupported ledger schema version {version!r}")
            db.executescript(_SCHEMA)
        with self._write() as db:
            expected = {
                "schema_version": _SCHEMA_VERSION,
                "acc_id": self._account.acc_id,
                "market": str(self._account.market),
            }
            rows = {
                row["key"]: row["value"] for row in db.execute("SELECT key, value FROM ledger_meta")
            }
            if not rows:
                db.executemany(
                    "INSERT INTO ledger_meta (key, value) VALUES (?, ?)", expected.items()
                )
            elif (
                rows.get("acc_id") != expected["acc_id"] or rows.get("market") != expected["market"]
            ):
                raise ValueError("ledger is bound to a different paper account")
            elif rows != expected:
                raise PersistenceError("ledger metadata is missing or invalid")

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self._path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            # WAL lets a reader (EOD sweep, health monitor) coexist with an active
            # cycle write; the 10s busy timeout rides on the connect call above.
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("PRAGMA synchronous = FULL")
            yield db
        except sqlite3.Error as exc:
            raise PersistenceError(f"ledger store failed: {exc}") from exc
        finally:
            db.close()

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise
            else:
                db.execute("COMMIT")

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        with self._connection() as db:
            db.execute("BEGIN")
            try:
                yield db
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise
            else:
                db.execute("COMMIT")

    @staticmethod
    def _require_intent(db: sqlite3.Connection, intent_id: str) -> None:
        if db.execute("SELECT 1 FROM intents WHERE intent_id = ?", (intent_id,)).fetchone() is None:
            raise ValueError(f"intent {intent_id!r} is not recorded")

    def _approved_order(self, db: sqlite3.Connection, intent_id: str) -> PaperOrder:
        self._require_intent(db, intent_id)
        row = db.execute(
            "SELECT payload, sha256 FROM approvals WHERE intent_id = ?", (intent_id,)
        ).fetchone()
        if row is None:
            raise ValueError(f"intent {intent_id!r} has no recorded approval")
        payload = _verified_json(row["payload"], row["sha256"], "approval")
        if not isinstance(payload, dict) or not isinstance(payload.get("order"), dict):
            raise PersistenceError("ledger approval row is invalid")
        return _paper_order_from_payload(payload["order"])

    @staticmethod
    def _require_submission(db: sqlite3.Connection, intent_id: str) -> None:
        row = db.execute("SELECT 1 FROM submissions WHERE intent_id = ?", (intent_id,)).fetchone()
        if row is None:
            raise ValueError(f"intent {intent_id!r} has no recorded submission")

    @staticmethod
    def _check_broker_mapping(db: sqlite3.Connection, broker_order_id: str, intent_id: str) -> None:
        for table in ("broker_orders", "fills"):
            row = db.execute(
                f"SELECT 1 FROM {table} WHERE broker_order_id = ? AND intent_id <> ? LIMIT 1",
                (broker_order_id, intent_id),
            ).fetchone()
            if row is not None:
                raise LedgerConflictError("broker order ID already maps to another intent")
            other = db.execute(
                f"SELECT 1 FROM {table} WHERE intent_id = ? AND broker_order_id <> ? LIMIT 1",
                (intent_id, broker_order_id),
            ).fetchone()
            if other is not None:
                raise LedgerConflictError("intent already maps to another broker order ID")

    def record_intent(self, intent: OrderIntent, *, run_id: str) -> None:
        if not isinstance(intent, OrderIntent):
            raise TypeError("record_intent requires an OrderIntent")
        run = _name(run_id, "run_id")
        _name(intent.intent_id, "intent_id")
        for field in ("target_qty", "current_qty", "delta_qty", "reference_price"):
            _finite(getattr(intent, field), field)
        if type(intent.planned_execution_date) is not date:
            raise ValueError("planned execution date must be a date")
        payload = _intent_payload(intent)
        sha256 = content_hash(payload)
        text = _encode(payload)
        with self._write() as db:
            row = db.execute(
                "SELECT payload, sha256, run_id FROM intents WHERE intent_id = ?",
                (intent.intent_id,),
            ).fetchone()
            if row is not None:
                if row["sha256"] != sha256 or row["run_id"] != run:
                    raise LedgerConflictError(
                        f"intent {intent.intent_id!r} already exists with different content or run"
                    )
                return
            db.execute(
                "INSERT INTO intents (intent_id, payload, sha256, run_id, recorded_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (intent.intent_id, text, sha256, run, _to_text(datetime.now(UTC))),
            )

    def record_approval(self, approved: ApprovedList, *, run_id: str, now: datetime) -> None:
        if not isinstance(approved, ApprovedList):
            raise TypeError("record_approval requires an ApprovedList")
        run = _name(run_id, "run_id")
        timestamp = _to_text(_aware(now, "now"))
        with self._write() as db:
            for item in approved.orders:
                order = item.order
                _name(order.intent_id, "intent_id")
                _name(order.symbol, "symbol")
                _finite(order.quantity, "quantity")
                _finite(order.reference_price, "reference_price")
                planned = _finite(item.planned_qty, "planned_qty")
                verdict = _name(item.auditor_verdict, "auditor_verdict")
                if item.engine.intent_id != order.intent_id:
                    raise ValueError("risk decision does not belong to the approved intent")
                if order.remark != order.intent_id:
                    raise ValueError("approved order remark must equal the intent ID")
                self._require_intent(db, order.intent_id)
                intent_row = db.execute(
                    "SELECT payload, sha256, run_id FROM intents WHERE intent_id = ?",
                    (order.intent_id,),
                ).fetchone()
                intent = _intent_from_payload(
                    _verified_json(intent_row["payload"], intent_row["sha256"], "intent")
                )
                if (
                    intent_row["run_id"] != run
                    or order.strategy_id != intent.strategy_id
                    or order.symbol != intent.symbol
                    or order.side is not intent.side
                    or order.reference_price != intent.reference_price
                    or order.order_type != "NORMAL"
                    or not 0 < order.quantity <= intent.quantity
                    or planned != intent.quantity
                    or item.engine.allowed is not True
                ):
                    raise ValueError("approval exceeds or contradicts its recorded intent")
                payload = {
                    "order": _paper_order_payload(order),
                    "planned_qty": planned,
                    "auditor_verdict": verdict,
                    "engine_allowed": bool(item.engine.allowed),
                    "engine_blocked_reason": item.engine.blocked_reason,
                }
                sha256 = content_hash(payload)
                row = db.execute(
                    "SELECT sha256 FROM approvals WHERE intent_id = ?", (order.intent_id,)
                ).fetchone()
                if row is not None:
                    if row["sha256"] != sha256:
                        raise LedgerConflictError(
                            f"approval for {order.intent_id!r} already exists "
                            "with different content"
                        )
                else:
                    db.execute(
                        "INSERT INTO approvals (intent_id, payload, sha256, run_id, recorded_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (order.intent_id, _encode(payload), sha256, run, timestamp),
                    )
                self._append_event(
                    db,
                    event_id=f"approval:{order.intent_id}",
                    kind=EVENT_APPROVALS,
                    intent_id=order.intent_id,
                    payload=payload,
                    occurred_at=now,
                    same_payload_is_duplicate=True,
                )
            for blocked in approved.blocked:
                _name(blocked.intent_id, "intent_id")
                _name(blocked.symbol, "symbol")
                planned = _finite(blocked.planned_qty, "planned_qty")
                reason = BlockReason(blocked.reason)
                self._require_intent(db, blocked.intent_id)
                payload = {
                    "intent_id": blocked.intent_id,
                    "symbol": blocked.symbol,
                    "planned_qty": planned,
                    "reason": reason.value,
                    "detail": blocked.detail,
                }
                sha256 = content_hash(payload)
                self._append_event(
                    db,
                    event_id=f"block:{blocked.intent_id}:{sha256[:16]}",
                    kind=EVENT_BLOCKS,
                    intent_id=blocked.intent_id,
                    payload=payload,
                    occurred_at=now,
                    same_payload_is_duplicate=True,
                )

    def record_submission(self, intent_id: str, *, run_id: str, claimed_at: datetime) -> None:
        identifier = _name(intent_id, "intent_id")
        run = _name(run_id, "run_id")
        claimed = _to_text(_aware(claimed_at, "claimed_at"))
        with self._write() as db:
            self._approved_order(db, identifier)
            approved_run = db.execute(
                "SELECT run_id FROM approvals WHERE intent_id = ?", (identifier,)
            ).fetchone()[0]
            if approved_run != run:
                raise LedgerConflictError("submission run differs from its approval")
            row = db.execute(
                "SELECT run_id, claimed_at FROM submissions WHERE intent_id = ?", (identifier,)
            ).fetchone()
            if row is not None:
                if row["run_id"] == run and row["claimed_at"] == claimed:
                    return
                raise LedgerConflictError(
                    f"submission for {identifier!r} already exists with a different claim"
                )
            db.execute(
                "INSERT INTO submissions (intent_id, run_id, claimed_at) VALUES (?, ?, ?)",
                (identifier, run, claimed),
            )

    def record_broker_order(self, result: BrokerOrderResult, *, observed_at: datetime) -> None:
        if not isinstance(result, BrokerOrderResult):
            raise TypeError("record_broker_order requires a BrokerOrderResult")
        observed = _to_text(_aware(observed_at, "observed_at"))
        _name(result.intent_id, "intent_id")
        broker_order_id = result.broker_order_id
        if broker_order_id is not None:
            _name(broker_order_id, "broker_order_id")
        payload = _broker_order_payload(result)
        text = _encode(payload)
        sha256 = content_hash({"payload": payload, "observed_at": observed})
        with self._write() as db:
            self._approved_order(db, result.intent_id)
            self._require_submission(db, result.intent_id)
            if broker_order_id is not None:
                self._check_broker_mapping(db, broker_order_id, result.intent_id)
            row = db.execute(
                "SELECT sha256 FROM broker_orders WHERE intent_id = ? AND broker_order_id IS ? "
                "AND observed_at = ?",
                (result.intent_id, broker_order_id, observed),
            ).fetchone()
            if row is not None:
                if row["sha256"] == sha256:
                    return
                raise LedgerConflictError("broker observation at the same time conflicts")
            db.execute(
                "INSERT INTO broker_orders "
                "(intent_id, broker_order_id, payload, sha256, observed_at) VALUES (?, ?, ?, ?, ?)",
                (result.intent_id, broker_order_id, text, sha256, observed),
            )

    def record_fill(self, fill: FillRecord) -> None:
        if not isinstance(fill, FillRecord):
            raise TypeError("record_fill requires a FillRecord")
        with self._write() as db:
            order = self._approved_order(db, fill.intent_id)
            self._require_submission(db, fill.intent_id)
            self._check_broker_mapping(db, fill.broker_order_id, fill.intent_id)
            if (
                db.execute(
                    "SELECT 1 FROM broker_orders WHERE intent_id = ? AND broker_order_id = ?",
                    (fill.intent_id, fill.broker_order_id),
                ).fetchone()
                is None
            ):
                raise ValueError("fill requires a directly observed broker order")
            approved_quantity = _decimal_value(order.quantity, "approved quantity")
            if fill.cumulative_quantity > approved_quantity + QUANTITY_TOLERANCE_DECIMAL:
                raise ValueError("fill quantity exceeds the approved order quantity")
            latest = db.execute(
                "SELECT cumulative_quantity, cumulative_notional FROM fills "
                "WHERE broker_order_id = ? ORDER BY fill_id DESC LIMIT 1",
                (fill.broker_order_id,),
            ).fetchone()
            if latest is not None:
                quantity = _decimal_value(latest["cumulative_quantity"], "cumulative_quantity")
                notional = _decimal_value(latest["cumulative_notional"], "cumulative_notional")
                if quantity - fill.cumulative_quantity > QUANTITY_TOLERANCE_DECIMAL:
                    raise LedgerConflictError("cumulative fill quantity cannot decrease")
                if abs(fill.cumulative_quantity - quantity) <= QUANTITY_TOLERANCE_DECIMAL:
                    if abs(fill.cumulative_notional - notional) <= _NOTIONAL_TOLERANCE:
                        return
                    raise LedgerConflictError(
                        "same filled quantity with a different price conflicts"
                    )
                if notional - fill.cumulative_notional > _NOTIONAL_TOLERANCE:
                    raise LedgerConflictError("cumulative fill notional cannot decrease")
            db.execute(
                "INSERT INTO fills (broker_order_id, intent_id, cumulative_quantity, "
                "cumulative_notional, observed_at, sha256) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    fill.broker_order_id,
                    fill.intent_id,
                    canonical_decimal_text(fill.cumulative_quantity, "cumulative_quantity"),
                    canonical_decimal_text(fill.cumulative_notional, "cumulative_notional"),
                    _to_text(fill.observed_at),
                    _fill_digest(fill),
                ),
            )

    def record_snapshot(
        self,
        *,
        positions: tuple[BrokerPosition, ...],
        cash: object,
        observed_at: datetime,
        run_id: str,
    ) -> str:
        seen: set[str] = set()
        for position in positions:
            if not isinstance(position, BrokerPosition):
                raise TypeError("snapshot positions must be BrokerPosition values")
            _name(position.symbol, "symbol")
            if position.symbol in seen:
                raise ValueError("snapshot positions must have unique symbols")
            seen.add(position.symbol)
        amount = canonical_decimal_text(_decimal_value(cash, "cash"), "cash")
        observed = _to_text(_aware(observed_at, "observed_at"))
        run = _name(run_id, "run_id")
        digest = snapshot_digest(positions, amount)
        ordered = sorted(positions, key=lambda position: position.symbol)
        text = _encode([_position_payload(position) for position in ordered])
        with self._write() as db:
            existing = db.execute(
                "SELECT sha256 FROM positions_snapshot WHERE run_id = ? AND observed_at = ?",
                (run, observed),
            ).fetchone()
            if existing is not None:
                if existing["sha256"] != digest:
                    raise LedgerConflictError("snapshot at the same time conflicts")
                return digest
            baseline = db.execute(
                "SELECT 1 FROM positions_snapshot WHERE is_baseline = 1"
            ).fetchone()
            is_baseline = baseline is None
            if is_baseline:
                for table in ("submissions", "broker_orders", "fills"):
                    if db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is not None:
                        raise LedgerConflictError(
                            "baseline snapshot must be recorded before any broker activity"
                        )
            db.execute(
                "INSERT INTO positions_snapshot "
                "(is_baseline, positions, cash, sha256, observed_at, run_id) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (1 if is_baseline else 0, text, amount, digest, observed, run),
            )
        return digest

    def record_nav(self, *, session: date, nav: object, observed_at: datetime) -> None:
        if type(session) is not date:
            raise ValueError("nav session must be a date")
        amount = canonical_decimal_text(_decimal_value(nav, "nav"), "nav")
        if _decimal_value(amount, "nav") < 0:
            raise ValueError("nav must be non-negative")
        observed = _to_text(_aware(observed_at, "observed_at"))
        with self._write() as db:
            row = db.execute(
                "SELECT nav FROM nav_daily WHERE session = ?", (session.isoformat(),)
            ).fetchone()
            if row is not None:
                if row["nav"] == amount:
                    return
                raise LedgerConflictError(f"nav for {session.isoformat()} is already recorded")
            db.execute(
                "INSERT INTO nav_daily (session, nav, observed_at) VALUES (?, ?, ?)",
                (session.isoformat(), amount, observed),
            )

    def navs(self) -> tuple[tuple[date, Decimal], ...]:
        """Recorded daily NAV rows, oldest first."""

        with self._read() as db:
            rows = db.execute("SELECT session, nav FROM nav_daily ORDER BY session").fetchall()
        return tuple(
            (date.fromisoformat(r["session"]), _decimal_value(r["nav"], "nav")) for r in rows
        )

    def record_fee(self, fee: FeeRecord, *, intent_ids: tuple[str, ...]) -> None:
        """Append one fee event; the same fee recorded twice is a no-op.

        Fees are durable per covered fill, not per order: a marketable limit order
        filled in parts may be charged a fee per execution, so a second fee on one
        order is accepted when ``covers`` shows fill growth past every watermark a
        prior event already paid for. Re-covering the same fill under a different
        event, a fee that does not grow the watermark, and a cover-less fee on an
        already-charged order all conflict — nothing is silently double-counted.
        """

        if not isinstance(fee, FeeRecord):
            raise TypeError("record_fee requires a FeeRecord")
        payload: dict[str, Any] = {
            "broker_order_ids": list(fee.broker_order_ids),
            "intent_ids": sorted(intent_ids),
            "amount": canonical_decimal_text(fee.amount, "fee amount"),
            "source": fee.source,
        }
        if fee.covers:
            payload["covers"] = [
                {
                    "broker_order_id": cover.broker_order_id,
                    "cumulative_quantity": canonical_decimal_text(
                        cover.cumulative_quantity, "cumulative_quantity"
                    ),
                    "cumulative_notional": canonical_decimal_text(
                        cover.cumulative_notional, "cumulative_notional"
                    ),
                }
                for cover in fee.covers
            ]
        with self._write() as db:
            if (
                db.execute("SELECT 1 FROM positions_snapshot WHERE is_baseline = 1").fetchone()
                is None
            ):
                raise PersistenceError("ledger has no baseline snapshot")
            existing = [
                self._fee_from_event(self._event_row(row))
                for row in db.execute(
                    "SELECT event_id, kind, intent_id, payload, sha256, occurred_at "
                    "FROM ledger_events WHERE kind = ?",
                    (EVENT_FEES,),
                ).fetchall()
            ]
            if fee.event_id not in {event.event_id for event in existing}:
                covered: dict[str, list[FeeCover]] = {}
                charged: set[str] = set()
                for event in existing:
                    charged.update(event.broker_order_ids)
                    for cover in event.covers:
                        covered.setdefault(cover.broker_order_id, []).append(cover)
                if fee.covers:
                    for cover in fee.covers:
                        for prior in covered.get(cover.broker_order_id, ()):
                            if (
                                cover.cumulative_quantity <= prior.cumulative_quantity
                                or cover.cumulative_notional <= prior.cumulative_notional
                            ):
                                raise LedgerConflictError(
                                    f"fee for {cover.broker_order_id} covers no fill "
                                    "beyond a recorded one"
                                )
                else:
                    overlap = charged & set(fee.broker_order_ids)
                    if overlap:
                        raise LedgerConflictError(
                            f"orders {sorted(overlap)} already carry a recorded fee"
                        )
            self._append_event(
                db,
                event_id=fee.event_id,
                kind=EVENT_FEES,
                intent_id=intent_ids[0] if len(intent_ids) == 1 else None,
                payload=payload,
                occurred_at=fee.observed_at,
            )

    def record_financing(self, financing: FinancingRecord) -> None:
        """Append one non-trade cash adjustment; the same adjustment again is a no-op.

        One event per ET date. A different amount for a date already recorded raises
        ``LedgerConflictError`` and the caller keeps the cash break (fail closed).
        """

        if not isinstance(financing, FinancingRecord):
            raise TypeError("record_financing requires a FinancingRecord")
        with self._write() as db:
            if (
                db.execute("SELECT 1 FROM positions_snapshot WHERE is_baseline = 1").fetchone()
                is None
            ):
                raise PersistenceError("ledger has no baseline snapshot")
            self._append_event(
                db,
                event_id=financing.event_id,
                kind=EVENT_FINANCING,
                intent_id=None,
                payload=financing.payload(),
                occurred_at=financing.observed_at,
                same_payload_is_duplicate=True,
            )

    def record_event(
        self,
        *,
        event_id: str,
        kind: str,
        intent_id: str | None,
        payload: dict[str, Any],
        occurred_at: datetime,
    ) -> None:
        identifier = _name(event_id, "event_id")
        event_kind = _name(kind, "kind")
        if intent_id is not None:
            _name(intent_id, "intent_id")
        if not isinstance(payload, dict):
            raise ValueError("event payload must be an object")
        occurred = _aware(occurred_at, "occurred_at")
        with self._write() as db:
            self._append_event(
                db,
                event_id=identifier,
                kind=event_kind,
                intent_id=intent_id,
                payload=payload,
                occurred_at=occurred,
            )

    @staticmethod
    def _append_event(
        db: sqlite3.Connection,
        *,
        event_id: str,
        kind: str,
        intent_id: str | None,
        payload: dict[str, Any],
        occurred_at: datetime,
        same_payload_is_duplicate: bool = False,
    ) -> None:
        occurred = _to_text(occurred_at)
        text = _encode(payload)
        sha256 = content_hash(
            {
                "event_id": event_id,
                "kind": kind,
                "intent_id": intent_id,
                "payload": payload,
                "occurred_at": occurred,
            }
        )
        row = db.execute(
            "SELECT kind, intent_id, payload, sha256, occurred_at FROM ledger_events "
            "WHERE event_id = ?",
            (event_id,),
        ).fetchone()
        if row is not None:
            if row["sha256"] == sha256:
                return
            if (
                same_payload_is_duplicate
                and row["kind"] == kind
                and row["intent_id"] == intent_id
                and row["payload"] == text
            ):
                return
            raise LedgerConflictError(f"event {event_id!r} already exists with different content")
        db.execute(
            "INSERT INTO ledger_events (event_id, kind, intent_id, payload, sha256, occurred_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (event_id, kind, intent_id, text, sha256, occurred),
        )

    @property
    def account(self) -> PaperAccountContext:
        return self._account

    @property
    def has_baseline(self) -> bool:
        with self._read() as db:
            return (
                db.execute("SELECT 1 FROM positions_snapshot WHERE is_baseline = 1").fetchone()
                is not None
            )

    def view(self) -> LedgerView:
        with self._read() as db:
            intents = tuple(
                _intent_from_payload(self._verified_row_payload(row, "intent", "intent_id"))
                for row in db.execute(
                    "SELECT intent_id, payload, sha256 FROM intents ORDER BY rowid"
                )
            )
            approved_orders = []
            for row in db.execute(
                "SELECT intent_id, payload, sha256 FROM approvals ORDER BY rowid"
            ):
                payload = _verified_json(row["payload"], row["sha256"], "approval")
                order = payload.get("order") if isinstance(payload, dict) else None
                if not isinstance(order, dict) or order.get("intent_id") != row["intent_id"]:
                    raise PersistenceError("ledger approval row does not match its identifier")
                approved_orders.append(_paper_order_from_payload(order))
            submissions = tuple(
                Submission(
                    intent_id=row["intent_id"],
                    run_id=row["run_id"],
                    claimed_at=_from_text(row["claimed_at"]),
                )
                for row in db.execute(
                    "SELECT intent_id, run_id, claimed_at FROM submissions ORDER BY rowid"
                )
            )
            latest: dict[tuple[str, str], tuple[tuple[str, int], BrokerOrderResult]] = {}
            for row in db.execute(
                "SELECT observation_id, intent_id, broker_order_id, payload, sha256, observed_at "
                "FROM broker_orders ORDER BY observation_id"
            ):
                result = self._broker_row(row)
                broker_order_id = row["broker_order_id"]
                key = (
                    ("order", broker_order_id)
                    if broker_order_id is not None
                    else ("intent", row["intent_id"])
                )
                rank = (row["observed_at"], row["observation_id"])
                current = latest.get(key)
                if current is None or rank > current[0]:
                    latest[key] = (rank, result)
            broker_orders = tuple(
                pair[1][1]
                for pair in sorted(
                    latest.items(),
                    key=lambda pair: (
                        pair[1][1].broker_order_id is None,
                        pair[1][1].broker_order_id or "",
                        pair[1][1].intent_id,
                    ),
                )
            )
            fills: dict[str, FillRecord] = {}
            for row in db.execute("SELECT * FROM fills ORDER BY fill_id"):
                fill = self._fill_row(row)
                fills[fill.broker_order_id] = fill
            snapshot = db.execute(
                "SELECT positions, cash, sha256, observed_at FROM positions_snapshot "
                "WHERE is_baseline = 1"
            ).fetchone()
            if snapshot is None:
                raise PersistenceError("ledger has no baseline snapshot")
            positions, cash = self._snapshot_row(snapshot)
            snapshot_at = _from_text(snapshot["observed_at"])
            fee_rows = db.execute(
                "SELECT event_id, kind, intent_id, payload, sha256, occurred_at "
                "FROM ledger_events WHERE kind = ? ORDER BY sequence",
                (EVENT_FEES,),
            ).fetchall()
            financing_rows = db.execute(
                "SELECT event_id, kind, intent_id, payload, sha256, occurred_at "
                "FROM ledger_events WHERE kind = ? ORDER BY sequence",
                (EVENT_FINANCING,),
            ).fetchall()
        fees = tuple(
            self._fee_from_event(event) for event in (self._event_row(row) for row in fee_rows)
        )
        financing = tuple(
            self._financing_from_event(event)
            for event in (self._event_row(row) for row in financing_rows)
        )
        return LedgerView(
            account=self._account,
            intents=intents,
            approved_orders=tuple(approved_orders),
            submissions=submissions,
            broker_orders=broker_orders,
            fills=tuple(fills[key] for key in sorted(fills)),
            positions=positions,
            cash=cash,
            snapshot_at=snapshot_at,
            fees=fees,
            financing=financing,
        )

    def events(self) -> tuple[dict[str, Any], ...]:
        with self._read() as db:
            rows = db.execute(
                "SELECT event_id, kind, intent_id, payload, sha256, occurred_at "
                "FROM ledger_events ORDER BY sequence"
            ).fetchall()
        return tuple(self._event_row(row) for row in rows)

    def broker_order_observations(self) -> tuple[BrokerOrderResult, ...]:
        with self._read() as db:
            rows = db.execute(
                "SELECT observation_id, intent_id, broker_order_id, payload, sha256, observed_at "
                "FROM broker_orders ORDER BY observation_id"
            ).fetchall()
        return tuple(self._broker_row(row) for row in rows)

    @staticmethod
    def _verified_row_payload(row: sqlite3.Row, name: str, key_column: str) -> dict[str, Any]:
        payload = _verified_json(row["payload"], row["sha256"], name)
        if not isinstance(payload, dict) or payload.get(key_column) != row[key_column]:
            raise PersistenceError(f"ledger {name} row does not match its identifier")
        return payload

    @staticmethod
    def _broker_row(row: sqlite3.Row) -> BrokerOrderResult:
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError) as exc:
            raise PersistenceError("ledger broker-order row holds invalid JSON") from exc
        if content_hash({"payload": payload, "observed_at": row["observed_at"]}) != row["sha256"]:
            raise PersistenceError("ledger broker-order row failed its content hash")
        if (
            not isinstance(payload, dict)
            or payload.get("intent_id") != row["intent_id"]
            or payload.get("broker_order_id") != row["broker_order_id"]
        ):
            raise PersistenceError("ledger broker-order row does not match its identifiers")
        return _broker_order_from_payload(payload)

    @staticmethod
    def _fill_row(row: sqlite3.Row) -> FillRecord:
        try:
            fill = FillRecord(
                broker_order_id=row["broker_order_id"],
                intent_id=row["intent_id"],
                cumulative_quantity=row["cumulative_quantity"],
                cumulative_notional=row["cumulative_notional"],
                observed_at=_from_text(row["observed_at"]),
            )
        except (TypeError, ValueError) as exc:
            raise PersistenceError("ledger fill row is invalid") from exc
        if _fill_digest(fill) != row["sha256"]:
            raise PersistenceError("ledger fill row failed its content hash")
        return fill

    @staticmethod
    def _financing_from_event(event: dict[str, Any]) -> FinancingRecord:
        payload = event["payload"]
        try:
            record = FinancingRecord(
                as_of=date.fromisoformat(payload["as_of"]),
                amount=payload["amount"],
                observed_at=_from_text(event["occurred_at"]),
                short_notional=payload["short_notional"],
                days=int(payload["days"]),
                source=payload["source"],
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise PersistenceError("ledger financing event is invalid") from exc
        if record.event_id != event["event_id"]:
            raise PersistenceError("ledger financing event id does not match its date")
        return record

    @staticmethod
    def _fee_from_event(event: dict[str, Any]) -> FeeRecord:
        payload = event["payload"]
        try:
            fee = FeeRecord(
                broker_order_ids=tuple(payload["broker_order_ids"]),
                amount=payload["amount"],
                observed_at=_from_text(event["occurred_at"]),
                source=payload["source"],
                covers=tuple(
                    FeeCover(
                        broker_order_id=cover["broker_order_id"],
                        cumulative_quantity=cover["cumulative_quantity"],
                        cumulative_notional=cover["cumulative_notional"],
                    )
                    for cover in payload.get("covers", ())
                ),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise PersistenceError("ledger fee event is invalid") from exc
        if fee.event_id != event["event_id"]:
            raise PersistenceError("ledger fee event id does not match its recorded fill identity")
        return fee

    @staticmethod
    def _snapshot_row(row: sqlite3.Row) -> tuple[tuple[BrokerPosition, ...], Decimal]:
        try:
            positions = _decode_positions(row["positions"])
            if len({position.symbol for position in positions}) != len(positions):
                raise ValueError("duplicate snapshot symbols")
            cash = _decimal_value(row["cash"], "cash")
        except (KeyError, TypeError, ValueError) as exc:
            raise PersistenceError("ledger baseline snapshot is invalid") from exc
        if snapshot_digest(positions, cash) != row["sha256"]:
            raise PersistenceError("ledger baseline snapshot failed its content hash")
        return positions, cash

    @staticmethod
    def _event_row(row: sqlite3.Row) -> dict[str, Any]:
        try:
            payload = json.loads(row["payload"])
            if not isinstance(payload, dict):
                raise TypeError("event payload must be an object")
        except (TypeError, ValueError) as exc:
            raise PersistenceError("ledger event row holds invalid JSON") from exc
        expected = content_hash(
            {
                "event_id": row["event_id"],
                "kind": row["kind"],
                "intent_id": row["intent_id"],
                "payload": payload,
                "occurred_at": row["occurred_at"],
            }
        )
        if expected != row["sha256"]:
            raise PersistenceError("ledger event row failed its content hash")
        return {
            "event_id": row["event_id"],
            "kind": row["kind"],
            "intent_id": row["intent_id"],
            "payload": payload,
            "occurred_at": row["occurred_at"],
        }

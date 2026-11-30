"""Closed domain enumerations used by deterministic services.

Ported from SignalFoundry ``core/enums.py``. ``RiskCheckCode`` gains the five
competition checks and the reduce-only mode check.
"""

from enum import StrEnum


class CandidateStatus(StrEnum):
    CANDIDATE = "CANDIDATE"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class StrategyStatus(StrEnum):
    CANDIDATE = "CANDIDATE"
    REJECTED = "REJECTED"
    APPROVED = "APPROVED"
    FROZEN = "FROZEN"
    PAPER_TRADING = "PAPER_TRADING"
    ACTIVE = "ACTIVE"
    WATCH = "WATCH"
    SUSPENDED = "SUSPENDED"
    RESEARCH_REQUIRED = "RESEARCH_REQUIRED"
    RETIRED = "RETIRED"


class OrderSide(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class BrokerOrderStatus(StrEnum):
    ACCEPTED = "ACCEPTED"
    FILLED = "FILLED"
    REJECTED = "REJECTED"
    UNCERTAIN = "UNCERTAIN"


class RiskCheckCode(StrEnum):
    # The 17 SignalFoundry pre-trade checks.
    STRATEGY_ACTIVE = "strategy_active"
    PAPER_ENVIRONMENT = "paper_environment"
    DATA_FRESH = "data_fresh"
    MARKET_SESSION_VALID = "market_session_valid"
    ORDER_QUANTITY_VALID = "order_quantity_valid"
    SYMBOL_IN_UNIVERSE = "symbol_in_universe"
    POSITION_LIMIT = "position_limit"
    GROSS_EXPOSURE = "gross_exposure"
    NET_EXPOSURE = "net_exposure"
    SINGLE_ORDER_NOTIONAL = "single_order_notional"
    BUYING_POWER = "buying_power"
    SHORT_BUYING_POWER = "short_buying_power"
    TURNOVER_LIMIT = "turnover_limit"
    NO_DUPLICATE_INTENT = "no_duplicate_intent"
    STRATEGY_NOT_SUSPENDED = "strategy_not_suspended"
    KILL_SWITCH_CLEAR = "kill_switch_clear"
    RECONCILIATION_HEALTHY = "reconciliation_healthy"
    # The 5 competition checks (BUILD.md section 5).
    MAX_POSITIONS = "max_positions"
    MIN_PRICE = "min_price"
    MIN_MARKET_CAP = "min_market_cap"
    DAILY_ORDER_CAP = "daily_order_cap"
    US_LISTED_ONLY = "us_listed_only"
    # Foundry halt behaviour: in reduce-only mode nothing may add risk.
    REDUCE_ONLY_MODE = "reduce_only_mode"


class MonitoringSeverity(StrEnum):
    HEALTHY = "HEALTHY"
    WATCH = "WATCH"
    SUSPEND = "SUSPEND"


class WeightingScheme(StrEnum):
    EQUAL = "equal"
    RANK_PROPORTIONAL = "rank_proportional"


class PaperCycleStatus(StrEnum):
    COMPLETED = "COMPLETED"
    PARTIAL = "PARTIAL"
    BLOCKED = "BLOCKED"

# Incident 2026-11-20 (Fri): batch crash, no orders placed

## Summary

The 07:20 ET production cycle placed no orders. A dotted class-share symbol (BF.B) entered the order plan and failed the execution contract; one bad order failed the whole S7 batch. Separately, an unverified broker order status code crashed S8 and suspended the strategy, and broker cash cent rounding broke reconciliation.

The narrative rests on commit messages and regression tests. Runtime logs for that day were not reviewed.

## Timeline (ET)

- 07:20: production cycle timer fires.
- Same cycle: BF.B enters the order plan. Intent `intent_BF.B` fails the execution contract and the S7 batch fails. No orders placed.
- Time unknown: unverified broker order status code raises in the order-history read; S8 crashes and the strategy is suspended.
- Time unknown: broker cash cent rounding breaks reconciliation.

## Impact

- No orders placed in the 07:20 cycle.
- Strategy suspended after the S8 crash.
- Reconciliation broken by cash cent rounding until fixed.

## Root cause

1. Universe: planned quantities were merged into the "held" set, so BF.B, a dotted class-share symbol, passed the universe check.
2. Batch isolation: one order failing the execution contract failed the whole S7 batch.
3. Unverified broker order status code raised in the order-history read and crashed S8.
4. Broker cash in cents was not rounded consistently, so reconciliation broke.

## Fixes (commits)

- `cbbc051a`: universe = eligible symbols plus broker-reported positions.
- `48a0abb6`: per-order contract isolation.
- `a8b47740`: overflow and arithmetic isolation.
- `2d22c6b2`: status code handling and broker cash cent rounding.

## Detection gap

- Runtime logs for the day were not reviewed; this write-up rests on commit messages and regression tests.
- How the failure was detected at the time: unknown.

## Follow-ups

- Nightly real-seat rehearsal (dry run, no executor) after 00:00 ET.
- 06:30 ET preflight readiness check.
- Cycle exit code 4 when a seat is degraded, so the dashboard shows it.
- Optional push alert.
- Install the owner-signed retry signer.

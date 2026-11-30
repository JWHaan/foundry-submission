# Incident 2026-11-27 (Fri): pre-trade guard reconciliation break, final session not traded

## Summary

The 07:20 ET cycle for the last competition session stopped at the pre-trade guard with `GUARD::RECON_DISCREPANCY`. The guard reconciliation found five breaks, and the strategy was suspended (`ACTIVE -> SUSPENDED`, actor `monitor`, reason `recon_break`). Four breaks were the 11-24 REIT shorts that the broker refused before creating an order. They came back as `fill_missing` because the after-close rule looked at the guard run's session rather than the claim's own session. The fifth was a $5.82 cash gap that opened with no orders between the clean 11-25 EOD and the morning of 11-27. The 06:30 preflight passed and caught neither, because it only read the previous EOD report and never reconciled the ledger against the broker as of that morning.

No orders were placed on 11-27. The kill switch stayed off (no unmatched broker order), so the 12:30 ET early-close EOD can still record the final NAV.

Source: VM journal and job log, run `run_20261127123356_5ba1115ad1`; ledger event 387 (`broker_observations`); `strategy_state.json` transitions.

## Timeline (ET)

- 11-25 16:20: EOD reconciled clean. Broker cash matched the ledger projection, 85,084.52.
- 11-26: Thanksgiving. Cycle and EOD skipped by the guard.
- 11-26 21:22: a manual preflight read of the broker showed cash 85,074.83 (-9.69 vs ledger).
- 11-27 00:40: rehearsal PASS. Researcher, PM and Auditor all valid (first real-seat confirmation of the "accepted submission ends the turn" fix).
- 11-27 06:30: preflight OK. Every check passed; `previous_eod` read the clean 11-25 report.
- 11-27 07:20: prepare started; 07:33:55 prepare finished (495 eligible, data as of 11-25 close).
- 11-27 07:33:59: guard reconciliation broke; strategy SUSPENDED; cycle exited 3.
- 11-27 09:18: found during a manual status check. The cycle window (07:15-08:00) had closed. A signed retry needs about 14 minutes of preparation plus up to 50 minutes of seats, so it could not finish before the 10:05 execution cutoff.

## Breaks (ledger event 387)

| Type | Symbol | Detail |
|---|---|---|
| `cash_mismatch` | | ledger projects 85,084.523, broker reports 85,078.704 |
| `fill_missing` | BXP | claim `intent_fc3923715c73700c184e9ef2` absent after 10 minutes |
| `fill_missing` | CPT | claim `intent_684a4e628cf01cc944223668` absent after 10 minutes |
| `fill_missing` | ESS | claim `intent_04e3d922b1623b20b3ac3d55` absent after 10 minutes |
| `fill_missing` | FRT | claim `intent_d9ddfaebbe447073faf3f923` absent after 10 minutes |

Positions matched exactly. No unmatched broker orders.

## Impact

- The final competition session placed no orders; the portfolio was carried unchanged through the 13:00 close.
- The strategy is SUSPENDED (sticky); clearing it is an owner decision.
- The 12:30 EOD will still find the cash break (the reconciler cannot explain it), so its report will not be clean, but it records the NAV before checking cleanliness.

## Root cause

1. **Stale-session claims.** `9a91ba1` stopped absent intraday claims from breaking once the session had closed, but it keyed the rule on the reconciling run's `cycle_date`. The EOD of the claim's own session is the only caller where those are equal. At 07:33 on 11-27, today's session had not closed, so the four 11-24 claims (refused by the broker before any order existed) broke again. The 11-25 EOD was clean only because it ran after that day's close.
2. **Non-trade cash movement.** Broker cash (`total_asset - long_mv - short_mv`) fell $5.82 with no orders between 11-25 16:20 and 11-27 07:33. The raw cash payload at 09:30 reproduces the reported figure exactly (100,259.587 - 44,793.603 + 29,612.72). With 29,612.72 short, $5.82 over two days is about 3.6% a year, consistent with the broker charging short financing directly to cash. The 21:22 reading on 11-26 was lower again (-9.69), so pre-market mark timing may add noise. The ledger has no event type for financing, and the reconciler deliberately allows only cent rounding (`test_cash_drift_is_not_forgiven`), so any such charge breaks it.
3. **Detection gap.** The preflight trusted the previous EOD report. Nothing reconciled the ledger against the broker between that EOD and the guard, so a break that opened in between showed up only inside the live cycle.

## Fixes

- **Claims stay in their own session (fixed):** `broker/reconcile.py` decides "after the close" from the claim's own session and never from the reconciling run: the intent's `planned_execution_date`, or the claim's ET date when no intent is recorded. A session date outside the competition calendar counts as closed once that date has passed, so no claim can stay live indefinitely. A refused or never-arrived intraday claim therefore cannot raise `fill_missing` in any later session's guard, S8 or EOD. A claim of the current, still-open session still breaks after the 10-minute grace. Tests: `test_absent_claim_from_a_closed_earlier_session_is_quiet_before_todays_close` (replays 11-27 and fails on the old code), `test_claim_without_a_recorded_intent_is_scoped_to_its_claim_date`, `test_claim_for_a_date_outside_the_calendar_expires_the_next_day`.
- **Non-trade cash adjustments (fixed):** a new `financing` ledger event (`FinancingRecord`, `LedgerStore.record_financing`). The ledger projects cash net of fees *and* financing. `infer_financing` records one adjustment per ET date when all of these hold:
  - cash is the only break (positions and orders match, no unmatched broker order);
  - no broker order shows a fill beyond the ledger's stored fill (trade costs stay with `infer_fee`);
  - no adjustment is recorded for that date yet;
  - |delta| is above cent rounding and within `0.50 + short notional x 10%/yr x days`, where days are calendar days since the last recorded cash event (fill, fee or financing).
  Charges and credits are both accepted. A re-observation of the same amount is a no-op; a different amount on the same date conflicts and stays a break, as does anything above the cap. It runs inside `LedgerReconciler` (pre-trade guard, S8 and EOD) and the post-execution observation, and the EOD report lists the adjustments. On 11-27 it would have recorded 5.819 against a cap of about 16.73 (29,612.72 short, 2 days), and the guard would have passed. The pure comparison (`reconcile_views`) still forgives nothing beyond cent rounding (`test_cash_drift_is_not_forgiven`). Tests: `tests/broker/test_financing.py`.
- **Detection (fixed):** `tools/preflight.py` gains a `reconciliation` check. It reads the ledger from a private copy (the production store is never opened), reads broker positions, today's orders and cash, and runs the same pure comparison as the guard, without recording anything. A break fails the 06:30 preflight and raises the alert 50 minutes before the cycle. The preflight does not infer financing, so a drift the guard would absorb shows up as a preflight failure; that is deliberate early warning.

## Resolution: 12:30 ET end of day

The early-close EOD (job run `20261127T173009Z-170177`, 12:30:09 ET) ran the deployed fix on production data:

- Ledger event 388, `financing:2026-11-27`: 5.819, 2 days, short notional 29,829.733 at the 12:30 marks (cap about $16.85).
- Ledger event 389: reconciliation clean. Positions match, orders match, no unmatched broker orders, no breaks. Broker cash 85,078.70 against a projection of 85,078.704 (85,084.523 - 5.819).
- NAV row for 2026-11-27: 100,096.74 (day -0.065% from 100,161.74; +0.097% on the $100,000 start; drawdown from peak 0.065%). Gross exposure 74.6%, net 15.0%, 70 positions. Marks are from 12:30 ET; the competition scores the 13:00 ET close.
- The job exited 2 because the strategy is still SUSPENDED, as designed: the EOD records NAV and reconciles but never resumes trading. systemd reports the unit as failed for that reason only.

## Follow-ups

- Confirm with Moomoo how paper accounts charge short financing, and revisit the 10%/yr ceiling if the observed rate differs.
- ~~Deploy to the VM before the EOD slot~~ Done 09:43 ET; the EOD reconciled clean (above).
- ~~Clear the strategy suspension (owner, `strategy_state.json`).~~ Done 28 Nov 13:39 UTC: the owner (`JWHaan`, human-approved) moved the strategy `SUSPENDED -> RETIRED` after the competition window closed (transition `transition_20261128133913_81e276b5aa`). The 27 Nov EOD had reconciled clean, with broker cash within cent rounding of the projection ($0.004). The pre-change state file is kept on the VM in `/var/backups/foundry/`.

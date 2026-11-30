# Incident 2026-11-23 (Mon): researcher defaulted, cycle sealed with no orders

## Summary

The Researcher seat (agent v4, session `sess_00wd2o47rj6rluks4dzc`) lost its scope list to context compaction during an 88-symbol scan. Both submits failed L2 coverage, and the outcome defaulted. Policy then froze entries and capped gross scale, so the planner dropped every name except AAPL. The cycle sealed with status completed and reason `no_orders`. The run exited 0, so nothing flagged it.

Source: VM journal summary, run `run_20261123122035_857bb20a1f`.

## Timeline (ET)

- 07:20: cycle started.
- Researcher spent 49.56 credits on an 88-symbol scope, then lost the scope list to context compaction and resubmitted 19 decisions.
- Both submits failed L2 coverage. Note: "second submit malformed; safe default applied". Outcome defaulted.
- Policy: `researcher_health` defaulted, so research became degraded and entries frozen, with `gross_scale_ceiling` 0.5.
- PM spent 8.51 credits, chose 0.5 scale, did not pause.
- Planner dropped every name as `entries_frozen` except AAPL (`below_minimum`; held 2 shares).
- 07:29: cycle sealed, status completed, reason `no_orders`.
- Reconciliation clean; no broker orders.
- PM session archive returned 409 "Version or state conflict" (logged, non-fatal).
- 09:35: execution window (after the seal, about two hours later). No retry was possible.
- 08:00 (13:00 UTC): Researcher v5 deployed (after the run).
- 08:04 ET: v5 rehearsal stopped at S1 with "invalid preparation timestamp" (data prepared after the rehearsal's shifted clock). It never reached the Researcher.

## Impact

- No broker orders placed.
- Entries frozen for the cycle; gross scale capped at 0.5.
- Only AAPL survived the planner, and it was below minimum.
- Credits spent on a run that produced no orders: 49.56 (Researcher) and 8.51 (PM).

## Root cause

1. Context compaction removed the 88-symbol scope list mid-scan, and the retry prompt carried only validator errors, not the scope.
2. Both submits failed L2 coverage; the second was malformed and the safe default was applied, so the outcome defaulted.
3. Policy treated the defaulted `researcher_health` as degraded research, which froze entries.

## Fixes (commits)

- `9955969e`: Researcher v5 (deployed 13:00 UTC 2026-11-23). Retry prompt restates the full scope; bare keep for unreviewed symbols; coverage checkpoint. Not yet run against the real cloud.
- `a8b47740`: owner-signed retry, which would have allowed a late rerun. Not usable yet: `late-start.allowed_signers` is missing on the VM.

## Detection gap

- The run exited 0, so nothing flagged it.
- The sealed `no_orders` result was not treated as degraded.
- The PM archive 409 was logged as non-fatal and did not raise an alert.
- The run sealed about two hours before the 09:35 ET execution window, with no check that would have caught it before then.

## Follow-ups

- Nightly real-seat rehearsal (dry run, no executor) after 00:00 ET.
- 06:30 ET preflight readiness check.
- Cycle exit code 4 when a seat is degraded, so the dashboard shows it.
- Optional push alert.
- Install the retry signer file `late-start.allowed_signers` on the VM.
- Get v5 through a real-cloud run; the 08:04 ET rehearsal stopped before the Researcher and has not validated v5.

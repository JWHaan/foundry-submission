# Decision log

The load-bearing decisions, newest first. Each one names what forced it and where the
evidence lives. Design-time reasoning (why SQLite, why signed retries, why the Executor
exists) is expanded in the private onboarding wiki (`wiki/principal-onboarding.md §4`, not in this public edition).

| Date | Decision | Why | Evidence |
|---|---|---|---|
| 11-28 | **Retire** the strategy after the competition window closed (`SUSPENDED -> RETIRED`, actor `JWHaan`, human-approved) | The 27 Nov EOD reconciled clean, so the halt's condition was resolved; with no further sessions, retiring is the terminal, auditable end state rather than leaving the strategy suspended. `RETIRED` has no outgoing transitions | `strategy_state.json` transition `transition_20261128133913_81e276b5aa`; [incident](incidents/2026-11-27-guard-recon-break.md) |
| 11-27 | Keep the strategy **suspended** after the fix; only the owner resumes it | Automation must never clear a halt it raised. The fix is verified when the end-of-day run reconciles clean on production data | `strategy_state.json` transitions; [incident](incidents/2026-11-27-guard-recon-break.md) |
| 11-27 | The 06:30 preflight runs the guard's exact reconciliation against live broker data, read-only | The preflight trusted the previous day's report, so a break that opened overnight surfaced only inside the live cycle | `tools/preflight.py` `check_reconciliation`; `tests/ops/test_preflight.py`; commit `903b9028` |
| 11-27 | Record non-trade cash (short financing) as a bounded, once-a-day `financing` ledger event. Do **not** widen the cash tolerance | $5.82 moved with no order and suspended the final session. Widening the tolerance would also forgive real errors. The event is capped at `$0.50 + short notional × 10%/yr × days`, and anything else still breaks | `src/foundry/broker/reconcile.py` `infer_financing`; `tests/broker/test_financing.py`; `903b9028` |
| 11-27 | A submission claim belongs to its own session for good | The after-close exemption used the reconciling run's date, so four refused 11-24 claims re-broke at the 11-27 pre-market guard | `tests/broker/test_reconcile.py`; `903b9028` |
| 11-25 | Only the owner can clear the kill switch, through a dedicated command | A false trip on 11-25 showed clearing must be deliberate, logged and human | `tools/clear_kill_switch.py`; `5a6859ab` |
| 11-25 | End of day matches the session's claims, not the EOD run's own ID | Matching on the EOD run ID made every order look unauthorised and tripped the kill switch on a clean day | `033a2d92`, `9a91ba19` |
| 11-24 | The Risk Auditor receives the account's recent broker rejections | The broker refused every REIT short even though short capacity was reported | `agents/risk_auditor/system.md`; deploy `91bbf09e` |
| 11-24 | A `session.error` the platform is retrying is not final | A transient platform error was misread as fatal and defaulted the Researcher mid-recovery | `src/foundry/cloud/runner.py`; `4453bff4` |
| 11-24 | Telemetry reads SQLite WAL stores from a verified private copy | Readers must never block or corrupt the writer during a live cycle | `c46c766a` |
| 11-24 | Preflight at 06:30 and a nightly rehearsal with the real seats | Problems must surface before the cycle window, not inside it | `10d88dfb` |
| 11-23 | Isolate failures per order, not per batch | One malformed ticker (BF.B) failed 77 valid orders on 11-20 | `src/foundry/cloud/execution_contract.py`; `48a0abb6`, `a8b47740`; [incident](incidents/2026-11-20-batch-crash.md) |
| 11-23 | A retry is a new, owner-signed attempt; a sealed day is never reopened | 11-23 sealed with no orders, and the only fixes were mutating history or doing nothing | `src/foundry/ops/retry.py`; `a8b47740`; [incident](incidents/2026-11-23-researcher-default.md) |
| 11-23 | Recover Researcher scope after context compaction | The seat lost its 88-name scope list mid-review and defaulted | `9955969e` |
| 11-21 | Classify unverified broker status codes from fill quantities, never guess | An unknown status code crashed S8 on 11-20 | `src/foundry/broker/reader.py`; `2d22c6b2` |
| 11-20 | Record broker fees as ledger events, inferred only within a per-fill cap | Paper order rows carry no fee field; a $0.99 commission broke the first reconciliation | `c39f14c0` |
| 11-20 | Planned symbols can never widen the tradable universe | Defence against a plan that names something outside the frozen universe | `cbbc051a` |
| 11-19 | Agents advise; code holds every authority | LLM output is stochastic. A safe system cannot depend on it behaving | private onboarding wiki §1 (not in this public edition) |
| 11-19 | Every seat pinned by version and hash; MCP default deny; real-money tools explicitly denied | Least privilege at the platform, and a deployment trail anyone can audit | [`AGENTS.md`](../AGENTS.md); `agents/registry.json` |

Rule for new entries: a decision that follows an incident lands with a regression test,
and the test is cited here.

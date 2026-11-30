# Artifact Contracts — Build Plan (Layer 1, reduced scope)

Status: plan v2, Tue 17 Nov 2026. Companion to `BUILD.md`. Replaces the 10-contract draft
(v1 is in git history, commit `b4f8a44`).

This layer defines the documents that pass between pipeline stages, how they are
validated, stamped and stored, and what happens when an agent produces something unusable.
It is the boundary that keeps four LLM seats from becoming four sources of unmeasured risk.

---

## 0. Summary

- **Two kinds of document.** *Agent contracts* are written by an LLM seat. They are strict,
  closed-enum Pydantic models with a JSON Schema export and a defined safe default.
  *Records* are written by deterministic code. They reuse the existing frozen dataclasses
  in `foundry.domain` and get the same envelope, hashing and storage. No order type is
  defined twice.
- **Four agent contracts** now (`researcher_review`, `pm_decision`, `risk_review`,
  `execution_report`), plus **five records** (`signal_book`, `order_plan`,
  `approved_list`, `broker_results`, `reconciliation`). `monitoring_alert` and `eod_report`
  are deferred until the monitor and reporter exist.
- **Agents write judgments, never facts.** Anything code already knows (side, quantities,
  prices, hashes, run IDs, timestamps) is joined in by the harness. An agent cannot get a
  fact wrong if it never writes one.
- **The harness stamps the envelope.** It runs on the Mac at ingestion time, so an agent
  cannot forge `strategy_hash`, `inputs` or `data_cutoff`, and every artifact records
  model, tokens, cost and attempt count.
- **Malformed and policy halt are different outcomes.** Malformed output gets one
  format-only retry, then the seat's safe default, and the run continues. A policy halt
  (for example, more than 10 vetoes) is a valid decision. It is logged and stops the cycle.
- **`intent_id` is the only order key.** It is the broker `remark`/`text`. Spike 0 showed
  it round-trips, so the "unmatched broker order activates the kill switch" control works.

Estimated build: about half a day after Spike 0's remaining legs. See §11.

---

## 1. Why this layer exists, and why it is this size

### 1.1 What it buys

The strategy is code. The agents are allowed only to subtract: veto a name, scale the book
down, pause, shrink or reject an order, or activate the kill switch (BUILD.md §3). That
rule is only real if it is structural. A prompt that says "never add a name" is a request.
A schema with no field for adding a name is a guarantee. This layer turns BUILD.md's
authority model into code.

It gives four things the project needs:

1. **Safety.** Unusable agent output degrades to a known-safe action and never reaches
   the broker.
2. **Measurability.** Every agent decision is stored with the prices and data cutoff it
   was made against, so after the window we can score whether vetoes, overrides and
   shrinks helped (§8).
3. **Token discipline.** Closed enums and short bounded notes keep outputs small. The
   context pack, built later, keeps inputs small. Contracts set the output budget.
4. **Reusable material.** The exported JSON Schemas are the Qoder output specs, the
   template a judge can reuse, and the diagrams in the deck.

### 1.2 Why the scope is reduced

- Strict validation exists to catch LLM failure modes: malformed JSON, invented symbols,
  attempted resizing, contradictory fields. Code-to-code handoffs don't have those
  failure modes. Their correctness comes from the existing typed dataclasses and tests.
- `OrderIntent`, `PaperOrder`, `RiskDecision`, `RiskCheckResult` and `BrokerOrderResult`
  already exist in `src/foundry/domain/`. Parallel Pydantic models would create two
  definitions of an order and two ID schemes, and they would drift.
- Contracts for a monitor and reporter that don't exist yet would be guesses. They are
  deferred, not dropped.
- There are 8 sessions in the window. Each day the loop isn't running costs both the
  25% return criterion and the live-run evidence for the 30% Qoder criterion.

Every handoff, code or agent, is still enveloped, hashed, stored write-once and indexed.
The audit chain from signal to fill is complete.

---

## 2. Design principles

These are the rules to check every field against. If a field breaks one, remove it.

| # | Principle | Consequence for the schemas |
|---|---|---|
| P1 | **Agents write judgments, never facts.** | No agent writes side, quantity (except a shrink), price, hash, run ID or timestamp. The harness joins facts in by key. |
| P2 | **No derivable fields from agents.** | No `overall: approve_all` alongside per-order verdicts. A derivable field can contradict its source, and then we have to decide which one to believe. |
| P3 | **The default action is the cheapest to express.** | `keep` needs no evidence. `veto` needs codes, confidence and at least one evidence ref. Deviating from the backtested book costs effort, so it happens only for a reason. |
| P4 | **Validation needs zero judgment.** | Every rule is checkable by code. Free text (`note`, `rationale`, `summary`) is display-only and never parsed or used for routing. |
| P5 | **Down-only authority by construction.** | Scale enum is `1.0 / 0.5 / 0.0`. Shrink must be strictly below planned quantity. There is no field to add a name or flip a side. |
| P6 | **Fail safe, not fail dead.** | Each seat has a defined safe default (§6). A bad response from a cheap model must not cost a rebalance we can't get back, and must never produce an order. |
| P7 | **Facts come from the broker.** | Fills, positions and cash come from the reconciler's direct broker read, never from an agent's report. |
| P8 | **Append-only.** | Artifacts are immutable. A correction is a new artifact that references the old one. |

---

## 3. The run: who produces what, and when

The contracts only make sense against a concrete run. Each cloud seat is a separate,
stateless Qoder session. The Mac orchestrator triggers each seat, builds its input from
stored artifacts, collects the output and ingests it (§7). Times are for a rebalance day.
On other days the same chain runs against the held book (§3.2).

| Stage | Time (ET / SGT) | Producer | Reads | Writes |
|---|---|---|---|---|
| S1 Signal | 07:30 / 20:30 | code (Mac) | frozen strategy, bars to `data_cutoff` | `signal_book` |
| S2 Research | 07:40 / 20:40 | Researcher (cloud) | context pack over `signal_book` names | `researcher_review` |
| S3 Portfolio | 08:15 / 21:15 | PM (cloud) | `signal_book`, `researcher_review`, ledger book | `pm_decision` |
| S4 Plan | 08:30 / 21:30 | code (Mac) | `signal_book`, `pm_decision`, positions | `order_plan` |
| S5 Audit | 08:40 / 21:40 | Risk Auditor (cloud, own session) | `order_plan`, risk pack | `risk_review` |
| S6 Gate | 09:32 / 22:32 | code (Mac): merge plus RiskEngine on live quotes | `order_plan`, `risk_review`, live quotes | `approved_list` |
| S7 Execute | 09:35 / 22:35 | Executor (cloud, Transport A) or script (Transport B) | `approved_list` only | `execution_report` (A) or nothing (B) |
| S8 Reconcile | end of cycle and EOD | code (Mac) | broker read, ledger | `broker_results`, `reconciliation` |

`data_cutoff` is the last completed session date. The agents run pre-market on news
up to S2's start. Planning prices are pre-market quotes. S6 re-checks every order against
live quotes (5-minute staleness rule), so a gap at the open can block an order but can
never enlarge it.

Everything that needs an LLM finishes before the open. Only S6 to S8 sit inside the
time-critical window, and S7 is either a cheap model or no model.

### 3.1 Why the Researcher reviews only signal-selected names

Models see at most 24 names (12 per side), not 50. That is BUILD.md §8's main token
control and keeps the Researcher's input bounded.

### 3.2 Non-rebalance days

The rebalance is weekly, so on most days `signal_book` has no rebalance trades. The
Researcher still reviews the **held book**. A veto on a held name becomes a reduce-only
exit in S4. That is how agents add value between rebalances: by removing a name whose
thesis broke (earnings miss, halt, fraud, guidance cut). They never add a name.

---

## 4. The envelope

Every artifact, agent or record, is stored as:

```
{ "envelope": {...}, "payload": {...} }
```

The agent produces only the `payload`. The Mac harness builds the `envelope` during
ingestion, after validation.

### 4.1 Stamp (all artifacts)

| Field | Type | Source and rule |
|---|---|---|
| `artifact_id` | str | `art_` + first 24 hex of `content_hash({run_id, artifact_type, payload_sha256})` + stage. Deterministic and run-scoped: the same payload on two days (an all-`keep` review of an unchanged book) is two artifacts, not a conflict. |
| `artifact_type` | enum | §5 catalog. Closed. |
| `schema_version` | int | Starts at 1. Additive-only within the competition window. |
| `run_id` | str | One per daily pipeline run, `new_id("run")`. |
| `cycle_date` | date | ET session date. Never SGT or UTC (BUILD.md §4 planner clock). |
| `stage` | enum | `S1`…`S8` |
| `producer` | enum | `signal`, `researcher`, `pm`, `planner`, `risk_auditor`, `risk_gate`, `executor`, `reconciler` |
| `strategy_id`, `strategy_hash` | str | From the live `FrozenStrategy`. Never from agent output. |
| `data_cutoff` | date | Last bar date S1 used. Every later stage in the run inherits it. |
| `inputs` | list of `{artifact_type, artifact_id, sha256}` | The artifacts this stage read. The harness fills this from what it actually handed over. |
| `payload_sha256` | str | `foundry.core.ids.content_hash(payload)`, canonical JSON. |
| `created_at` | UTC datetime | Harness clock at ingestion. |

### 4.2 Agent call block (agent contracts only, `null` for records)

This block is where most of the Qoder-usage and cost evidence for the deck comes from.

| Field | Type | Rule |
|---|---|---|
| `agent_id` | str | Qoder agent/template ID |
| `prompt_version` | str | Matches `AGENTS.md` entry |
| `model` | str | Model actually used |
| `session_id` | str | Qoder session, for tracing back to the session log |
| `context_pack_sha256` | str | Hash of exactly what the agent was shown |
| `tokens_in`, `tokens_out` | int or null | From the session log if Qoder exposes them (open question Q5) |
| `cost_credits` | float or null | Same |
| `attempts` | int | 1 or 2 (§6.2) |
| `outcome` | enum | `valid`, `valid_after_retry`, `defaulted` |
| `raw_refs` | list of str | Path to every response the seat gave, one per attempt, valid or not. The agent's own words, verbatim. |

A defaulted artifact is still a normal artifact of its type, with `outcome = defaulted`.
Downstream stages don't need special handling, and the default rate per seat is
countable.

### 4.3 Hashing

- Use the existing `foundry.core.ids.canonical_json` and `content_hash`: sorted keys,
  `(",", ":")` separators, UTF-8. Do not add a second hashing scheme.
- `payload_sha256` covers the payload only. The envelope is hashed separately for the
  ledger index row (`envelope_sha256`), so restamping can never change a payload's
  identity.
- Floats go through Pydantic's JSON mode before hashing, so the same value always
  serialises the same way.

---

## 5. Contract catalog

### 5.0 Shared enums (`artifacts/types.py`)

- `Confidence`: `low | medium | high`
- `VetoCode`: `earnings_event`, `guidance_change`, `corporate_action`, `trading_halt`,
  `legal_regulatory`, `fraud_or_accounting`, `analyst_downgrade_cluster`,
  `sentiment_shock`, `unusual_options_activity`, `abnormal_flow`, `liquidity`,
  `squeeze_risk`, `stale_or_missing_data`, `other`
- `OverrideCode`: `evidence_insufficient`, `evidence_stale`, `already_priced`,
  `book_balance`, `other`
- `PauseCode`: `market_event`, `data_quality`, `operational`, `other`
- `AuditCode`: the existing `foundry.core.enums.RiskCheckCode` values, plus
  `event_risk`, `liquidity`, `concentration`, `gap_risk`, `other`. Reusing
  `RiskCheckCode` means auditor reasons and engine reasons can be compared directly.
- `KillCode`: `unexplained_broker_activity`, `systemic_market_event`,
  `reconciliation_break`, `repeated_execution_errors`, `other`
- `SubmitStatus`: `submitted`, `rejected_by_broker`, `not_submitted`

Codes are the decision signal. Every list is closed, and `other` requires a `note`. If
`other` turns up often in testing, the missing code gets added before the window starts.
New codes cannot be added mid-competition (§12).

Bounded text, all display-only. Validators check only the length, never the content,
and code never routes on it:

| Field | Max | Where | Purpose |
|---|---|---|---|
| `note` | 280, single line | each decision | One-line headline for the dashboard |
| `rationale` | 1,000, multi-line | each veto/keep, PM ruling, PM book call, auditor verdict | The argument: evidence weighed, why this action, what would change it |
| `kill_rationale` | 1,000 | `risk_review` | The argument for stopping the strategy |
| `summary` | 1,500 | every agent contract | The seat's reasoning over the whole cycle |

`rationale` and `summary` are optional in the schema so a missing explanation never
throws away a valid decision. The prompts ask for them on every non-`keep` decision.
A persuasive rationale cannot change what happens, because the action comes only from
the closed codes. Extra cost is roughly 50 to 150 output tokens per non-`keep`
decision; on a typical 24-name day with two or three vetoes that is a few hundred
tokens. When a seat defaults, the harness writes the validation errors into its
`summary`, so the ledger also says why the agent's own reasoning is missing.

---

### 5.1 `researcher_review` (agent, S2)

**Job:** for each name in scope, `keep` or `veto`.

```
decisions[]:
  symbol            str          must be in scope; exactly once each
  decision          keep | veto
  veto_codes[]      VetoCode     required, non-empty iff veto; empty iff keep
  confidence        Confidence   required iff veto
  evidence_refs[]   str          required (>=1) iff veto; each must exist in the context pack index
  note              str<=280     optional; required if veto_codes contains "other"
```

The harness joins in `side`, `target_qty`, `reference_price` and `rank` from
`signal_book` by symbol. The agent doesn't write them (P1).

**Validation**
- Schema: enums, lengths, conditional requirements above.
- Referential: symbol set equals the scope set exactly, with no additions and no
  omissions. Every `evidence_ref` resolves in the pack index.
- Policy: more than 10 vetoes is a **policy halt**. The artifact is stored as valid, the
  cycle makes no rebalance, and the event is logged (BUILD.md §3).

**Safe default:** every name `keep`. That is exactly the backtested book.

**Why it is shaped this way**
- Asymmetric effort (P3) works against two opposite failure modes: a rubber-stamp agent
  and a trigger-happy agent. A veto costs codes, confidence and a cited piece of evidence.
- `confidence` makes vetoes scorable. After the window we can check whether high-confidence
  vetoes did better than low-confidence ones (§8).
- Evidence refs point into the pack, not into raw text. The agent cannot cite something it
  wasn't shown, and the output stays small.
- News and comments are untrusted input. Because the only decision-bearing outputs are
  closed codes plus refs, an injected instruction in a headline can at most produce a
  veto. A veto can only remove risk, and it is capped at 10.

---

### 5.2 `pm_decision` (agent, S3)

**Job:** rule on each veto, set the book's gross scale, or pause.

```
veto_rulings[]:
  symbol            str          exactly the researcher's vetoed symbols, each once
  ruling            accept | override
  override_code     OverrideCode required iff override
  note              str<=280     optional; required if override_code == "other"
gross_scale         1.0 | 0.5 | 0.0
pause               bool
pause_code          PauseCode    required iff pause
note                str<=280     optional book-level comment
```

**The meaning of the action fields is fixed here because they move money:**

| Action | Effect in S4 |
|---|---|
| `gross_scale = 1.0` | Target book as the signal sized it, minus accepted vetoes. |
| `gross_scale = 0.5` | Every target quantity halved. Trades toward the halved book. |
| `gross_scale = 0.0` | **Flatten.** Target is zero everywhere, all orders reduce-only. |
| `pause = true` | **Hold.** No orders this cycle, positions untouched. `gross_scale` is ignored. |

Pause and 0.0 are different things. "Stop trading" must not be able to turn into
"sell everything" by accident.

**Validation**
- Referential: rulings cover the researcher's vetoes exactly. If the Researcher defaulted
  (no vetoes), `veto_rulings` must be empty.
- No field can add a symbol or raise the scale above 1.0 (P5).

**Safe default:** accept all vetoes, `gross_scale = 0.5`, `pause = false`. If the
portfolio seat can't be heard, the book trades at half risk without the flagged names.

**Strategy consequence (owned by the planner, stated here because the PM triggers it):**
accepted vetoes can shrink one side of a long/short book and push net exposure past 0.20.
The planner does **not** backfill with the next-ranked name, because that would be adding
a name the agent didn't select from the frozen ranking. It scales the heavier side down
until net is within 0.20. A veto therefore makes the book smaller, never different.

---

### 5.3 `risk_review` (agent, S5)

**Job:** independent per-order review of the planned orders, and the kill switch.

```
verdicts[]:
  intent_id         str          every order_plan intent exactly once
  verdict           approve | shrink | reject
  shrink_qty        int          required iff shrink; 0 < shrink_qty < planned qty, whole shares
  audit_codes[]     AuditCode    required, non-empty iff shrink or reject
  note              str<=280     optional; required if "other"
activate_kill_switch  bool
kill_code         KillCode       required iff activate_kill_switch
kill_note         str<=280       required iff activate_kill_switch
```

There is no `overall` field (P2). It is derived from the verdicts.

**Binding rules, applied by code in S6**
- An auditor verdict binds in the down direction: final qty =
  min(planned, auditor shrink_qty, RiskEngine-allowed qty). The engine still runs every
  check. The auditor can only make orders smaller.
- A shrink that leaves notional below the $500 minimum becomes a reject. This is recorded
  in `approved_list.blocked` with reason `coerced_reject`, not as a validation failure.
- An order with no RiskEngine decision is blocked (`engine_block`). Missing evidence fails
  closed.
- `activate_kill_switch = true` activates the durable kill switch immediately, with
  actor `risk_auditor`, the code and the note (`risk/kill_switch.py`). No agent can clear
  it. Only Han can. Reduce-only orders still pass (BUILD.md §5).

**Safe default:** every intent `reject`, kill switch **not** activated. An unreadable
auditor costs one cycle and never trips the switch, because a broken response is not
evidence of market danger.

**Why the shape**
- Reusing `RiskCheckCode` in `AuditCode` lets the deck put "the auditor said X" next to
  "the engine said Y" per order, which is a clear example of layered risk design.
- The kill switch is a separate field from the verdicts. Then "reject everything this
  cycle" (a cycle judgment) and "stop the strategy" (a system judgment) cannot be confused.

---

### 5.4 `execution_report` (agent, S7, Transport A only)

**Job:** say which approved orders were submitted. Nothing more.

```
results[]:
  intent_id         str          every approved_list intent exactly once
  status            SubmitStatus
  broker_order_id   str          required iff submitted
  broker_message    str<=200     broker's text for rejects, verbatim, optional
```

- The Executor's context pack is the `approved_list` and nothing else. The order
  `remark`/`text` it submits must equal `intent_id`.
- **Untrusted by design (P7).** No fills, prices or quantities. The reconciler reads the
  broker directly. A disagreement between this report and the broker read is a
  reconciliation break, and the broker read wins.
- The control that matters lives in S8, not here: any broker order whose `remark` is not
  an `intent_id` in the day's `approved_list` activates the kill switch. Spike 0 showed
  `text` round-trips verbatim on buy and sell, which is what makes this control work.

**Safe default:** every intent `not_submitted` with status unknown. The reconciler
treats each as `BrokerOrderStatus.UNCERTAIN` and resolves it from the broker read before
any further order for that symbol.

**If Transport B wins**, no model is in the order path. The script writes the same
payload as a record, with `producer = executor` and a null agent call block. The rest of
the pipeline doesn't change.

---

### 5.5 Records (code-produced)

Each record is serialised through a Pydantic `TypeAdapter` over the existing frozen
dataclasses, so no new order model is written. They are wrapped in the same envelope and
stored the same way.

| Record | Stage | Payload | Notes |
|---|---|---|---|
| `signal_book` | S1 | `targets[]` of `{symbol, side, rank, signal_value, target_qty, current_qty, reference_price}`, plus `scope` (the names agents review) and `rebalance_due: bool` | `reference_price` and `data_cutoff` are what §8 scores vetoes against. |
| `order_plan` | S4 | `OrderIntent[]` (existing), plus `applied: {gross_scale, pause, accepted_vetoes, net_rebalance_scale}` | Deterministic `intent_id` from `domain/order.py`. Empty list on pause. |
| `approved_list` | S6 | `orders[]` of `{order: PaperOrder (quantity = final), planned_qty, auditor_verdict, engine: RiskDecision}`; `blocked[]` of `{intent_id, symbol, planned_qty, reason, detail}` with reason `auditor_reject \| coerced_reject \| engine_block \| kill_switch`; `kill_switch_active` | **Security boundary.** The Executor sees `orders` only; `blocked` stays on the Mac for the decision log, so a rejected order can never be mistaken for one to submit. Every order's `remark` must equal its `intent_id` (checked at construction). Nothing outside `orders` can be submitted without tripping the kill switch. |
| `broker_results` | S8 | `BrokerOrderResult[]` (existing), from a direct broker read | Matching is on `order_id` + `text`, never symbol + market. Spike 0 found history uses `market: 2` while positions use `market: 100`. |
| `reconciliation` | S8 | `positions_match`, `orders_match`, `unmatched_broker_orders[]`, `breaks[]` of `{type, symbol, detail}`, `broker_snapshot_sha256`, `ledger_snapshot_sha256` | New small frozen dataclass in `domain/`. Any unmatched broker order activates the kill switch. Any break puts the strategy in SUSPEND and hold (BUILD.md §5). |

### 5.6 Deferred

- `monitoring_alert`: when `monitoring/strategy_monitor.py` is ported. It will be a
  record, because the monitor is code (BUILD.md §4).
- `eod_report`: when the reporter seat exists. It will be an agent contract with
  `artifact_refs[]` that must resolve, and display-only content.
- `candidate_spec`: only if a Discovery seat is ever built. It is out of scope for this
  competition, because the strategy is frozen before the first trade.

---

## 6. Validation and failure handling

### 6.1 Three layers, in order

| Layer | Checks | Failure means |
|---|---|---|
| L1 Schema | JSON parses; Pydantic model with `extra="forbid"`, `frozen=True`; enums, lengths, conditional fields | `MalformedArtifact` |
| L2 Referential | Symbols and intent IDs match the input artifacts exactly; evidence refs resolve; shrink below planned qty | `MalformedArtifact` |
| L3 Policy | Veto cap (10); anything else BUILD.md states as a cycle-level halt | `PolicyHalt`. The artifact is **valid**, stored, and the cycle stops. |

L2 failures count as malformed on purpose. An agent that names a symbol it wasn't given
has misread its input, which is a quality failure and not a decision.

Per-order limits (position cap, $10k max order, 150 submissions per session, buying power)
are **not** schema rules. They need ledger and live context, so they belong to the
RiskEngine and the persisted rate limiter in S6.

### 6.2 Retry, then default

1. Agent output fails L1 or L2.
2. The harness sends one retry in the same session, containing only the validation errors
   (field path plus message) and the instruction to fix the format without changing any
   decision that was valid. Exactly one retry.
3. Still invalid: write the seat's safe default with `outcome = defaulted`, save the raw
   responses under `raw/`, and continue the run.

The retry gives the model no new information, so it can't be used to get a different
decision out of it. Two attempts at most keeps cost and latency predictable.

### 6.3 Safe defaults

| Seat | Default | Why it is safe |
|---|---|---|
| Researcher | all `keep` | Identical to the backtested book |
| PM | accept all vetoes, `gross_scale 0.5`, no pause | Half risk, flagged names removed |
| Risk Auditor | all `reject`, no kill switch | No new orders this cycle. A broken reply is not a market signal. |
| Executor | all `not_submitted`, statuses UNCERTAIN | Reconciler resolves from the broker before any new order |

### 6.4 Infrastructure failure

If a session never responds, times out past the stage's slot, or the return path fails,
the harness treats it as a defaulted seat. If S6 cannot run before 10:00 ET, the cycle
is skipped. A missed cycle costs less than a late, unaudited one.

---

## 7. Storage and ingestion

```
artifacts/<cycle_date>/<run_id>/<stage>_<artifact_type>.json
artifacts/<cycle_date>/<run_id>/raw/<stage>_<attempt>.txt      # only when outcome != valid
```

- `store.py` **receives** artifacts. It does not assume it produced them. The flow is:
  orchestrator gets payload bytes back from a cloud session (through whichever return
  path Spike 0 proves), then `validate`, then stamp the envelope, then write. The same
  path handles local stub output, so the stub harness exercises exactly the production
  code.
- Write-once, one slot per artifact type per run: rewriting a slot with identical
  content is a no-op; different content raises `ArtifactConflictError`. Re-running a
  stage means a new `run_id`. Files are written atomically, then indexed.
- Agent seats (`researcher_review`, `pm_decision`, `risk_review`) cannot be stored without
  an agent call block, so they can only enter through `ingest_agent_output`.
- Every stored `inputs` ref is checked against the stored artifact's hash at write time.
- Index table `artifacts` in `<root>/index.sqlite`: `artifact_id`, `artifact_type`,
  `run_id`, `cycle_date`, `stage`, `producer`, `strategy_hash`, `payload_sha256`,
  `envelope_sha256`, `outcome`, `model`, `attempts`, `tokens_in`, `tokens_out`,
  `cost_credits`, `created_at`, `path`. Unique on `(run_id, artifact_type)`.
- The file is the source of truth. The index is for queries. Every read re-hashes the
  payload and envelope against the index; `verify_all()` is the startup check and also
  fails on any artifact file that is not indexed. Any mismatch raises
  `ArtifactIntegrityError`, and the pipeline refuses to run.
- **One decision log.** BUILD.md §4's decision-log line format and the dashboard's
  decision view are projections over these artifacts. They are not written separately.

### 7.1 Reasoning ledger

The `reasoning` table in `index.sqlite` is the record of *why*: one row per decision,
written in the same transaction as the artifact. It is what the dashboard's decision
view reads.

| Column | Content |
|---|---|
| `seat`, `stage`, `model`, `outcome`, `session_id` | Who decided, with which model, and whether it was their own answer or a default |
| `subject`, `symbol` | What the decision is about. `symbol` is filled for every per-name row, including auditor and executor rows (resolved from their input artifacts), so one name's history reads across all seats |
| `action` | `keep`, `veto`, `veto_accept`, `veto_override`, `gross_scale_0.5`, `pause`, `approve`, `shrink_to_4`, `reject`, `activate`, `submitted`, `blocked`, `summary` |
| `codes`, `confidence`, `evidence_refs` | The structured reason |
| `note`, `rationale` | The written reason |
| `raw_refs` | The verbatim responses behind the row |

- Subjects that are not names: `book` (PM scale or pause), `kill_switch`, and `cycle`
  (each seat's summary).
- The S6 gate writes a `blocked` row for every order it stops (`auditor_reject`,
  `coerced_reject`, `engine_block`, `kill_switch`), so the dashboard can show why an
  order the agents approved still did not go out.
- `ArtifactStore.reasoning(run_id=, seat=, symbol=, subject=, cycle_date=)` is the query
  API. `tools/reasoning_log.py` prints it, for example `--symbol TSLA`.
- The table is a projection. `rebuild_reasoning()` regenerates it from the verified
  artifact files, and the artifacts win if they ever disagree.
- **What it cannot hold:** a model's private thinking. Hosted models don't expose
  internal reasoning tokens; the ledger holds what the agent writes out. The full
  Qoder session transcript, fetched by `session_id` and archived under the run folder,
  is the remaining piece and waits on the Spike 0 return path (§12 Q1).

---

## 8. Effect on agent input and output quality

### 8.1 Output

- **Small and comparable.** A typical `researcher_review` for 24 names, mostly `keep`, is
  a few hundred tokens. Outputs look the same from day to day and model to model, so they
  can be compared directly.
- **Fewer ways to be wrong.** P1 and P2 remove whole error classes: wrong side, wrong
  quantity, contradicting summary fields, hallucinated symbols.
- **Measured reliability.** `outcome` per seat per day gives a direct reliability number.
  If a Fast-tier model defaults more than about 1 in 5 cycles in dry runs, move that seat
  up a tier before the window. That is a cost decision based on data rather than guesses.

### 8.2 Input

- The contracts define what the context pack has to provide: a scope list, an
  evidence index whose IDs the Researcher cites, and for the auditor the `order_plan`.
  This layer defines only the **pack index** (`pack_sha256`, `built_at`, `evidence[] of
  {ref, kind, symbol, source, as_of}`). The pack builder that fills it is the next build.
- **The agent-side no-look-ahead rule is "nothing after the pack was built".** Each
  evidence item's `as_of` (UTC timestamp) must be at or before the pack's `built_at`.
  The cutoff is deliberately *not* the run's bar `data_cutoff`: that is the last
  completed session, and the Researcher's most useful evidence is overnight news from the
  run day itself.
- L2 rejects unscoped evidence and evidence tied to another symbol (a TSLA headline
  cannot justify an AAPL veto). The runner binds known Moomoo symbol tools explicitly,
  exact-ticker `keyword` searches, and single-symbol quote `code_list` requests. Broad
  searches, multi-symbol batches and option-contract lookups do not acquire an equity
  binding; fetch a separately scoped item before citing it for an equity veto.

### 8.3 What becomes measurable after the window

Each item below can be computed purely from stored artifacts:

| Question | Computed from |
|---|---|
| Did vetoes help? | Vetoed names' forward return vs. kept names, signed by side, from `signal_book.reference_price` |
| Does confidence mean anything? | Same, split by `confidence` |
| Were PM overrides right? | Overridden names' forward return vs. accepted vetoes |
| What did the auditor change? | `approved_list` final qty vs. `order_plan` qty, by `audit_code` |
| Did the auditor and the engine agree? | `AuditCode` vs. engine `RiskCheckCode` per order |
| What did each seat cost? | Index `tokens_*` / `cost_credits` by producer and day |
| How reliable was each model? | `outcome` counts by seat and model |

With 8 sessions this is not statistically significant, and the deck should say so. What
matters for judging is that the system is built to measure its own agents. Most entries
won't be.

---

## 9. Effect on the kind of strategy we can run

The contracts lock in the shape of the strategy. That is deliberate:

- **The signal makes every positive decision.** Names, direction and size come from the
  frozen DSL strategy. That fits a cross-sectional long/short ranking over a fixed
  universe, rebalanced weekly, which is what BUILD.md specifies. A news-driven or
  discretionary strategy cannot be expressed: no contract can add a name. That is the
  point. The live book stays the book the backtest measured, so the backtest evidence
  still describes what is trading.
- **Agents act as a subtractive risk overlay.** Their value comes from avoiding tail
  events (earnings, halts, fraud, squeezes), not from alpha generation. `VetoCode` is
  written around those events. Judges can evaluate this claim, and §8 can measure it.
- **The strategy has to survive losing names.** Up to 10 vetoes, plus net-exposure
  re-scaling (§5.2), mean the sizing rule must hold down to 40 eligible names. It does
  (BUILD.md §4 sizing rule). Any future strategy plugged into these contracts must pass
  the same check.
- **Any frozen strategy plugs in unchanged.** Contracts refer to `strategy_hash`, not to
  strategy internals. Swapping in a different frozen DSL strategy changes none of this
  layer. That is the reusability claim for the 15% criterion.
- **Out of scope by construction:** options (no contract field), intraday trading (one
  cycle per day, `cycle_date` key), leverage increases (scale enum tops out at 1.0).

---

## 10. Effect on the project outcome

| Judging criterion | Weight | What this layer contributes |
|---|---|---|
| Qoder & Cloud Agent usage | 30% | Four separate seats with typed, versioned interfaces; per-call model, token and cost records; schema files as Qoder output specs; a measured reliability number per seat |
| Strategy & risk design | 30% | Down-only authority enforced by schema; safe defaults; auditor plus engine layered checks; a kill switch only humans clear; broker-truth reconciliation; injection containment |
| Risk-adjusted return | 25% | Indirect. Keeps the live book equal to the backtested one, and halves risk rather than trading blind when a seat fails. Mainly protects against agent-caused losses. |
| Reusability & docs | 15% | Exported JSON Schemas, stub harness as a runnable demo with no private modules, one artifact format behind the dashboard and decision log |

**Risks this design introduces, and how to watch them**

| Risk | Signal | Response |
|---|---|---|
| Seats default often, so the agents add nothing | `outcome = defaulted` rate in dry runs | Raise model tier, tighten prompt, before the window |
| Researcher rubber-stamps (never vetoes) | Veto rate is zero across dry runs on known event days | Seed the dry run with a past earnings-day pack and check the veto fires |
| Researcher over-vetoes | Frequent policy halts | Review codes and evidence; the cap holds in the meantime |
| Chained sessions are too slow for the slots | Stage latency in dry runs | All LLM stages are pre-market with slack; drop to fewer seats only if a dry run misses |
| Qoder doesn't expose tokens or cost | Null fields | Fall back to credit balance deltas per run; say so in the deck |
| Envelope or enums need a change mid-window | — | Additive only (new optional fields, new codes at a new `schema_version`) and only at a weekend boundary |

---

## 11. Module layout and build checklist

```
src/foundry/artifacts/
  __init__.py
  types.py          # §5.0 enums, ARTIFACT_SPEC (type -> stage, producer)
  envelope.py       # RunStamp, AgentCall, Envelope; build_envelope(); ref_to(); hashing via core.ids
  contracts.py      # ResearcherReview, PmDecision, RiskReview, ExecutionReport (Pydantic v2)
  records.py        # record dataclasses + TypeAdapters over existing domain types
  pack.py           # ContextPackIndex (index only; builder is the next layer)
  validate.py       # ValidationContext; parse_agent_output: L1/L2/L3 -> model | Malformed | PolicyHalt
  defaults.py       # safe default per seat, built from the same ValidationContext
  ingest.py         # ingest_agent_output: validate -> one retry -> default -> stamp -> store
  gate.py           # S6 binding rules (merge_gate) + auditor kill-switch activation
  store.py          # write-once files + SQLite index; hash check on every read; verify_all
  schema_export.py  # writes schemas/<artifact_type>.schema.json + envelope.schema.json
  reasoning.py      # reasoning ledger rows: one per decision, projected from artifacts
  stub.py           # stub harness: full S1..S8 with canned agents, three scenarios
src/foundry/domain/reconciliation.py   # Reconciliation, ReconBreak (frozen dataclasses)
schemas/                               # generated, committed, freshness-tested
tests/artifacts/
  test_contracts.py                    # contract conditional rules, record round-trips
  test_pipeline.py                     # L1-L3, ingest, store, gate, stub scenarios, schemas
tools/stub_run.py                      # CLI: run all stub scenarios, then verify_all
tools/reasoning_log.py                 # CLI: print the reasoning ledger by run, seat or symbol
```

The stub harness lives in the package (`stub.py`) so tests can run it; `tools/stub_run.py`
is a thin CLI. Contract fixtures are inline in the tests rather than JSON files.

### Checklist (in build order)

- [ ] **0. Finish Spike 0** (BUILD.md §4): cloud-session leg, return path to the Mac,
      transport A or B, two vaults. Record the results in BUILD.md §11.
      *Done already:* `remark`/`text` round-trips on buy and sell
      (`sf-spike0-intent-001/002`); match on `order_id` + `text`, not symbol + market.
- [x] **1. `types.py` + `envelope.py`** — enums, envelope with the agent call block,
      canonical hashing via `core.ids`, run-scoped artifact IDs.
- [x] **2. `contracts.py`** — four models, `extra="forbid"`, `frozen=True`, conditional
      field rules as model validators.
- [x] **3. `records.py` + `domain/reconciliation.py`** — record dataclasses over existing
      domain types; no new order type. `approved_list` splits `orders` from `blocked`.
- [x] **4. `pack.py`** — pack index with `built_at` cutoff; evidence `as_of` must not be
      later.
- [x] **5. `validate.py` + `defaults.py` + `ingest.py`** — L1, L2, L3; `MalformedArtifact`
      vs `PolicyHalt`; one errors-only retry; default per seat. Tested: 11 vetoes is a
      stored, valid halt; invented symbols, missing coverage, foreign evidence and
      non-shrinking shrinks are malformed; two malformed attempts give the default with
      `outcome = defaulted` and both raw responses saved; no response defaults without a
      retry.
- [x] **6. `store.py`** — write-once slots, SQLite index with outcome/model/tokens/cost,
      hash check on read, `verify_all`. Tested: same payload on two days is two artifacts;
      a different payload in the same slot conflicts; a tampered file and an unindexed
      file both fail; a stale `inputs` hash is refused.
- [x] **7. `schema_export.py`** — `schemas/*.json` committed; a test fails if they drift.
- [x] **8. Stub harness** — S1 to S8 through `ingest_agent_output` with a real `inputs`
      chain. Scenarios: `clean` (veto, shrink, execute), `researcher_malformed` (prose, then
      bad JSON, then default), `kill_switch` (auditor activates it, nothing that adds risk
      is approved, Executor never called). Tested that every `inputs` ref resolves and
      `verify_all` passes.
- [x] **9. Reasoning ledger** — `rationale`, `kill_rationale` and `summary` fields; every
      raw response kept; `reasoning` table with a row per decision and gate block; query
      API, CLI and rebuild. Tested: rows per decision, one symbol across seats, kill switch
      and gate blocks recorded, rebuild matches.
- [ ] **10. Session transcript archive** — fetch by `session_id` after each seat. Waits
      on the Spike 0 return path.
- [x] **Done** — `uv run --extra dev pytest` (318 passed), `ruff check` and
      `ruff format --check` clean on the artifact layer.

Items 1 to 3 can be built in parallel with Spike 0. Item 6's wiring to a live return
path waits for Spike 0.

---

## 12. Decisions and open questions

### Decided

1. **PM can override vetoes, with an `OverrideCode`.** BUILD.md §3: the PM "accepts or
   drops each veto." Overrides are counted and scored (§8.3).
2. **`execution_report` is one artifact per cycle.** Unfilled balances are cancelled at
   cycle end (BUILD.md §4), so each order ends in one state. Event-level detail comes from
   the broker read in `broker_results`, so the audit trail loses nothing.
3. **Ledger and artifact store live on the Mac.** Cloud sessions return payloads; the Mac
   validates, stamps and stores. `store.py` takes input instead of producing it, so it
   works with any return path.
4. **`gross_scale 0.0` flattens; `pause` holds.** They are different actions (§5.2).
5. **Vetoes never trigger backfill.** The planner shrinks the heavier side to keep net
   exposure at or below 0.20 (§5.2).
6. **Schema changes during the window are additive only,** at a new `schema_version`,
   at a weekend boundary.

### Open

| # | Question | Settled by | Blocks |
|---|---|---|---|
| Q1 | Return path from a cloud session to the Mac (session log via PAT?) | Spike 0 cloud leg | Live wiring of `store.py` |
| Q2 | Transport A or B | Spike 0 | Whether `execution_report` is agent or record |
| Q3 | Can one Moomoo ID authorise two vaults with different scopes? | Spike 0 | Executor isolation claim |
| Q4 | Can the Mac trigger a Qoder session with a given input and wait for it, or only schedules? | Spike 0 / Qoder docs | §3 chaining; fallback is one session running several seats in sequence, with the same contracts |
| Q5 | Does Qoder expose tokens and cost per session? | Qoder docs / session log | Agent call block cost fields (nullable until then) |
| Q6 | What dry-run default rate per seat counts as acceptable? Proposed: ≤1 in 5 | Han, after first dry runs | Model tier per seat |

---

## 13. Non-goals (this layer)

- No agent prompts, Qoder templates, vaults or schedules. Those are deployment.
- No context-pack builder. Only its index format (§8.2).
- No counterfactual scoring code. Only the fields it needs (§8.3).
- No monitor, reporter or Discovery contracts (§5.6).
- No options, intraday, or multi-strategy support.

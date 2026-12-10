# Architecture

Foundry is a paper-only, intraday equities long/short system. Four LLM agents on Qoder
Cloud give judgments; deterministic Python decides whether any order reaches the Moomoo
paper broker. This page is the map. The full reasoning, with a citation for every claim,
is in a private onboarding wiki that is not part of this public edition.

## The daily cycle

One durable state machine, `CycleRunner` ([`src/foundry/ops/cycle.py`](../src/foundry/ops/cycle.py)),
runs at 07:20 ET on a single Azure VM. Each stage is a durable claim in SQLite, so a crash
replays finished stages and re-runs only unfinished ones.

```mermaid
flowchart TD
    PF["06:30 preflight<br/>live ledger vs broker check, read-only"] --> G
    G{"pre-trade guard<br/>reconcile ledger vs broker"}
    G -- "clean" --> S1["S1 Signal book · code<br/>frozen universe, point-in-time data"]
    G -- "any break" --> SUS["SUSPEND (sticky)<br/>owner clears"]
    G -- "unauthorised broker order" --> KILL["KILL SWITCH (sticky)<br/>owner clears"]
    S1 --> S2["S2 Researcher · agent<br/>keep / veto, cited evidence"]
    S2 --> S3["S3 PM · agent<br/>scale 1.0 / 0.5 / 0.0, pause"]
    S3 --> S4["S4 Order planner · code<br/>sizes every order"]
    S4 --> S5["S5 Risk Auditor · agent<br/>approve / shrink / reject"]
    S5 --> S6["S6 Approved list · code<br/>risk engine re-check, pricing"]
    S6 --> S7["S7 Executor · agent + code gate<br/>each order confirmed, claimed first"]
    S7 --> S8["S8 Reconcile · code<br/>broker truth, seal the run"]
    S8 --> EOD["EOD · code<br/>reconcile, NAV, drawdown monitor"]
    S8 -- "break" --> SUS
    S8 -- "unauthorised order" --> KILL
```

If a seat fails, its stage falls back to a designed conservative default, and the most
restrictive default applies when several seats fail ([`src/foundry/ops/policy.py`](../src/foundry/ops/policy.py)):

| Seat defaults | Effect |
|---|---|
| Researcher | freeze new entries; exits still run |
| PM | full S1 sizing, no pause (the Auditor and gate still run) |
| Risk Auditor | reject every entry; keep exits |

## Trust boundaries

```mermaid
flowchart LR
    subgraph cloud["Qoder Cloud · one session per seat"]
        R[Researcher v6]
        P[PM v4]
        A[Risk Auditor v6]
        E[Executor v2]
    end
    subgraph vm["Azure VM · deterministic Python"]
        C[CycleRunner]
        GATE["OrderConfirmGate<br/>exact match + durable claim"]
        LED[("Ledger · SQLite WAL<br/>append-only")]
        REC[Reconciler]
        KS[("Kill switch")]
    end
    M[("Moomoo paper account<br/>via Moomoo MCP")]
    C -- "scoped inputs" --> R & P & A & E
    R & P & A -- "schema-validated submissions" --> C
    E -- "sim_trade_input_order (always_ask)" --> GATE
    GATE -- "allow once / deny" --> E
    E -- "paper order" --> M
    GATE --> LED
    M -- "positions, orders, cash (read)" --> REC
    REC --> LED
    REC --> KS
```

- **Agents hold no authority.** Inputs are built by code. Outputs go through a typed
  submit tool with a committed JSON Schema ([`schemas/`](../schemas/)) plus cross-field
  validation. Prose fields are for display only.
- **Least privilege at the platform.** MCP defaults to deny for every seat. Real-money,
  crypto and order-modify tools are explicitly denied. Built-in tools, skills and child
  agents are off. Only the Executor holds the trade-scoped vault, and its two order
  tools are `always_ask` ([`AGENTS.md`](../AGENTS.md)).
- **The gate is the only door.** `OrderConfirmGate`
  ([`src/foundry/cloud/gate_confirm.py`](../src/foundry/cloud/gate_confirm.py)) allows a
  call only when every argument equals an approved, priced order. Quantity and price are
  compared with decimal equality. The gate writes a durable claim *before* allowing the
  call and never releases it, so an order reaches the broker at most once.
- **Broker truth wins.** The reconciler
  ([`src/foundry/broker/reconcile.py`](../src/foundry/broker/reconcile.py)) compares the
  ledger with the broker before trading, after execution and at end of day:
  - any break suspends the strategy;
  - a broker order no claim authorised trips the kill switch;
  - only the owner can clear either one.

## Components

| Component | Owns | Code |
|---|---|---|
| `CycleRunner` | S1–S8 state machine, stage claims, degradation | `src/foundry/ops/cycle.py` |
| `SeatRunner` | Qoder session lifecycle, submission validation | `src/foundry/cloud/runner.py` |
| Seat deployer | pinned, hashed, drift-checked agent definitions | `src/foundry/cloud/deploy.py` |
| `OrderConfirmGate` | last barrier before any broker write | `src/foundry/cloud/gate_confirm.py` |
| Planner | deterministic order intents | `src/foundry/portfolio/planner.py` |
| Pricing | marketable limits, 3% collar, 5-minute quote age | `src/foundry/ops/pricing.py` |
| `LedgerStore` | append-only submissions, fills, fees, financing | `src/foundry/ledger/store.py` |
| Reconciler | ledger vs broker; fee and financing inference | `src/foundry/broker/reconcile.py` |
| Kill switch | durable halt, owner-only clear | `src/foundry/risk/kill_switch.py` |
| Telemetry | NAV, decision log, dashboard snapshots | `src/foundry/telemetry/` |

The trust leaves (`ledger`, `artifacts`, `ops/progress`, `risk/kill_switch`) depend on
nothing above them, so a seat or broker failure cannot corrupt the money record.

## Deployment

```
Mac (development, dry runs, deploys) ──git push──▶ GitHub ──git pull──▶ Azure VM
                                                                         systemd timers:
                                                                           06:30 preflight
                                                                           07:20 cycle
                                                                           after close: EOD
                                                                           nightly: rehearsal, backup
VM ──snapshot JSON──▶ private Azure Blob ──read──▶ dashboard (Next.js on Vercel)
```

The infrastructure runbook and hosting decisions are private and not part of this
public edition.

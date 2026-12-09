# Foundry

**Deterministic multi-agent trading architecture with fail-closed risk controls.**

[![tests](https://github.com/JWHaan/foundry-submission/actions/workflows/tests.yml/badge.svg)](https://github.com/JWHaan/foundry-submission/actions/workflows/tests.yml)
![Python 3.12](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white)
![Paper trading only](https://img.shields.io/badge/broker-Moomoo%20paper%20only-555)
![Agents: Qoder Cloud](https://img.shields.io/badge/agents-Qoder%20Cloud-6E40C9)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

> **Agents decide *what*. Code decides *whether*.**
>
> Four LLM agents read the market and give narrow, schema-checked judgments. Deterministic
> Python sizes every order, enforces every limit, writes a durable claim before anything
> reaches the broker, and reconciles against broker truth before it trusts anything.

> **Public submission edition.** The frozen strategy, its parameters, live configuration, cloud IDs and
> infrastructure scripts are withheld, along with the tests that depend on them.
> Deck: [live](https://jwhaan.github.io/foundry-submission/docs/submission/) · [PDF](docs/submission/foundry-deck.pdf) · [submission details](docs/submission/README.md)

Built for the Moomoo x Qoder AI Trading Agent Challenge (November 2026). It trades a
US-equities long/short book on a Moomoo **paper** account from one Azure VM, and the four
agents run on Qoder Cloud.

## Architecture

```mermaid
flowchart LR
    subgraph agents["Qoder Cloud · one pinned, least-privilege session per seat"]
        R["Researcher v6<br/>keep / veto names"]
        P["PM v4<br/>scale 1.0 · 0.5 · 0 / pause"]
        A["Risk Auditor v6<br/>approve · shrink · reject"]
        E["Executor v2<br/>copies approved orders"]
    end
    subgraph code["Deterministic core · Python on the VM"]
        G0{"pre-trade<br/>reconciliation guard"}
        S1["S1 signal book"]
        S4["S4 planner<br/>sizes every order"]
        S6["S6 risk engine<br/>limits · pricing · collar"]
        GATE["confirmation gate<br/>exact match → claim"]
        WAL[("ledger + claims<br/>SQLite WAL, append-only")]
        S8{"S8 / EOD<br/>reconciliation"}
    end
    M[("Moomoo MCP<br/>paper account")]

    G0 -- clean --> S1 --> R --> P --> S4 --> A --> S6 --> E
    E -- "sim_trade_input_order<br/>always_ask" --> GATE
    GATE -- "claim written first" --> WAL
    GATE -- "allow once" --> E
    E --> M
    M -- "positions · orders · cash" --> S8 --> WAL
    G0 -. "break → SUSPEND · rogue order → KILL" .-> HALT["halt<br/>owner clears"]
    S8 -.-> HALT
```

| Guarantee | How |
|---|---|
| Agents cannot add risk | Seat outputs, validated against closed schemas, can only remove names, shrink the book or shrink an order. Code sizes everything. |
| No order is sent twice | A SQLite claim is written before each broker call and never released, even on a timeout or crash. |
| No order the code did not approve | The Executor's order tool is `always_ask`. The gate allows a call only when every field equals an approved order. |
| No real money | Real-money, crypto and order-modify tools are explicitly denied in every agent definition, and the gate refuses them by name. |
| Broker truth wins | The ledger is reconciled with the broker before trading, after execution and at end of day. A break suspends; an unauthorised order trips the kill switch. Only the owner clears either. |

More detail: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) ·
[decision log](docs/DECISION_LOG.md) · [agent register](AGENTS.md)

## Quickstart (30 seconds, offline)

```bash
uv sync --extra dev
uv run python scripts/e2e_rehearsal.py
```

This runs one full S1–S8 cycle against in-memory fakes on the production code paths: no
network, no tokens, no broker orders. It injects three faults:

- a malformed order, which is withheld while its companions proceed;
- a fill that grows across two observations, with a broker fee on each;
- a broker rejection.

It ends with `PASS overall 19/19 checks`.

Other things you can run without credentials:

```bash
uv run python -m foundry.cloud.deploy                             # preview all four agent definitions; no token, no writes
uv run python tools/reasoning_log.py --root data --run <run_id>   # agent reasoning for a run (needs a local ledger)
uv run --extra dev pytest                                         # full suite
```

## Use it with your own strategy: `foundry-exec`

Foundry is the execution side of a trading system; the strategy it traded stays private.
[`reusable/`](reusable/) packages that execution layer so anyone can put their own
strategy behind it, on any broker:

```bash
pip install "git+https://github.com/JWHaan/foundry-submission#subdirectory=reusable"
foundry-exec demo    # five offline trading days with injected failures, no keys needed
```

You write a class that returns target weights. `foundry-exec` sizes every order, applies
hard limits, writes a claim before anything reaches the broker, sends each order at most
once, reconciles before and after every session, and halts on anything it cannot
explain. Brokers included: an offline paper simulator, **Alpaca paper trading** and
Moomoo paper trading. An optional `JsonReviewer` lets any LLM veto or shrink, never add.
No dependencies beyond the standard library. See the
[foundry-exec README](reusable/README.md).

## Production incidents

Every incident becomes a regression test before its fix counts as done. Write-ups are in
[`docs/incidents/`](docs/incidents/).

**[27 Nov 2026: pre-trade guard halt](docs/incidents/2026-11-27-guard-recon-break.md)**
The final session's guard found five ledger-versus-broker breaks:

- four refused order claims from 24 Nov, re-raised by a session-scoping bug;
- a $5.82 cash drop with no order, consistent with overnight short financing.

The guard suspended the strategy before any agent ran or any order was sent. Both causes
were fixed and tested the same morning (`903b9028`) without widening the cash tolerance.

| Date | Incident |
|---|---|
| 20 Nov | [One malformed ticker failed the whole order batch](docs/incidents/2026-11-20-batch-crash.md): failures are now isolated per order |
| 23 Nov | [Researcher lost its scope to context compaction](docs/incidents/2026-11-23-researcher-default.md): conservative default applied; scope recovery added |
| 27 Nov | [Guard halt on session scoping and non-trade cash](docs/incidents/2026-11-27-guard-recon-break.md) |

## Repository layout

| Path | Contents |
|---|---|
| `src/foundry/` | Production code. The trust leaves (`ledger`, `artifacts`, `ops/progress`, `risk/kill_switch`) have no upward dependencies |
| `tests/` | Failure-mode specifications, written with fakes, not mocks |
| `agents/` | The four seat prompts and configs, deployment registry withheld |
| `schemas/` | JSON Schemas for each seat's submit tool |
| `configs/` | Risk limits, universe overrides, example token file |
| `strategies/` | A synthetic demo strategy for tests, not the traded one |
| `tools/` | Operator entry points: `run_cycle`, `run_eod`, `preflight`, `prepare_market_data`, `clear_kill_switch`, `reasoning_log` |
| `scripts/` | Offline rehearsals and backup verification |
| `dashboard/` | Read-only Next.js operations dashboard |
| `reusable/` | `foundry-exec`: the execution layer as a package (bring your own strategy and broker), plus the seat templates |
| `docs/` | [Architecture](docs/ARCHITECTURE.md), [decisions](docs/DECISION_LOG.md), [incidents](docs/incidents/), `onboarding`, `contributor guide`, `infrastructure` |
| `AGENTS.md` | Agent register and the deployment history, appended by the deployer |
| `ARTIFACTS.md` | The artifact contract (cited throughout `src/foundry/artifacts/`) |

## Operating

Production ran on an Azure VM under systemd timers (`infra/`, withheld here):

- 06:30 ET preflight, including a read-only live reconciliation;
- 07:20 ET cycle;
- end of day after the close;
- nightly rehearsal and backup.

Every job goes through `infra/bin/foundry-job`. Both are withheld from this edition.

## Configuration and secrets

Copy [`.env.example`](.env.example) to `.env` and fill it in:

- the Qoder token;
- the path to the Moomoo OAuth token file (format in
  [`configs/moomoo_token.example.json`](configs/moomoo_token.example.json));
- the data directory;
- the telemetry upload SAS.

Secrets, tokens, keys, SQLite stores and their WAL files are git-ignored. The Moomoo token
used by code is read-only (`quote:read trade:read`). Paper orders are placed only by the
Executor seat, through its own trade-scoped Qoder vault.

## License

[MIT](LICENSE).

---

Paper trading only. Nothing here is investment advice.

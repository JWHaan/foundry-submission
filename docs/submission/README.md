# Foundry submission

**Autonomous multi-agent trading system with deterministic, fail-closed risk gating.**

| Item | Link |
|---|---|
| Repository | https://github.com/JWHaan/foundry-submission |
| Live deck | https://jwhaan.github.io/foundry-submission/docs/submission/ |
| Deck PDF | [foundry-deck.pdf](foundry-deck.pdf) (Google Drive fallback: to be added) |
| Demo video | To be added |

## Description (max 1000 characters)

<!-- desc:start -->
Foundry is an autonomous multi-agent system that traded US equities long/short on a Moomoo paper account, built for the Moomoo x Qoder AI Trading Agent Challenge. Agents decide what; deterministic code decides whether. Four Qoder Cloud agents (Researcher, PM, Risk Auditor, Executor) give narrow, schema-checked judgments: they can veto names, scale the book down, or shrink orders, never add risk. Python sizes every order, runs 23 risk checks, and writes a durable SQLite claim before any broker call, so none is sent twice. Broker truth is reconciled before trading, after execution and at end of day; an unexplained break suspends trading until a human clears it. It ended the contest at +0.097% (12:30 ET marks) with 0.065% max drawdown and no unauthorised orders, placing orders in 1 of 5 sessions. On 27 Nov the guard found five breaks and halted before any order was sent. The public repo contains the sanitised code and tests; the strategy and live configuration stay private.
<!-- desc:end -->

---
marp: true
theme: default
paginate: true
size: 16:9
title: Foundry
description: Deterministic risk and execution harness for multi-agent trading. Moomoo x Qoder AI Trading Agent Challenge, November 2026.
footer: "FOUNDRY · MOOMOO x QODER AI TRADING AGENT CHALLENGE · PAPER ACCOUNT"
style: |
  :root {
    --bg:#181817; --card:#222220; --line:#333330; --fg:#EDEDEC; --dim:#A1A19F;
    --ok:#10B981; --warn:#F59E0B; --bad:#F43F5E; --info:#06B6D4;
    --mono:"Geist Mono","JetBrains Mono",Consolas,ui-monospace,monospace;
    --sans:Inter,system-ui,-apple-system,"Segoe UI",sans-serif;
  }
  section { background:var(--bg); color:var(--fg); font-family:var(--sans); font-size:19px; line-height:1.38; padding:38px 52px 50px; justify-content:flex-start; }
  section::after { font-family:var(--mono); color:var(--dim); font-size:12px; }
  footer { font-family:var(--mono); color:#6E6E6B; font-size:11px; letter-spacing:1px; left:52px; bottom:18px; }
  h1 { font-family:var(--mono); font-size:64px; font-weight:700; letter-spacing:-2px; color:var(--fg); margin:0; }
  h2 { font-family:var(--mono); font-size:13px; font-weight:600; letter-spacing:2.5px; text-transform:uppercase; color:var(--info); margin:0 0 4px; }
  h3 { font-family:var(--sans); font-size:29px; font-weight:700; letter-spacing:-0.4px; color:var(--fg); margin:0 0 16px; }
  p { margin:6px 0; }
  strong, b { color:var(--fg); font-weight:700; }
  code { font-family:var(--mono); background:#2B2B28; color:var(--fg); border-radius:4px; padding:1px 5px; font-size:0.82em; }
  pre { background:var(--card); border:1px solid var(--line); border-radius:10px; margin:0; padding:12px 16px; font-size:13.5px; line-height:1.4; }
  pre code { background:transparent; padding:0; font-size:1em; }
  table { border-collapse:collapse; width:100%; font-size:15px; margin:0; }
  table tr, table tr:nth-child(2n), table td, table th { background:transparent !important; color:var(--fg); }
  table thead th { font-family:var(--mono); font-size:11px; letter-spacing:1.5px; text-transform:uppercase; color:var(--dim); font-weight:600; text-align:left; }
  td, th { padding:6px 10px; border:none !important; border-bottom:1px solid var(--line) !important; }
  ul { margin:4px 0 0; padding-left:18px; }
  li { margin:2px 0; }
  .g2 { display:grid; grid-template-columns:repeat(2,1fr); gap:16px; }
  .g3 { display:grid; grid-template-columns:repeat(3,1fr); gap:16px; }
  .g4 { display:grid; grid-template-columns:repeat(4,1fr); gap:16px; }
  .g5 { display:grid; grid-template-columns:repeat(5,1fr); gap:12px; }
  .wide { display:grid; grid-template-columns:3fr 2fr; gap:16px; }
  .sp { margin-top:16px; }
  .card { background:var(--card); border:1px solid var(--line); border-radius:10px; padding:14px 16px; font-size:15.5px; }
  .card.ok { border-top:3px solid var(--ok); }
  .card.warn { border-top:3px solid var(--warn); }
  .card.bad { border-top:3px solid var(--bad); }
  .card.info { border-top:3px solid var(--info); }
  .k { display:block; font-family:var(--mono); font-size:11px; letter-spacing:1.5px; text-transform:uppercase; color:var(--dim); margin-bottom:6px; }
  .n { display:block; font-family:var(--mono); font-size:32px; font-weight:700; letter-spacing:-1px; line-height:1.1; }
  .l { display:block; font-size:13px; color:var(--dim); margin-top:4px; }
  .t-ok { color:var(--ok); } .t-warn { color:var(--warn); } .t-bad { color:var(--bad); } .t-info { color:var(--info); } .t-dim { color:var(--dim); }
  .pill { display:inline-block; font-family:var(--mono); font-size:11.5px; font-weight:600; letter-spacing:0.5px; padding:2px 9px; border-radius:999px; border:1px solid; vertical-align:2px; }
  .p-ok { color:var(--ok); border-color:rgba(16,185,129,.45); background:rgba(16,185,129,.10); }
  .p-warn { color:var(--warn); border-color:rgba(245,158,11,.45); background:rgba(245,158,11,.10); }
  .p-bad { color:var(--bad); border-color:rgba(244,63,94,.45); background:rgba(244,63,94,.10); }
  .p-info { color:var(--info); border-color:rgba(6,182,212,.45); background:rgba(6,182,212,.10); }
  .p-dim { color:var(--dim); border-color:var(--line); background:transparent; }
  .step { background:var(--card); border:1px solid var(--line); border-radius:8px; padding:8px 10px; font-size:13px; }
  .step b { display:block; font-family:var(--mono); font-size:12px; margin-bottom:2px; }
  .agent { border-color:rgba(6,182,212,.55); }
  .agent b { color:var(--info); }
  .code b { color:var(--fg); }
  .row9 { display:grid; grid-template-columns:repeat(9,1fr); gap:6px; }
  .thesis { font-family:var(--mono); font-size:22px; border-left:3px solid var(--info); padding:6px 0 6px 18px; margin:22px 0; }
  .note { font-size:13.5px; color:var(--dim); margin-top:12px; }
  section.cover { justify-content:center; }
---

<!-- _class: cover -->
<!-- _paginate: false -->

## Moomoo x Qoder AI Trading Agent Challenge · November 2026

# Foundry

<p class="t-dim">Deterministic risk and execution harness for multi-agent trading</p>

<div class="thesis">Agents decide <span class="t-info">what</span>. Code decides <span class="t-ok">whether</span>.</div>

<div class="g4">
<div class="card info"><span class="n">4</span><span class="l">pinned Qoder Cloud seats, least privilege</span></div>
<div class="card ok"><span class="n t-ok">0</span><span class="l">unauthorised broker orders</span></div>
<div class="card ok"><span class="n">0.065%</span><span class="l">max drawdown from peak</span></div>
<div class="card ok"><span class="n">56/56</span><span class="l">kit tests green in CI</span></div>
</div>

<p class="note"><span class="pill p-dim">PAPER ACCOUNT</span> <span class="pill p-dim">MIT</span> &nbsp; Han Jia Wei (JWHaan) · github.com/JWHaan/foundry-submission</p>

<!--
Open with the thesis: Foundry is a safety architecture first and a strategy second.
Everything that follows is evidence for one claim: an LLM can contribute judgment
without ever holding the authority to add risk.
-->

---

## Problem & philosophy

### LLMs are stochastic. Broker plumbing is not forgiving.

<div class="g3">
<div class="card bad">
<span class="k t-bad">The vibe-coded agent</span>
<ul>
<li>The agent holds the order tool</li>
<li>The prompt <i>is</i> the risk policy</li>
<li>A timeout retry can send an order twice</li>
<li>Cash drift is "close enough"</li>
<li>Whoever halts it can also resume it</li>
</ul>
</div>
<div class="card warn">
<span class="k t-warn">What actually broke, on the record</span>
<ul>
<li><b>20 Nov</b> one malformed ticker failed a batch</li>
<li><b>21 Nov</b> undocumented broker status code</li>
<li><b>23 Nov</b> Researcher lost scope to compaction</li>
<li><b>24 Nov</b> transient platform error read as fatal</li>
<li><b>24 Nov</b> broker refused 4 REIT shorts</li>
<li><b>27 Nov</b> $5.82 cash moved with no order</li>
</ul>
</div>
<div class="card ok">
<span class="k t-ok">Foundry</span>
<ul>
<li>Agents may only <b>remove or shrink</b></li>
<li>Code sizes, limits and prices every order</li>
<li>Durable claim before every broker call</li>
<li>Broker truth reconciled 3× a day</li>
<li>Halts are cleared by a <b>human</b> only</li>
</ul>
</div>
</div>

<p class="note">Every item in the middle column became a regression test before its fix counted as done.</p>

<!--
The middle column is the evidence: six real failures in five live sessions, each in
docs/incidents or the decision log. Hallucinated sizes and duplicate sends did not
happen live; they are guarded by design and exercised in tests.
-->

---

## Architecture

### Four agent seats between deterministic gates

<div class="row9">
<div class="step code"><b>G0</b>guard: ledger vs broker</div>
<div class="step code"><b>S1</b>signal book</div>
<div class="step agent"><b>S2</b>Researcher keep / veto</div>
<div class="step agent"><b>S3</b>PM scale / pause</div>
<div class="step code"><b>S4</b>planner: hashed intents</div>
<div class="step agent"><b>S5</b>Auditor approve / shrink</div>
<div class="step code"><b>S6</b>risk engine limits · collar</div>
<div class="step agent"><b>S7</b>Executor + gate → WAL claim</div>
<div class="step code"><b>S8</b>reconcile vs broker</div>
</div>

<p class="note"><span class="pill p-info">AGENT</span> narrow, schema-checked judgment &nbsp; <span class="pill p-dim">CODE</span> holds every authority. A missing or invalid seat output defaults to veto, pause or reject.</p>

<div class="g4 sp">
<div class="card info"><span class="k">Researcher v6</span><b>qmodel_latest</b> · high<br><span class="t-dim">Keep or veto names · 9 read-only market tools</span></div>
<div class="card info"><span class="k">PM v4</span><b>ultimate</b> · high<br><span class="t-dim">Scale the book 1.0 · 0.5 · 0, or pause</span></div>
<div class="card info"><span class="k">Risk Auditor v6</span><b>ultimate</b> · high<br><span class="t-dim">Approve · shrink · reject each order</span></div>
<div class="card info"><span class="k">Executor v2</span><b>fast</b><br><span class="t-dim">Copies approved orders; order tool is </span><code>always_ask</code></div>
</div>

<!--
S4 turns the book into hashed intents; the write-ahead claim is written at the S7
confirmation gate, immediately before the one allowed broker call. If every agent
failed at once, the cycle would place zero orders, not wrong ones.
-->

---

## Qoder engine & reusable kit

### Pinned, least-privilege seats on a schedule, plus the safety core extracted

<div class="wide">
<div class="g2">
<div class="card info"><span class="k">Deployment discipline</span>
<ul>
<li>Seats pinned by version + SHA-256</li>
<li><b>18</b> deployments in <code>AGENTS.md</code></li>
<li>Closed JSON Schema submit tools</li>
<li>Model routed per seat</li>
</ul></div>
<div class="card bad"><span class="k">MCP permissions</span>
<ul>
<li>Default <b>deny</b></li>
<li>Real-money, crypto, modify: <code>always_deny</code> on every seat</li>
<li>Paper order tool on the Executor only</li>
</ul></div>
<div class="card"><span class="k">Automation · ET, Mon–Fri</span>
<code>00:40</code> rehearsal, real seats<br><code>06:30</code> preflight + live recon<br><code>07:20</code> cycle · <code>16:20</code> end of day<br><code>2 min</code> telemetry publish</div>
<div class="card"><span class="k">Read-only dashboard</span>
Performance · portfolio · trades · cycles · decisions · governance · operations. No broker token, no write path.</div>
</div>
<div class="card ok"><span class="k t-ok">reusable/ · MIT · stdlib only</span>
<div class="g2">
<div><span class="n">30</span><span class="l">files</span></div>
<div><span class="n t-ok">56</span><span class="l">tests, green in CI</span></div>
<div><span class="n">3</span><span class="l">drop-in skills</span></div>
<div><span class="n">4</span><span class="l">seat templates</span></div>
</div>
<ul class="sp">
<li><code>skill_recon_guard.py</code></li>
<li><code>skill_wal_order_gate.py</code></li>
<li><code>skill_moomoo_mcp_adapter.py</code></li>
<li>Templates hash-checked against deployed prompts</li>
</ul>
</div>
</div>

<!--
Qoder is doing real work: per-seat model routing, per-seat MCP allowlists, custom
submit-tool contracts, and a deployer with drift checks and a journaled pending write
so a timeout never replays. Schedules are systemd timers on the VM that open Qoder
Cloud sessions.
-->

---

## Production incident · 27 Nov, final session

### <span class="pill p-bad">GUARD::RECON_DISCREPANCY</span> 07:33:59 ET: the system stopped itself

<div class="g5">
<div class="card bad"><span class="k t-bad">07:34 · Halt</span>5 breaks · <b>0 orders</b> · strategy SUSPENDED · kill switch off</div>
<div class="card warn"><span class="k t-warn">09:18 · Detected</span>Manual status check<br><span class="n t-warn">1h44m</span></div>
<div class="card info"><span class="k t-info">09:41 · Fixed</span>Commit <code>903b9028</code> with regression tests</div>
<div class="card info"><span class="k t-info">09:43 · Deployed</span>Detection to deploy<br><span class="n t-info">25 min</span></div>
<div class="card ok"><span class="k t-ok">12:30 · EOD</span>Reconciliation clean · <b>0 breaks</b> · still SUSPENDED</div>
</div>

<div class="g2 sp">
<div class="card bad"><span class="k">4 × fill_missing · BXP · CPT · ESS · FRT</span>REIT shorts the broker <b>refused on 24 Nov</b> before any order existed. A session-scoping bug judged "after the close" by the reconciling run's date, not the claim's own, so they broke again on 27 Nov. <span class="pill p-ok">FIX</span> claims belong to their own session.</div>
<div class="card warn"><span class="k">1 × cash_mismatch · $5.82</span>Cash fell with no order. That is <b>consistent with</b> short financing on the $29.6k short book (≈3.6%/yr over 2 days; rules: 6.0% p.a.). <span class="pill p-ok">FIX</span> bounded <code>financing</code> ledger event: <b>$5.819</b> booked, cap ≈ $16.85. The tolerance was not widened.</div>
</div>

<p class="note">The REIT refusals caused the four missing-fill breaks; the cash break is consistent with short financing. Positions matched exactly. The final session did not trade.</p>

<!--
Be exact: the four REITs were never held short. Twenty-five minutes is detection to
deployment, not halt to deployment; the 1h44m gap is why alerting is first on the
roadmap. Fail-closed worked: an unexplained $5.82 was enough to stop a $100k book.
-->

---

## Risk management in practice

### Self-imposed limits far inside the contest's, enforced in code

<div class="g3">
<div class="card ok"><span class="k">Largest single name</span><span class="n t-ok">1.19%</span><span class="l">F · Foundry cap <b>5%</b> · contest limit <b>40%</b></span></div>
<div class="card ok"><span class="k">Net exposure</span><span class="n">15.0%</span><span class="l">cap 20%</span></div>
<div class="card ok"><span class="k">Gross exposure</span><span class="n">74.6%</span><span class="l">cap 100%</span></div>
</div>

<div class="g2 sp">
<div class="card"><span class="k">Hard limits · frozen policy</span>

| Limit | Cap | Actual |
|---|---|---|
| Order notional | $10,000 | max fill $1,151.85 |
| Orders per day | 150 (contest 200) | 73 |
| Positions | 100 | 70 |
| Price · market cap | ≥ $1 · ≥ $500M | enforced |

</div>
<div class="card"><span class="k">Zero-trust gates and halts</span>

| Trigger | Response |
|---|---|
| Drawdown ≥ 7% · ≥ 10% | <span class="pill p-warn">WATCH</span> · <span class="pill p-bad">SUSPEND</span> |
| Ledger ≠ broker | <span class="pill p-bad">SUSPEND</span> before any agent |
| Broker order with no claim | <span class="pill p-bad">KILL</span> |
| Order ≠ approved order | gate refuses the call |
| Market data > 24 h old | cycle blocked |

</div>
</div>

<!--
Every trigger is in the frozen, hash-covered risk policy, not in a prompt. Only the
owner clears a suspension or the kill switch, through a dedicated, logged command.
-->

---

## Final portfolio & execution

### Sized for survival on unfamiliar infrastructure

<div class="g4">
<div class="card ok"><span class="k">Final NAV · 12:30 ET marks</span><span class="n">$100,096.74</span><span class="l t-ok">+0.097% on $100,000</span></div>
<div class="card ok"><span class="k">Max drawdown</span><span class="n">0.065%</span><span class="l">from the $100,161.74 peak</span></div>
<div class="card"><span class="k">Positions</span><span class="n">70</span><span class="l">40 long · 30 short</span></div>
<div class="card"><span class="k">Exposure</span><span class="n">74.6%</span><span class="l">gross · 15.0% net</span></div>
</div>

<div class="g5 sp">
<div class="card"><span class="k">20 Nov</span><b>99,984.85</b></div>
<div class="card"><span class="k">23 Nov</span><b>99,996.71</b></div>
<div class="card"><span class="k">24 Nov · traded</span><b>100,143.51</b></div>
<div class="card"><span class="k">25 Nov · peak</span><b>100,161.74</b></div>
<div class="card"><span class="k">27 Nov · halted</span><b>100,096.74</b></div>
</div>

<div class="g3 sp">
<div class="card info"><span class="k">Strategy · frozen 19 Nov</span>Long/short book on the point-in-time S&amp;P 500, equal weight. Signal and parameters withheld.</div>
<div class="card"><span class="k">Execution · 24 Nov</span><b>73</b> claims · <b>69</b> fills · <b>4</b> refused by broker<br>Fees $75.03 · financing $5.82<br><b>1 of 5</b> sessions placed orders</div>
<div class="card warn"><span class="k t-warn">Sharpe / Sortino</span><b>Not reported.</b> 4 daily NAV changes; Foundry's monitor and dashboard need 20 before quoting either. Drawdown is the honest risk figure.</div>
</div>

<!--
The competition scores the 13:00 ET close; our EOD read 12:30 marks, so the official
figure can differ slightly. The return is modest and we report it exactly. Owner to
confirm the thesis wording.
-->

---

## Reconciliation & audit trail

### Append-only from intent to fill, checked against broker truth three times a day

```text
 intent ──► approval ──► CLAIM ─────────────► broker order ──► fill observations
 (S4,       (S5 + S6,    SQLite WAL,           observed with     cumulative, append-only
  hashed)    hashed)     BEGIN IMMEDIATE        its broker ID
                            ├─ submitted, no order ID ─► UNCERTAIN: never retried
                            ├─ refused by broker      ─► REJECTED_BY_BROKER: closes in its own session
                            └─ timeout or crash       ─► claim stays: the order is never resent
```

<div class="g3 sp">
<div class="card"><span class="k">Reconciled at</span><span class="pill p-info">G0 PRE-TRADE</span> <span class="pill p-info">S8 POST-TRADE</span> <span class="pill p-info">EOD</span><br><br>Verdicts: <span class="pill p-ok">CLEAN</span> <span class="pill p-warn">SUSPEND</span> <span class="pill p-bad">KILL</span></div>
<div class="card ok"><span class="k">27 Nov EOD · event 389</span><span class="n t-ok">&lt; $0.01</span><span class="l">broker cash 85,078.70 vs ledger projection 85,078.704 · 0 breaks</span></div>
<div class="card"><span class="k">Proven by tests</span><code>never_retried</code> · <code>concurrent_claims_admit_exactly_one</code> · <code>never_reopens_or_overwrites</code> · <code>cash_drift_is_not_forgiven</code></div>
</div>

<!--
Statuses in the kit: CLAIMED, SUBMITTED, REJECTED_BY_BROKER, UNCERTAIN. Every step is
a new hashed row, so the ledger is an audit trail, not a mutable status field. The
cash tolerance is cent rounding; fees and financing are explained by capped, recorded
events, never forgiven.
-->

---

## Reusability & extensibility

### The safety core as drop-in skills: bring your own broker and strategy

<div class="g3">
<div class="card ok"><span class="k">Recon guard · broker-agnostic</span>Compare a ledger with a broker snapshot; get CLEAN, SUSPEND or KILL. Capped fee and financing inference, session-scoped claims.</div>
<div class="card ok"><span class="k">WAL order gate · broker-agnostic</span>plan → audit → risk → price → execute → confirm. Agents can only shrink. One claim per intent, never released.</div>
<div class="card info"><span class="k">MCP adapter · Moomoo</span>Reads retry; writes are sent <b>once</b> and become "uncertain" on failure. Forbidden tools refused by name. <b>Swap this file</b> for another broker.</div>
</div>

<div class="wide sp">
<div class="card"><span class="k">Quickstart · offline, no credentials</span>

```bash
uv run python reusable/examples/mock_cycle.py      # no order bypasses a claim
uv run python scripts/e2e_rehearsal.py             # PASS overall 19/19 checks
uv run python reusable/tools/sync_templates.py --check
```

</div>
<div class="card"><span class="k">Test depth</span>
<div class="g2">
<div><span class="n t-ok">56</span><span class="l">kit tests</span></div>
<div><span class="n">2,036</span><span class="l">main-suite tests</span></div>
</div>
<span class="l">Failure-mode specs with fakes, not mocks · GitHub Actions on main</span></div>
</div>

<!--
The guard and the gate are stdlib only and know nothing about Moomoo; only the adapter
does. A new broker means one new adapter, not a new safety model.
-->

---

## Summary & roadmap

### Agents decided what. Code decided whether, including whether to stop.

<div class="g3">
<div class="card bad"><span class="k t-bad">Fail closed, then explain</span>A $5.82 halt cost one session. A silent drift would have cost the audit trail.</div>
<div class="card warn"><span class="k t-warn">Halts are human</span>The strategy is still <b>SUSPENDED</b> after the final close. Lifting it is the owner's decision, recorded in <code>strategy_state.json</code>.</div>
<div class="card ok"><span class="k t-ok">Detection beats tolerance</span>We added an earlier check, not a wider band: the 06:30 preflight now runs the guard's reconciliation.</div>
</div>

<div class="g4 sp">
<div class="card info"><span class="k t-info">01 · Alerting</span>Page on any guard exit: detection from 1h44m to minutes</div>
<div class="card info"><span class="k t-info">02 · Factor integration</span>Researcher evidence into ranked factors in code, still unable to add risk</div>
<div class="card info"><span class="k t-info">03 · Rust core</span>Port the gate and reconciler for a memory-safe core. Seat time, not latency, is today's bottleneck</div>
<div class="card info"><span class="k t-info">04 · Financing rate</span>Confirm Moomoo's paper rate and tighten the 10%/yr cap to it</div>
</div>

<p class="note">github.com/JWHaan/foundry-submission · paper trading only · not investment advice</p>

<!--
Close on the thesis. Thank the judges, then take questions.
-->

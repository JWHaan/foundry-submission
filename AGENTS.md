# Foundry cloud agent register

This file records the four cloud runtime seats, not instructions granting coding agents trading authority. Source prompts and configurations are under `agents/<seat>/`; committed JSON Schemas supply the custom submit-tool contracts.

## Local definitions

| Seat | Prompt | Configuration | Model | Submit tool | Deadline | Session vault role |
|---|---|---|---|---|---|---|
| Researcher | [system](agents/researcher/system.md) | [config](agents/researcher/agent.json) | qmodel_latest, high effort | submit_researcher_review | 30 min | moomoo-read |
| PM | [system](agents/pm/system.md) | [config](agents/pm/agent.json) | ultimate, high effort | submit_pm_decision | 10 min | moomoo-read |
| Risk Auditor | [system](agents/risk_auditor/system.md) | [config](agents/risk_auditor/agent.json) | ultimate, high effort | submit_risk_review | 10 min | moomoo-read |
| Executor | [system](agents/executor/system.md) | [config](agents/executor/agent.json) | fast | submit_execution_report | 30 min | moomoo-trade |

MCP: `https://mcp.moomoo.com/mcp`. Built-in tools disabled; no skills or child agents. MCP defaults to deny; per-seat read allowlists are explicit. All real-money and crypto order tools and all order modification tools are disabled. Only the Executor exposes `sim_trade_input_order` and `sim_trade_cancel_order`, both `always_ask`.

Model IDs and paper tool schemas were read from the connected catalogs on 2026-11-18. Cloud schema acceptance, vault scope separation, and the end-to-end paper order gate still need Spike 1 verification. Local definitions are not deployed agents. No live sessions, schedules or broker orders have been started by creating these files.

## Deployment

From the repository root, `python -m foundry.cloud.deploy` previews all four complete API payloads without a token, network access or writes. `--seat researcher` selects one seat. After reviewing the payload, `--apply` creates or updates agent definitions using `QODER_ACCESS_TOKEN`; it never creates sessions or attaches vaults. Deployments send prompts and schemas to Qoder Cloud, so review them before applying.

The deployer checks model availability, exact permission allowlists, schema freshness and cloud drift before writing. `agents/registry.json` contains actual returned IDs, numeric versions, prompt and definition hashes, deployment timestamps and full definition snapshots; it starts empty rather than inventing pins. Identical definitions do not create new versions. This register appends an audit entry for each completed deployment.

A pending write is journaled in `agents/deployment.pending.json`. On a timeout or uncertain result, later deploys stop rather than replaying the request. Inspect the cloud Agent list for the matching `foundry_deployment` metadata, then run `python -m foundry.cloud.deploy --recover-agent-id agent_ID` to verify the exact definition and finish the local pin without another cloud write. If the server definitively rejected the operation and no agent/version exists, inspect the journal and cloud state before removing the pending journal manually; never remove it merely to bypass an error.

Use `foundry.cloud.deploy.load_seat_spec` with an explicit environment ID and a mapping of vault roles to real vault IDs. The loader rejects undeployed or changed definitions and shared read/trade vault IDs. This checks IDs, not OAuth scopes: verify scopes separately. Keep every seat in its own session. The local paper gate enforces explicit account/market binding, numeric side/type, intraday-only execution, exact quantity/price and durable submission claims. The Executor must still not run until the actual paper account, broker mappings/session behavior, cloud confirmation and direct broker reconciliation have been verified; local tests are not that verification. Remaining integration priorities are tracked in `AGENT_FINDINGS.md`.

## Cloud deployment history

The initial registry is empty. Entries below are appended only after verified deployment responses.

<!-- deployment:537c38ee80b34d5dbd4e42301b78d562 -->
### researcher — 2026-11-19T08:19:29.982963+00:00

- Agent: `<private-agent-id>`, pinned version `1`.
- Prompt: `agents/researcher/system.md`; SHA-256 `e7940f05c00561935db03df35fe32a0066281b87c7f9811dda85cbddda2e68d8`.
- Definition SHA-256: `bc06f2852ee5ae642b73f110e96689f4137e14e5a6ae651e7b889078233d737e`.
- Model: `"fast"`.
- MCP: `https://mcp.moomoo.com/mcp`; default deny; news_search=always_allow, quote_stock_quote=always_allow, quote_community_search=always_allow, quote_cur_kline=always_allow, quote_capital_flow=always_allow, quote_option_chain=always_allow, quote_option_volatility=always_allow, quote_short_interest=always_allow, quote_financials_earnings_price_history=always_allow, trading_order_place=always_deny, trading_order_replace=always_deny, trading_order_cancel=always_deny, trading_order_confirm=always_deny, sim_trade_input_order=always_deny, sim_trade_cancel_order=always_deny, sim_trade_modify_order=always_deny, crypto_account_create_order=always_deny, crypto_account_cancel_order=always_deny, crypto_account_modify_order=always_deny.
- Built-ins disabled; skills none; submit tool `submit_researcher_review`.

<!-- deployment:9e3a5f309cdb4cc6a2d11de90e645044 -->
### pm — 2026-11-19T08:19:30.029005+00:00

- Agent: `<private-agent-id>`, pinned version `1`.
- Prompt: `agents/pm/system.md`; SHA-256 `e626dca4f402dc4286d58a0be439af0910a86bfa848041232c050b383bd053d8`.
- Definition SHA-256: `24583d58064d79b4f741ea8ad364036a1e0053ff19da323daeee7af0a6762d95`.
- Model: `{"effort": "high", "id": "ultimate"}`.
- MCP: `https://mcp.moomoo.com/mcp`; default deny; quote_stock_quote=always_allow, trading_order_place=always_deny, trading_order_replace=always_deny, trading_order_cancel=always_deny, trading_order_confirm=always_deny, sim_trade_input_order=always_deny, sim_trade_cancel_order=always_deny, sim_trade_modify_order=always_deny, crypto_account_create_order=always_deny, crypto_account_cancel_order=always_deny, crypto_account_modify_order=always_deny.
- Built-ins disabled; skills none; submit tool `submit_pm_decision`.

<!-- deployment:36f163c9aefb4007a1a7a629ce52f49a -->
### risk_auditor — 2026-11-19T08:19:30.072351+00:00

- Agent: `<private-agent-id>`, pinned version `1`.
- Prompt: `agents/risk_auditor/system.md`; SHA-256 `46a66ee2cb55f4deb9fbb1d8bb891efe38741f3cfe505a4e36986efa4d89a477`.
- Definition SHA-256: `1226a590b87e7d7420ed4eb97e3581d8c70f3c6a25301efd6128c18f7ecfa3ce`.
- Model: `{"effort": "high", "id": "ultimate"}`.
- MCP: `https://mcp.moomoo.com/mcp`; default deny; quote_stock_quote=always_allow, quote_capital_flow=always_allow, quote_option_chain=always_allow, quote_option_volatility=always_allow, trading_order_place=always_deny, trading_order_replace=always_deny, trading_order_cancel=always_deny, trading_order_confirm=always_deny, sim_trade_input_order=always_deny, sim_trade_cancel_order=always_deny, sim_trade_modify_order=always_deny, crypto_account_create_order=always_deny, crypto_account_cancel_order=always_deny, crypto_account_modify_order=always_deny.
- Built-ins disabled; skills none; submit tool `submit_risk_review`.

<!-- deployment:af3346504fb74455a3dee456d887d715 -->
### researcher — 2026-11-19T16:01:44.019467+00:00

- Agent: `<private-agent-id>`, pinned version `2`.
- Prompt: `agents/researcher/system.md`; SHA-256 `9a25684106f7d4f2fb5e8687eda4e518a4844caff82157a5fdd446f2be8c5e69`.
- Definition SHA-256: `f0a774b7b05aa381692fed2096ecfc6ada0496d7b9220c234fa82334e949a2a5`.
- Model: `"fast"`.
- MCP: `https://mcp.moomoo.com/mcp`; default deny; news_search=always_allow, quote_stock_quote=always_allow, quote_community_search=always_allow, quote_cur_kline=always_allow, quote_capital_flow=always_allow, quote_option_chain=always_allow, quote_option_volatility=always_allow, quote_short_interest=always_allow, quote_financials_earnings_price_history=always_allow, trading_order_place=always_deny, trading_order_replace=always_deny, trading_order_cancel=always_deny, trading_order_confirm=always_deny, sim_trade_input_order=always_deny, sim_trade_cancel_order=always_deny, sim_trade_modify_order=always_deny, crypto_account_create_order=always_deny, crypto_account_cancel_order=always_deny, crypto_account_modify_order=always_deny.
- Built-ins disabled; skills none; submit tool `submit_researcher_review`.

<!-- deployment:e094ce7cd30d49c3961dec21a170eb9c -->
### pm — 2026-11-19T16:01:44.300999+00:00

- Agent: `<private-agent-id>`, pinned version `2`.
- Prompt: `agents/pm/system.md`; SHA-256 `8b3f49b439a929b5d8b3b5564037088f8fdef248f1189d3d3d37c56391d3112a`.
- Definition SHA-256: `aeca77e4cdaa29bf800f2bbb2cef47708a32146a21f92095baaed59582db78ac`.
- Model: `{"effort": "high", "id": "ultimate"}`.
- MCP: `https://mcp.moomoo.com/mcp`; default deny; quote_stock_quote=always_allow, trading_order_place=always_deny, trading_order_replace=always_deny, trading_order_cancel=always_deny, trading_order_confirm=always_deny, sim_trade_input_order=always_deny, sim_trade_cancel_order=always_deny, sim_trade_modify_order=always_deny, crypto_account_create_order=always_deny, crypto_account_cancel_order=always_deny, crypto_account_modify_order=always_deny.
- Built-ins disabled; skills none; submit tool `submit_pm_decision`.

<!-- deployment:0062aa82cdf94b4d8579af3067688a94 -->
### risk_auditor — 2026-11-19T16:01:44.590869+00:00

- Agent: `<private-agent-id>`, pinned version `2`.
- Prompt: `agents/risk_auditor/system.md`; SHA-256 `13323ebd9972588668fb2deac1b547d857594bde6bcfb0c7e565306bf4b67d52`.
- Definition SHA-256: `584a7b292ad2ef2aefe843690ad1e5187b291562ab85982826fcc30f71174f1d`.
- Model: `{"effort": "high", "id": "ultimate"}`.
- MCP: `https://mcp.moomoo.com/mcp`; default deny; quote_stock_quote=always_allow, quote_capital_flow=always_allow, quote_option_chain=always_allow, quote_option_volatility=always_allow, trading_order_place=always_deny, trading_order_replace=always_deny, trading_order_cancel=always_deny, trading_order_confirm=always_deny, sim_trade_input_order=always_deny, sim_trade_cancel_order=always_deny, sim_trade_modify_order=always_deny, crypto_account_create_order=always_deny, crypto_account_cancel_order=always_deny, crypto_account_modify_order=always_deny.
- Built-ins disabled; skills none; submit tool `submit_risk_review`.

<!-- deployment:8fbb14eb0a91461086f1ce589a5055bd -->
### researcher — 2026-11-19T16:19:07.879643+00:00

- Agent: `<private-agent-id>`, pinned version `3`.
- Prompt: `agents/researcher/system.md`; SHA-256 `f51f894494c8514785e0aa2582f0ebb7fc1277c1a52daabb6b0646ccb8abd2fd`.
- Definition SHA-256: `3758fcac348f6d3cc5b9803b1aac3966d05d88904a87936c9f36d8be06e4f08f`.
- Model: `"fast"`.
- MCP: `https://mcp.moomoo.com/mcp`; default deny; news_search=always_allow, quote_stock_quote=always_allow, quote_community_search=always_allow, quote_cur_kline=always_allow, quote_capital_flow=always_allow, quote_option_chain=always_allow, quote_option_volatility=always_allow, quote_short_interest=always_allow, quote_financials_earnings_price_history=always_allow, trading_order_place=always_deny, trading_order_replace=always_deny, trading_order_cancel=always_deny, trading_order_confirm=always_deny, sim_trade_input_order=always_deny, sim_trade_cancel_order=always_deny, sim_trade_modify_order=always_deny, crypto_account_create_order=always_deny, crypto_account_cancel_order=always_deny, crypto_account_modify_order=always_deny.
- Built-ins disabled; skills none; submit tool `submit_researcher_review`.

<!-- deployment:64c336eb266f4ef6adda56e441b675e5 -->
### researcher — 2026-11-19T16:26:25.179299+00:00

- Agent: `<private-agent-id>`, pinned version `4`.
- Prompt: `agents/researcher/system.md`; SHA-256 `f51f894494c8514785e0aa2582f0ebb7fc1277c1a52daabb6b0646ccb8abd2fd`.
- Definition SHA-256: `ffddda440297b9be20b42f9a077e84592576461445d0868ace4c935e8aeab26d`.
- Model: `{"effort": "high", "id": "qmodel_latest"}`.
- MCP: `https://mcp.moomoo.com/mcp`; default deny; news_search=always_allow, quote_stock_quote=always_allow, quote_community_search=always_allow, quote_cur_kline=always_allow, quote_capital_flow=always_allow, quote_option_chain=always_allow, quote_option_volatility=always_allow, quote_short_interest=always_allow, quote_financials_earnings_price_history=always_allow, trading_order_place=always_deny, trading_order_replace=always_deny, trading_order_cancel=always_deny, trading_order_confirm=always_deny, sim_trade_input_order=always_deny, sim_trade_cancel_order=always_deny, sim_trade_modify_order=always_deny, crypto_account_create_order=always_deny, crypto_account_cancel_order=always_deny, crypto_account_modify_order=always_deny.
- Built-ins disabled; skills none; submit tool `submit_researcher_review`.

<!-- deployment:5bfd4c769dd542dd85f1db3fdcc3bcb8 -->
### pm — 2026-11-19T16:37:21.340390+00:00

- Agent: `<private-agent-id>`, pinned version `3`.
- Prompt: `agents/pm/system.md`; SHA-256 `b1c58fe1455b6c647c5ae303b5374e5e684b861de129211e2a7e7007773fc9a5`.
- Definition SHA-256: `889c39c10f7efab22954abaf03bafbdc8920dced40bba6274ee8ecac1b5809d9`.
- Model: `{"effort": "high", "id": "ultimate"}`.
- MCP: `https://mcp.moomoo.com/mcp`; default deny; quote_stock_quote=always_allow, trading_order_place=always_deny, trading_order_replace=always_deny, trading_order_cancel=always_deny, trading_order_confirm=always_deny, sim_trade_input_order=always_deny, sim_trade_cancel_order=always_deny, sim_trade_modify_order=always_deny, crypto_account_create_order=always_deny, crypto_account_cancel_order=always_deny, crypto_account_modify_order=always_deny.
- Built-ins disabled; skills none; submit tool `submit_pm_decision`.

<!-- deployment:991319317644406883f766314cad7e46 -->
### risk_auditor — 2026-11-19T16:37:21.656378+00:00

- Agent: `<private-agent-id>`, pinned version `3`.
- Prompt: `agents/risk_auditor/system.md`; SHA-256 `cdbf6b154fdf1998b3360fb3b58a13864cabbc5b02999c8feb921cec1f21ac3c`.
- Definition SHA-256: `31a592292e0f83cc43eb366098b1c6af0c003d0c769390756fb48cc39dd0deac`.
- Model: `{"effort": "high", "id": "ultimate"}`.
- MCP: `https://mcp.moomoo.com/mcp`; default deny; quote_stock_quote=always_allow, quote_capital_flow=always_allow, quote_option_chain=always_allow, quote_option_volatility=always_allow, trading_order_place=always_deny, trading_order_replace=always_deny, trading_order_cancel=always_deny, trading_order_confirm=always_deny, sim_trade_input_order=always_deny, sim_trade_cancel_order=always_deny, sim_trade_modify_order=always_deny, crypto_account_create_order=always_deny, crypto_account_cancel_order=always_deny, crypto_account_modify_order=always_deny.
- Built-ins disabled; skills none; submit tool `submit_risk_review`.

<!-- deployment:1aa2d07c926c4c21bd67e7b35008f9b8 -->
### risk_auditor — 2026-11-19T16:38:52.723642+00:00

- Agent: `<private-agent-id>`, pinned version `4`.
- Prompt: `agents/risk_auditor/system.md`; SHA-256 `cdbf6b154fdf1998b3360fb3b58a13864cabbc5b02999c8feb921cec1f21ac3c`.
- Definition SHA-256: `5046736d67a3c73068a0053b96b396b8257e489bc7c2c101d0d927c447e59539`.
- Model: `{"effort": "high", "id": "kmodel_latest"}`.
- MCP: `https://mcp.moomoo.com/mcp`; default deny; quote_stock_quote=always_allow, quote_capital_flow=always_allow, quote_option_chain=always_allow, quote_option_volatility=always_allow, trading_order_place=always_deny, trading_order_replace=always_deny, trading_order_cancel=always_deny, trading_order_confirm=always_deny, sim_trade_input_order=always_deny, sim_trade_cancel_order=always_deny, sim_trade_modify_order=always_deny, crypto_account_create_order=always_deny, crypto_account_cancel_order=always_deny, crypto_account_modify_order=always_deny.
- Built-ins disabled; skills none; submit tool `submit_risk_review`.

<!-- deployment:030c219df3864fcda5f0c312e6e71716 -->
### risk_auditor — 2026-11-19T16:39:33.672487+00:00

- Agent: `<private-agent-id>`, pinned version `5`.
- Prompt: `agents/risk_auditor/system.md`; SHA-256 `cdbf6b154fdf1998b3360fb3b58a13864cabbc5b02999c8feb921cec1f21ac3c`.
- Definition SHA-256: `31a592292e0f83cc43eb366098b1c6af0c003d0c769390756fb48cc39dd0deac`.
- Model: `{"effort": "high", "id": "ultimate"}`.
- MCP: `https://mcp.moomoo.com/mcp`; default deny; quote_stock_quote=always_allow, quote_capital_flow=always_allow, quote_option_chain=always_allow, quote_option_volatility=always_allow, trading_order_place=always_deny, trading_order_replace=always_deny, trading_order_cancel=always_deny, trading_order_confirm=always_deny, sim_trade_input_order=always_deny, sim_trade_cancel_order=always_deny, sim_trade_modify_order=always_deny, crypto_account_create_order=always_deny, crypto_account_cancel_order=always_deny, crypto_account_modify_order=always_deny.
- Built-ins disabled; skills none; submit tool `submit_risk_review`.

<!-- deployment:7db0065f61b340ac9db7c1d09b8991fe -->
### executor — 2026-11-19T16:52:12.522984+00:00

- Agent: `<private-agent-id>`, pinned version `1`.
- Prompt: `agents/executor/system.md`; SHA-256 `f0dccc3fefd91bb264588993072ea5f3c08a597d55f424987d36d78b751fc2c6`.
- Definition SHA-256: `b0d11a347edb820ee5f00574c426df1a8939dc5a25b718a42a90bc3e936260a9`.
- Model: `"fast"`.
- MCP: `https://mcp.moomoo.com/mcp`; default deny; sim_trade_input_order=always_ask, sim_trade_cancel_order=always_ask, sim_trade_cash_info=always_allow, sim_trade_position_list=always_allow, sim_trade_history_order_list=always_allow, sim_trade_max_buy_sell=always_allow, quote_stock_quote=always_allow, quote_order_book=always_allow, trading_order_place=always_deny, trading_order_replace=always_deny, trading_order_cancel=always_deny, trading_order_confirm=always_deny, sim_trade_modify_order=always_deny, crypto_account_create_order=always_deny, crypto_account_cancel_order=always_deny, crypto_account_modify_order=always_deny.
- Built-ins disabled; skills none; submit tool `submit_execution_report`.

<!-- deployment:f7a977144f0b43ccaebfeae9c324e819 -->
### researcher — 2026-11-23T13:00:46.089161+00:00

- Agent: `<private-agent-id>`, pinned version `5`.
- Prompt: `agents/researcher/system.md`; SHA-256 `f84c6473249949712e4e0b707a1ef220f2407b580f1c4ff5e90059758f680fca`.
- Definition SHA-256: `d9534aee8946dd4203629a6bbf0550652381e9cbf685c87a3cf06b529c978ac5`.
- Model: `{"effort": "high", "id": "qmodel_latest"}`.
- MCP: `https://mcp.moomoo.com/mcp`; default deny; news_search=always_allow, quote_stock_quote=always_allow, quote_community_search=always_allow, quote_cur_kline=always_allow, quote_capital_flow=always_allow, quote_option_chain=always_allow, quote_option_volatility=always_allow, quote_short_interest=always_allow, quote_financials_earnings_price_history=always_allow, trading_order_place=always_deny, trading_order_replace=always_deny, trading_order_cancel=always_deny, trading_order_confirm=always_deny, sim_trade_input_order=always_deny, sim_trade_cancel_order=always_deny, sim_trade_modify_order=always_deny, crypto_account_create_order=always_deny, crypto_account_cancel_order=always_deny, crypto_account_modify_order=always_deny.
- Built-ins disabled; skills none; submit tool `submit_researcher_review`.

<!-- deployment:dad2a48f2ce44b6682ad86c59530eeb4 -->
### researcher — 2026-11-24T15:34:38.705847+00:00

- Agent: `<private-agent-id>`, pinned version `6`.
- Prompt: `agents/researcher/system.md`; SHA-256 `f9710a2af9e367bde41ceae1305fd74abec8a51d4ed7fb7acea1d6dc5e0443b3`.
- Definition SHA-256: `9761a0eb895b95bdac55bd9a4b1fb0e774d315bfb1af59abe2fe88d7560e80a6`.
- Model: `{"effort": "high", "id": "qmodel_latest"}`.
- MCP: `https://mcp.moomoo.com/mcp`; default deny; news_search=always_allow, quote_stock_quote=always_allow, quote_community_search=always_allow, quote_cur_kline=always_allow, quote_capital_flow=always_allow, quote_option_chain=always_allow, quote_option_volatility=always_allow, quote_short_interest=always_allow, quote_financials_earnings_price_history=always_allow, trading_order_place=always_deny, trading_order_replace=always_deny, trading_order_cancel=always_deny, trading_order_confirm=always_deny, sim_trade_input_order=always_deny, sim_trade_cancel_order=always_deny, sim_trade_modify_order=always_deny, crypto_account_create_order=always_deny, crypto_account_cancel_order=always_deny, crypto_account_modify_order=always_deny.
- Built-ins disabled; skills none; submit tool `submit_researcher_review`.

<!-- deployment:45fd346c511545e69e523a56a1e199e0 -->
### pm — 2026-11-24T15:34:38.822959+00:00

- Agent: `<private-agent-id>`, pinned version `4`.
- Prompt: `agents/pm/system.md`; SHA-256 `3304fc4b5d4266bed672e4e665dfef83b944dfe1f9f2010c3d9902ae0bc7726b`.
- Definition SHA-256: `1350b9bee07d882fa638fe3e0d7a65503279c389b463967dad19b4598e5eeb3a`.
- Model: `{"effort": "high", "id": "ultimate"}`.
- MCP: `https://mcp.moomoo.com/mcp`; default deny; quote_stock_quote=always_allow, trading_order_place=always_deny, trading_order_replace=always_deny, trading_order_cancel=always_deny, trading_order_confirm=always_deny, sim_trade_input_order=always_deny, sim_trade_cancel_order=always_deny, sim_trade_modify_order=always_deny, crypto_account_create_order=always_deny, crypto_account_cancel_order=always_deny, crypto_account_modify_order=always_deny.
- Built-ins disabled; skills none; submit tool `submit_pm_decision`.

<!-- deployment:6a4d1308f7c74685b1da5968467af7ae -->
### risk_auditor — 2026-11-24T15:34:38.927842+00:00

- Agent: `<private-agent-id>`, pinned version `6`.
- Prompt: `agents/risk_auditor/system.md`; SHA-256 `569cbc797004eeb229b8cf8bbec0d7c07cf1a6dd81e2b22583036950801688e8`.
- Definition SHA-256: `83039cc703f6551ce3e212c6d66510297faa53e8ff51cc9b2e5c2ceba6c1d6ea`.
- Model: `{"effort": "high", "id": "ultimate"}`.
- MCP: `https://mcp.moomoo.com/mcp`; default deny; quote_stock_quote=always_allow, quote_capital_flow=always_allow, quote_option_chain=always_allow, quote_option_volatility=always_allow, trading_order_place=always_deny, trading_order_replace=always_deny, trading_order_cancel=always_deny, trading_order_confirm=always_deny, sim_trade_input_order=always_deny, sim_trade_cancel_order=always_deny, sim_trade_modify_order=always_deny, crypto_account_create_order=always_deny, crypto_account_cancel_order=always_deny, crypto_account_modify_order=always_deny.
- Built-ins disabled; skills none; submit tool `submit_risk_review`.

<!-- deployment:f44058be43d749e8af70191fb393195a -->
### executor — 2026-11-24T15:34:39.034138+00:00

- Agent: `<private-agent-id>`, pinned version `2`.
- Prompt: `agents/executor/system.md`; SHA-256 `06b9f9dec45faa80828432eb60246e77dbf9fb61efc9457ec9af0c325aabd3a2`.
- Definition SHA-256: `dd551d315ae8425ab69cc8964ed6df267f9f11864c8d1d0bde8218c2f85bc884`.
- Model: `"fast"`.
- MCP: `https://mcp.moomoo.com/mcp`; default deny; sim_trade_input_order=always_ask, sim_trade_cancel_order=always_ask, sim_trade_cash_info=always_allow, sim_trade_position_list=always_allow, sim_trade_history_order_list=always_allow, sim_trade_max_buy_sell=always_allow, quote_stock_quote=always_allow, quote_order_book=always_allow, trading_order_place=always_deny, trading_order_replace=always_deny, trading_order_cancel=always_deny, trading_order_confirm=always_deny, sim_trade_modify_order=always_deny, crypto_account_create_order=always_deny, crypto_account_cancel_order=always_deny, crypto_account_modify_order=always_deny.
- Built-ins disabled; skills none; submit tool `submit_execution_report`.

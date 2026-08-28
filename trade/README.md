# Local Base / BSC buyer

This is a local, native-asset buyer for a dedicated low-balance hot wallet. It buys EVM tokens with ETH on Base/Robinhood Chain or BNB on BSC through DEX aggregators.

## Setup

```powershell
cd trade
Copy-Item .env.example .env
npm install
```

Fill `TRADE_PRIVATE_KEY`, the RPC URLs, and provider credentials in `.env`. The route order is **OKX DEX → 1inch Classic**; a provider without configured credentials, no supported route, or a failed preflight is skipped. `.env` is ignored by Git. Never use a main-wallet key.

## Buy

```powershell
npm run buy -- --chain base --token 0xYOUR_TOKEN_CONTRACT --amount 0.01
npm run buy -- --chain bsc --token 0xYOUR_TOKEN_CONTRACT --amount 0.10 --slippage-bps 300
npm run buy -- --chain robinhood --token 0xYOUR_TOKEN_CONTRACT --amount-usd 100
```

`TRADE_SLIPPAGE_PERCENT` defaults to `6` and is hard-capped at 6%. A command may set a lower `--slippage-bps`, never a higher one. Each provider must return a nonzero minimum-receive amount; the program independently calculates its implied slippage and rejects it if it exceeds the cap. It fetches a new firm quote for each attempt, simulates it, then sends it. It makes at most three total attempts. If a transaction has been broadcast but its receipt cannot be confirmed, it stops instead of risking a duplicate buy.

Use `--dry-run` to get a current real quote and execute `eth_call` simulation without signing or broadcasting. Dry runs do not require a private broadcast RPC:

```powershell
npm run buy -- --chain base --token 0xTOKEN --amount-usd 2 --dry-run
```

Set `ALCHEMY_RPC_URL` once with either an Alchemy API key or any normal Alchemy mainnet URL such as `https://base-mainnet.g.alchemy.com/v2/API_KEY`. The program extracts only the API-key portion locally and derives the Base, BSC, and Robinhood Chain read endpoints (`base-mainnet`, `bnb-mainnet`, and `robinhood-mainnet`); explicit `*_RPC_URL` values override it. Alchemy supports all three endpoint forms. [Alchemy's supported-chain reference](https://www.alchemy.com/docs/reference/node-supported-chains)

For automatic buys, `REQUIRE_PRIVATE_RPC=true` is the default. Set a trusted, provider-specific private-transaction endpoint for each enabled chain (`*_PRIVATE_RPC_URL`). A normal Alchemy RPC is authenticated but is not automatically a private transaction relay, so it cannot satisfy this setting. To deliberately use ordinary Alchemy transaction broadcasting, set `REQUIRE_PRIVATE_RPC=false`; then the derived Alchemy URL is also used for writes. The program checks both read and write RPC chain IDs before signing. A private broadcast endpoint reduces public-mempool sandwich exposure; it does not replace the on-chain minimum-receive protection.

The JSON result includes the transaction hash, quote minimum, and the balance-delta amount received in raw token units. A contract can still be malicious or tax tokens after a successful simulation; this is execution tooling, not a token safety guarantee.

1inch is queried first for every route; OKX DEX is used only when 1inch has no executable route. A normal authenticated Alchemy endpoint is not a private transaction relay.

To exit a position, convert the full balance of one ERC-20 back to native ETH/BNB. The command obtains a 1inch route, and, if needed, sends an approval limited exactly to the current token balance before submitting the sell:

```powershell
npm run buy -- --chain bsc --token 0xTOKEN --sell-all --dry-run
npm run buy -- --chain bsc --token 0xTOKEN --sell-all
```

## Relay copy-trade watcher

`watch-copy` polls both `mvp/relay-v3-new-trades.jsonl` and `mvp/relay-v3-new-trades.csv` at the configured interval. JSONL is the primary append-only source; CSV is a secondary source. It de-duplicates records by `request_id`, makes a baseline at startup, and writes only future valid `success` records to `copy-jobs.jsonl`.

The USD job amount is calculated as:

```text
min(source_usd, source_usd * COPY_MAX_PERCENT / 100, COPY_MAX_USD)
```

An env cap set to `0` is removed from that calculation. Thus `COPY_MAX_PERCENT=0` means no percentage cap, `COPY_MAX_USD=0` means no dollar cap, and both set to `0` copies up to 100% of the source signal. `COPY_MAX_PERCENT` is restricted to 0–100.

`COPY_MAX_SIGNAL_AGE_SECONDS=5` is enabled by default. It rejects late upstream backfills by comparing `relay_updated_at` (or `completed_at`) to the current time; `0` disables this freshness gate. Every skipped stale signal is recorded in `copy-skips.jsonl`.

```powershell
cd trade
npm run watch-copy
```

With `COPY_EXECUTION=false` (the default), the watcher only writes normalized USD jobs. Set `COPY_EXECUTION=true` only after a small live test: each queued job is then sent to the local buyer, with one serial queue per destination chain to prevent nonce collisions. The outcome is appended to `copy-executions.jsonl`.

Set `COPY_SELL_AFTER_SECONDS=90` to sell the token's entire current balance back to native ETH/BNB 90 seconds after its purchase receipt is confirmed. `0` (the default) disables it. The buy, waiting period, and sell remain serialised per chain, so a later signal on the same chain waits for the scheduled exit to finish.

The configured copy-trade funding assets are native ETH on Base, native BNB on BSC, and native ETH on Robinhood Chain. `buy --amount-usd` obtains a read-only native-to-stable quote before each buy attempt and reserves the configured slippage amount below the calculated native amount. It is an approximate USD ceiling; the on-chain trade itself is an exact native-input swap.

Run the isolated watcher test before enabling automatic execution. It starts with a historical signal, appends one new JSONL record, then mirrors the same record to CSV. It verifies that the historical record is ignored and the new request creates exactly one job:

```powershell
npm run test:watch-copy
```

## Unified local service and dashboard

Use the unified service for normal operation instead of starting the upstream monitor and `watch-copy` separately:

```powershell
cd trade
npm run service
```

It starts and supervises both processes:

- upstream: `mvp/relay_v3_batch_monitor.py` (one Relay poll per second);
- downstream: `copy-watch.ts` (the configured file-polling interval and copy-trade guards);
- dashboard/API: `http://127.0.0.1:8787`.

The dashboard is local-only, has no wallet controls, and displays upstream signal rows, downstream queued jobs, actual execution outcomes, stale-signal skips, process health, child output, and restart counts. The service writes `unified-service-health.json` and `copy-watch-health.json` so monitoring status does not depend on parsing a terminal window.

If either child exits unexpectedly, the supervisor restarts it after a 1–30 second exponential backoff and records the failure in `unified-service.log`. The downstream watcher still makes a startup baseline, so a supervisor restart does not replay old CSV/JSONL rows as buys. A restart does create a short observation gap; it cannot recover a signal that arrives and disappears entirely during that gap.

For continuous Windows operation, `run-unified-service.ps1` is the outer watchdog used by the `FomoUnifiedService` Task Scheduler task. It keeps the unified service alive independently of a terminal window and starts again at the next Windows sign-in.

Optional service settings in `trade/.env`:

```text
UNIFIED_SERVICE_HOST=127.0.0.1
UNIFIED_SERVICE_PORT=8787
# UPSTREAM_PYTHON=C:\Python314\python.exe
```

Do not expose this dashboard through a public host: it includes operational trade history. The service itself does not write trades; the existing `COPY_EXECUTION` setting remains the only switch that enables the downstream buyer.

The unified service uses direct networking by default. If a development machine deliberately needs a proxy, set `OKX_HTTPS_PROXY` in `trade/.env`; no system proxy or DNS setting is changed. Production should use direct egress with a trusted DNS resolver instead of a desktop proxy.

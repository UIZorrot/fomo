# FOMO Fast Watch MVP

This is a read-only, public-data monitor intended to beat the FOMO Feed delay. It follows the known Solana fee-payer/relayer, reads confirmed transactions, and calculates SPL token-account balance diffs for only the wallets in `watchlist.example.json`.

It emits compact JSONL signals with a Solscan link. A `BUY` is a watched wallet whose USDC fell while another SPL asset rose in the same relayer transaction; `SELL` is the inverse. These events are confirmed on-chain, normally ahead of an application feed, but are **not** pending-order intelligence.

## Run

Python 3.10+ is enough; there are no dependencies or credentials.

```powershell
cd D:\_Vibe\Fomo
python .\mvp\fomo_fast_watch.py resolve 2heJbC32Tpfcb3nbUb5ER61K11FGZVfVGtVnDm6LDogF
python .\mvp\fomo_fast_watch.py replay --limit 100
python .\mvp\fomo_fast_watch.py watch --output .\mvp\signals.jsonl
```

Copy `watchlist.example.json` before changing it if you want a separate list. `poll_seconds` is deliberately 1 second; public Solana RPC may rate-limit lower values. For production, replace `SOLANA_RPC` with a paid RPC and move the signature feed to `logsSubscribe` for lower delivery latency.

## EVM resolution rule

`resolve` queries Relay's public request history and retains an EVM recipient only if all of these agree: the request is successful, `referrer=fomo`, the Solana wallet is both `user` and metadata `sender`, the metadata recipient equals the request recipient, origin is Solana USDC, and the destination transaction shows a positive credit of the requested output token to that recipient. It reports `rotating` instead of pretending a multi-recipient history is one permanent EVM identity.

## What Relayer data can and cannot tell us

The public relayer path can identify a trade's token and direction only after the relayer transaction is visible/confirmed. It cannot reveal a FOMO user's still-private signed intent before the relayer broadcasts it. Getting that earlier signal would require an authorised FOMO/relayer event feed; it should not be approximated by guessing from unrelated relayer traffic.

For EVM-side FOMO trades, use `resolve` outputs as supplementary monitoring targets. This MVP's fast trade inference covers Solana executions because those give a clear SPL balance-diff trail; an AA/smart-wallet EVM execution needs chain-specific trace/log decoding.

## Public Relay timing audit

`relay_latency_audit.py` is a separate, passive experiment. It polls the public FOMO-tagged Relay request index only for the Solana wallets in the watchlist and writes every observed status transition to JSONL:

```powershell
python .\mvp\relay_latency_audit.py --once
python .\mvp\relay_latency_audit.py --output .\mvp\relay-audit.jsonl
```

The field `candidate_pre_fill_visibility` is deliberately conservative: it is true only when a requested destination token is present while the Relay status is non-terminal and no destination transaction reports success. It is an observation to validate later, **not evidence that a trade can be predicted or executed ahead of another user**. Review repeated records against independent destination-chain receipts before drawing a conclusion.

## Historical recap

The historical recap retrieves completed public Relay records, validates the same Solana-to-EVM credit relationship used by the resolver, and writes JSON plus a compact Markdown report:

```powershell
python .\mvp\relay_history_report.py --pages 4
```

It reports trade flow only: verified swaps, Solana-USDC input, target-chain/token concentration, and Relay source-to-destination timing. It cannot reconstruct when a field first appeared to the public; the live timing audit is the appropriate tool for that.

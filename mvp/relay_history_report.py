#!/usr/bin/env python3
"""Create a read-only historical recap from publicly indexed FOMO Relay swaps."""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fomo_fast_watch import USDC, load_watchlist, relay_pages, verified_relay_transfer


if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")


def raw_usdc(value: Any) -> float | None:
    try:
        return int(str(value)) / 1_000_000
    except (TypeError, ValueError):
        return None


def transaction_time(transactions: Any, chain_id: int | None = None) -> int | None:
    values = []
    for transaction in transactions or []:
        if chain_id is not None and transaction.get("chainId") != chain_id:
            continue
        if transaction.get("status") != "success":
            continue
        value = transaction.get("timestamp")
        if isinstance(value, int):
            values.append(value)
    return min(values) if values else None


def summarize_request(wallet: str, name: str, request: dict[str, Any]) -> dict[str, Any] | None:
    verified = verified_relay_transfer(wallet, request)
    if not verified:
        return None
    data = request.get("data") or {}
    metadata = data.get("metadata") or {}
    currency_in = metadata.get("currencyIn") or {}
    in_currency = currency_in.get("currency") or {}
    input_amount = raw_usdc(currency_in.get("amount")) if in_currency.get("address") == USDC else None
    source_time = transaction_time(data.get("inTxs"), 792_703_809)
    destination_time = transaction_time(data.get("outTxs"), verified["chain_id"])
    return {
        "name": name,
        "solana": wallet,
        "request_id": request.get("id"),
        "created_at": request.get("createdAt"),
        "updated_at": request.get("updatedAt"),
        "recipient": verified["evm"],
        "destination_chain_id": verified["chain_id"],
        "destination_token": verified["token"],
        "input_usdc": input_amount,
        "source_timestamp": source_time,
        "destination_timestamp": destination_time,
        "relay_seconds": destination_time - source_time if source_time is not None and destination_time is not None else None,
    }


def fetch_wallet(wallet: str, name: str, pages: int) -> list[dict[str, Any]]:
    return [entry for request in relay_pages(wallet, pages) if (entry := summarize_request(wallet, name, request))]


def percentile(values: list[float], point: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, round((len(ordered) - 1) * point))
    return ordered[index]


def table_row(values: list[str]) -> str:
    return "| " + " | ".join(values) + " |"


def report(records: list[dict[str, Any]], pages: int) -> tuple[dict[str, Any], str]:
    per_user: dict[str, dict[str, Any]] = {}
    for name in sorted({record["name"] for record in records}):
        subset = [record for record in records if record["name"] == name]
        amounts = [record["input_usdc"] for record in subset if record["input_usdc"] is not None]
        delays = [record["relay_seconds"] for record in subset if record["relay_seconds"] is not None and record["relay_seconds"] >= 0]
        chains = Counter(str(record["destination_chain_id"]) for record in subset)
        targets = Counter(record["destination_token"] for record in subset)
        per_user[name] = {
            "completed_verified_swaps": len(subset),
            "input_usdc_total": round(sum(amounts), 6),
            "input_usdc_median": round(statistics.median(amounts), 6) if amounts else None,
            "relay_seconds_median": statistics.median(delays) if delays else None,
            "relay_seconds_p95": percentile(delays, 0.95),
            "destination_chains": dict(chains.most_common()),
            "top_destination_tokens": [{"token": token, "count": count} for token, count in targets.most_common(5)],
        }

    global_targets = Counter(record["destination_token"] for record in records)
    global_chains = Counter(str(record["destination_chain_id"]) for record in records)
    total_amount = sum(record["input_usdc"] or 0 for record in records)
    output = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "scope": "completed, publicly indexed Relay requests verified as FOMO Solana-USDC to EVM destination credits",
        "pages_per_wallet": pages,
        "verified_swaps": len(records),
        "input_usdc_total": round(total_amount, 6),
        "destination_chains": dict(global_chains.most_common()),
        "top_destination_tokens": [{"token": token, "count": count} for token, count in global_targets.most_common(20)],
        "traders": per_user,
        "records": sorted(records, key=lambda record: record.get("created_at") or "", reverse=True),
    }

    lines = [
        "# FOMO Relay historical recap",
        "",
        "Scope: completed requests whose public Relay data verifies FOMO attribution, the Solana wallet, Solana USDC input and a positive EVM destination credit. This is trade-flow analysis, not PnL or investment advice.",
        "",
        f"- Generated: {output['generated_at']}",
        f"- Pages per wallet: {pages} (up to {pages * 50} rows queried per wallet)",
        f"- Verified cross-chain swaps: {len(records)}",
        f"- Verified Solana-USDC input: ${output['input_usdc_total']:,.2f}",
        "",
        "## By trader",
        "",
        table_row(["Trader", "Verified swaps", "USDC input", "Median relay sec", "Top target token"]),
        table_row(["---", "---:", "---:", "---:", "---"]),
    ]
    for name, metrics in per_user.items():
        top = metrics["top_destination_tokens"]
        top_text = f"{top[0]['token']} ({top[0]['count']})" if top else "—"
        median = f"{metrics['relay_seconds_median']:.1f}" if metrics["relay_seconds_median"] is not None else "—"
        lines.append(table_row([name, str(metrics["completed_verified_swaps"]), f"${metrics['input_usdc_total']:,.2f}", median, top_text]))
    lines.extend(["", "## Most frequent destination tokens", ""])
    for target in output["top_destination_tokens"][:10]:
        lines.append(f"- `{target['token']}` — {target['count']} verified swaps")
    lines.extend(["", "## Limits", "", "Historical Relay rows preserve completed request data, but not the exact instant when each field first became publicly visible. Use the separate live timing audit for that question."])
    return output, "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only historical recap of verified FOMO Relay swaps")
    parser.add_argument("--watchlist", type=Path, default=Path(__file__).with_name("watchlist.example.json"))
    parser.add_argument("--pages", type=int, default=4, help="Relay pages per wallet, 50 rows each")
    parser.add_argument("--json", type=Path, default=Path(__file__).with_name("relay-history-report.json"))
    parser.add_argument("--markdown", type=Path, default=Path(__file__).with_name("relay-history-report.md"))
    args = parser.parse_args()
    profiles, _ = load_watchlist(args.watchlist)
    print(f"fetching up to {args.pages * 50} rows for each of {len(profiles)} wallets", file=sys.stderr)
    records: list[dict[str, Any]] = []
    # Keep the public endpoint well below burst limits. The request helper also
    # backs off on 429 responses.
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = {pool.submit(fetch_wallet, wallet, name, args.pages): wallet for wallet, name in profiles.items()}
        for future in as_completed(futures):
            wallet = futures[future]
            try:
                records.extend(future.result())
            except Exception as error:
                print(f"warning: skipped {wallet}: {error}", file=sys.stderr)
    data, markdown = report(records, args.pages)
    args.json.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    args.markdown.write_text(markdown, encoding="utf-8")
    print(f"wrote {len(records)} verified swaps to {args.json} and {args.markdown}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

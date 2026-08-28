#!/usr/bin/env python3
"""Read-only, low-rate v2 monitor for an explicit local Solana watchlist.

One request is made per interval across the whole watchlist (not per wallet).
The first --baseline run seeds IDs without treating old history as new trades.
No quotes, wallet actions, or transaction submission are performed.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from relay_endpoint_compare import API, SOLANA_CHAIN, load_key


if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")


CHAIN_NAMES = {1: "Ethereum", 56: "BNB Chain", 8453: "Base", 4663: "Robinhood Chain", 792_703_809: "Solana"}


def chain_name(value: Any) -> str | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return CHAIN_NAMES.get(number, f"chain:{number}")


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def parse_amount(entry: dict[str, Any]) -> tuple[str | None, str | None, str | None]:
    currency = entry.get("currency") or {}
    symbol = currency.get("symbol")
    address = currency.get("address")
    amount = entry.get("amountFormatted")
    if amount is None:
        amount = entry.get("amount")
    return symbol, address, str(amount) if amount is not None else None


def iso_timestamp(value: Any) -> str | None:
    if not isinstance(value, (int, float)):
        return None
    seconds = value / 1000 if value > 10_000_000_000 else value
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def request_rows(wallet: str | None, api_key: str | None) -> tuple[int, list[dict[str, Any]]]:
    params = {
        "originChainId": SOLANA_CHAIN,
        "limit": 50,
        "sortBy": "createdAt",
        "sortDirection": "desc",
    }
    if wallet:
        params["user"] = wallet
        params["referrer"] = "fomo"
    else:
        params["referrer"] = "fomo"
    headers = {"accept": "application/json", "user-agent": "fomo-readonly-monitor/0.1"}
    if api_key:
        headers["x-api-key"] = api_key
    request = Request(f"{API}/v2?{urlencode(params)}", headers=headers)
    try:
        with urlopen(request, timeout=20) as response:
            payload = json.load(response)
            return response.status, payload.get("requests", [])
    except HTTPError as error:
        return error.code, []
    except (URLError, TimeoutError, json.JSONDecodeError):
        return 0, []


def record_from_request(profile: dict[str, str], request: dict[str, Any], source: str) -> dict[str, Any] | None:
    data = request.get("data") or {}
    metadata = data.get("metadata") or {}
    source_data = metadata.get("currencyIn") or {}
    destination_data = metadata.get("currencyOut") or {}
    if not (destination_data.get("currency") or {}).get("address"):
        return None
    source_symbol, source_address, source_amount = parse_amount(source_data)
    destination_symbol, destination_address, destination_amount = parse_amount(destination_data)
    successful_out = [tx for tx in data.get("outTxs") or [] if tx.get("status") == "success"]
    completed_at = max((value for tx in successful_out if (value := iso_timestamp(tx.get("timestamp")))), default=None)
    source_usd = source_data.get("amountUsd")
    return {
        "detected_at": now(),
        "query_source": source,
        "name": profile["name"],
        "solana": profile["solana"],
        "request_id": request.get("id"),
        "status": request.get("status"),
        "source_chain_id": (source_data.get("currency") or {}).get("chainId"),
        "source_chain": chain_name((source_data.get("currency") or {}).get("chainId")),
        "source_token": source_symbol,
        "source_token_address": source_address,
        "source_amount": source_amount,
        "source_usdc": source_amount if source_symbol == "USDC" else None,
        "source_usd": str(source_usd) if source_usd is not None else None,
        "destination_chain_id": (destination_data.get("currency") or {}).get("chainId"),
        "destination_chain": chain_name((destination_data.get("currency") or {}).get("chainId")),
        "destination_token": destination_symbol,
        "destination_token_address": destination_address,
        "destination_amount": destination_amount,
        "started_at": request.get("createdAt"),
        "completed_at": completed_at,
        "completed_at_source": "outTx.status=success timestamp" if completed_at else None,
    }


def load_state(path: Path) -> tuple[set[str], set[str]]:
    if not path.exists():
        return set(), set()
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        return set(state.get("seen_request_ids", [])), set(state.get("recorded_request_ids", []))
    except (OSError, json.JSONDecodeError):
        return set(), set()


def save_state(path: Path, seen: set[str], recorded: set[str]) -> None:
    path.write_text(
        json.dumps({"seen_request_ids": sorted(seen), "recorded_request_ids": sorted(recorded)}, indent=2),
        encoding="utf-8",
    )


def append_records(records: list[dict[str, Any]], jsonl_path: Path, csv_path: Path) -> None:
    if not records:
        return
    with jsonl_path.open("a", encoding="utf-8") as handle:
        for item in records:
            handle.write(json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n")
    write_header = not csv_path.exists() or csv_path.stat().st_size == 0
    with csv_path.open("a", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(records[0]))
        if write_header:
            writer.writeheader()
        writer.writerows(records)


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only, round-robin FOMO v2 watchlist monitor")
    parser.add_argument("--watchlist", type=Path, default=Path(__file__).with_name("watchlist.json"))
    parser.add_argument("--dotenv", type=Path, default=Path(".env"))
    parser.add_argument("--state", type=Path, default=Path(__file__).with_name("relay-v2-monitor-state.json"))
    parser.add_argument("--jsonl", type=Path, default=Path(__file__).with_name("relay-v2-new-trades.jsonl"))
    parser.add_argument("--csv", type=Path, default=Path(__file__).with_name("relay-v2-new-trades.csv"))
    parser.add_argument("--interval", type=float, default=1.0, help="seconds between all requests; minimum 1")
    parser.add_argument(
        "--strategy",
        choices=("global", "per-user"),
        default="global",
        help="global fetches the newest 50 FOMO requests then filters locally; per-user queries every wallet separately",
    )
    parser.add_argument("--baseline", action="store_true", help="seed current IDs without writing historical trades")
    parser.add_argument("--cycles", type=int, help="full watchlist cycles before exit; omit to keep monitoring")
    args = parser.parse_args()
    if args.interval < 1:
        parser.error("--interval must be at least 1 second")
    profiles = json.loads(args.watchlist.read_text(encoding="utf-8")).get("watchlist", [])
    if not profiles:
        parser.error("watchlist is empty")
    key = load_key(args.dotenv)
    seen, recorded = load_state(args.state)
    baseline = args.baseline or not args.state.exists()
    profiles_by_solana = {profile["solana"]: profile for profile in profiles}
    cycle = 0
    request_number = 0
    print(
        f"read-only monitor: strategy={args.strategy}; {len(profiles)} wallets; total request cadence {args.interval:g}s",
        file=sys.stderr,
    )
    while args.cycles is None or cycle < args.cycles:
        query_profiles: list[dict[str, str] | None] = [None] if args.strategy == "global" else profiles
        for queried_profile in query_profiles:
            source = "anonymous" if request_number % 2 == 0 else "api_key"
            status, rows = request_rows(
                queried_profile["solana"] if queried_profile else None,
                key if source == "api_key" else None,
            )
            request_number += 1
            if status == 429:
                print("stopped: public v2 returned 429", file=sys.stderr)
                save_state(args.state, seen, recorded)
                return 2
            new_records = []
            for item in rows:
                request_id = item.get("id")
                profile = queried_profile or profiles_by_solana.get(item.get("user"))
                if not request_id or not profile:
                    continue
                seen.add(request_id)
                record = record_from_request(profile, item, source)
                if baseline:
                    if record:
                        recorded.add(request_id)
                elif record and request_id not in recorded:
                    recorded.add(request_id)
                    new_records.append(record)
            if new_records:
                append_records(new_records, args.jsonl, args.csv)
                for record in new_records:
                    print(json.dumps(record, ensure_ascii=False), flush=True)
            save_state(args.state, seen, recorded)
            time.sleep(args.interval)
        baseline = False
        cycle += 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

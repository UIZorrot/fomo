#!/usr/bin/env python3
"""Read-only daily recap for a local FOMO Solana watchlist using Relay v3."""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from relay_endpoint_compare import API, SOLANA_CHAIN, load_key, rows


SHANGHAI = timezone(timedelta(hours=8), name="Asia/Shanghai")
CHAIN_NAMES = {1: "Ethereum", 56: "BNB Chain", 8453: "Base", 4663: "Robinhood Chain", 792_703_809: "Solana"}


def chain_name(value: Any) -> str:
    try:
        return CHAIN_NAMES.get(int(value), f"chain:{int(value)}")
    except (TypeError, ValueError):
        return "unknown"


def formatted_currency(value: Any) -> tuple[str, str | None, str | None]:
    item = value if isinstance(value, dict) else {}
    currency = item.get("currency") or {}
    return str(currency.get("symbol") or currency.get("address") or "unknown"), currency.get("address"), item.get("amountFormatted")


def local_time(value: Any) -> str | None:
    if isinstance(value, str):
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, (int, float)):
        seconds = value / 1000 if value > 10_000_000_000 else value
        return datetime.fromtimestamp(seconds, timezone.utc).astimezone(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S")
    return None


def fetch_page(filters: list[dict[str, str]], start: int, end: int, key: str, continuation: str | None) -> dict[str, Any]:
    params: dict[str, Any] = {
        "originChainId": SOLANA_CHAIN,
        "startTimestamp": start,
        "endTimestamp": end,
        "limit": 50,
        "sortBy": "createdAt",
        "sortDirection": "desc",
        "filters": json.dumps(filters, separators=(",", ":")),
    }
    if continuation:
        params["continuation"] = continuation
    request = Request(
        f"{API}/v3?{urlencode(params)}",
        headers={"accept": "application/json", "user-agent": "fomo-readonly-report/0.1", "x-api-key": key},
    )
    try:
        with urlopen(request, timeout=20) as response:
            return json.load(response)
    except HTTPError as error:
        raise RuntimeError(f"Relay v3 returned HTTP {error.code}") from error
    except (URLError, TimeoutError, json.JSONDecodeError) as error:
        raise RuntimeError(f"Relay v3 request failed: {type(error).__name__}") from error


def summarize(item: dict[str, Any], name: str) -> dict[str, Any]:
    data = item.get("data") or {}
    route = ((data.get("route") or {}).get("actual") or {})
    origin = route.get("origin") or {}
    destination = route.get("destination") or {}
    source_symbol, source_address, source_amount = formatted_currency(origin.get("inputCurrency"))
    destination_symbol, destination_address, destination_amount = formatted_currency(destination.get("outputCurrency"))
    successful_out = [tx for tx in data.get("outTxs") or [] if tx.get("status") == "success"]
    completed_values = [local_time(tx.get("timestamp")) for tx in successful_out]
    return {
        "name": name,
        "request_id": item.get("id"),
        "status": item.get("status"),
        "source_chain": chain_name(((origin.get("inputCurrency") or {}).get("currency") or {}).get("chainId")),
        "source_token": source_symbol,
        "source_token_address": source_address,
        "source_amount": source_amount,
        "source_usd": (origin.get("inputCurrency") or {}).get("amountUsd"),
        "destination_chain": chain_name(((destination.get("outputCurrency") or {}).get("currency") or {}).get("chainId")),
        "destination_token": destination_symbol,
        "destination_token_address": destination_address,
        "destination_amount": destination_amount,
        "started_at_cst": local_time(item.get("createdAt")),
        "completed_at_cst": max((value for value in completed_values if value), default=None),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Daily v3 recap for a local FOMO watchlist")
    parser.add_argument("--date", required=True, help="calendar date in Asia/Shanghai, e.g. 2026-08-26")
    parser.add_argument("--watchlist", type=Path, default=Path(__file__).with_name("watchlist.json"))
    parser.add_argument("--dotenv", type=Path, default=Path(".env"))
    parser.add_argument("--output", type=Path, default=Path(__file__).with_name("relay-v3-daily-report.json"))
    args = parser.parse_args()
    local_day = date.fromisoformat(args.date)
    start_local = datetime.combine(local_day, time.min, tzinfo=SHANGHAI)
    end_local = start_local + timedelta(days=1)
    profiles = json.loads(args.watchlist.read_text(encoding="utf-8")).get("watchlist", [])
    by_wallet = {profile["solana"]: profile["name"] for profile in profiles}
    filters = [{"user": wallet} for wallet in by_wallet]
    key = load_key(args.dotenv)
    all_rows: list[dict[str, Any]] = []
    continuation = None
    while True:
        page = fetch_page(filters, int(start_local.timestamp()), int(end_local.timestamp()), key, continuation)
        all_rows.extend(rows(page))
        continuation = page.get("continuation")
        if not continuation:
            break
    records = [summarize(item, by_wallet[item.get("user")]) for item in all_rows if item.get("user") in by_wallet]
    records.sort(key=lambda item: item["started_at_cst"] or "")
    output = {
        "date_cst": args.date,
        "range_cst": [start_local.isoformat(), end_local.isoformat()],
        "request_count": len(records),
        "records": records,
    }
    args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    grouped: dict[str, int] = defaultdict(int)
    for record in records:
        grouped[record["name"]] += 1
    print(json.dumps({"requests": len(records), "by_name": dict(grouped)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

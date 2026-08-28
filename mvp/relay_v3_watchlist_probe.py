#!/usr/bin/env python3
"""Read-only v3 compatibility probe for a local Solana watchlist."""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from relay_endpoint_compare import API, SOLANA_CHAIN, load_key, rows


if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")


CHAIN_NAMES = {
    1: "Ethereum",
    56: "BNB Chain",
    8453: "Base",
    4663: "Robinhood Chain",
    792_703_809: "Solana",
}


def chain_name(chain_id: Any) -> str | None:
    try:
        number = int(chain_id)
    except (TypeError, ValueError):
        return None
    return CHAIN_NAMES.get(number, f"chain:{number}")


def currency_name(value: Any) -> str | None:
    currency = value if isinstance(value, dict) else {}
    symbol = currency.get("symbol")
    address = currency.get("address")
    if symbol and address:
        return f"{symbol} ({address})"
    return symbol or address


def timestamp_iso(value: Any) -> str | None:
    if not isinstance(value, (int, float)):
        return None
    seconds = value / 1000 if value > 10_000_000_000 else value
    return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat()


def latest_trade(item: dict[str, Any]) -> dict[str, Any]:
    data = item.get("data") or {}
    route = ((data.get("route") or {}).get("actual") or {})
    origin = route.get("origin") or {}
    destination = route.get("destination") or {}
    source_currency = (origin.get("inputCurrency") or {}).get("currency") or {}
    destination_currency = (destination.get("outputCurrency") or {}).get("currency") or {}
    successful_out = [tx for tx in data.get("outTxs") or [] if tx.get("status") == "success"]
    completed = max((value for tx in successful_out if (value := timestamp_iso(tx.get("timestamp")))), default=None)
    return {
        "request_id": item.get("id"),
        "request_status": item.get("status"),
        "source_chain": chain_name(source_currency.get("chainId")) or chain_name(item.get("originChainId")),
        "source_token": currency_name(source_currency),
        "destination_chain": chain_name(destination_currency.get("chainId")) or chain_name(item.get("destinationChainId")),
        "destination_token": currency_name(destination_currency),
        "started_at": item.get("createdAt"),
        "completed_at": completed,
        "completed_at_source": "outTx.status=success timestamp" if completed else None,
    }


def get_v3(wallet: str, key: str) -> tuple[int, Any]:
    params = {
        "user": wallet,
        "originChainId": SOLANA_CHAIN,
        "limit": 50,
        "sortBy": "createdAt",
        "sortDirection": "desc",
    }
    request = Request(
        f"{API}/v3?{urlencode(params)}",
        headers={"accept": "application/json", "user-agent": "fomo-readonly-audit/0.1", "x-api-key": key},
    )
    try:
        with urlopen(request, timeout=20) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        try:
            return error.code, json.load(error)
        except json.JSONDecodeError:
            return error.code, {"error": "non_json_error"}
    except (URLError, TimeoutError) as error:
        return 0, {"error": type(error).__name__}


def has_v3_output_currency(item: dict[str, Any]) -> bool:
    route = (((item.get("data") or {}).get("route") or {}).get("actual") or {})
    return bool((((route.get("destination") or {}).get("outputCurrency") or {}).get("currency")))


def main() -> int:
    parser = argparse.ArgumentParser(description="Probe v3 visibility for a local watchlist without exposing API keys")
    parser.add_argument("--watchlist", type=Path, default=Path(__file__).with_name("watchlist.json"))
    parser.add_argument("--dotenv", type=Path, default=Path(".env"))
    parser.add_argument("--output", type=Path, default=Path(__file__).with_name("relay-v3-watchlist-probe.json"))
    args = parser.parse_args()
    key = load_key(args.dotenv)
    profiles = json.loads(args.watchlist.read_text(encoding="utf-8")).get("watchlist", [])
    result = []
    for profile in profiles:
        code, payload = get_v3(profile["solana"], key)
        entries = rows(payload)
        result.append(
            {
                "name": profile["name"],
                "solana": profile["solana"],
                "http_status": code,
                "rows": len(entries),
                "unique_request_ids": len({item.get("id") for item in entries if item.get("id")}),
                "statuses": dict(Counter(item.get("status", "unknown") for item in entries)),
                "rows_with_output_currency": sum(has_v3_output_currency(item) for item in entries),
                "error_code": payload.get("code") if isinstance(payload, dict) and code >= 400 else None,
                "latest_trade": latest_trade(entries[0]) if entries else None,
            }
        )
    output = {"generated_at": datetime.now(timezone.utc).isoformat(), "results": result}
    args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

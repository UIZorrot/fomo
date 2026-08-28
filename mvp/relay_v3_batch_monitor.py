#!/usr/bin/env python3
"""Read-only one-request-per-interval v3 monitor for a local Solana watchlist."""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from relay_endpoint_compare import API, SOLANA_CHAIN, load_key, rows


if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")


CHAINS = {1: "Ethereum", 56: "BNB Chain", 8453: "Base", 4663: "Robinhood Chain", 792_703_809: "Solana"}


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def chain_name(value: Any) -> str | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return CHAINS.get(number, f"chain:{number}")


def completed_at(data: dict[str, Any]) -> str | None:
    values = []
    for tx in data.get("outTxs") or []:
        if tx.get("status") != "success" or not isinstance(tx.get("timestamp"), (int, float)):
            continue
        stamp = tx["timestamp"] / 1000 if tx["timestamp"] > 10_000_000_000 else tx["timestamp"]
        values.append(datetime.fromtimestamp(stamp, timezone.utc).isoformat())
    return max(values, default=None)


def first_hash(transactions: list[dict[str, Any]], status: str | None = None) -> str | None:
    for tx in transactions:
        if status is not None and tx.get("status") != status:
            continue
        value = tx.get("txHash") or tx.get("hash")
        if value:
            return value
    return None


def elapsed_seconds(started_at: Any, finished_at: str | None) -> float | None:
    if not isinstance(started_at, str) or not finished_at:
        return None
    try:
        start = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
        finish = datetime.fromisoformat(finished_at.replace("Z", "+00:00"))
        return round((finish - start).total_seconds(), 3)
    except ValueError:
        return None


def poll(filters: list[dict[str, str]], key: str) -> tuple[int, list[dict[str, Any]]]:
    params = {
        "originChainId": SOLANA_CHAIN,
        "limit": 50,
        "sortBy": "createdAt",
        "sortDirection": "desc",
        "filters": json.dumps(filters, separators=(",", ":")),
    }
    request = Request(
        f"{API}/v3?{urlencode(params)}",
        headers={"accept": "application/json", "user-agent": "fomo-readonly-monitor/0.1", "x-api-key": key},
    )
    try:
        with urlopen(request, timeout=20) as response:
            return response.status, rows(json.load(response))
    except HTTPError as error:
        return error.code, []
    except (URLError, TimeoutError, json.JSONDecodeError):
        return 0, []


def to_record(profile: dict[str, str], item: dict[str, Any]) -> dict[str, Any] | None:
    data = item.get("data") or {}
    route = ((data.get("route") or {}).get("actual") or {})
    origin = route.get("origin") or {}
    destination = route.get("destination") or {}
    source_value = origin.get("inputCurrency") or {}
    destination_value = destination.get("outputCurrency") or {}
    source_currency = source_value.get("currency") or {}
    destination_currency = destination_value.get("currency") or {}
    if not destination_currency.get("address"):
        return None
    source_amount = source_value.get("amountFormatted") or source_value.get("amount")
    destination_amount = destination_value.get("amountFormatted") or destination_value.get("amount")
    finished = completed_at(data)
    return {
        "detected_at": now(),
        "name": profile["name"],
        "solana": profile["solana"],
        "request_id": item.get("id"),
        "status": item.get("status"),
        "relay_updated_at": item.get("updatedAt"),
        "recipient": item.get("recipient"),
        "source_chain": chain_name(source_currency.get("chainId")),
        "source_token": source_currency.get("symbol") or source_currency.get("address"),
        "source_token_address": source_currency.get("address"),
        "source_amount": str(source_amount) if source_amount is not None else None,
        "source_usdc": str(source_amount) if source_currency.get("symbol") == "USDC" and source_amount is not None else None,
        "source_usd": str(source_value.get("amountUsd")) if source_value.get("amountUsd") is not None else None,
        "origin_tx_hash": first_hash(data.get("inTxs") or []),
        "destination_chain": chain_name(destination_currency.get("chainId")),
        "destination_token": destination_currency.get("symbol") or destination_currency.get("address"),
        "destination_token_address": destination_currency.get("address"),
        "destination_amount": str(destination_amount) if destination_amount is not None else None,
        "destination_usd": str(destination_value.get("amountUsd")) if destination_value.get("amountUsd") is not None else None,
        "destination_tx_hash": first_hash(data.get("outTxs") or [], status="success"),
        "started_at": item.get("createdAt"),
        "completed_at": finished,
        "completed_at_source": "outTx.status=success timestamp" if finished else None,
        "relay_to_completion_seconds": elapsed_seconds(item.get("createdAt"), finished),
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
    path.write_text(json.dumps({"seen_request_ids": sorted(seen), "recorded_request_ids": sorted(recorded)}, indent=2), encoding="utf-8")


def save_health(path: Path, health: dict[str, Any]) -> None:
    """Publish a small, locally-readable monitor heartbeat.

    A direct write is intentional: Windows file viewers can transiently lock the
    target and reject an otherwise atomic replace operation.
    """
    path.write_text(json.dumps(health, indent=2), encoding="utf-8")


def append(records: list[dict[str, Any]], jsonl: Path, csv_path: Path) -> None:
    if not records:
        return
    with jsonl.open("a", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
    new_fields = list(records[0])
    if not csv_path.exists() or csv_path.stat().st_size == 0:
        with csv_path.open("a", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=new_fields)
            writer.writeheader()
            writer.writerows(records)
        return
    with csv_path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        old_fields = reader.fieldnames or []
        old_rows = list(reader)
    fields = list(dict.fromkeys([*old_fields, *new_fields]))
    if fields == old_fields:
        with csv_path.open("a", encoding="utf-8", newline="") as handle:
            csv.DictWriter(handle, fieldnames=fields).writerows(records)
        return
    with csv_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(old_rows)
        writer.writerows(records)


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only v3 batch watchlist monitor")
    parser.add_argument("--watchlist", type=Path, default=Path(__file__).with_name("watchlist.json"))
    parser.add_argument("--dotenv", type=Path, default=Path(".env"))
    parser.add_argument("--state", type=Path, default=Path(__file__).with_name("relay-v3-monitor-state.json"))
    parser.add_argument("--jsonl", type=Path, default=Path(__file__).with_name("relay-v3-new-trades.jsonl"))
    parser.add_argument("--csv", type=Path, default=Path(__file__).with_name("relay-v3-new-trades.csv"))
    parser.add_argument("--health", type=Path, default=Path(__file__).with_name("relay-v3-monitor-health.json"))
    parser.add_argument("--interval", type=float, default=1.0)
    parser.add_argument("--baseline", action="store_true")
    parser.add_argument("--cycles", type=int, help="number of one-request batch polls before exit")
    args = parser.parse_args()
    if args.interval < 1:
        parser.error("--interval must be at least 1 second")
    profiles = json.loads(args.watchlist.read_text(encoding="utf-8")).get("watchlist", [])
    if not profiles:
        parser.error("watchlist is empty")
    by_wallet = {profile["solana"]: profile for profile in profiles}
    filters = [{"user": wallet} for wallet in by_wallet]
    key = load_key(args.dotenv)
    seen, recorded = load_state(args.state)
    baseline = args.baseline or not args.state.exists()
    count = 0
    failures = 0
    monitor_started_at = now()
    next_poll = time.monotonic()
    print(f"read-only v3 batch monitor: {len(profiles)} wallets; one request every {args.interval:g}s", file=sys.stderr)
    while args.cycles is None or count < args.cycles:
        delay = next_poll - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        poll_started_at = now()
        poll_started = time.monotonic()
        status, records = poll(filters, key)
        poll_finished_at = now()
        latency_ms = round((time.monotonic() - poll_started) * 1000, 1)
        if status != 200:
            failures += 1
            save_health(args.health, {
                "updated_at": poll_finished_at,
                "running": False,
                "pid": os.getpid(),
                "monitor_started_at": monitor_started_at,
                "poll_count": count + 1,
                "last_poll_started_at": poll_started_at,
                "last_poll_finished_at": poll_finished_at,
                "last_http_status": status,
                "last_latency_ms": latency_ms,
                "last_result_count": 0,
                "last_new_record_count": 0,
                "consecutive_failures": failures,
                "last_error": f"Relay v3 returned HTTP {status}",
            })
            print(f"stopped: Relay v3 returned HTTP {status}", file=sys.stderr)
            save_state(args.state, seen, recorded)
            return 2
        new_records = []
        for item in records:
            request_id = item.get("id")
            profile = by_wallet.get(item.get("user"))
            if not request_id or not profile:
                continue
            seen.add(request_id)
            record = to_record(profile, item)
            if baseline:
                if record:
                    recorded.add(request_id)
            elif record and request_id not in recorded:
                recorded.add(request_id)
                new_records.append(record)
        append(new_records, args.jsonl, args.csv)
        for record in new_records:
            print(json.dumps(record, ensure_ascii=False), flush=True)
        save_state(args.state, seen, recorded)
        failures = 0
        save_health(args.health, {
            "updated_at": poll_finished_at,
            "running": True,
            "pid": os.getpid(),
            "monitor_started_at": monitor_started_at,
            "poll_count": count + 1,
            "last_poll_started_at": poll_started_at,
            "last_poll_finished_at": poll_finished_at,
            "last_http_status": status,
            "last_latency_ms": latency_ms,
            "last_result_count": len(records),
            "last_new_record_count": len(new_records),
            "consecutive_failures": failures,
            "last_error": None,
        })
        baseline = False
        count += 1
        next_poll += args.interval
        if next_poll < time.monotonic():
            next_poll = time.monotonic()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

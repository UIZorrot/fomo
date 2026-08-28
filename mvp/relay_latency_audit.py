#!/usr/bin/env python3
"""Read-only audit of when FOMO Relay requests expose destination-token data.

This tool does not construct quotes, submit transactions, connect a wallet, or
use FOMO credentials.  It records evidence needed to answer one narrow
question: did a public Relay request identify its requested destination asset
before Relay reported a destination submission or success?
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from fomo_fast_watch import RELAY_API, RELAY_SOLANA_CHAIN_ID, get_json, load_watchlist


if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")


TERMINAL = {"success", "failure", "refund", "fallback"}


def utc_now() -> str:
    return datetime.now(tz=timezone.utc).isoformat()


def recent_fomo_requests(limit: int) -> list[dict[str, Any]]:
    query = urlencode(
        {
            "originChainId": RELAY_SOLANA_CHAIN_ID,
            "referrer": "fomo",
            "limit": min(limit, 50),
            "sortBy": "createdAt",
            "sortDirection": "desc",
        }
    )
    payload = get_json(f"{RELAY_API}?{query}")
    return payload.get("requests", [])


def address(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def destination_token(request: dict[str, Any]) -> tuple[str | None, str | None, str | None]:
    """Return (token, source, chain id) without guessing from calldata."""
    data = request.get("data") or {}
    currency_out = (data.get("metadata") or {}).get("currencyOut") or {}
    currency = currency_out.get("currency") or {}
    token = address(currency.get("address"))
    if token:
        return token, "metadata.currencyOut", str(currency.get("chainId"))

    # Requests v3 promotes the route and separates its quoted and actual forms.
    actual_route = ((data.get("route") or {}).get("actual") or {})
    v3_currency_out = ((actual_route.get("destination") or {}).get("outputCurrency") or {})
    currency = v3_currency_out.get("currency") or {}
    token = address(currency.get("address"))
    if token:
        return token, "route.actual.destination.outputCurrency", str(currency.get("chainId"))

    # State changes are reliable only as an observed recipient credit. They are
    # a fallback for completed transactions, never evidence of a pre-fill asset.
    recipient = request.get("recipient")
    for out_tx in data.get("outTxs") or []:
        for item in out_tx.get("stateChanges") or []:
            change = item.get("change") or {}
            token = address((change.get("data") or {}).get("tokenAddress"))
            try:
                positive = int(change.get("balanceDiff", "0")) > 0
            except (TypeError, ValueError):
                positive = False
            if token and positive and item.get("address", "").lower() == str(recipient).lower():
                return token, "outTx.stateChanges.recipientCredit", str(out_tx.get("chainId"))
    return None, None, None


def tx_summary(transactions: Any) -> list[dict[str, Any]]:
    return [
        {
            "hash": tx.get("hash") or tx.get("txHash"),
            "status": tx.get("status"),
            "chain_id": tx.get("chainId"),
            "timestamp": tx.get("timestamp"),
            "block": tx.get("block"),
        }
        for tx in (transactions or [])
    ]


def field_presence(request: dict[str, Any]) -> dict[str, bool | int]:
    """Describe visible public fields without inferring anything from calldata."""
    data = request.get("data") or {}
    metadata = data.get("metadata") or {}
    actual_route = ((data.get("route") or {}).get("actual") or {})
    actual_destination = actual_route.get("destination") or {}
    in_txs = data.get("inTxs") or []
    out_txs = data.get("outTxs") or []
    return {
        "recipient": bool(request.get("recipient")),
        "metadata.currencyIn": bool((metadata.get("currencyIn") or {}).get("currency")),
        "metadata.currencyOut": bool((metadata.get("currencyOut") or {}).get("currency")),
        "route.actual.destination.outputCurrency": bool(
            (actual_destination.get("outputCurrency") or {}).get("currency")
        ),
        "inTxs": bool(in_txs),
        "inTx.hash": any(tx.get("hash") or tx.get("txHash") for tx in in_txs),
        "inTx.status": any(tx.get("status") for tx in in_txs),
        "outTxs": bool(out_txs),
        "outTx.hash": any(tx.get("hash") or tx.get("txHash") for tx in out_txs),
        "outTx.status": any(tx.get("status") for tx in out_txs),
        "outTx.stateChanges": any(tx.get("stateChanges") for tx in out_txs),
        "outTx.success": any(tx.get("status") == "success" for tx in out_txs),
        "inTx.count": len(in_txs),
        "outTx.count": len(out_txs),
    }


def snapshot(request: dict[str, Any], watched: dict[str, str], first_seen: str) -> dict[str, Any]:
    data = request.get("data") or {}
    token, token_source, target_chain = destination_token(request)
    status = request.get("status") or "unknown"
    out_txs = tx_summary(data.get("outTxs"))
    return {
        "observed_at": utc_now(),
        "first_seen_at": first_seen,
        "request_id": request.get("id"),
        "request_status": status,
        "solana": request.get("user"),
        "name": watched.get(request.get("user"), "unattributed-fomo-user"),
        "recipient": request.get("recipient"),
        "created_at": request.get("createdAt"),
        "updated_at": request.get("updatedAt"),
        "destination_token": token,
        "destination_token_source": token_source,
        "destination_chain_id": target_chain,
        "origin_transactions": tx_summary(data.get("inTxs")),
        "destination_transactions": out_txs,
        "field_presence": field_presence(request),
        "candidate_pre_fill_visibility": bool(token) and status not in TERMINAL and not any(
            tx.get("status") == "success" for tx in out_txs
        ),
        "interpretation": (
            "candidate_only: target token is visible while Relay has not reported a successful destination transaction"
            if bool(token) and status not in TERMINAL and not any(tx.get("status") == "success" for tx in out_txs)
            else "not_pre_fill_evidence: token absent, terminal state, or destination transaction already reports success"
        ),
    }


def emit(record: dict[str, Any], output: Path) -> None:
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
    print(line, flush=True)
    with output.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def run(args: argparse.Namespace) -> int:
    profiles, _config = load_watchlist(args.watchlist)
    output = args.output
    known: dict[str, dict[str, Any]] = {}
    print(
        (
            "read-only audit: all public FOMO requests"
            if args.all_fomo
            else f"read-only audit: {len(profiles)} watched wallets"
        )
        + f"; polling public Relay every {args.poll_seconds:g}s",
        file=sys.stderr,
    )
    while True:
        for request in recent_fomo_requests(args.limit):
            wallet = request.get("user")
            request_id = request.get("id")
            if (not args.all_fomo and wallet not in profiles) or not request_id:
                continue
            now = utc_now()
            state = snapshot(request, profiles, known.get(request_id, {}).get("first_seen_at", now))
            fingerprint = json.dumps(
                {
                    "status": state["request_status"],
                    "token": state["destination_token"],
                    "out": state["destination_transactions"],
                    "updated": state["updated_at"],
                },
                sort_keys=True,
            )
            previous = known.get(request_id)
            if not previous or previous["fingerprint"] != fingerprint:
                known[request_id] = {"first_seen_at": state["first_seen_at"], "fingerprint": fingerprint}
                emit(state, output)
        if args.once:
            break
        time.sleep(args.poll_seconds)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Passive Relay timing audit for FOMO cross-chain requests")
    parser.add_argument("--watchlist", type=Path, default=Path(__file__).with_name("watchlist.example.json"))
    parser.add_argument("--output", type=Path, default=Path(__file__).with_name("relay-audit.jsonl"))
    parser.add_argument("--limit", type=int, default=50, help="newest public requests to inspect per poll")
    parser.add_argument("--poll-seconds", type=float, default=2.0, help="public API poll interval")
    parser.add_argument("--all-fomo", action="store_true", help="audit all public requests attributed to referrer=fomo")
    parser.add_argument("--once", action="store_true", help="record one snapshot and exit")
    args = parser.parse_args()
    if args.poll_seconds < 1:
        parser.error("poll-seconds must be at least 1 to respect public API limits")
    try:
        return run(args)
    except Exception as error:  # Keep a long audit alive only when explicitly restarted.
        print(f"error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

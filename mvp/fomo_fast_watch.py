#!/usr/bin/env python3
"""Fast public-chain FOMO trade monitor.

It deliberately makes no authenticated FOMO API calls and never submits a
transaction.  It resolves Solana -> EVM only when a completed Relay request
contains a consistent sender, recipient and destination credit.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


# Windows PowerShell may still expose a GBK console. Watchlist names can contain
# emoji, so make JSONL stdout deterministic instead of failing on a real signal.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")


SOLANA_RPC = "https://api.mainnet-beta.solana.com"
RELAY_API = "https://api.relay.link/requests/v2"
RELAYER = "AgmLJBMDCqWynYnQiPCuj9ewsNNsBJXyzoUhD9LJzN51"
USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
RELAY_SOLANA_CHAIN_ID = 792_703_809
EVM_CHAINS = {1, 56, 143, 4663, 8453}


class NetworkError(RuntimeError):
    pass


def get_json(url: str, timeout: int = 20) -> Any:
    request = Request(url, headers={"accept": "application/json", "user-agent": "fomo-fast-watch/0.1"})
    for attempt in range(4):
        try:
            with urlopen(request, timeout=timeout) as response:
                return json.load(response)
        except HTTPError as error:
            if error.code == 429 and attempt < 3:
                time.sleep(1 << attempt)
                continue
            raise NetworkError(f"GET {url}: {error}") from error
        except (URLError, TimeoutError, json.JSONDecodeError) as error:
            raise NetworkError(f"GET {url}: {error}") from error
    raise AssertionError("unreachable retry loop")


def post_json(url: str, body: Any, timeout: int = 20) -> Any:
    request = Request(
        url,
        data=json.dumps(body).encode(),
        headers={"content-type": "application/json", "user-agent": "fomo-fast-watch/0.1"},
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            payload = json.load(response)
    except (HTTPError, URLError, TimeoutError, json.JSONDecodeError) as error:
        raise NetworkError(f"POST {url}: {error}") from error
    if payload.get("error"):
        raise NetworkError(f"RPC error: {payload['error']}")
    return payload["result"]


def rpc(method: str, params: list[Any]) -> Any:
    return post_json(SOLANA_RPC, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})


def relay_pages(wallet: str, max_pages: int = 4) -> list[dict[str, Any]]:
    """Fetch a bounded, newest-first Relay history for this Solana wallet."""
    base = {
        "user": wallet,
        "originChainId": RELAY_SOLANA_CHAIN_ID,
        "referrer": "fomo",
        "status": "success",
        "limit": 50,
        "sortBy": "createdAt",
        "sortDirection": "desc",
    }
    all_requests: list[dict[str, Any]] = []
    continuation: str | None = None
    for _ in range(max_pages):
        params = dict(base)
        if continuation:
            params["continuation"] = continuation
        page = get_json(f"{RELAY_API}?{urlencode(params)}")
        all_requests.extend(page.get("requests", []))
        continuation = page.get("continuation")
        if not continuation:
            break
    return all_requests


def same_address(left: Any, right: Any) -> bool:
    return isinstance(left, str) and isinstance(right, str) and left.lower() == right.lower()


def is_evm_address(address: Any) -> bool:
    return isinstance(address, str) and len(address) == 42 and address[:2] == "0x" and all(c in "0123456789abcdefABCDEF" for c in address[2:])


def verified_relay_transfer(wallet: str, request: dict[str, Any]) -> dict[str, Any] | None:
    """Return a verified mapping; reject records with incomplete evidence."""
    if request.get("status") != "success" or request.get("referrer") != "fomo" or request.get("user") != wallet:
        return None
    recipient = request.get("recipient")
    data = request.get("data") or {}
    metadata = data.get("metadata") or {}
    if not is_evm_address(recipient) or metadata.get("sender") != wallet or not same_address(metadata.get("recipient"), recipient):
        return None

    currency_in = metadata.get("currencyIn") or {}
    currency_out = metadata.get("currencyOut") or {}
    input_currency = currency_in.get("currency") or {}
    output_currency = currency_out.get("currency") or {}
    if input_currency.get("chainId") != RELAY_SOLANA_CHAIN_ID or input_currency.get("address") != USDC:
        return None
    if output_currency.get("chainId") not in EVM_CHAINS or not is_evm_address(output_currency.get("address")):
        return None

    credited = any(
        tx.get("chainId") == output_currency.get("chainId")
        and tx.get("status") == "success"
        and any(
            same_address(change.get("address"), recipient)
            and same_address((change.get("change") or {}).get("data", {}).get("tokenAddress"), output_currency.get("address"))
            and int((change.get("change") or {}).get("balanceDiff", "0")) > 0
            for change in tx.get("stateChanges", [])
        )
        for tx in data.get("outTxs", [])
    )
    if not credited:
        return None
    return {
        "evm": recipient,
        "chain_id": output_currency["chainId"],
        "token": output_currency["address"],
        "created_at": request.get("createdAt"),
        "request_id": request.get("id") or request.get("requestId"),
    }


def resolve(wallet: str, max_pages: int) -> dict[str, Any]:
    verified = [entry for request in relay_pages(wallet, max_pages) if (entry := verified_relay_transfer(wallet, request))]
    # Retain an address only once, retaining its newest verified appearance.
    addresses: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in verified:
        key = entry["evm"].lower()
        if key not in seen:
            addresses.append(entry)
            seen.add(key)
    return {
        "solana": wallet,
        "verified_evm": addresses,
        "status": "resolved" if len(addresses) == 1 else ("rotating" if addresses else "no_verified_relay_match"),
        "method": "completed Relay request: FOMO referrer + sender/recipient + destination token credit",
        "sample_size": len(verified),
    }


def load_watchlist(path: Path) -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    profiles: dict[str, str] = {}
    for item in payload.get("watchlist", []):
        address = item["solana"].strip()
        profiles[address] = item.get("name", address)
    if not profiles:
        raise ValueError("watchlist is empty")
    return profiles, payload


def token_amount(balance: dict[str, Any] | None) -> int:
    if not balance:
        return 0
    return int((balance.get("uiTokenAmount") or {}).get("amount", "0"))


def wallet_deltas(transaction: dict[str, Any], watched: set[str]) -> dict[str, dict[str, int]]:
    """Calculate SPL-token raw-unit deltas per watched token-account owner."""
    meta = transaction.get("meta") or {}
    before = {(item.get("owner"), item.get("accountIndex"), item.get("mint")): token_amount(item) for item in meta.get("preTokenBalances", [])}
    after = {(item.get("owner"), item.get("accountIndex"), item.get("mint")): token_amount(item) for item in meta.get("postTokenBalances", [])}
    totals: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for owner, _account, mint in before.keys() | after.keys():
        if owner in watched and mint:
            totals[owner][mint] += after.get((owner, _account, mint), 0) - before.get((owner, _account, mint), 0)
    return totals


def infer_trade(deltas: dict[str, int]) -> tuple[str, list[dict[str, Any]], float | None]:
    usdc_delta = deltas.get(USDC, 0)
    assets = [{"mint": mint, "raw_delta": amount} for mint, amount in deltas.items() if mint != USDC and amount]
    if usdc_delta < 0 and any(asset["raw_delta"] > 0 for asset in assets):
        action = "BUY"
    elif usdc_delta > 0 and any(asset["raw_delta"] < 0 for asset in assets):
        action = "SELL"
    elif assets:
        action = "SWAP_OR_TRANSFER"
    else:
        action = "USDC_TRANSFER"
    notional = round(abs(usdc_delta) / 1_000_000, 6) if usdc_delta else None
    return action, assets, notional


def trade_events(signature: str, transaction: dict[str, Any], profiles: dict[str, str]) -> list[dict[str, Any]]:
    if not transaction or (transaction.get("meta") or {}).get("err") is not None:
        return []
    block_time = transaction.get("blockTime")
    timestamp = datetime.fromtimestamp(block_time, tz=timezone.utc).isoformat() if block_time else None
    events = []
    for owner, deltas in wallet_deltas(transaction, set(profiles)).items():
        action, assets, usdc_notional = infer_trade(deltas)
        if not assets:
            continue
        events.append({
            "observed_at": datetime.now(tz=timezone.utc).isoformat(),
            "block_time": timestamp,
            "signal": "FOMO_RELAYER_CONFIRMED",
            "confidence": "high" if action in {"BUY", "SELL"} else "medium",
            "action": action,
            "name": profiles[owner],
            "solana": owner,
            "usdc_raw_delta": deltas.get(USDC, 0),
            "usdc_notional": usdc_notional,
            "assets": assets,
            "signature": signature,
            "solscan": f"https://solscan.io/tx/{signature}",
        })
    return events


def latest_signatures(limit: int) -> list[str]:
    records = rpc("getSignaturesForAddress", [RELAYER, {"limit": limit, "commitment": "confirmed"}])
    return [record["signature"] for record in records if not record.get("err")]


def transaction_for(signature: str) -> dict[str, Any] | None:
    return rpc("getTransaction", [signature, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0, "commitment": "confirmed"}])


def write_event(event: dict[str, Any], output: Path | None) -> None:
    line = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
    print(line, flush=True)
    if output:
        with output.open("a", encoding="utf-8") as file:
            file.write(line + "\n")


def command_resolve(args: argparse.Namespace) -> int:
    for wallet in args.solana:
        print(json.dumps(resolve(wallet, args.pages), ensure_ascii=False, indent=2))
    return 0


def command_replay(args: argparse.Namespace) -> int:
    profiles, _ = load_watchlist(args.watchlist)
    count = 0
    for signature in reversed(latest_signatures(args.limit)):
        for event in trade_events(signature, transaction_for(signature), profiles):
            write_event(event, args.output)
            count += 1
    print(f"replay complete: {count} watched-wallet events", file=sys.stderr)
    return 0


def command_watch(args: argparse.Namespace) -> int:
    profiles, config = load_watchlist(args.watchlist)
    interval = float(config.get("poll_seconds", args.poll_seconds))
    # Establish a baseline so startup does not emit historical transactions.
    seen = set(latest_signatures(args.limit))
    print(f"watching {len(profiles)} Solana wallets via FOMO relayer; baseline={len(seen)}", file=sys.stderr)
    while True:
        try:
            current = latest_signatures(args.limit)
            unseen = [signature for signature in current if signature not in seen]
            for signature in reversed(unseen):
                for event in trade_events(signature, transaction_for(signature), profiles):
                    write_event(event, args.output)
            seen.update(current)
            # Keep only a bounded dedup set; this monitor is intended for a live session.
            seen.intersection_update(current[: args.limit])
        except NetworkError as error:
            print(f"network warning: {error}", file=sys.stderr)
        time.sleep(interval)


def main() -> int:
    parser = argparse.ArgumentParser(description="Fast public-chain trade signal monitor for FOMO wallets")
    subparsers = parser.add_subparsers(dest="command", required=True)
    resolve_parser = subparsers.add_parser("resolve", help="verify Solana -> EVM mappings from Relay history")
    resolve_parser.add_argument("solana", nargs="+", help="Solana wallet address(es)")
    resolve_parser.add_argument("--pages", type=int, default=4, help="Relay pages per address, 50 rows each (default: 4)")
    resolve_parser.set_defaults(func=command_resolve)
    for name, handler, help_text in (("replay", command_replay, "analyse latest relayer transactions once"), ("watch", command_watch, "poll relayer for new confirmed transactions")):
        child = subparsers.add_parser(name, help=help_text)
        child.add_argument("--watchlist", type=Path, default=Path(__file__).with_name("watchlist.example.json"))
        child.add_argument("--limit", type=int, default=100, help="relayer signatures held in the live window")
        child.add_argument("--output", type=Path, help="append JSONL signals to this file")
        child.add_argument("--poll-seconds", type=float, default=1.0, help="fallback poll interval if config omits it")
        child.set_defaults(func=handler)
    args = parser.parse_args()
    try:
        return args.func(args)
    except (NetworkError, ValueError, KeyError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

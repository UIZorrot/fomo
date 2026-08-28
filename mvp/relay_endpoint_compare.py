#!/usr/bin/env python3
"""Read-only, low-rate comparison of Relay Requests API visibility.

The script accepts an API key only through RELAY_API_KEY in the process
environment or the workspace .env file. It never prints or writes the key.
"""

from __future__ import annotations

import argparse
import json
import os
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


API = "https://api.relay.link/requests"
SOLANA_CHAIN = 792_703_809


def load_key(dotenv: Path) -> str:
    key = os.environ.get("RELAY_API_KEY", "").strip()
    if key:
        return key
    if dotenv.exists():
        for raw in dotenv.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if line.startswith("RELAY_API_KEY="):
                value = line.split("=", 1)[1].strip().strip('"').strip("'")
                if value:
                    return value
    raise RuntimeError("RELAY_API_KEY is not set in the environment or .env")


def fetch(version: str, api_key: str | None) -> tuple[int, Any]:
    params = {
        "originChainId": SOLANA_CHAIN,
        "referrer": "fomo",
        "limit": 50,
        "sortBy": "createdAt",
        "sortDirection": "desc",
    }
    # Relay's v3 referrer filter explicitly requires this query parameter.
    # Keep the same key in the header as documented; neither is logged or saved.
    if version == "v3" and api_key:
        params["apiKey"] = api_key
    headers = {"accept": "application/json", "user-agent": "fomo-readonly-audit/0.1"}
    if api_key:
        headers["x-api-key"] = api_key
    request = Request(f"{API}/{version}?{urlencode(params)}", headers=headers)
    try:
        with urlopen(request, timeout=20) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        try:
            body = json.load(error)
        except json.JSONDecodeError:
            body = {"error": "non_json_error"}
        return error.code, body
    except (URLError, TimeoutError) as error:
        return 0, {"error": type(error).__name__}


def rows(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        return []
    result = payload.get("requests")
    return result if isinstance(result, list) else []


def one_observation(version: str, source: str, api_key: str | None) -> dict[str, Any]:
    status_code, payload = fetch(version, api_key)
    entries = rows(payload)
    return {
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "version": version,
        "source": source,
        "http_status": status_code,
        "request_count": len(entries),
        "request_ids": [entry.get("id") for entry in entries if entry.get("id")],
        "statuses": Counter(entry.get("status", "unknown") for entry in entries),
        "has_currency_out": sum(
            bool((((entry.get("data") or {}).get("metadata") or {}).get("currencyOut") or {}).get("currency"))
            or bool(
                (((((entry.get("data") or {}).get("route") or {}).get("actual") or {}).get("destination") or {}).get(
                    "outputCurrency", {}
                ).get("currency"))
            )
            for entry in entries
        ),
        "error_code": payload.get("code") if isinstance(payload, dict) and status_code >= 400 else None,
    }


def aggregate(observations: list[dict[str, Any]]) -> dict[str, Any]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for item in observations:
        groups.setdefault(f"{item['version']}:{item['source']}", []).append(item)
    summary = {}
    for name, group in groups.items():
        http = Counter(str(item["http_status"]) for item in group)
        statuses = Counter()
        request_ids: set[str] = set()
        for item in group:
            statuses.update(item["statuses"])
            request_ids.update(item["request_ids"])
        summary[name] = {
            "attempts": len(group),
            "http_statuses": dict(http),
            "rows_seen": sum(item["request_count"] for item in group),
            "unique_request_ids": len(request_ids),
            "status_rows": dict(statuses),
            "currency_out_rows": sum(item["has_currency_out"] for item in group),
        }
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Compare read-only Relay Requests visibility without exposing API keys")
    parser.add_argument("--mode", choices=("v3", "v2-compare"), required=True)
    parser.add_argument("--seconds", type=int, default=60)
    parser.add_argument("--dotenv", type=Path, default=Path(".env"))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not 1 <= args.seconds <= 60:
        parser.error("--seconds must be between 1 and 60")
    key = load_key(args.dotenv)
    observations: list[dict[str, Any]] = []
    for index in range(args.seconds):
        if args.mode == "v3":
            observations.append(one_observation("v3", "api_key", key))
        else:
            source, supplied_key = ("anonymous", None) if index % 2 == 0 else ("api_key", key)
            observations.append(one_observation("v2", source, supplied_key))
        if index + 1 < args.seconds:
            time.sleep(1)
    output = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "mode": args.mode,
        "seconds": args.seconds,
        "summary": aggregate(observations),
        "observations": observations,
        "notes": "Read-only endpoint comparison. API keys and response bodies are intentionally omitted.",
    }
    args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(output["summary"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

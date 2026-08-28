#!/usr/bin/env python3
"""Summarize passive Relay observations by request lifecycle status.

This reads JSONL emitted by relay_latency_audit.py.  It does not call any API,
construct quotes, or submit transactions.
"""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any


FIELDS = (
    "metadata.currencyIn",
    "metadata.currencyOut",
    "route.actual.destination.outputCurrency",
    "inTx.hash",
    "outTx.hash",
    "outTx.stateChanges",
    "outTx.success",
)

ORDER = {"waiting": 0, "depositing": 1, "pending": 2, "submitted": 3, "success": 4, "failure": 5, "refund": 6, "fallback": 7}
TERMINAL = {"success", "failure", "refund", "fallback"}


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def load(path: Path) -> list[dict[str, Any]]:
    records = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        try:
            record = json.loads(line)
        except json.JSONDecodeError as error:
            raise ValueError(f"invalid JSON on line {line_number}: {error}") from error
        if record.get("request_id") and record.get("observed_at"):
            records.append(record)
    return sorted(records, key=lambda item: (item["request_id"], parse_time(item["observed_at"])))


def percent(value: int, total: int) -> str:
    return "—" if not total else f"{value}/{total} ({value / total:.0%})"


def report(records: list[dict[str, Any]]) -> str:
    by_status: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_request: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for record in records:
        by_status[record.get("request_status", "unknown")].append(record)
        by_request[record["request_id"]].append(record)

    lines = [
        "# FOMO Relay stage-field audit",
        "",
        "Passive observations only. A field being visible is not evidence of an executable opportunity or of a completed fill.",
        "",
        f"- Observations: {len(records)}",
        f"- Unique requests: {len(by_request)}",
        "",
        "## Field coverage by observed status",
        "",
        "| Status | Samples | " + " | ".join(FIELDS) + " |",
        "| --- | ---: | " + " | ".join("---:" for _ in FIELDS) + " |",
    ]
    for status in sorted(by_status, key=lambda item: (ORDER.get(item, 99), item)):
        samples = by_status[status]
        values = [percent(sum(bool((x.get("field_presence") or {}).get(field)) for x in samples), len(samples)) for field in FIELDS]
        lines.append(f"| {status} | {len(samples)} | " + " | ".join(values) + " |")

    first_pre_success: list[dict[str, Any]] = []
    for request_id, observations in by_request.items():
        for observation in observations:
            token = observation.get("destination_token")
            status = observation.get("request_status")
            successful_out = bool((observation.get("field_presence") or {}).get("outTx.success"))
            if token and status not in TERMINAL and not successful_out:
                first_pre_success.append(observation)
                break

    lines.extend(["", "## Earliest target-asset visibility before success", ""])
    if not first_pre_success:
        lines.append("No observed request exposed a target asset before a successful destination transaction.")
    else:
        lines.append("| Request | First observed status | Asset source | Observed at |")
        lines.append("| --- | --- | --- | --- |")
        for observation in first_pre_success[:50]:
            lines.append(
                f"| `{observation['request_id']}` | {observation.get('request_status')} | "
                f"{observation.get('destination_token_source')} | {observation.get('observed_at')} |"
            )
    lines.extend(["", "## Interpretation", "", "`submitted` needs direct samples. Do not infer its field coverage from `pending` or `success` rows."])
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="Summarize passive FOMO Relay lifecycle observations")
    parser.add_argument("--input", type=Path, default=Path(__file__).with_name("relay-all-fomo-audit.jsonl"))
    parser.add_argument("--output", type=Path, default=Path(__file__).with_name("relay-stage-report.md"))
    args = parser.parse_args()
    result = report(load(args.input))
    args.output.write_text(result, encoding="utf-8")
    print(f"wrote {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

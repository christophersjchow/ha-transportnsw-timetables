"""Evaluate the required GitHub checks for a manually dispatched release."""

from __future__ import annotations

import json
import sys
from collections.abc import Mapping, Sequence
from typing import Any

REQUIRED_CHECKS = ("Python checks", "Home Assistant hassfest", "HACS validation")


def _check_run_pages(payload: object) -> list[Mapping[str, Any]]:
    """Flatten GitHub's paginated check-runs response."""
    if isinstance(payload, Mapping):
        pages: Sequence[object] = [payload]
    elif isinstance(payload, list):
        pages = payload
    else:
        raise ValueError("Expected a check-runs response or a list of response pages")

    runs: list[Mapping[str, Any]] = []
    for page in pages:
        if not isinstance(page, Mapping) or not isinstance(
            page.get("check_runs"), list
        ):
            raise ValueError("Each response page must contain a check_runs list")
        runs.extend(
            run
            for run in page["check_runs"]
            if isinstance(run, Mapping) and isinstance(run.get("name"), str)
        )
    return runs


def _attempt_order(run: Mapping[str, Any]) -> tuple[str, int]:
    """Return a stable order that selects the newest check attempt."""
    timestamp = run.get("started_at") or run.get("created_at") or ""
    return str(timestamp), int(run.get("id", 0))


def evaluate_check_runs(payload: object) -> dict[str, object]:
    """Return ready, waiting, or failed based on the latest required attempts."""
    runs = _check_run_pages(payload)
    latest: dict[str, Mapping[str, Any]] = {}
    for name in REQUIRED_CHECKS:
        matching = [run for run in runs if run.get("name") == name]
        if matching:
            latest[name] = max(matching, key=_attempt_order)

    missing: list[str] = []
    pending: list[str] = []
    failed: list[dict[str, str]] = []
    for name in REQUIRED_CHECKS:
        run = latest.get(name)
        if run is None:
            missing.append(name)
        elif run.get("status") != "completed":
            pending.append(name)
        elif run.get("conclusion") != "success":
            failed.append(
                {"name": name, "conclusion": str(run.get("conclusion") or "unknown")}
            )

    state = "failed" if failed else "waiting" if missing or pending else "ready"
    return {"state": state, "missing": missing, "pending": pending, "failed": failed}


def main() -> None:
    """Read check-runs JSON from stdin and write a compact decision to stdout."""
    decision = evaluate_check_runs(json.load(sys.stdin))
    json.dump(decision, sys.stdout, separators=(",", ":"))
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()

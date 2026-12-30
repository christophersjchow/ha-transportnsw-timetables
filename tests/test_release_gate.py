"""Saved GitHub check-run fixtures for the manual release gate."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from scripts.release_gate import evaluate_check_runs

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "release_gate"


def _load_fixture(name: str) -> Any:
    return json.loads((FIXTURE_DIR / f"{name}.json").read_text())


@pytest.mark.parametrize(
    ("fixture", "state"),
    [
        ("missing", "waiting"),
        ("pending", "waiting"),
        ("failed", "failed"),
        ("unrelated", "ready"),
        ("rerun_success", "ready"),
        ("rerun_failure", "failed"),
        ("rerun_queued", "waiting"),
    ],
)
def test_release_gate_uses_required_latest_attempts(fixture: str, state: str) -> None:
    """Only the latest attempt of each named required check controls release."""
    assert evaluate_check_runs(_load_fixture(fixture))["state"] == state


def test_missing_and_pending_required_checks_are_reported() -> None:
    decision = evaluate_check_runs(_load_fixture("missing"))

    assert decision["missing"] == ["HACS validation"]
    assert decision["pending"] == []

    decision = evaluate_check_runs(_load_fixture("pending"))
    assert decision["missing"] == []
    assert decision["pending"] == ["Python checks"]


def test_required_failure_is_reported_while_unrelated_failures_are_ignored() -> None:
    failed = evaluate_check_runs(_load_fixture("failed"))
    assert failed["failed"] == [{"name": "Python checks", "conclusion": "failure"}]

    unrelated = evaluate_check_runs(_load_fixture("unrelated"))
    assert unrelated["failed"] == []


def test_newer_pending_rerun_supersedes_an_older_success() -> None:
    decision = evaluate_check_runs(_load_fixture("rerun_queued"))

    assert decision["state"] == "waiting"
    assert decision["pending"] == ["Python checks"]


def test_check_run_id_breaks_created_at_ties() -> None:
    payload = _load_fixture("rerun_success")
    python_attempts = [
        run for run in payload["check_runs"] if run["name"] == "Python checks"
    ]
    for run in python_attempts:
        run["created_at"] = "2026-12-30T10:00:00Z"
    python_attempts[0]["started_at"] = "2026-12-30T12:00:00Z"
    python_attempts[1]["started_at"] = "2026-12-30T11:00:00Z"

    assert evaluate_check_runs(payload)["state"] == "ready"


def test_release_gate_flattens_paginated_api_responses() -> None:
    payload = _load_fixture("unrelated")
    check_runs = payload["check_runs"]
    pages = [{"check_runs": check_runs[:2]}, {"check_runs": check_runs[2:]}]

    assert evaluate_check_runs(pages)["state"] == "ready"

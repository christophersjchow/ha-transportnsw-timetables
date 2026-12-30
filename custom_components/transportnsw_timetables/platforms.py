"""Normalize provider platform values without changing named facilities."""

from __future__ import annotations

import re


_PLATFORM_SUFFIX = re.compile(r"(?:platform|track)\s+(.+)$", re.IGNORECASE)
_STATION_PLATFORM_CODE = re.compile(r"^([A-Z]{3,4})(\d+[A-Z]?)$", re.IGNORECASE)
_WATERFRONT_PREFIXES = {"PIER", "WHARF", "WHF"}


def normalize_platform(value: str) -> str:
    """Strip labels and known station prefixes while retaining facility names."""
    text = value.strip()
    suffix = _PLATFORM_SUFFIX.search(text)
    if suffix:
        text = suffix.group(1).strip()
    code = _STATION_PLATFORM_CODE.fullmatch(text)
    if code is None or code.group(1).upper() in _WATERFRONT_PREFIXES:
        return text
    return code.group(2)

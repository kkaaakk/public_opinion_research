"""Sanitized evidence files for Spike 02."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any

from common.config import SPIKE_ROOT, require_api_key

RESULTS_ROOT = SPIKE_ROOT / "results" / "02_durable_execution"
_SECRET_PATTERN = re.compile(r"sk-[A-Za-z0-9_-]{8,}")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sanitize(value: Any, secrets: list[str]) -> Any:
    if isinstance(value, str):
        for secret in secrets:
            if secret:
                value = value.replace(secret, "***")
        return _SECRET_PATTERN.sub("sk-***", value)
    if isinstance(value, list):
        return [_sanitize(item, secrets) for item in value]
    if isinstance(value, dict):
        return {str(key): _sanitize(item, secrets) for key, item in value.items()}
    return value


def save_evidence(name: str, payload: dict[str, Any]) -> str:
    RESULTS_ROOT.mkdir(parents=True, exist_ok=True)
    path = RESULTS_ROOT / f"{name}.json"
    secrets = []
    try:
        secrets.append(require_api_key())
    except RuntimeError:
        pass
    clean = _sanitize(payload, secrets)
    path.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(path)

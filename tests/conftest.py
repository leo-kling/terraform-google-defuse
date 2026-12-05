import io
import json
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from google.cloud import billing_v1

from defuse import log
from defuse.pricing import Sku

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(scope="session")
def catalog() -> dict[str, list[Sku]]:
    """Trimmed extract of the public Cloud Billing Catalog (USD, fetched 2026-12-04)."""
    raw = json.loads((FIXTURES / "catalog_sample.json").read_text())
    out: dict[str, list[Sku]] = {}
    for service_id, skus in raw.items():
        parsed = (
            Sku.from_catalog(billing_v1.Sku.from_json(json.dumps(s), ignore_unknown_fields=True))
            for s in skus
        )
        out[service_id] = [s for s in parsed if s is not None]
    return out


class Logs:
    def __init__(self, buffer: io.StringIO) -> None:
        self._buffer = buffer

    @property
    def entries(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self._buffer.getvalue().splitlines()]

    @property
    def alerts(self) -> list[dict[str, Any]]:
        return [e for e in self.entries if e.get("defuse_alert")]

    @property
    def errors(self) -> list[dict[str, Any]]:
        return [e for e in self.entries if e["severity"] in {"ERROR", "CRITICAL"}]


@pytest.fixture
def logs() -> Iterator[Logs]:
    log.setup()
    handler = log._logger.handlers[0]
    assert isinstance(handler, logging.StreamHandler)
    buffer = io.StringIO()
    previous = handler.setStream(buffer)
    yield Logs(buffer)
    handler.setStream(previous)


def _check_firestore_value(value: Any, in_array: bool = False) -> None:
    """Firestore rejects arrays directly nested in arrays."""
    if isinstance(value, list | tuple):
        if in_array:
            raise ValueError("Firestore does not support nested arrays")
        for item in value:
            _check_firestore_value(item, in_array=True)
    elif isinstance(value, dict):
        for item in value.values():
            _check_firestore_value(item)


class FakeResponse:
    """An HTTP response: what the tools and the Gemini review read of one."""

    def __init__(self, status_code: int, body: Any = None) -> None:
        self.status_code = status_code
        self.text = "" if body is None else json.dumps(body)

    def json(self) -> Any:
        return json.loads(self.text)


class MemoryStore:
    """In-memory stand-in for FirestoreStore, with Firestore's value rules."""

    def __init__(self) -> None:
        self.docs: dict[str, dict[str, Any]] = {}
        self.collections: dict[str, list[dict[str, Any]]] = {}

    def get(self, key: str) -> dict[str, Any] | None:
        return self.docs.get(key)

    def set(self, key: str, data: dict[str, Any]) -> None:
        _check_firestore_value(data)
        self.docs[key] = data

    def append(self, collection: str, data: dict[str, Any]) -> None:
        _check_firestore_value(data)
        self.collections.setdefault(collection, []).append(data)


@pytest.fixture
def store() -> MemoryStore:
    return MemoryStore()

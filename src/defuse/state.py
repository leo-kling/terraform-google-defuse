"""Persistent state in Defuse's own Firestore database.

- `state/catalog`: last resolved SKUs per family (one compressed blob, so a run
  costs a single read).
- `state/alerts`: when each alert key last fired, to avoid repeating e-mails.
- `state/health`: since when a self-check has seen no usage at all ("blind").
- `sku_changes/*`: append-only history of price changes and new/removed SKUs.
"""

import json
import zlib
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from defuse import log
from defuse.pricing import Sku

Catalog = dict[str, list[Sku]]  # family name -> SKUs


@dataclass(frozen=True, slots=True)
class CatalogSnapshot:
    refreshed_at: datetime
    currency: str
    families: Catalog


class Store(Protocol):
    def get(self, key: str) -> dict[str, Any] | None: ...
    def set(self, key: str, data: dict[str, Any]) -> None: ...
    def append(self, collection: str, data: dict[str, Any]) -> None: ...


class FirestoreStore:
    def __init__(self, project_id: str, database: str) -> None:
        self._project_id = project_id
        self._database = database
        self._client: Any = None

    @property
    def _db(self) -> Any:
        # Created on first use: building a State never fails, reading it may.
        if self._client is None:
            from google.cloud import firestore  # noqa: PLC0415 - keep cold starts light

            self._client = firestore.Client(project=self._project_id, database=self._database)
        return self._client

    def get(self, key: str) -> dict[str, Any] | None:
        snapshot = self._db.collection("state").document(key).get()
        return snapshot.to_dict() if snapshot.exists else None

    def set(self, key: str, data: dict[str, Any]) -> None:
        self._db.collection("state").document(key).set(data)

    def append(self, collection: str, data: dict[str, Any]) -> None:
        self._db.collection(collection).add(data)


class State:
    def __init__(self, store: Store) -> None:
        self._store = store
        # What this instance alerted on while Firestore was failing.
        self._sent_in_memory: dict[str, str] = {}

    def load_catalog(self) -> CatalogSnapshot | None:
        doc = self._store.get("catalog")
        if not doc:
            return None
        raw = json.loads(zlib.decompress(doc["skus"]))
        return CatalogSnapshot(
            refreshed_at=doc["refreshed_at"],
            currency=doc["currency"],
            families={name: [Sku.from_dict(s) for s in skus] for name, skus in raw.items()},
        )

    def save_catalog(self, snapshot: CatalogSnapshot) -> None:
        raw = {name: [s.to_dict() for s in skus] for name, skus in snapshot.families.items()}
        self._store.set(
            "catalog",
            {
                "refreshed_at": snapshot.refreshed_at,
                "currency": snapshot.currency,
                "skus": zlib.compress(json.dumps(raw, separators=(",", ":")).encode()),
            },
        )

    def record_changes(self, at: datetime, changes: dict[str, Any]) -> None:
        self._store.append("sku_changes", {"at": at, **changes})

    def sent_alerts(self) -> dict[str, str]:
        """Alert key -> the period it was last sent for ('2026-12', '2026-12-04')."""
        return dict((self._store.get("alerts") or {}).get("sent", {}))

    def blind_since(self, check: str) -> datetime | None:
        """Since when `check` has seen no usage, or None if it sees some."""
        since: datetime | None = (self._store.get("health") or {}).get(check)
        return since

    def set_blind(self, check: str, since: datetime | None) -> None:
        """Written only when a check changes state, not on every run."""
        doc = dict(self._store.get("health") or {})
        if since is None:
            doc.pop(check, None)
        else:
            doc[check] = since
        self._store.set("health", doc)

    def alert_once(self, key: str, now: datetime, period_key: str) -> bool:
        """should_alert(), but True when Firestore fails: two e-mails beat none.

        Not one every 5 minutes though: Cloud Monitoring stops notifying after 20
        a day per policy. While Firestore fails, this instance remembers.
        """
        try:
            return self.should_alert(key, now, period_key)
        except Exception:
            if self._sent_in_memory.get(key) == period_key:
                return False
            self._sent_in_memory[key] = period_key
            log.error("Cannot read alert history from Firestore, alerting anyway.", exc_info=True)
            return True

    def should_alert(self, key: str, now: datetime, period_key: str) -> bool:
        """True once per (key, period): e.g. period_key='2026-12' -> once a month."""
        sent = self.sent_alerts()
        if sent.get(key) == period_key:
            return False
        sent[key] = period_key
        self._store.set("alerts", {"sent": sent, "updated_at": now})
        return True

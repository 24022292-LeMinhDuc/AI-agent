"""Small scope-keyed runtime store used by the HTTP API process."""

from __future__ import annotations

import re
from threading import RLock
from typing import Any

import pandas as pd


_SCOPE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")


class DatasetRegistry:
    """Keep uploaded/canonical frames available between API requests per scope."""

    def __init__(self) -> None:
        self._lock = RLock()
        self._stores: dict[str, dict[str, Any]] = {}

    @staticmethod
    def validate_scope(scope_id: str) -> str:
        scope = str(scope_id).strip()
        if not _SCOPE.fullmatch(scope):
            raise ValueError("scope_id must contain 1 to 128 letters, digits, dots, dashes, or underscores.")
        return scope

    def get(self, scope_id: str) -> dict[str, Any] | None:
        scope = self.validate_scope(scope_id)
        with self._lock:
            return self._stores.get(scope)

    def put(self, scope_id: str, store: dict[str, Any]) -> None:
        scope = self.validate_scope(scope_id)
        with self._lock:
            self._stores[scope] = store

    def require(self, scope_id: str) -> dict[str, Any]:
        store = self.get(scope_id)
        if store is None:
            raise KeyError(f"No dataset is registered for scope_id '{scope_id}'.")
        return store

    def clear(self) -> None:
        with self._lock:
            self._stores.clear()


datasets = DatasetRegistry()


def records_to_frame(records: list[dict[str, Any]]) -> pd.DataFrame:
    return pd.DataFrame.from_records(records)

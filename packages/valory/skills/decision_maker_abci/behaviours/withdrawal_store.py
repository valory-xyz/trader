# -*- coding: utf-8 -*-
# ------------------------------------------------------------------------------
#
#   Copyright 2026 Valory AG
#
#   Licensed under the Apache License, Version 2.0 (the "License");
#   you may not use this file except in compliance with the License.
#   You may obtain a copy of the License at
#
#       http://www.apache.org/licenses/LICENSE-2.0
#
#   Unless required by applicable law or agreed to in writing, software
#   distributed under the License is distributed on an "AS IS" BASIS,
#   WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#   See the License for the specific language governing permissions and
#   limitations under the License.
#
# ------------------------------------------------------------------------------

"""The withdrawal's part of the chatui JSON store, shared by Omen and Polymarket."""

import json
from logging import Logger
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from packages.valory.skills.agent_performance_summary_abci.models import (
    write_json_atomically,
)
from packages.valory.skills.chatui_abci.models import WITHDRAWAL_STATE_COMPLETE

RowsKey = Literal["withdrawal_fills", "withdrawal_errors"]
FILLS_KEY: Literal["withdrawal_fills"] = "withdrawal_fills"
ERRORS_KEY: Literal["withdrawal_errors"] = "withdrawal_errors"
STATE_KEY = "withdrawal_state"
# The ``token_id`` of a row that is not about one identifiable position.
TOP_LEVEL_ERROR_TOKEN_ID = ""  # nosec B105


class WithdrawalStore:
    """The withdrawal's fields in the settings file, which is never written over if unreadable."""

    log_prefix = "withdrawal"

    def __init__(
        self,
        store_dir: Path,
        filename: str,
        logger: Logger,
        unsaved: Dict[RowsKey, List[Dict[str, Any]]],
    ) -> None:
        """Bind to a directory + filename + logger.

        :param store_dir: directory holding the chatui JSON store.
        :param filename: store filename.
        :param logger: skill logger.
        :param unsaved: the rows not on disk yet, by key; shared by the behaviours
            of one withdrawal.
        """
        self._store_dir = store_dir
        self._filename = filename
        self._logger = logger
        self._unsaved = unsaved

    def path(self) -> Path:
        """Return the absolute path of the chatui JSON store."""
        return self._store_dir / self._filename

    def _load(self) -> Optional[Dict[str, Any]]:
        """Load the store: ``{}`` when there is no file, ``None`` when it can't be read."""
        try:
            with open(self.path(), "r") as f:
                store = json.load(f)
            if not isinstance(store, dict):
                raise ValueError("not a JSON object")
            return store
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            self._logger.error(
                f"{self.log_prefix}: failed to read store {self.path()}: {exc}"
            )
            return None

    def read(self) -> Dict[str, Any]:
        """Load the store, returning ``{}`` when it is missing or can't be read."""
        return self._load() or {}

    def _write(self, store: Dict[str, Any]) -> bool:
        """Replace the store; log on OS-level write failure.

        :param store: the whole content to persist.
        :return: whether it was saved.
        """
        try:
            write_json_atomically(self.path(), store)
        except OSError as exc:
            self._logger.error(f"{self.log_prefix}: failed to write store: {exc}")
            return False
        return True

    def update(self, changes: Dict[str, Any]) -> bool:
        """Save the unsaved rows and then the given fields, leaving the rest as is.

        :param changes: the fields to overwrite.
        :return: whether they were saved.
        """
        store = self._load()
        if store is None:
            return False
        for key, rows in self._unsaved.items():
            store[key] = (store.get(key) or []) + rows
        store.update(changes)
        if not self._write(store):
            return False
        self._unsaved.clear()
        return True

    def append(self, key: RowsKey, row: Dict[str, Any]) -> None:
        """Add a fill or error row, kept in memory until it is saved."""
        self._unsaved.setdefault(key, []).append(row)
        self.update({})

    def _rows(self, key: RowsKey) -> Optional[List[Dict[str, Any]]]:
        """Return a key's rows with the unsaved ones, or ``None`` if unreadable."""
        store = self._load()
        if store is None:
            return None
        return (store.get(key) or []) + self._unsaved.get(key, [])

    def fills(self) -> Optional[List[Dict[str, Any]]]:
        """Return every fill of the withdrawal, or ``None`` when they can't be read."""
        return self._rows(FILLS_KEY)

    def errors(self) -> List[Dict[str, Any]]:
        """Return the latest sweep's errors."""
        rows = self._rows(ERRORS_KEY)
        return self._unsaved.get(ERRORS_KEY, []) if rows is None else rows

    def has_errors(self) -> bool:
        """Return whether the latest sweep recorded errors, or they can't be read."""
        rows = self._rows(ERRORS_KEY)
        return rows is None or bool(rows)

    def clear_errors(self) -> None:
        """Clear the last sweep's errors; fills accumulate until a new withdrawal."""
        self._unsaved.pop(ERRORS_KEY, None)
        self.update({ERRORS_KEY: []})

    def set_state(self, state: str) -> bool:
        """Update ``withdrawal_state`` on disk and log the transition.

        :param state: the new state.
        :return: whether it was saved.
        """
        if not self.update({STATE_KEY: state}):
            return False
        self._logger.info(f"{self.log_prefix}: state -> {state}")
        return True

    def is_complete(self) -> bool:
        """Return whether an earlier sweep already finished the withdrawal."""
        return self.read().get(STATE_KEY) == WITHDRAWAL_STATE_COMPLETE

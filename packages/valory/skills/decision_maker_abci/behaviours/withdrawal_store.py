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
from typing import Any, Dict, List, Optional, Tuple

from packages.valory.skills.agent_performance_summary_abci.models import (
    write_json_atomically,
)
from packages.valory.skills.chatui_abci.models import (
    ERRORS_KEY,
    FILLS_KEY,
    RowsKey,
    WITHDRAWAL_STATE_COMPLETE,
    WITHDRAWAL_STATE_KEY,
    WithdrawalKey,
    WithdrawalState,
)

# The ``token_id`` of a row that is not about one identifiable position.
TOP_LEVEL_ERROR_TOKEN_ID = ""  # nosec B105
UNKNOWN_SALE_REASON = "a sale's outcome is unknown"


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

    def _write(self, store: Dict[str, Any]) -> bool:
        """Replace the store; log on OS-level write failure.

        :param store: the whole content to persist.
        :return: whether it was saved.
        """
        try:
            write_json_atomically(self.path(), store)
        except OSError as exc:
            self._logger.error(
                f"{self.log_prefix}: failed to write store {self.path()}: {exc}"
            )
            return False
        return True

    def update(self, changes: Dict[WithdrawalKey, Any]) -> bool:
        """Save the unsaved rows and then the given fields, leaving the rest as is.

        :param changes: the fields to overwrite.
        :return: whether they were saved.
        """
        store = self._load()
        if store is not None:
            for key, rows in self._unsaved.items():
                store[key] = (store.get(key) or []) + rows
            for changed_key, value in changes.items():
                store[changed_key] = value
            if self._write(store):
                self._unsaved.clear()
                return True
        self._logger.error(
            f"{self.log_prefix}: not saved to {self.path()}: "
            f"{sorted({*self._unsaved, *changes})}"
        )
        return False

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

    def errors(self) -> Optional[List[Dict[str, Any]]]:
        """Return the latest sweep's errors, or ``None`` when they can't be read."""
        return self._rows(ERRORS_KEY)

    def feed_rows(
        self,
    ) -> Optional[Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]]:
        """Return the fills and errors for the feed card, or ``None`` if either is unreadable."""
        fills, errors = self.fills(), self.errors()
        if fills is None or errors is None:
            self._logger.error(
                f"{self.log_prefix}: can't read the fills or errors, so the feed card of "
                "this withdrawal was not recorded"
            )
            return None
        return fills, errors

    def clear_errors(self) -> None:
        """Clear the last sweep's errors; fills accumulate until a new withdrawal."""
        self._unsaved.pop(ERRORS_KEY, None)
        self.update({ERRORS_KEY: []})

    def set_state(self, state: WithdrawalState) -> bool:
        """Update ``withdrawal_state`` on disk and log the transition.

        :param state: the new state.
        :return: whether it was saved.
        """
        if not self.update({WITHDRAWAL_STATE_KEY: state}):
            return False
        self._logger.info(f"{self.log_prefix}: state -> {state}")
        return True

    def is_complete(self) -> Optional[bool]:
        """Return whether the withdrawal is finished, or ``None`` when it can't be read."""
        store = self._load()
        if store is None:
            return None
        return store.get(WITHDRAWAL_STATE_KEY) == WITHDRAWAL_STATE_COMPLETE

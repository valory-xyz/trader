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

"""Omen's fill and error records on top of the shared withdrawal store."""

import time
from logging import Logger
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from packages.valory.skills.chatui_abci.models import (
    ERRORS_KEY,
    FILLS_KEY,
    PLANNED_FPMMS_KEY,
    RowsKey,
    WITHDRAWAL_STATE_COMPLETE,
    WITHDRAWAL_STATE_ERRORED,
)
from packages.valory.skills.decision_maker_abci.behaviours.withdrawal_store import (
    TOP_LEVEL_ERROR_TOKEN_ID,
    WithdrawalStore,
)
from packages.valory.skills.market_manager_abci.graph_tooling.utils import (
    WithdrawablePosition,
)


class OmenWithdrawalStore(WithdrawalStore):
    """The withdrawal store with Omen's records and its planned markets."""

    log_prefix = "omen withdrawal"

    def __init__(
        self,
        store_dir: Path,
        filename: str,
        logger: Logger,
        unsaved: Dict[RowsKey, List[Dict[str, Any]]],
        on_finished: Optional[
            Callable[[List[Dict[str, Any]], List[Dict[str, Any]], bool], None]
        ] = None,
    ) -> None:
        """Bind to a directory + filename + logger.

        :param store_dir: directory holding the chatui JSON store.
        :param filename: store filename.
        :param logger: skill logger.
        :param unsaved: see :class:`WithdrawalStore`.
        :param on_finished: called when ``complete`` or ``errored`` is saved and the rows
            can be read, with the withdrawal's fills, the sweep's errors and whether
            it is ``complete``.
        """
        super().__init__(store_dir, filename, logger, unsaved)
        self._on_finished = on_finished

    def set_state(self, state: str) -> bool:
        """Save the state, and report a final result whose rows can be read.

        :param state: the new state.
        :return: whether it was saved.
        """
        if not super().set_state(state):
            return False
        finished = state in (WITHDRAWAL_STATE_COMPLETE, WITHDRAWAL_STATE_ERRORED)
        if not finished or self._on_finished is None:
            return True
        fills, errors = self.fills(), self.errors()
        if fills is None or errors is None:
            self._logger.error(
                f"{self.log_prefix}: can't read the fills or errors, so the feed card of "
                "this withdrawal was not recorded"
            )
            return True
        self._on_finished(fills, errors, state == WITHDRAWAL_STATE_COMPLETE)
        return True

    def record_fill(self, event: Dict[str, Any]) -> None:
        """Append a fill record from a decoded ``FPMMSell`` event.

        Computes a display-friendly ``fill_price`` (wxDAI per share)
        for the FE without having to redo the math.

        :param event: a single decoded FPMMSell event as returned by
            :func:`packages.valory.contracts.market_maker.contract.\
parse_sell_events`.
        """
        outcome_tokens_sold = int(event.get("outcome_tokens_sold", 0))
        return_amount = int(event.get("return_amount", 0))
        fee_amount = int(event.get("fee_amount", 0))
        shares_sold = outcome_tokens_sold / 1e18
        fill_price = (return_amount / 1e18) / shares_sold if shares_sold > 0 else 0.0
        self.append(
            FILLS_KEY,
            {
                # token_id derivation requires position-id keccak; the FE
                # tolerates an empty string and uses (fpmm, outcome_index)
                # for display. The OmenWithdrawBehaviour planning step
                # captures the decimal position id in its error records;
                # fills only need the venue-specific identifier pair.
                "token_id": TOP_LEVEL_ERROR_TOKEN_ID,
                "shares_sold": shares_sold,
                "fill_price": fill_price,
                "ts": int(time.time()),
                "fpmm": event.get("fpmm"),
                "outcome_index": int(event.get("outcome_index", 0)),
                "return_amount": return_amount / 1e18,
                "fee_amount": fee_amount / 1e18,
            },
        )

    def record_error(self, position: WithdrawablePosition, reason: str) -> None:
        """Append an error record for a per-position drop.

        :param position: the position that couldn't be included in the
            sweep multisend (e.g. ``calcSellAmount`` reverted, halve
            attempts exhausted).
        :param reason: short human-readable reason; goes verbatim into
            the FE row.
        """
        self.append(
            ERRORS_KEY,
            {
                "token_id": position.token_id,
                "shares_remaining": position.balance / 1e18,
                "reason": reason,
                "ts": int(time.time()),
                "fpmm": position.fpmm_address,
                "outcome_index": position.outcome_index,
            },
        )
        self._logger.warning(
            f"omen withdrawal: drop {position.fpmm_address} "
            f"outcome={position.outcome_index} reason={reason!r}"
        )

    def record_top_level_error(self, reason: str) -> None:
        """Record an error that affected the whole sweep (no per-position attribution).

        :param reason: complete reason string for the FE row.
        """
        self.append(
            ERRORS_KEY,
            {
                "token_id": TOP_LEVEL_ERROR_TOKEN_ID,
                "shares_remaining": 0.0,
                "reason": reason,
                "ts": int(time.time()),
            },
        )
        self._logger.error(f"omen withdrawal: top-level failure: {reason}")

    def record_planned_fpmms(self, fpmms: List[str]) -> bool:
        """Persist the FPMM addresses whose sales may be recorded.

        Used as the allowlist for post-settlement receipt parsing —
        without it, an FPMMSell event emitted by a non-target FPMM in
        the same receipt (e.g. via a future cross-contract hook) would
        silently land in the operator-visible fill audit trail.
        Addresses are stored lower-cased so receipt-side comparisons
        don't need to worry about checksum casing.

        :param fpmms: FPMM addresses of this sweep and of any sale still unread.
        :return: whether they were saved.
        """
        return self.update(
            {PLANNED_FPMMS_KEY: sorted({addr.lower() for addr in fpmms if addr})}
        )

    def planned_fpmms(self) -> Optional[List[str]]:
        """Return the planned markets, or ``None`` when the store can't be read."""
        store = self._load()
        return None if store is None else list(store.get(PLANNED_FPMMS_KEY) or [])

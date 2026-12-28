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

"""What the Polymarket withdrawal's check and its sell step share."""

import time
from abc import ABC
from pathlib import Path
from typing import Any, Dict, Generator

from packages.valory.skills.chatui_abci.models import (
    CHATUI_PARAM_STORE,
    WITHDRAWAL_STATE_COMPLETE,
    WITHDRAWAL_STATE_ERRORED,
)
from packages.valory.skills.decision_maker_abci.behaviours.polymarket_deposit_wallet import (
    GET_ORDER_TERMINAL_STATUSES,
    ORDER_STATUS_CANCELED,
    ORDER_STATUS_CANCELED_MARKET_RESOLVED,
    ORDER_STATUS_INVALID,
    ORDER_STATUS_MATCHED,
    PolymarketDepositWalletBehaviour,
)
from packages.valory.skills.decision_maker_abci.behaviours.withdrawal_store import (
    ERRORS_KEY,
    FILLS_KEY,
    WithdrawalStore,
)

# Dust threshold for both whole-position filtering and per-position residual
# completion. 0.01 CTF shares is at most ~1¢ of stuck value at any realistic
# CTF price (0 < p < 1 USDC/share), and below this the SDK's 6-decimal-fixed
# maker/taker amount calc can round to 0 — the CLOB rejects such orders with
# "invalid amounts, maker and taker amount must be higher than 0". Treating
# such residuals as fully sold avoids a guaranteed-failing retry burn.
DUST_EPSILON = 1e-2
# Terminal status vocabulary observed empirically from get_order responses.
# Permanent-failure values (``invalid``, ``market_resolved``) short-circuit
# the per-position retry loop because retrying them is mathematically
# guaranteed to fail. ``canceled`` stays in the retryable bucket — without
# production data we cannot distinguish FAK kills from external cancels.
# Unrecognized values fall through to ``unmatched`` (retryable) defensively.
TERMINAL_STATUS_MAP = {
    ORDER_STATUS_MATCHED: "matched",
    ORDER_STATUS_CANCELED: "canceled",
    ORDER_STATUS_INVALID: "invalid",
    ORDER_STATUS_CANCELED_MARKET_RESOLVED: "market_resolved",
}
# Position amounts and get_order's ``size_matched`` are fixed-point, like pUSD.
CTF_DECIMAL_FACTOR = 10**6


class PolymarketWithdrawalBaseBehaviour(PolymarketDepositWalletBehaviour, ABC):
    """Holds the withdrawal store, its result, and orders left without an outcome."""

    @property
    def _store(self) -> WithdrawalStore:
        """Lazily-instantiated chatui JSON-store helper."""
        if getattr(self, "_store_cache", None) is None:
            self._store_cache = WithdrawalStore(
                store_dir=Path(self.context.params.store_path),
                filename=CHATUI_PARAM_STORE,
                logger=self.context.logger,
                unsaved=self.shared_state.withdrawal_unsaved_records,
            )
        return self._store_cache

    def _finish_withdrawal(self, complete: bool) -> None:
        """Persist the check's result and tell the feed what was sold, if anything.

        :param complete: whether nothing is left to sell and nothing failed.
        """
        state = WITHDRAWAL_STATE_COMPLETE if complete else WITHDRAWAL_STATE_ERRORED
        if not self._store.set_state(state):
            return
        fills = self._store.fills()
        if fills:
            self._record_positions_sold(fills, self._store.errors(), complete)

    def _record_fill(self, token_id: str, shares: float, fill_price: float) -> None:
        """Append a fill record to ``withdrawal_fills``."""
        self._store.append(
            FILLS_KEY,
            {
                "token_id": token_id,
                "shares_sold": shares,
                "fill_price": fill_price,
                "ts": int(time.time()),
            },
        )

    def _record_error(
        self, token_id: str, shares_remaining: float, reason: str
    ) -> None:
        """Append an error record to ``withdrawal_errors``."""
        self._store.append(
            ERRORS_KEY,
            {
                "token_id": token_id,
                "shares_remaining": shares_remaining,
                "reason": reason,
                "ts": int(time.time()),
            },
        )

    def _keep_unresolved(self, order_id: str, token_id: str, shares: float) -> None:
        """Remember an order that may still have sold, so a later check looks it up."""
        self.shared_state.polymarket_unresolved_orders[order_id] = (token_id, shares)

    def _settle_unresolved_orders(self) -> Generator[None, None, None]:
        """Look up the orders without an outcome, and record what they sold.

        :yield: framework yields between dispatch and the connection response.
        """
        unresolved = self.shared_state.polymarket_unresolved_orders
        for order_id, (token_id, shares) in list(unresolved.items()):
            order, error = yield from self._request_get_order(order_id)
            if not order or order.get("status") not in GET_ORDER_TERMINAL_STATUSES:
                self.context.logger.warning(
                    f"withdrawal: order {order_id} for {token_id} is still "
                    f"unresolved (error: {error})"
                )
                continue
            result = self._fill_from_terminal_get_order(order, order_id)
            if result.get("error"):
                self.context.logger.error(
                    f"withdrawal: order {order_id} for {token_id} is still "
                    f"unresolved: {result['error']}"
                )
                continue
            del unresolved[order_id]
            filled = result["filled_shares"]
            self.context.logger.info(
                f"withdrawal: order {order_id} sold {filled} of {token_id}"
            )
            if filled > 0:
                self._record_fill(token_id, filled, result["fill_price"])
            if shares - filled <= DUST_EPSILON:
                self.shared_state.withdrawal_unsold_positions -= {token_id}

    def _fill_from_terminal_get_order(
        self, order: Dict[str, Any], order_id: str
    ) -> Dict[str, Any]:
        """Compute fill response fields from a terminal ``get_order`` payload.

        ``size_matched`` is fixed-math 6-decimal shares; ``price`` is decimal
        USDC/share (the order's price field, used as an approximation of the
        fill price — for a multi-level fill this may diverge from VWAP, but
        the value is operator-reporting-only and not used in any decision
        logic).

        Maps the raw ``ORDER_STATUS_*`` value to a normalized status the
        per-position retry loop can branch on. Unmapped values fall through
        to ``"unmatched"`` (retryable) so an SDK contract change introducing
        a new status doesn't crash the sweep — instead a warning is logged
        so the new status can be added to the map deliberately.

        :param order: terminal ``get_order`` payload.
        :param order_id: order id (passthrough; ``order['id']`` may be unset).
        :return: response dict matching ``_request_sell``'s return shape.
        """
        size_matched_raw = order.get("size_matched") or "0"
        price_str = order.get("price") or "0"
        try:
            filled_shares = int(size_matched_raw) / CTF_DECIMAL_FACTOR
        except (ValueError, TypeError) as e:
            error_msg = (
                f"size_matched={size_matched_raw!r} not parseable as "
                f"6-decimal fixed-point int: {e}"
            )
            self.context.logger.error(error_msg)
            return {"error": error_msg}
        try:
            fill_price = float(price_str)
        except (ValueError, TypeError) as e:
            error_msg = f"price={price_str!r} not parseable as float: {e}"
            self.context.logger.error(error_msg)
            return {"error": error_msg}
        filled_usdc = filled_shares * fill_price
        status_raw = order.get("status") or ""
        status_norm = TERMINAL_STATUS_MAP.get(status_raw)
        if status_norm is None:
            self.context.logger.warning(
                f"withdrawal: unrecognized terminal status {status_raw!r}; "
                "treating as unmatched (retryable). Possibly an SDK contract "
                "change — verify against current Polymarket CLOB behaviour."
            )
            status_norm = "unmatched"
        return {
            "order_id": order_id,
            "status": status_norm,
            "filled_shares": filled_shares,
            "filled_usdc": filled_usdc,
            "fill_price": fill_price,
            "raw": order,
        }

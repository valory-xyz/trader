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

import math
import time
from abc import ABC
from pathlib import Path
from typing import Any, Dict, Generator, List, Optional

from packages.valory.connections.polymarket_client.connection import CTF_DECIMAL_FACTOR
from packages.valory.skills.chatui_abci.models import (
    CHATUI_PARAM_STORE,
    ERRORS_KEY,
    FILLS_KEY,
    WITHDRAWAL_STATE_COMPLETE,
    WITHDRAWAL_STATE_ERRORED,
)
from packages.valory.skills.decision_maker_abci.behaviours.polymarket_deposit_wallet import (
    DUST_EPSILON,
    GET_ORDER_TERMINAL_STATUSES,
    ORDER_STATUS_CANCELED,
    ORDER_STATUS_CANCELED_MARKET_RESOLVED,
    ORDER_STATUS_INVALID,
    ORDER_STATUS_MATCHED,
    PolymarketDepositWalletBehaviour,
)
from packages.valory.skills.decision_maker_abci.behaviours.withdrawal_store import (
    UNKNOWN_SALE_REASON,
    WithdrawalStore,
)
from packages.valory.skills.decision_maker_abci.models import UnresolvedOrder

# "canceled" is retryable: a FAK kill can't be told from an external cancel.
TERMINAL_STATUS_MAP = {
    ORDER_STATUS_MATCHED: "matched",
    ORDER_STATUS_CANCELED: "canceled",
    ORDER_STATUS_INVALID: "invalid",
    ORDER_STATUS_CANCELED_MARKET_RESOLVED: "market_resolved",
}
PERMANENT_FAILURE_STATUSES = frozenset(
    TERMINAL_STATUS_MAP[status]
    for status in (ORDER_STATUS_INVALID, ORDER_STATUS_CANCELED_MARKET_RESOLVED)
)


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
        unanswered = self.shared_state.polymarket_unanswered_sells
        if unanswered:
            # Their shares may be sold, but no fill records it.
            complete = False
            explained = {error["token_id"] for error in self._store.errors() or []}
            for token_id in sorted(set(unanswered) - explained):
                self.context.logger.warning(
                    f"withdrawal: up to {unanswered[token_id]} of {token_id} may be "
                    "sold without a recorded fill"
                )
                self._record_error(token_id, 0.0, UNKNOWN_SALE_REASON)
        state = WITHDRAWAL_STATE_COMPLETE if complete else WITHDRAWAL_STATE_ERRORED
        if not self._store.set_state(state):
            return
        rows = self._store.feed_rows()
        if rows is not None and rows[0]:
            self._record_positions_sold(*rows, complete)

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
        for order in self._unresolved_orders_of(token_id):
            order.unrecorded -= shares
        unanswered = self.shared_state.polymarket_unanswered_sells
        self._note_unanswered(token_id, unanswered.get(token_id, 0.0) - shares)

    def _unresolved_orders_of(self, token_id: str) -> List[UnresolvedOrder]:
        """Return the token's orders without an outcome."""
        orders = self.shared_state.polymarket_unresolved_orders
        return [order for order in orders if order.token_id == token_id]

    def _note_unanswered(self, token_id: str, shares: float) -> None:
        """Set how many shares of a token may be sold without a recorded fill."""
        if shares > DUST_EPSILON:
            self.shared_state.polymarket_unanswered_sells[token_id] = shares
        else:
            self.shared_state.polymarket_unanswered_sells.pop(token_id, None)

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

    @staticmethod
    def _open_positions_params(
        address: Optional[str], onchain: bool = True
    ) -> Dict[str, Any]:
        """Return the request for a wallet's unredeemable positions, without the dust.

        :param address: the wallet to read; the Safe if not given.
        :param onchain: whether to take the sizes from the chain.
        :return: the parameters of a ``FETCH_ALL_POSITIONS`` request.
        """
        params: Dict[str, Any] = {
            "redeemable": False,
            "onchain": onchain,
            "size_threshold": DUST_EPSILON,
        }
        if address:
            params["address"] = address
        return params

    @staticmethod
    def _position_size(position: Dict[str, Any]) -> Optional[float]:
        """Return the shares of a positions row, or ``None`` when they can't be read."""
        try:
            size = float(position["size"])
        except (KeyError, TypeError, ValueError):
            return None
        return size if math.isfinite(size) else None

    @classmethod
    def _unreadable_reason(cls, position: Dict[str, Any]) -> Optional[str]:
        """Return why a positions row can't be sold or ignored, or ``None`` if it can."""
        size = cls._position_size(position)
        if size is None:
            return "malformed position record (missing or non-numeric size)"
        if size > DUST_EPSILON and not str(position.get("asset")).isdecimal():
            return "malformed position record (missing or non-numeric asset)"
        return None

    def _settle_unresolved_orders(self) -> Generator[None, None, None]:
        """Look up the orders without an outcome, and record what they sold.

        :yield: framework yields between dispatch and the connection response.
        """
        for order in list(self.shared_state.polymarket_unresolved_orders):
            yield from self._settle_order(order)

    def _settle_order(self, order: UnresolvedOrder) -> Generator[None, None, None]:
        """Settle an order from its own status, if that is final.

        :param order: the order to settle.
        :yield: framework yields between dispatch and the connection response.
        """
        order_id, token_id = order.order_id, order.token_id
        reply, error = yield from self._request_get_order(order_id)
        status = (reply or {}).get("status")
        if not reply or status not in GET_ORDER_TERMINAL_STATUSES:
            self.context.logger.warning(
                f"withdrawal: order {order_id} for {token_id} is still "
                f"unresolved (status: {status}, error: {error})"
            )
            return
        result = self._fill_from_terminal_get_order(reply, order_id)
        if result.get("error"):
            self.context.logger.error(
                f"withdrawal: order {order_id} for {token_id} is still "
                f"unresolved: {result['error']}"
            )
            return
        filled = result["filled_shares"]
        self.shared_state.polymarket_unresolved_orders.remove(order)
        self.context.logger.info(
            f"withdrawal: order {order_id} sold {filled} of {token_id}"
        )
        if filled > 0:
            self._record_fill(token_id, filled, result["fill_price"])
        if order.shares - filled <= DUST_EPSILON:
            self.shared_state.withdrawal_unsold_positions -= {token_id}

    def _fill_from_terminal_get_order(
        self, order: Dict[str, Any], order_id: str
    ) -> Dict[str, Any]:
        """Compute fill response fields from a terminal ``get_order`` payload.

        ``price`` is the order's own price, so a multi-level fill is approximate.

        :param order: terminal ``get_order`` payload.
        :param order_id: order id (passthrough; ``order['id']`` may be unset).
        :return: response dict with the keys of a sell response, or only
            ``error`` when the order's fill can't be read or contradicts its status.
        """
        size_matched_raw = order.get("size_matched")
        try:
            filled_shares = int(size_matched_raw) / CTF_DECIMAL_FACTOR  # type: ignore[arg-type]
        except (ValueError, TypeError) as e:
            error_msg = (
                f"size_matched={size_matched_raw!r} not parseable as "
                f"6-decimal fixed-point int: {e}"
            )
            self.context.logger.error(error_msg)
            return {"error": error_msg}
        if order.get("status") == ORDER_STATUS_MATCHED and not filled_shares:
            error_msg = f"order {order_id} is matched, but nothing was filled"
            self.context.logger.error(error_msg)
            return {"error": error_msg}
        price_str = order.get("price") if filled_shares else "0"
        try:
            fill_price = float(price_str)  # type: ignore[arg-type]
        except (ValueError, TypeError) as e:
            error_msg = f"price={price_str!r} not parseable as float: {e}"
            self.context.logger.error(error_msg)
            return {"error": error_msg}
        if not math.isfinite(fill_price):
            error_msg = f"price={price_str!r} is not a finite number"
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

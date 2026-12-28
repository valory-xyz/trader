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
from packages.valory.connections.polymarket_client.request_types import RequestType
from packages.valory.skills.chatui_abci.models import (
    CHATUI_PARAM_STORE,
    ERRORS_KEY,
    FILLS_KEY,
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
    WithdrawalStore,
)
from packages.valory.skills.decision_maker_abci.models import UnresolvedOrder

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
# Long enough for the wallet's trades to list anything an order sold.
ORDER_LOOKUP_WINDOW_S = 600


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
        fills, errors = self._store.fills(), self._store.errors()
        if fills is None or errors is None:
            self.context.logger.error(
                "withdrawal: can't read the fills or errors, so the feed card of this "
                "withdrawal was not recorded"
            )
            return
        if fills:
            self._record_positions_sold(fills, errors, complete)

    def _record_fill(
        self,
        token_id: str,
        shares: float,
        fill_price: float,
        dated_at: Optional[int] = None,
    ) -> None:
        """Append a fill record to ``withdrawal_fills``, dated now by default."""
        self._store.append(
            FILLS_KEY,
            {
                "token_id": token_id,
                "shares_sold": shares,
                "fill_price": fill_price,
                "ts": int(time.time()) if dated_at is None else dated_at,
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
        unresolved = self.shared_state.polymarket_unresolved_orders
        for order in list(unresolved):
            if order.order_id is not None:
                yield from self._settle_from_status(order, order.order_id)

        due_before = time.time() - ORDER_LOOKUP_WINDOW_S
        for token_id in {order.token_id: None for order in unresolved}:
            orders = [order for order in unresolved if order.token_id == token_id]
            if all(order.placed_at <= due_before for order in orders):
                yield from self._settle_from_trades(token_id, orders, due_before)

    def _settle_from_status(
        self, order: UnresolvedOrder, order_id: str
    ) -> Generator[None, None, None]:
        """Settle an order from its own status, if that is final.

        :param order: the order to settle.
        :param order_id: its id.
        :yield: framework yields between dispatch and the connection response.
        """
        reply, error = yield from self._request_get_order(order_id)
        status = (reply or {}).get("status")
        if not reply or status not in GET_ORDER_TERMINAL_STATUSES:
            self.context.logger.warning(
                f"withdrawal: order {order_id} for {order.token_id} is still "
                f"unresolved (status: {status}, error: {error})"
            )
            return
        result = self._fill_from_terminal_get_order(reply, order_id)
        if result.get("error"):
            self.context.logger.error(
                f"withdrawal: order {order_id} for {order.token_id} is still "
                f"unresolved: {result['error']}"
            )
            return
        self._settle([order], result["filled_shares"], result["fill_price"])

    def _settle_from_trades(
        self, token_id: str, orders: List[UnresolvedOrder], due_before: float
    ) -> Generator[None, None, None]:
        """Settle a token's orders from what the DepositWallet sold of it.

        :param token_id: the token.
        :param orders: every unresolved order of the token.
        :param due_before: the time up to which the trades list every sale.
        :yield: framework yields between dispatch and the connection response.
        """
        dw_address = self._resolve_deposit_wallet()
        if not dw_address:
            self.context.logger.warning(
                f"withdrawal: DepositWallet address unknown; the orders of {token_id} "
                "stay unresolved"
            )
            return
        fills = self._store.fills()
        if fills is None:
            self.context.logger.warning(
                f"withdrawal: can't read the recorded fills of {token_id}; its orders "
                "stay unresolved"
            )
            return
        since = min(order.selling_since for order in orders)
        counted = [
            fill
            for fill in fills
            if fill["token_id"] == token_id and fill.get("ts", 0) >= since
        ]
        if any(fill["ts"] > due_before for fill in counted):
            self.context.logger.info(
                f"withdrawal: the trades may not list the latest fill of {token_id} "
                "yet; its orders stay unresolved"
            )
            return
        trades = yield from self._send_polymarket_request(
            RequestType.FETCH_ALL_TRADES, {"address": dw_address}
        )
        if trades is None:
            self.context.logger.warning(
                f"withdrawal: no answer for the DepositWallet's trades of {token_id}; "
                "its orders stay unresolved"
            )
            return
        try:
            sells = [
                (float(trade["size"]), float(trade["price"]))
                for trade in trades
                if trade["asset"] == token_id
                and trade["side"] == "SELL"
                and int(trade["timestamp"]) >= since
            ]
            if not all(math.isfinite(number) for sell in sells for number in sell):
                raise ValueError("non-finite size or price")
        except (KeyError, TypeError, ValueError) as e:
            self.context.logger.warning(
                f"withdrawal: can't read the DepositWallet's trades of {token_id} "
                f"({e!r}); its orders stay unresolved"
            )
            return
        sold = sum(size for size, _ in sells)
        recorded = sum(fill["shares_sold"] for fill in counted)
        unrecorded = sold - recorded
        if unrecorded < -DUST_EPSILON:
            self.context.logger.warning(
                f"withdrawal: the trades of {token_id} list {sold} sold but {recorded} "
                "are recorded; its orders stay unresolved"
            )
            return
        if unrecorded <= DUST_EPSILON:
            self._settle(orders, 0.0, 0.0)
            return
        received = sum(size * price for size, price in sells) - sum(
            fill["shares_sold"] * fill["fill_price"] for fill in counted
        )
        if received < 0:
            self.context.logger.warning(
                f"withdrawal: the recorded fills of {token_id} are worth {-received} "
                f"more than its trades; {unrecorded} recovered shares get the price 0"
            )
        self._settle(orders, unrecorded, max(received / unrecorded, 0.0))

    def _settle(
        self, orders: List[UnresolvedOrder], filled: float, fill_price: float
    ) -> None:
        """Forget a token's orders and record what they sold together.

        :param orders: the orders, all of one token.
        :param filled: the shares they sold.
        :param fill_price: the price per share.
        """
        (token_id,) = {order.token_id for order in orders}
        for order in orders:
            self.shared_state.polymarket_unresolved_orders.remove(order)
        self.context.logger.info(
            f"withdrawal: order(s) {[order.order_id for order in orders]} sold "
            f"{filled} of {token_id}"
        )
        if filled > 0:
            # Dated by the sell-off, so that a later one does not count it as its own.
            since = min(order.selling_since for order in orders)
            self._record_fill(token_id, filled, fill_price, dated_at=since)
        if max(order.shares for order in orders) - filled <= DUST_EPSILON:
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

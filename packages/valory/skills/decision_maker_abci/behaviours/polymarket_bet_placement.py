# -*- coding: utf-8 -*-
# ------------------------------------------------------------------------------
#
#   Copyright 2023-2026 Valory AG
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

"""This module contains the behaviour for sampling a bet."""

import json
import math
import re
from typing import Any, Dict, Generator, List, Optional, Tuple

from packages.valory.connections.polymarket_client.connection import (
    MIN_MARKETABLE_USD,
)
from packages.valory.connections.polymarket_client.request_types import RequestType
from packages.valory.skills.abstract_round_abci.base import BaseTxPayload
from packages.valory.skills.agent_performance_summary_abci.paper_trades import (
    PaperFill,
    PaperTrade,
)
from packages.valory.skills.decision_maker_abci.behaviours.base import (
    PUSD_UNITS,
    SKIP_ORDERBOOK_UNAVAILABLE,
    SKIP_ORDER_IMPOSSIBLE,
    SKIP_ORDER_NOT_FILLED,
)
from packages.valory.skills.decision_maker_abci.behaviours.polymarket_deposit_wallet import (
    ORDER_STATUS_MATCHED,
    PolymarketDepositWalletBehaviour,
)
from packages.valory.skills.decision_maker_abci.behaviours.storage_manager import (
    StorageManagerBehaviour,
)
from packages.valory.skills.decision_maker_abci.payloads import (
    PolymarketBetPlacementPayload,
)
from packages.valory.skills.decision_maker_abci.states.base import Event
from packages.valory.skills.decision_maker_abci.states.polymarket_bet_placement import (
    PolymarketBetPlacementRound,
)
from packages.valory.skills.market_manager_abci.bets import Bet

# Prefixes the signed-order cache key so that entries from a prior CLOB version
# (v1, signed against the retired CTF exchange) naturally orphan after cutover
# rather than being replayed and rejected by the server.
CLOB_VERSION = "v2"
# Seconds to wait before each lookup confirming an order; their sum must stay well
# inside the round timeout.
ORDER_CONFIRM_BACKOFFS_S = (2.0, 5.0, 10.0, 15.0, 25.0)
# ``post_order``'s status for an order matched on the spot.
POST_STATUS_MATCHED = "matched"
# The CLOB's answer to a resent order: "order 0x... is invalid. Duplicated."
DUPLICATED_ORDER_ID_RE = re.compile(r"order\s+(0x[0-9a-fA-F]+)\s+is invalid", re.I)


def fill_from_asks(
    asks: List[Dict[str, Any]], amount: float
) -> Optional[List[PaperFill]]:
    """Walk the asks from the best price until their cost covers ``amount``, as Kelly's ``walk_book`` does.

    :param asks: the book's asks, each with a ``price`` and a ``size`` in shares.
    :param amount: the spend to fill, in pUSD.
    :return: the levels walked, in order, whose cost adds up to ``amount``;
        ``None`` when the book cannot cover it.
    """
    fills: List[PaperFill] = []
    remaining = amount
    for level in sorted(asks, key=lambda ask: float(ask["price"])):
        price, shares = float(level["price"]), float(level["size"])
        if price <= 0 or shares <= 0:
            continue
        if price * shares >= remaining or math.isclose(price * shares, remaining):
            fills.append(PaperFill(price=price, shares=remaining / price))
            return fills
        fills.append(PaperFill(price=price, shares=shares))
        remaining -= price * shares
    return None


class PolymarketBetPlacementBehaviour(
    PolymarketDepositWalletBehaviour, StorageManagerBehaviour
):
    """A behaviour in which the agents blacklist the sampled bet."""

    matching_round = PolymarketBetPlacementRound

    def __init__(self, **kwargs: Any) -> None:
        """Initialize the bet placement behaviour."""
        super().__init__(**kwargs)
        self.buy_amount = 0

    def async_act(self) -> Generator:
        """Do the action."""

        with self.context.benchmark_tool.measure(self.behaviour_id).local():
            yield from self.wait_for_condition_with_sleep(self.check_balance)

        outcome = self.sampled_bet.get_outcome(self.outcome_index)
        if self.sampled_bet.outcome_token_ids is None:
            self.context.logger.error("Failed to place bet: outcome_token_ids is None")
            payload = PolymarketBetPlacementPayload(
                self.context.agent_address,
                None,
                None,
                False,
                event=Event.BET_PLACEMENT_FAILED.value,
            )
            yield from self.finish_behaviour(payload)
            return

        token_id = self.sampled_bet.outcome_token_ids[outcome]
        # The full ``investment_amount`` reaches the book. The SDK sizes a market
        # buy against the funder's live balance and holds the CLOB taker fee back
        # out of it, so the top-up round funds the DepositWallet with the bet
        # *plus* the quoted fee (see ``PolymarketTopUpBehaviour._top_up_amount``);
        # the fee then comes out of that reserve instead of out of the bet.
        amount = self.usdc_to_native(self.investment_amount)

        # Before the balance check: the recorded trade has already spent the budget.
        if self.is_paper_trading and self._paper_trade_recorded(token_id):
            payload = PolymarketBetPlacementPayload(
                self.context.agent_address,
                None,
                None,
                False,
                event=Event.MOCK_TX.value,
            )
            yield from self.finish_behaviour(payload)
            return

        if self.investment_amount > self.token_balance:
            self.context.logger.error("Failed to place bet: insufficient token balance")
            payload = PolymarketBetPlacementPayload(
                self.context.agent_address,
                None,
                None,
                False,
                event=Event.INSUFFICIENT_BALANCE.value,
            )
            yield from self.finish_behaviour(payload)
            return

        if self.is_paper_trading:
            yield from self._place_paper_bet(token_id, outcome, amount)
            return

        # Generate cache key and check for cached order. The CLOB_VERSION
        # prefix guarantees v1 cache entries orphan on cutover.
        cache_key = (
            f"{CLOB_VERSION}_{self.synchronized_data.period_count}_"
            f"{self.sampled_bet.id}_{token_id}"
        )
        cached_orders = self.synchronized_data.cached_signed_orders
        cached_signed_order_json = cached_orders.get(cache_key)

        # Prepare payload data. Under CLOB v2 the order is funded by
        # the DepositWallet (signature_type=3); pass it so the connection signs
        # with funder=DW even if it learned a different/no DW at startup.
        params = {
            "token_id": token_id,
            "amount": amount,
            "market_version": self.sampled_bet.market_version,
        }
        dw_address = self._resolve_deposit_wallet()
        if dw_address:
            params["funder"] = dw_address

        # Add cached order if available
        if cached_signed_order_json:
            params["cached_signed_order_json"] = cached_signed_order_json

        polymarket_bet_payload = {
            "request_type": RequestType.PLACE_BET.value,
            "params": params,
        }

        response = yield from self.send_polymarket_connection_request(
            polymarket_bet_payload
        )

        error_message = None
        event: Event
        skip_reason = SKIP_ORDER_IMPOSSIBLE
        updated_cache = dict(cached_orders)
        signed_order_json = None

        if response is None:
            error_message = "Failed to place bet: No response from connection"
            self.context.logger.error(error_message)
            event = Event.BET_PLACEMENT_FAILED
        else:
            signed_order_json = response.get("signed_order_json")
            error_msg = response.get("error")
            status = response.get("status")
            order_id = response.get("orderID")
            tx_hashes = response.get("transactionsHashes", [])
            # Only the order POST's own answer says anything about the order;
            # an error before it leaves the market open for a retry.
            posted = bool(response.get("posted"))
            is_duplicate_error = posted and "duplicated" in str(error_msg).lower()

            self.context.logger.info(
                f"Bet placement: Status={status}, OrderID={order_id}, TX={tx_hashes}, IsDuplicate={is_duplicate_error}"
            )

            # The amount is baked into the signature, so retrying cannot change
            # it; BET_PLACEMENT_FAILED would loop straight back into this round.
            response_str = str(response)
            if response.get("below_minimum"):
                error_message = f"Failed to place bet: {error_msg}"
                self.context.logger.error(error_message)
                event = Event.BET_PLACEMENT_IMPOSSIBLE
            elif "No orderbook exists for the requested token id" in response_str:
                error_message = "Failed to place bet: No orderbook exists for the requested token id"
                self.context.logger.error(error_message)
                event = Event.BET_PLACEMENT_IMPOSSIBLE
            # The CLOB answers "Duplicated" to any order id it has seen, matched
            # or not, so only the earlier attempt's own record says it was placed.
            elif is_duplicate_error:
                matched = yield from self._duplicate_order_matched(str(error_msg))
                if matched:
                    self.update_bet_transaction_information()
                    event = Event.BET_PLACEMENT_DONE
                else:
                    event = Event.BET_PLACEMENT_IMPOSSIBLE
                    skip_reason = SKIP_ORDER_NOT_FILLED
            elif posted and not response.get("retryable"):
                error_message = f"Failed to place bet: {error_msg}"
                self.context.logger.error(error_message)
                event = Event.BET_PLACEMENT_IMPOSSIBLE
                if response.get("fok_killed"):
                    skip_reason = SKIP_ORDER_NOT_FILLED
            elif status == POST_STATUS_MATCHED or tx_hashes:
                self.update_bet_transaction_information()
                self.context.logger.info("Bet placement successful.")
                event = Event.BET_PLACEMENT_DONE
            # Any other accepted answer (e.g. delayed) may still be killed, so it
            # counts only once the CLOB's record of the order says matched.
            elif response.get("success") and order_id:
                if (yield from self._order_matched(order_id)):
                    self.update_bet_transaction_information()
                    event = Event.BET_PLACEMENT_DONE
                else:
                    event = Event.BET_PLACEMENT_IMPOSSIBLE
                    skip_reason = SKIP_ORDER_NOT_FILLED
            # With no order id to look up, resending the same signed order makes
            # the CLOB answer "Duplicated" with the id, which _duplicate_order_matched
            # then confirms.
            elif response.get("success"):
                self.context.logger.error(
                    f"Bet placement accepted with status {status!r} but no order id "
                    "to confirm it; the signed order is kept for a resend."
                )
                event = Event.BET_PLACEMENT_FAILED
            else:
                resend_note = (
                    "; the signed order is kept for a resend"
                    if signed_order_json
                    else ""
                )
                self.context.logger.error(
                    f"Bet placement failed (status={status!r}, "
                    f"error={error_msg or response.get('errorMsg')!r}){resend_note}."
                )
                event = Event.BET_PLACEMENT_FAILED

        if event == Event.BET_PLACEMENT_FAILED:
            if signed_order_json:
                updated_cache[cache_key] = signed_order_json
        else:
            updated_cache.pop(cache_key, None)

        if event == Event.BET_PLACEMENT_IMPOSSIBLE:
            self._record_market_skipped(self.get_active_sampled_bet(), skip_reason)

        # On success, record conditionId → (identity, tool) key so the redeem behaviour
        # can later update the e-greedy policy's accuracy store for this position.
        utilized_tools_json = None
        policy_str = None
        if event == Event.BET_PLACEMENT_DONE:
            condition_id = self.get_active_sampled_bet().condition_id
            mech_tool_key = self.synchronized_data.mech_tool_key
            if condition_id is None:
                self.context.logger.warning(
                    "No condition_id found on the sampled bet; "
                    "utilized_tools will not be updated for this placement."
                )
            elif mech_tool_key is not None:
                self.utilized_tools[condition_id] = mech_tool_key
                utilized_tools_json = json.dumps(self.utilized_tools, sort_keys=True)
                self.context.logger.info(
                    f"Recorded mech tool {mech_tool_key!r} "
                    f"for condition_id {condition_id!r} in utilized_tools."
                )

            # Increment pending for the tool that was used
            if self.synchronized_data.is_policy_set and mech_tool_key is not None:
                self._policy = self.synchronized_data.policy
                self.policy.tool_used(mech_tool_key)
                policy_str = self.policy.serialize()
                self._store_policy()

        payload = PolymarketBetPlacementPayload(
            self.context.agent_address,
            None,
            None,
            False,
            event=event.value,
            cached_signed_orders=json.dumps(updated_cache),
            utilized_tools=utilized_tools_json,
            policy=policy_str,
        )

        yield from self.finish_behaviour(payload)

    def _place_paper_bet(self, token_id: str, outcome: str, amount: float) -> Generator:
        """Record the bet in the paper store instead of sending it, and finish.

        :param token_id: the outcome token the order would buy.
        :param outcome: the outcome's name.
        :param amount: the bet, in pUSD.
        :yield: framework yields around the quote and order book requests.
        """
        event = yield from self._record_paper_bet(token_id, outcome, amount)
        payload = PolymarketBetPlacementPayload(
            self.context.agent_address, None, None, False, event=event.value
        )
        yield from self.finish_behaviour(payload)

    def _paper_trade_key(self, token_id: str) -> Tuple[int, str, str]:
        """Return the key of this round's paper trade on ``token_id``.

        :param token_id: the outcome token the order would buy.
        :return: the period count, the bet id and the token id.
        """
        return (self.synchronized_data.period_count, self.sampled_bet.id, token_id)

    def _paper_trade_recorded(self, token_id: str) -> bool:
        """Return whether this round already recorded its paper trade.

        :param token_id: the outcome token the order would buy.
        :return: whether the trade is recorded.
        """
        # In memory: the period count restarts with the agent but the store does not.
        if self.shared_state.last_paper_trade_key != self._paper_trade_key(token_id):
            return False
        self.context.logger.warning(
            f"Paper trade on token {token_id} was already recorded by this round."
        )
        return True

    def _record_paper_bet(
        self, token_id: str, outcome: str, amount: float
    ) -> Generator[None, None, Event]:
        """Record the bet once per period, and mark its market as traded.

        :param token_id: the outcome token the order would buy.
        :param outcome: the outcome's name.
        :param amount: the bet, in pUSD.
        :yield: framework yields around the quote and order book requests.
        :return: ``MOCK_TX`` once the trade is recorded, else ``BET_PLACEMENT_IMPOSSIBLE``:
            with a skip posted when the order cannot be placed, and none when only
            its record could not be written.
        """
        bet = self.sampled_bet
        where = f"market {bet.id}, token {token_id}"
        trade, skip_reason = yield from self._quote_paper_trade(
            bet, where, token_id, outcome, amount
        )
        if skip_reason is not None:
            self._record_market_skipped(self.get_active_sampled_bet(), skip_reason)
            return Event.BET_PLACEMENT_IMPOSSIBLE
        if not self._record_paper_prediction(bet, trade, None):
            self.context.logger.warning(
                f"The paper trade {trade} on {where} is not placed."
            )
            return Event.BET_PLACEMENT_IMPOSSIBLE
        self.shared_state.last_paper_trade_key = self._paper_trade_key(token_id)
        self.context.logger.info(f"Paper trade recorded: {trade}")
        self.update_bet_transaction_information(record_ledger=False)
        return Event.MOCK_TX

    def _quote_paper_trade(
        self, bet: Bet, where: str, token_id: str, outcome: str, amount: float
    ) -> Generator[None, None, Tuple[Optional[PaperTrade], Optional[str]]]:
        """Price the bet at its average fill over the book now, without placing it.

        :param bet: the sampled bet.
        :param where: the market and token, for the logs.
        :param token_id: the outcome token the order would buy.
        :param outcome: the outcome's name.
        :param amount: the bet, in pUSD.
        :yield: framework yields around the quote and order book requests.
        :return: the trade to record and no reason, or ``None`` and the reason it is skipped.
        """
        if bet.condition_id is None:
            self.context.logger.error(f"Paper trade on {where} has no condition id.")
            return None, SKIP_ORDER_IMPOSSIBLE
        if amount < MIN_MARKETABLE_USD:
            self.context.logger.error(
                f"Paper trade of ${amount:.4f} on {where} is under the CLOB's "
                f"${MIN_MARKETABLE_USD:.0f} marketable minimum."
            )
            return None, SKIP_ORDER_IMPOSSIBLE

        quote = yield from self._send_polymarket_request(
            RequestType.QUOTE_BUY, {"token_id": token_id, "amount": amount}
        )
        price = (quote or {}).get("price")
        fee_usd = (quote or {}).get("fee_usd")
        if price is None or fee_usd is None:
            self.context.logger.error(
                f"Paper trade on {where} could not be priced for its size: {quote}"
            )
            return None, SKIP_ORDER_IMPOSSIBLE

        size = self.investment_amount
        fee = math.ceil(fee_usd * PUSD_UNITS)
        if size + fee > self.token_balance:
            self.context.logger.error(
                f"Paper trade of {size} plus a {fee} fee on {where} is over the "
                f"paper budget left ({self.token_balance})."
            )
            return None, SKIP_ORDER_IMPOSSIBLE

        book, _ = yield from self._fetch_orderbook(token_id)
        if book is None:
            self.context.logger.error(
                f"Paper trade on {where} has no average fill: its order book could not be read."
            )
            self.shared_state.orderbook_fetch_failed = True
            return None, SKIP_ORDERBOOK_UNAVAILABLE
        asks = book.get("asks") or []
        fills = fill_from_asks(asks, amount)
        if fills is None:
            self.context.logger.error(
                f"Paper trade of ${amount:.4f} on {where} is more than the book's "
                f"asks can fill: {asks}"
            )
            return None, SKIP_ORDER_IMPOSSIBLE
        trade = PaperTrade(
            token_id=token_id,
            outcome_index=self.outcome_index,
            side=outcome,
            size=size,
            fee=fee,
            price=amount / sum(fill["shares"] for fill in fills),
            best_ask=self.best_ask(asks),
            fills=fills,
        )
        return trade, None

    def _duplicate_order_matched(self, error_msg: str) -> Generator[None, None, bool]:
        """Whether the earlier attempt behind a "Duplicated" answer was matched.

        :param error_msg: the CLOB's "Duplicated" error text, carrying the order id.
        :yield: framework yields between lookups.
        :return: ``True`` only when the CLOB's record of the order says matched.
        """
        found = DUPLICATED_ORDER_ID_RE.search(error_msg)
        if found is None:
            self.context.logger.error(
                f"No order id in the duplicate answer {error_msg!r}; "
                "the bet is not recorded."
            )
            return False
        return (yield from self._order_matched(found.group(1)))

    def _order_matched(self, order_id: str) -> Generator[None, None, bool]:
        """Whether the CLOB's record of ``order_id`` says it was matched.

        :param order_id: CLOB order id to confirm.
        :yield: framework yields between lookups.
        :return: ``True`` only on ``ORDER_STATUS_MATCHED``.
        """
        order, poll_error = yield from self._poll_order_until_terminal_cooperative(
            order_id, ORDER_CONFIRM_BACKOFFS_S, "bet placement: "
        )
        if poll_error is not None:
            self.context.logger.error(
                f"Order {order_id} could not be looked up ({poll_error}); it may "
                "have matched, but the bet is not recorded."
            )
            return False
        if order is None:
            self.context.logger.error(
                f"Order {order_id} still unresolved after confirmation; it may "
                "still match, but the bet is not recorded."
            )
            return False
        status = order.get("status")
        if status == ORDER_STATUS_MATCHED:
            self.context.logger.info(f"Order {order_id} was matched.")
            return True
        self.context.logger.warning(
            f"Order {order_id} not confirmed as matched "
            f"(status={status}); the bet is not recorded."
        )
        return False

    def finish_behaviour(self, payload: BaseTxPayload) -> Generator:
        """Finish the behaviour."""
        self._store_utilized_tools()
        yield from super().finish_behaviour(payload)

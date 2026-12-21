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

"""Tests for PolymarketBetPlacementBehaviour."""

import json
from unittest.mock import MagicMock, PropertyMock, patch

import pytest

from packages.valory.skills.agent_performance_summary_abci.paper_trades import (
    PAPER_TRADES_FILE,
)
from packages.valory.skills.decision_maker_abci.behaviours.base import (
    SKIP_ORDERBOOK_UNAVAILABLE,
    SKIP_ORDER_IMPOSSIBLE,
    SKIP_ORDER_NOT_FILLED,
)
from packages.valory.skills.decision_maker_abci.behaviours.polymarket_bet_placement import (
    ORDER_CONFIRM_BACKOFFS_S,
    PolymarketBetPlacementBehaviour,
)
from packages.valory.skills.decision_maker_abci.behaviours.sampling import (
    SamplingBehaviour,
)
from packages.valory.skills.decision_maker_abci.models import PaperStrategyCall
from packages.valory.skills.decision_maker_abci.payloads import (
    PolymarketBetPlacementPayload,
)
from packages.valory.skills.decision_maker_abci.states.base import Event
from packages.valory.skills.market_manager_abci.behaviours.base import (
    MULTI_BETS_FILENAME,
)
from packages.valory.skills.market_manager_abci.bets import Bet, QueueStatus

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _noop_gen():  # type: ignore[no-untyped-def]
    """A no-op generator that yields once."""
    yield  # type: ignore[no-untyped-def]


def _return_gen(value):  # type: ignore[no-untyped-def]
    """A generator that yields once and returns a value."""
    yield  # type: ignore[no-untyped-def]
    return value


def _make_behaviour():  # type: ignore[no-untyped-def]
    """Return a PolymarketBetPlacementBehaviour with mocked dependencies."""
    behaviour = object.__new__(PolymarketBetPlacementBehaviour)  # type: ignore[no-untyped-def]
    behaviour.buy_amount = 0
    behaviour._mech_id = 0
    behaviour._mech_hash = ""
    behaviour._utilized_tools = {}
    behaviour._mech_tools = set()

    context = MagicMock()
    context.agent_address = "test_agent"
    behaviour.__dict__["_context"] = context

    return behaviour


def _run_placement(response, order_lookups=(), cached_orders=None):  # type: ignore[no-untyped-def]
    """Run one placement against ``response``; lookups answer ``GET_ORDER`` in turn.

    :param response: what the connection answers to ``PLACE_BET``.
    :param order_lookups: the ``GET_ORDER`` answers, in order; ``None`` after.
    :param cached_orders: the signed orders cached by earlier attempts.
    :return: the behaviour, the payload it sent and the order ids looked up.
    """
    behaviour = _make_behaviour()
    behaviour.token_balance = 1000
    behaviour.wait_for_condition_with_sleep = lambda condition: _noop_gen()  # type: ignore[method-assign]
    behaviour.check_balance = lambda: _return_gen(True)  # type: ignore[method-assign]
    behaviour.sleep = lambda seconds: _noop_gen()  # type: ignore[method-assign]
    behaviour._store_utilized_tools = MagicMock()  # type: ignore[method-assign]
    behaviour._record_market_skipped = MagicMock()  # type: ignore[method-assign]
    behaviour.update_bet_transaction_information = MagicMock()  # type: ignore[method-assign]
    behaviour.usdc_to_native = lambda x: x  # type: ignore[method-assign]
    answers = list(order_lookups)
    looked_up = []

    def _route(payload):  # type: ignore[no-untyped-def]
        if payload["request_type"] == "get_order":
            looked_up.append(payload["params"]["order_id"])
            return _return_gen(answers.pop(0) if answers else None)
        return _return_gen(response)

    behaviour.send_polymarket_connection_request = _route  # type: ignore[method-assign]
    sent = []
    behaviour.finish_behaviour = lambda payload: (  # type: ignore[method-assign]
        sent.append(payload) or (yield)  # type: ignore[func-returns-value]
    )
    bet = MagicMock(id="bet1", condition_id=None, outcome_token_ids={"Yes": "tok"})
    bet.get_outcome.return_value = "Yes"
    cls = type(behaviour)
    with (
        patch.object(cls, "sampled_bet", new_callable=PropertyMock, return_value=bet),
        patch.object(cls, "outcome_index", new_callable=PropertyMock, return_value=0),
        patch.object(
            cls, "investment_amount", new_callable=PropertyMock, return_value=100
        ),
        patch.object(
            cls,
            "synchronized_data",
            new_callable=PropertyMock,
            return_value=MagicMock(
                period_count=1,
                cached_signed_orders=dict(cached_orders or {}),
                mech_tool_key=None,
            ),
        ),
        patch.object(cls, "get_active_sampled_bet", return_value=bet),
        patch(
            "packages.valory.skills.decision_maker_abci.behaviours.base.record_event"
        ),
    ):
        for _ in behaviour.async_act():
            pass
    return behaviour, sent[0], looked_up


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestPolymarketBetPlacementBehaviour:
    """Tests for PolymarketBetPlacementBehaviour."""

    def test_init(self) -> None:
        """__init__ should set buy_amount to 0."""
        with patch(
            "packages.valory.skills.decision_maker_abci.behaviours.polymarket_bet_placement.StorageManagerBehaviour.__init__",
            return_value=None,
        ):
            behaviour = PolymarketBetPlacementBehaviour(
                name="test", skill_context=MagicMock()
            )
            assert behaviour.buy_amount == 0

    def test_async_act_outcome_token_ids_none(self) -> None:
        """When outcome_token_ids is None, should send failed payload."""
        behaviour = _make_behaviour()
        behaviour.token_balance = 1000

        payloads_sent = []

        def mock_wait(condition) -> None:  # type: ignore[no-untyped-def, misc]
            """Mock wait for condition."""
            yield  # type: ignore[no-untyped-def]

        behaviour.wait_for_condition_with_sleep = mock_wait  # type: ignore[method-assign]
        behaviour.check_balance = lambda: _return_gen(True)  # type: ignore[method-assign]
        behaviour._store_utilized_tools = MagicMock()  # type: ignore[method-assign]

        mock_bet = MagicMock()
        mock_bet.get_outcome.return_value = "Yes"
        mock_bet.outcome_token_ids = None

        with patch.object(
            type(behaviour), "sampled_bet", new_callable=PropertyMock
        ) as mock_sb:
            mock_sb.return_value = mock_bet
            with patch.object(
                type(behaviour), "outcome_index", new_callable=PropertyMock
            ) as mock_oi:
                mock_oi.return_value = 0

                behaviour.send_a2a_transaction = lambda payload: _noop_gen()  # type: ignore[method-assign]
                behaviour.wait_until_round_end = lambda: _noop_gen()  # type: ignore[method-assign]
                behaviour.set_done = MagicMock()  # type: ignore[method-assign]

                behaviour.finish_behaviour = lambda payload: (  # type: ignore[method-assign]
                    payloads_sent.append(payload) or (yield)  # type: ignore[func-returns-value]
                )
                # type: ignore[func-returns-value]
                gen = behaviour.async_act()
                try:
                    while True:
                        next(gen)
                except StopIteration:
                    pass

        assert len(payloads_sent) == 1
        assert isinstance(payloads_sent[0], PolymarketBetPlacementPayload)
        assert payloads_sent[0].event == Event.BET_PLACEMENT_FAILED.value

    def test_async_act_insufficient_balance(self) -> None:
        """When balance is insufficient, should send insufficient balance payload."""
        behaviour = _make_behaviour()
        behaviour.token_balance = 10

        payloads_sent = []

        def mock_wait(condition) -> None:  # type: ignore[no-untyped-def, misc]
            """Mock wait for condition."""
            yield  # type: ignore[no-untyped-def]

        behaviour.wait_for_condition_with_sleep = mock_wait  # type: ignore[method-assign]
        behaviour.check_balance = lambda: _return_gen(True)  # type: ignore[method-assign]
        behaviour._store_utilized_tools = MagicMock()  # type: ignore[method-assign]

        mock_bet = MagicMock()
        mock_bet.get_outcome.return_value = "Yes"
        mock_bet.outcome_token_ids = {"Yes": "token123"}

        with patch.object(
            type(behaviour), "sampled_bet", new_callable=PropertyMock
        ) as mock_sb:
            mock_sb.return_value = mock_bet
            with patch.object(
                type(behaviour), "outcome_index", new_callable=PropertyMock
            ) as mock_oi:
                mock_oi.return_value = 0
                with patch.object(
                    type(behaviour), "investment_amount", new_callable=PropertyMock
                ) as mock_inv:
                    mock_inv.return_value = 100

                    behaviour.usdc_to_native = lambda x: x / 10**6  # type: ignore[method-assign]
                    behaviour.finish_behaviour = lambda payload: (  # type: ignore[method-assign]
                        payloads_sent.append(payload) or (yield)  # type: ignore[func-returns-value]
                    )
                    # type: ignore[func-returns-value]
                    gen = behaviour.async_act()
                    try:
                        while True:
                            next(gen)
                    except StopIteration:
                        pass

        assert len(payloads_sent) == 1
        assert payloads_sent[0].event == Event.INSUFFICIENT_BALANCE.value

    def test_async_act_success(self) -> None:
        """When bet placement succeeds, should send done payload."""
        behaviour = _make_behaviour()
        behaviour.token_balance = 1000

        payloads_sent = []

        def mock_wait(condition) -> None:  # type: ignore[no-untyped-def, misc]
            """Mock wait for condition."""
            yield  # type: ignore[no-untyped-def]

        behaviour.wait_for_condition_with_sleep = mock_wait  # type: ignore[method-assign]
        behaviour.check_balance = lambda: _return_gen(True)  # type: ignore[method-assign]
        behaviour._store_utilized_tools = MagicMock()  # type: ignore[method-assign]
        behaviour.update_bet_transaction_information = MagicMock()  # type: ignore[method-assign]

        mock_bet = MagicMock()
        mock_bet.get_outcome.return_value = "Yes"
        mock_bet.outcome_token_ids = {"Yes": "token123"}
        mock_bet.condition_id = "0xcond123"

        response = {
            "success": True,
            "orderID": "order1",
            "transactionsHashes": ["0xhash"],
            "signed_order_json": None,
            "error": None,
            "status": "matched",
        }

        behaviour.send_polymarket_connection_request = lambda payload: _return_gen(  # type: ignore[method-assign]
            response
        )

        with patch.object(
            type(behaviour), "sampled_bet", new_callable=PropertyMock
        ) as mock_sb:
            mock_sb.return_value = mock_bet
            with patch.object(
                type(behaviour), "outcome_index", new_callable=PropertyMock
            ) as mock_oi:
                mock_oi.return_value = 0
                with patch.object(
                    type(behaviour), "investment_amount", new_callable=PropertyMock
                ) as mock_inv:
                    mock_inv.return_value = 100
                    with patch.object(
                        type(behaviour),
                        "synchronized_data",
                        new_callable=PropertyMock,
                    ) as mock_sd:
                        mock_sd.return_value = MagicMock(
                            period_count=1,
                            cached_signed_orders={},
                            mech_tool="tool1",
                            mech_tool_key="tool1",
                            is_policy_set=False,
                        )
                        with patch.object(
                            type(behaviour),
                            "get_active_sampled_bet",
                        ) as mock_gasb:
                            mock_gasb.return_value = mock_bet

                            behaviour.usdc_to_native = lambda x: x / 10**6  # type: ignore[method-assign]
                            behaviour.finish_behaviour = lambda payload: (  # type: ignore[method-assign]
                                payloads_sent.append(payload) or (yield)  # type: ignore[func-returns-value]
                            )
                            # type: ignore[func-returns-value]
                            gen = behaviour.async_act()
                            try:
                                while True:
                                    next(gen)
                            except StopIteration:
                                pass

        assert len(payloads_sent) == 1
        assert payloads_sent[0].event == Event.BET_PLACEMENT_DONE.value
        behaviour.update_bet_transaction_information.assert_called_once_with()

    def test_async_act_with_deposit_wallet_adds_funder(self) -> None:
        """When the store resolves a DepositWallet, the bet request adds funder."""
        behaviour = _make_behaviour()
        behaviour.token_balance = 1000
        behaviour._resolve_deposit_wallet = lambda: "0xDW"  # type: ignore[method-assign]

        def mock_wait(condition) -> None:  # type: ignore[no-untyped-def, misc]
            """Mock wait for condition."""
            yield  # type: ignore[no-untyped-def]

        behaviour.wait_for_condition_with_sleep = mock_wait  # type: ignore[method-assign]
        behaviour.check_balance = lambda: _return_gen(True)  # type: ignore[method-assign]
        behaviour._store_utilized_tools = MagicMock()  # type: ignore[method-assign]
        behaviour.update_bet_transaction_information = MagicMock()  # type: ignore[method-assign]

        mock_bet = MagicMock()
        mock_bet.get_outcome.return_value = "Yes"
        mock_bet.outcome_token_ids = {"Yes": "token123"}
        mock_bet.condition_id = "0xcond123"

        sent = {}

        def _capture(payload):  # type: ignore[no-untyped-def]
            sent["payload"] = payload
            yield
            return {"success": True, "transactionsHashes": ["0xh"], "status": "matched"}

        behaviour.send_polymarket_connection_request = _capture  # type: ignore[method-assign]

        with patch.object(
            type(behaviour), "sampled_bet", new_callable=PropertyMock
        ) as mock_sb:
            mock_sb.return_value = mock_bet
            with patch.object(
                type(behaviour), "outcome_index", new_callable=PropertyMock
            ) as mock_oi:
                mock_oi.return_value = 0
                with patch.object(
                    type(behaviour), "investment_amount", new_callable=PropertyMock
                ) as mock_inv:
                    mock_inv.return_value = 100
                    with patch.object(
                        type(behaviour),
                        "synchronized_data",
                        new_callable=PropertyMock,
                    ) as mock_sd:
                        mock_sd.return_value = MagicMock(
                            period_count=1,
                            cached_signed_orders={},
                            mech_tool="tool1",
                            mech_tool_key="tool1",
                            is_policy_set=False,
                        )
                        with patch.object(
                            type(behaviour), "get_active_sampled_bet"
                        ) as mock_gasb:
                            mock_gasb.return_value = mock_bet
                            behaviour.usdc_to_native = lambda x: x / 10**6  # type: ignore[method-assign]
                            behaviour.finish_behaviour = lambda payload: (yield)  # type: ignore[method-assign]
                            gen = behaviour.async_act()
                            try:
                                while True:
                                    next(gen)
                            except StopIteration:
                                pass

        assert sent["payload"]["params"]["funder"] == "0xDW"

    def test_async_act_no_deposit_wallet_omits_funder(self) -> None:
        """When no DepositWallet is known, the bet request omits funder."""
        behaviour = _make_behaviour()
        behaviour.token_balance = 1000
        behaviour._resolve_deposit_wallet = lambda: None  # type: ignore[method-assign]

        def mock_wait(condition) -> None:  # type: ignore[no-untyped-def, misc]
            """Mock wait for condition."""
            yield  # type: ignore[no-untyped-def]

        behaviour.wait_for_condition_with_sleep = mock_wait  # type: ignore[method-assign]
        behaviour.check_balance = lambda: _return_gen(True)  # type: ignore[method-assign]
        behaviour._store_utilized_tools = MagicMock()  # type: ignore[method-assign]
        behaviour.update_bet_transaction_information = MagicMock()  # type: ignore[method-assign]

        mock_bet = MagicMock()
        mock_bet.get_outcome.return_value = "Yes"
        mock_bet.outcome_token_ids = {"Yes": "token123"}
        mock_bet.condition_id = "0xcond123"

        sent = {}

        def _capture(payload):  # type: ignore[no-untyped-def]
            sent["payload"] = payload
            yield
            return {"success": True, "transactionsHashes": ["0xh"], "status": "matched"}

        behaviour.send_polymarket_connection_request = _capture  # type: ignore[method-assign]

        with patch.object(
            type(behaviour), "sampled_bet", new_callable=PropertyMock
        ) as mock_sb:
            mock_sb.return_value = mock_bet
            with patch.object(
                type(behaviour), "outcome_index", new_callable=PropertyMock
            ) as mock_oi:
                mock_oi.return_value = 0
                with patch.object(
                    type(behaviour), "investment_amount", new_callable=PropertyMock
                ) as mock_inv:
                    mock_inv.return_value = 100
                    with patch.object(
                        type(behaviour),
                        "synchronized_data",
                        new_callable=PropertyMock,
                    ) as mock_sd:
                        mock_sd.return_value = MagicMock(
                            period_count=1,
                            cached_signed_orders={},
                            mech_tool="tool1",
                            mech_tool_key="tool1",
                            is_policy_set=False,
                            deposit_wallet_address=None,
                        )
                        with patch.object(
                            type(behaviour), "get_active_sampled_bet"
                        ) as mock_gasb:
                            mock_gasb.return_value = mock_bet
                            behaviour.usdc_to_native = lambda x: x / 10**6  # type: ignore[method-assign]
                            behaviour.finish_behaviour = lambda payload: (yield)  # type: ignore[method-assign]
                            gen = behaviour.async_act()
                            try:
                                while True:
                                    next(gen)
                            except StopIteration:
                                pass

        assert "funder" not in sent["payload"]["params"]

    def test_async_act_no_response(self) -> None:
        """When no response from connection, should send failed payload."""
        behaviour = _make_behaviour()
        behaviour.token_balance = 1000

        payloads_sent = []

        def mock_wait(condition) -> None:  # type: ignore[no-untyped-def, misc]
            """Mock wait for condition."""
            yield  # type: ignore[no-untyped-def]

        behaviour.wait_for_condition_with_sleep = mock_wait  # type: ignore[method-assign]
        behaviour.check_balance = lambda: _return_gen(True)  # type: ignore[method-assign]
        behaviour._store_utilized_tools = MagicMock()  # type: ignore[method-assign]

        mock_bet = MagicMock()
        mock_bet.get_outcome.return_value = "Yes"
        mock_bet.outcome_token_ids = {"Yes": "token123"}

        behaviour.send_polymarket_connection_request = lambda payload: _return_gen(None)  # type: ignore[method-assign]

        with patch.object(
            type(behaviour), "sampled_bet", new_callable=PropertyMock
        ) as mock_sb:
            mock_sb.return_value = mock_bet
            with patch.object(
                type(behaviour), "outcome_index", new_callable=PropertyMock
            ) as mock_oi:
                mock_oi.return_value = 0
                with patch.object(
                    type(behaviour), "investment_amount", new_callable=PropertyMock
                ) as mock_inv:
                    mock_inv.return_value = 100
                    with patch.object(
                        type(behaviour),
                        "synchronized_data",
                        new_callable=PropertyMock,
                    ) as mock_sd:
                        mock_sd.return_value = MagicMock(
                            period_count=1,
                            cached_signed_orders={},
                        )

                        behaviour.usdc_to_native = lambda x: x / 10**6  # type: ignore[method-assign]
                        behaviour.finish_behaviour = lambda payload: (  # type: ignore[method-assign]
                            payloads_sent.append(payload) or (yield)  # type: ignore[func-returns-value]
                        )
                        # type: ignore[func-returns-value]
                        gen = behaviour.async_act()
                        try:
                            while True:
                                next(gen)
                        except StopIteration:
                            pass

        assert len(payloads_sent) == 1
        assert payloads_sent[0].event == Event.BET_PLACEMENT_FAILED.value

    def test_async_act_no_orderbook_error(self) -> None:
        """When no orderbook exists, should send impossible payload."""
        behaviour = _make_behaviour()
        skipped_bet = MagicMock()
        behaviour.get_active_sampled_bet = MagicMock(return_value=skipped_bet)  # type: ignore[method-assign]
        behaviour._record_market_skipped = MagicMock()  # type: ignore[method-assign]
        behaviour.token_balance = 1000

        payloads_sent = []

        def mock_wait(condition) -> None:  # type: ignore[no-untyped-def, misc]
            """Mock wait for condition."""
            yield  # type: ignore[no-untyped-def]

        behaviour.wait_for_condition_with_sleep = mock_wait  # type: ignore[method-assign]
        behaviour.check_balance = lambda: _return_gen(True)  # type: ignore[method-assign]
        behaviour._store_utilized_tools = MagicMock()  # type: ignore[method-assign]

        mock_bet = MagicMock()
        mock_bet.get_outcome.return_value = "Yes"
        mock_bet.outcome_token_ids = {"Yes": "token123"}

        response = {
            "success": False,
            "orderID": None,  # type: ignore[var-annotated]
            "transactionsHashes": [],
            "signed_order_json": None,
            "error": "No orderbook exists for the requested token id",
            "status": "failed",
        }

        behaviour.send_polymarket_connection_request = lambda payload: _return_gen(  # type: ignore[method-assign]
            response
        )

        with patch.object(
            type(behaviour), "sampled_bet", new_callable=PropertyMock
        ) as mock_sb:
            mock_sb.return_value = mock_bet
            with patch.object(
                type(behaviour), "outcome_index", new_callable=PropertyMock
            ) as mock_oi:
                mock_oi.return_value = 0
                with patch.object(
                    type(behaviour), "investment_amount", new_callable=PropertyMock
                ) as mock_inv:
                    mock_inv.return_value = 100
                    with patch.object(
                        type(behaviour),
                        "synchronized_data",
                        new_callable=PropertyMock,
                    ) as mock_sd:
                        mock_sd.return_value = MagicMock(
                            period_count=1,
                            cached_signed_orders={},
                        )

                        behaviour.usdc_to_native = lambda x: x / 10**6  # type: ignore[method-assign]
                        behaviour.finish_behaviour = lambda payload: (  # type: ignore[method-assign]
                            payloads_sent.append(payload) or (yield)  # type: ignore[func-returns-value]
                        )
                        # type: ignore[func-returns-value]
                        gen = behaviour.async_act()
                        try:
                            while True:
                                next(gen)
                        except StopIteration:
                            pass

        assert len(payloads_sent) == 1
        assert payloads_sent[0].event == Event.BET_PLACEMENT_IMPOSSIBLE.value
        behaviour._record_market_skipped.assert_called_once_with(  # type: ignore[attr-defined]
            skipped_bet, SKIP_ORDER_IMPOSSIBLE
        )

    def test_async_act_below_minimum_leaves_the_round(self) -> None:
        """An under-minimum order blacklists instead of looping on itself.

        ``BET_PLACEMENT_FAILED`` transitions back into this same round, so an
        order the venue can never accept would be retried forever. It must
        leave via ``BET_PLACEMENT_IMPOSSIBLE``, and the doomed order must not
        stay in the cache to be replayed.
        """
        behaviour = _make_behaviour()
        skipped_bet = MagicMock()
        behaviour.get_active_sampled_bet = MagicMock(return_value=skipped_bet)  # type: ignore[method-assign]
        behaviour._record_market_skipped = MagicMock()  # type: ignore[method-assign]
        behaviour.token_balance = 2_000_000

        payloads_sent = []

        def mock_wait(condition) -> None:  # type: ignore[no-untyped-def, misc]
            """Mock wait for condition."""
            yield  # type: ignore[no-untyped-def]

        behaviour.wait_for_condition_with_sleep = mock_wait  # type: ignore[method-assign]
        behaviour.check_balance = lambda: _return_gen(True)  # type: ignore[method-assign]
        behaviour._store_utilized_tools = MagicMock()  # type: ignore[method-assign]
        behaviour.update_bet_transaction_information = MagicMock()  # type: ignore[method-assign]

        mock_bet = MagicMock()
        mock_bet.get_outcome.return_value = "Yes"
        mock_bet.outcome_token_ids = {"Yes": "token123"}
        mock_bet.id = "bet1"

        response = {
            "error": "Order below the CLOB minimum: the taker fee leaves only "
            "$0.9800 of this $1.0000 buy on the book",
            "below_minimum": True,
        }

        behaviour.send_polymarket_connection_request = lambda payload: _return_gen(  # type: ignore[method-assign]
            response
        )

        cache_key = "v2_1_bet1_token123"
        with patch.object(
            type(behaviour), "sampled_bet", new_callable=PropertyMock
        ) as mock_sb:
            mock_sb.return_value = mock_bet
            with patch.object(
                type(behaviour), "outcome_index", new_callable=PropertyMock
            ) as mock_oi:
                mock_oi.return_value = 0
                with patch.object(
                    type(behaviour), "investment_amount", new_callable=PropertyMock
                ) as mock_inv:
                    mock_inv.return_value = 1000000
                    with patch.object(
                        type(behaviour),
                        "synchronized_data",
                        new_callable=PropertyMock,
                    ) as mock_sd:
                        mock_sd.return_value = MagicMock(
                            period_count=1,
                            cached_signed_orders={cache_key: '{"stale": true}'},
                        )

                        behaviour.usdc_to_native = lambda x: x / 10**6  # type: ignore[method-assign]
                        behaviour.finish_behaviour = lambda payload: (  # type: ignore[method-assign]
                            payloads_sent.append(payload) or (yield)  # type: ignore[func-returns-value]
                        )
                        gen = behaviour.async_act()
                        try:
                            while True:
                                next(gen)
                        except StopIteration:
                            pass

        assert len(payloads_sent) == 1
        assert payloads_sent[0].event == Event.BET_PLACEMENT_IMPOSSIBLE.value
        assert json.loads(payloads_sent[0].cached_signed_orders) == {}
        behaviour.update_bet_transaction_information.assert_not_called()
        behaviour._record_market_skipped.assert_called_once_with(  # type: ignore[attr-defined]
            skipped_bet, SKIP_ORDER_IMPOSSIBLE
        )

    def test_async_act_non_terminal_failure_is_not_blacklisted(self) -> None:
        """Without the flag, a failure still retries and keeps its cached order.

        Named for the gate so that widening it — defaulting the flag to true, or
        testing a truthy error string — fails here instead of silently turning
        every placement failure into a blacklisting.
        """
        behaviour = _make_behaviour()
        behaviour.token_balance = 2_000_000

        payloads_sent = []

        def mock_wait(condition) -> None:  # type: ignore[no-untyped-def, misc]
            """Mock wait for condition."""
            yield  # type: ignore[no-untyped-def]

        behaviour.wait_for_condition_with_sleep = mock_wait  # type: ignore[method-assign]
        behaviour.check_balance = lambda: _return_gen(True)  # type: ignore[method-assign]
        behaviour._store_utilized_tools = MagicMock()  # type: ignore[method-assign]

        mock_bet = MagicMock()
        mock_bet.get_outcome.return_value = "Yes"
        mock_bet.outcome_token_ids = {"Yes": "token123"}
        mock_bet.id = "bet1"

        response = {
            "success": False,
            "error": "not enough balance / allowance",
            "signed_order_json": '{"clob_version": "v2"}',
        }

        behaviour.send_polymarket_connection_request = lambda payload: _return_gen(  # type: ignore[method-assign]
            response
        )

        with patch.object(
            type(behaviour), "sampled_bet", new_callable=PropertyMock
        ) as mock_sb:
            mock_sb.return_value = mock_bet
            with patch.object(
                type(behaviour), "outcome_index", new_callable=PropertyMock
            ) as mock_oi:
                mock_oi.return_value = 0
                with patch.object(
                    type(behaviour), "investment_amount", new_callable=PropertyMock
                ) as mock_inv:
                    mock_inv.return_value = 1000000
                    with patch.object(
                        type(behaviour),
                        "synchronized_data",
                        new_callable=PropertyMock,
                    ) as mock_sd:
                        mock_sd.return_value = MagicMock(
                            period_count=1,
                            cached_signed_orders={},
                        )

                        behaviour.usdc_to_native = lambda x: x / 10**6  # type: ignore[method-assign]
                        behaviour.finish_behaviour = lambda payload: (  # type: ignore[method-assign]
                            payloads_sent.append(payload) or (yield)  # type: ignore[func-returns-value]
                        )
                        gen = behaviour.async_act()
                        try:
                            while True:
                                next(gen)
                        except StopIteration:
                            pass

        assert len(payloads_sent) == 1
        assert payloads_sent[0].event == Event.BET_PLACEMENT_FAILED.value
        assert json.loads(payloads_sent[0].cached_signed_orders) == {
            "v2_1_bet1_token123": '{"clob_version": "v2"}'
        }

    def test_async_act_failure_with_signed_order_caches(self) -> None:
        """When placement fails with signed order, should cache it."""
        behaviour = _make_behaviour()
        behaviour.token_balance = 1000

        payloads_sent = []

        def mock_wait(condition) -> None:  # type: ignore[no-untyped-def, misc]
            """Mock wait for condition."""
            yield  # type: ignore[no-untyped-def]

        behaviour.wait_for_condition_with_sleep = mock_wait  # type: ignore[method-assign]
        behaviour.check_balance = lambda: _return_gen(True)  # type: ignore[method-assign]
        behaviour._store_utilized_tools = MagicMock()  # type: ignore[method-assign]
        behaviour.update_bet_transaction_information = MagicMock()  # type: ignore[method-assign]

        mock_bet = MagicMock()
        mock_bet.get_outcome.return_value = "Yes"
        mock_bet.outcome_token_ids = {"Yes": "token123"}
        mock_bet.id = "bet1"

        response = {
            "success": False,
            "orderID": None,  # type: ignore[var-annotated]
            "transactionsHashes": [],
            "signed_order_json": '{"order": "data"}',
            "error": "Execution failed",
            "status": "failed",
        }

        behaviour.send_polymarket_connection_request = lambda payload: _return_gen(  # type: ignore[method-assign]
            response
        )

        with patch.object(
            type(behaviour), "sampled_bet", new_callable=PropertyMock
        ) as mock_sb:
            mock_sb.return_value = mock_bet
            with patch.object(
                type(behaviour), "outcome_index", new_callable=PropertyMock
            ) as mock_oi:
                mock_oi.return_value = 0
                with patch.object(
                    type(behaviour), "investment_amount", new_callable=PropertyMock
                ) as mock_inv:
                    mock_inv.return_value = 100
                    with patch.object(
                        type(behaviour),
                        "synchronized_data",
                        new_callable=PropertyMock,
                    ) as mock_sd:
                        mock_sd.return_value = MagicMock(
                            period_count=1,
                            cached_signed_orders={},
                        )

                        behaviour.usdc_to_native = lambda x: x / 10**6  # type: ignore[method-assign]
                        behaviour.finish_behaviour = lambda payload: (  # type: ignore[method-assign]
                            payloads_sent.append(payload) or (yield)  # type: ignore[func-returns-value]
                        )
                        # type: ignore[func-returns-value]
                        gen = behaviour.async_act()
                        try:
                            while True:
                                next(gen)
                        except StopIteration:
                            pass

        assert len(payloads_sent) == 1
        assert payloads_sent[0].event == Event.BET_PLACEMENT_FAILED.value
        cached = json.loads(payloads_sent[0].cached_signed_orders)
        assert len(cached) > 0
        behaviour.update_bet_transaction_information.assert_not_called()

    def test_async_act_failure_no_signed_order(self) -> None:
        """When placement fails without signed_order_json, should not cache."""
        behaviour = _make_behaviour()
        behaviour.token_balance = 1000

        payloads_sent = []

        def mock_wait(condition) -> None:  # type: ignore[no-untyped-def, misc]
            """Mock wait for condition."""
            yield  # type: ignore[no-untyped-def]

        behaviour.wait_for_condition_with_sleep = mock_wait  # type: ignore[method-assign]
        behaviour.check_balance = lambda: _return_gen(True)  # type: ignore[method-assign]
        behaviour._store_utilized_tools = MagicMock()  # type: ignore[method-assign]

        mock_bet = MagicMock()
        mock_bet.get_outcome.return_value = "Yes"
        mock_bet.outcome_token_ids = {"Yes": "token123"}
        mock_bet.id = "bet1"

        response = {
            "success": False,
            "orderID": None,  # type: ignore[var-annotated]
            "transactionsHashes": [],
            "signed_order_json": None,
            "error": "Some other error",
            "status": "failed",
        }

        behaviour.send_polymarket_connection_request = lambda payload: _return_gen(  # type: ignore[method-assign]
            response
        )

        with patch.object(
            type(behaviour), "sampled_bet", new_callable=PropertyMock
        ) as mock_sb:
            mock_sb.return_value = mock_bet
            with patch.object(
                type(behaviour), "outcome_index", new_callable=PropertyMock
            ) as mock_oi:
                mock_oi.return_value = 0
                with patch.object(
                    type(behaviour), "investment_amount", new_callable=PropertyMock
                ) as mock_inv:
                    mock_inv.return_value = 100
                    with patch.object(
                        type(behaviour),
                        "synchronized_data",
                        new_callable=PropertyMock,
                    ) as mock_sd:
                        mock_sd.return_value = MagicMock(
                            period_count=1,
                            cached_signed_orders={},
                        )

                        behaviour.usdc_to_native = lambda x: x / 10**6  # type: ignore[method-assign]
                        behaviour.finish_behaviour = lambda payload: (  # type: ignore[method-assign]
                            payloads_sent.append(payload) or (yield)  # type: ignore[func-returns-value]
                        )
                        # type: ignore[func-returns-value]
                        gen = behaviour.async_act()
                        try:
                            while True:
                                next(gen)
                        except StopIteration:
                            pass

        assert len(payloads_sent) == 1
        assert payloads_sent[0].event == Event.BET_PLACEMENT_FAILED.value
        cached = json.loads(payloads_sent[0].cached_signed_orders)
        # No signed order should be cached
        assert len(cached) == 0

    def test_async_act_success_with_policy_increment(self) -> None:
        """When bet succeeds and is_policy_set, policy should be incremented."""
        behaviour = _make_behaviour()
        behaviour.token_balance = 1000

        payloads_sent = []

        def mock_wait(condition) -> None:  # type: ignore[no-untyped-def, misc]
            """Mock wait for condition."""
            yield  # type: ignore[no-untyped-def]

        behaviour.wait_for_condition_with_sleep = mock_wait  # type: ignore[method-assign]
        behaviour.check_balance = lambda: _return_gen(True)  # type: ignore[method-assign]
        behaviour._store_utilized_tools = MagicMock()  # type: ignore[method-assign]
        behaviour.update_bet_transaction_information = MagicMock()  # type: ignore[method-assign]
        behaviour._store_policy = MagicMock()  # type: ignore[method-assign]

        mock_bet = MagicMock()
        mock_bet.get_outcome.return_value = "Yes"
        mock_bet.outcome_token_ids = {"Yes": "token123"}
        mock_bet.condition_id = "0xcond123"

        response = {
            "success": True,
            "orderID": "order1",
            "transactionsHashes": ["0xhash"],
            "signed_order_json": None,
            "error": None,
            "status": "matched",
        }

        behaviour.send_polymarket_connection_request = lambda payload: _return_gen(  # type: ignore[method-assign]
            response
        )

        mock_policy = MagicMock()
        mock_policy.serialize.return_value = '{"serialized": "policy"}'

        with patch.object(
            type(behaviour), "sampled_bet", new_callable=PropertyMock
        ) as mock_sb:
            mock_sb.return_value = mock_bet
            with patch.object(
                type(behaviour), "outcome_index", new_callable=PropertyMock
            ) as mock_oi:
                mock_oi.return_value = 0
                with patch.object(
                    type(behaviour), "investment_amount", new_callable=PropertyMock
                ) as mock_inv:
                    mock_inv.return_value = 100
                    with patch.object(
                        type(behaviour),
                        "synchronized_data",
                        new_callable=PropertyMock,
                    ) as mock_sd:
                        mock_sd.return_value = MagicMock(
                            period_count=1,
                            cached_signed_orders={},
                            mech_tool="tool1",
                            mech_tool_key="tool1",
                            is_policy_set=True,
                            policy=mock_policy,
                        )
                        with patch.object(
                            type(behaviour),
                            "get_active_sampled_bet",
                        ) as mock_gasb:
                            mock_gasb.return_value = mock_bet

                            behaviour.usdc_to_native = lambda x: x / 10**6  # type: ignore[method-assign]
                            behaviour.finish_behaviour = lambda payload: (  # type: ignore[method-assign]
                                payloads_sent.append(payload) or (yield)  # type: ignore[func-returns-value]
                            )
                            # type: ignore[func-returns-value]
                            gen = behaviour.async_act()
                            try:
                                while True:
                                    next(gen)
                            except StopIteration:
                                pass

        assert len(payloads_sent) == 1
        assert payloads_sent[0].event == Event.BET_PLACEMENT_DONE.value
        # Verify policy was incremented
        mock_policy.tool_used.assert_called_once_with("tool1")
        mock_policy.serialize.assert_called_once()
        behaviour._store_policy.assert_called_once()
        assert payloads_sent[0].policy == '{"serialized": "policy"}'

    def test_async_act_success_with_no_condition_id(self) -> None:
        """When bet succeeds but no condition_id, utilized_tools not updated."""
        behaviour = _make_behaviour()
        behaviour.token_balance = 1000

        payloads_sent = []

        def mock_wait(condition) -> None:  # type: ignore[no-untyped-def, misc]
            """Mock wait for condition."""
            yield  # type: ignore[no-untyped-def]

        behaviour.wait_for_condition_with_sleep = mock_wait  # type: ignore[method-assign]
        behaviour.check_balance = lambda: _return_gen(True)  # type: ignore[method-assign]
        behaviour._store_utilized_tools = MagicMock()  # type: ignore[method-assign]
        behaviour.update_bet_transaction_information = MagicMock()  # type: ignore[method-assign]

        mock_bet = MagicMock()
        mock_bet.get_outcome.return_value = "Yes"
        mock_bet.outcome_token_ids = {"Yes": "token123"}
        mock_bet.condition_id = None

        response = {
            "success": True,
            "orderID": "order1",
            "transactionsHashes": ["0xhash"],
            "signed_order_json": None,
            "error": None,
            "status": "matched",
        }

        behaviour.send_polymarket_connection_request = lambda payload: _return_gen(  # type: ignore[method-assign]
            response
        )

        with patch.object(
            type(behaviour), "sampled_bet", new_callable=PropertyMock
        ) as mock_sb:
            mock_sb.return_value = mock_bet
            with patch.object(
                type(behaviour), "outcome_index", new_callable=PropertyMock
            ) as mock_oi:
                mock_oi.return_value = 0
                with patch.object(
                    type(behaviour), "investment_amount", new_callable=PropertyMock
                ) as mock_inv:
                    mock_inv.return_value = 100
                    with patch.object(
                        type(behaviour),
                        "synchronized_data",
                        new_callable=PropertyMock,
                    ) as mock_sd:
                        mock_sd.return_value = MagicMock(
                            period_count=1,
                            cached_signed_orders={},
                            mech_tool="tool1",
                            mech_tool_key="tool1",
                            is_policy_set=False,
                        )
                        with patch.object(
                            type(behaviour),
                            "get_active_sampled_bet",
                        ) as mock_gasb:
                            mock_gasb.return_value = mock_bet

                            behaviour.usdc_to_native = lambda x: x / 10**6  # type: ignore[method-assign]
                            behaviour.finish_behaviour = lambda payload: (  # type: ignore[method-assign]
                                payloads_sent.append(payload) or (yield)  # type: ignore[func-returns-value]
                            )
                            # type: ignore[func-returns-value]
                            gen = behaviour.async_act()
                            try:
                                while True:
                                    next(gen)
                            except StopIteration:
                                pass

        assert len(payloads_sent) == 1
        assert payloads_sent[0].event == Event.BET_PLACEMENT_DONE.value
        # utilized_tools should be None since condition_id is None
        assert payloads_sent[0].utilized_tools is None

    @pytest.mark.parametrize("market_version", ["v1", "v2"])
    def test_async_act_with_cached_signed_order(self, market_version: str) -> None:
        """When cached signed order exists, should include it in request params, with the bet's market version."""
        behaviour = _make_behaviour()
        behaviour.token_balance = 1000

        payloads_sent = []

        def mock_wait(condition) -> None:  # type: ignore[no-untyped-def, misc]
            """Mock wait for condition."""
            yield  # type: ignore[no-untyped-def]

        behaviour.wait_for_condition_with_sleep = mock_wait  # type: ignore[method-assign]
        behaviour.check_balance = lambda: _return_gen(True)  # type: ignore[method-assign]
        behaviour._store_utilized_tools = MagicMock()  # type: ignore[method-assign]
        behaviour.update_bet_transaction_information = MagicMock()  # type: ignore[method-assign]

        mock_bet = MagicMock()
        mock_bet.get_outcome.return_value = "Yes"
        mock_bet.outcome_token_ids = {"Yes": "token123"}
        mock_bet.condition_id = "0xcond123"
        mock_bet.id = "bet1"
        mock_bet.market_version = market_version

        response = {
            "success": True,
            "orderID": "order1",
            "transactionsHashes": ["0xhash"],
            "signed_order_json": None,
            "error": None,
            "status": "matched",
        }

        request_payloads = []

        def mock_send(payload) -> None:  # type: ignore[no-untyped-def, misc]
            """Mock send polymarket connection request."""
            request_payloads.append(payload)  # type: ignore[no-untyped-def]
            yield
            return response

        behaviour.send_polymarket_connection_request = mock_send  # type: ignore[method-assign]

        cache_key = "v2_1_bet1_token123"
        cached_orders = {cache_key: '{"cached": "order"}'}

        with patch.object(
            type(behaviour), "sampled_bet", new_callable=PropertyMock
        ) as mock_sb:
            mock_sb.return_value = mock_bet
            with patch.object(
                type(behaviour), "outcome_index", new_callable=PropertyMock
            ) as mock_oi:
                mock_oi.return_value = 0
                with patch.object(
                    type(behaviour), "investment_amount", new_callable=PropertyMock
                ) as mock_inv:
                    mock_inv.return_value = 100
                    with patch.object(
                        type(behaviour),
                        "synchronized_data",
                        new_callable=PropertyMock,
                    ) as mock_sd:
                        mock_sd.return_value = MagicMock(
                            period_count=1,
                            cached_signed_orders=cached_orders,
                            mech_tool="tool1",
                            mech_tool_key="tool1",
                            is_policy_set=False,
                        )
                        with patch.object(
                            type(behaviour),
                            "get_active_sampled_bet",
                        ) as mock_gasb:
                            mock_gasb.return_value = mock_bet

                            behaviour.usdc_to_native = lambda x: x / 10**6  # type: ignore[method-assign]
                            behaviour.finish_behaviour = lambda payload: (  # type: ignore[method-assign]
                                payloads_sent.append(payload) or (yield)  # type: ignore[func-returns-value]
                            )
                            # type: ignore[func-returns-value]
                            gen = behaviour.async_act()
                            try:
                                while True:
                                    next(gen)
                            except StopIteration:
                                pass

        assert len(payloads_sent) == 1
        assert payloads_sent[0].event == Event.BET_PLACEMENT_DONE.value
        assert request_payloads[0]["params"].get("market_version") == market_version

    def test_async_act_fallback_event_none_with_signed_order(self) -> None:
        """Exercise fallback when event is None and signed_order_json is present."""
        behaviour = _make_behaviour()
        behaviour.token_balance = 1000

        payloads_sent = []

        def mock_wait(condition) -> None:  # type: ignore[no-untyped-def, misc]
            """Mock wait for condition."""
            yield  # type: ignore[no-untyped-def]

        behaviour.wait_for_condition_with_sleep = mock_wait  # type: ignore[method-assign]
        behaviour.check_balance = lambda: _return_gen(True)  # type: ignore[method-assign]
        behaviour._store_utilized_tools = MagicMock()  # type: ignore[method-assign]

        mock_bet = MagicMock()
        mock_bet.get_outcome.return_value = "Yes"
        mock_bet.outcome_token_ids = {"Yes": "token123"}
        mock_bet.id = "bet1"

        # Create a response where we can control the flow
        # We'll patch Event to make the first few comparisons fail
        # so that event stays None, triggering the fallback path
        response = {
            "success": False,
            "orderID": None,  # type: ignore[var-annotated]
            "transactionsHashes": [],
            "signed_order_json": '{"order": "cached"}',
            "error": None,
            "status": "unknown",
        }

        behaviour.send_polymarket_connection_request = lambda payload: _return_gen(  # type: ignore[method-assign]
            response
        )

        with patch.object(
            type(behaviour), "sampled_bet", new_callable=PropertyMock
        ) as mock_sb:
            mock_sb.return_value = mock_bet
            with patch.object(
                type(behaviour), "outcome_index", new_callable=PropertyMock
            ) as mock_oi:
                mock_oi.return_value = 0
                with patch.object(
                    type(behaviour), "investment_amount", new_callable=PropertyMock
                ) as mock_inv:
                    mock_inv.return_value = 100
                    with patch.object(
                        type(behaviour),
                        "synchronized_data",
                        new_callable=PropertyMock,
                    ) as mock_sd:
                        mock_sd.return_value = MagicMock(
                            period_count=1,
                            cached_signed_orders={},
                        )

                        behaviour.usdc_to_native = lambda x: x / 10**6  # type: ignore[method-assign]

                        # Patch the str() of response to avoid "No orderbook" match
                        # and also ensure error_msg is None (no duplicate error)
                        # and success is False, tx_hashes is empty
                        # In this case: not no_orderbook, not duplicate, not success
                        # -> goes to else branch -> event = BET_PLACEMENT_FAILED
                        # This already covers lines 160-164, which we need

                        behaviour.finish_behaviour = lambda payload: (  # type: ignore[method-assign]
                            payloads_sent.append(payload) or (yield)  # type: ignore[func-returns-value]
                        )
                        # type: ignore[func-returns-value]
                        gen = behaviour.async_act()
                        try:
                            while True:
                                next(gen)
                        except StopIteration:
                            pass

        assert len(payloads_sent) == 1
        # Event is BET_PLACEMENT_FAILED since success is False
        assert payloads_sent[0].event == Event.BET_PLACEMENT_FAILED.value
        # The signed_order_json should be cached
        cached = json.loads(payloads_sent[0].cached_signed_orders)
        assert "v2_1_bet1_token123" in cached

    def test_finish_behaviour_stores_tools(self) -> None:
        """finish_behaviour should call _store_utilized_tools before super."""
        behaviour = _make_behaviour()
        behaviour._store_utilized_tools = MagicMock()  # type: ignore[method-assign]

        payloads_sent = []
        behaviour.send_a2a_transaction = lambda payload: (  # type: ignore[method-assign]
            payloads_sent.append(payload) or (yield)  # type: ignore[func-returns-value]
        )
        behaviour.wait_until_round_end = lambda: (yield)  # type: ignore[func-returns-value, method-assign]
        behaviour.set_done = MagicMock()  # type: ignore[method-assign]

        payload = PolymarketBetPlacementPayload(
            "test_agent", None, None, False, event="done"
        )

        gen = behaviour.finish_behaviour(payload)
        try:
            while True:
                next(gen)
        except StopIteration:
            pass

        behaviour._store_utilized_tools.assert_called_once()

    def test_posted_fok_kill_skips_the_market_without_recording(self) -> None:
        """A FOK order the CLOB killed is skipped with the not-filled reason, not cached."""
        behaviour, payload, _ = _run_placement(
            {
                "error": "order couldn't be fully filled. FOK orders are fully filled or killed.",
                "posted": True,
                "fok_killed": True,
            },
            cached_orders={"v2_1_bet1_tok": '{"clob_version": "v2"}'},
        )

        assert payload.event == Event.BET_PLACEMENT_IMPOSSIBLE.value
        assert json.loads(payload.cached_signed_orders) == {}
        behaviour.update_bet_transaction_information.assert_not_called()
        behaviour._record_market_skipped.assert_called_once()
        assert behaviour._record_market_skipped.call_args[0][1] == SKIP_ORDER_NOT_FILLED

    def test_duplicated_and_matched_records_the_trade_once(self) -> None:
        """A "Duplicated" order the lookup reports matched is placed and recorded once."""
        behaviour, payload, looked_up = _run_placement(
            {"error": "order 0xf51b is invalid. Duplicated.", "posted": True},
            order_lookups=[{"status": "ORDER_STATUS_MATCHED"}],
            cached_orders={"v2_1_bet1_tok": '{"clob_version": "v2"}'},
        )

        assert payload.event == Event.BET_PLACEMENT_DONE.value
        assert json.loads(payload.cached_signed_orders) == {}
        assert looked_up == ["0xf51b"]
        behaviour.update_bet_transaction_information.assert_called_once_with()
        behaviour._record_market_skipped.assert_not_called()

    def test_duplicated_and_never_confirmed_is_skipped_unrecorded(self) -> None:
        """An order still live when the backoffs run out is not recorded."""
        behaviour, payload, looked_up = _run_placement(
            {"error": "order 0xf51b is invalid. Duplicated.", "posted": True},
            order_lookups=[{"status": "ORDER_STATUS_LIVE"}]
            * len(ORDER_CONFIRM_BACKOFFS_S),
        )

        assert payload.event == Event.BET_PLACEMENT_IMPOSSIBLE.value
        assert len(looked_up) == len(ORDER_CONFIRM_BACKOFFS_S)
        assert sum(ORDER_CONFIRM_BACKOFFS_S) <= 60
        behaviour.update_bet_transaction_information.assert_not_called()
        assert behaviour._record_market_skipped.call_args[0][1] == SKIP_ORDER_NOT_FILLED
        errors = [c.args[0] for c in behaviour.context.logger.error.call_args_list]
        assert any("0xf51b" in e and "may still match" in e for e in errors)

    def test_retryable_answer_keeps_the_signed_order_for_a_resend(self) -> None:
        """No reply, a 5xx or a 429 retries the round with the same signed order."""
        behaviour, payload, _ = _run_placement(
            {
                "error": "Request exception!",
                "posted": True,
                "retryable": True,
                "signed_order_json": '{"clob_version": "v2"}',
            }
        )

        assert payload.event == Event.BET_PLACEMENT_FAILED.value
        assert json.loads(payload.cached_signed_orders) == {
            "v2_1_bet1_tok": '{"clob_version": "v2"}'
        }
        behaviour.update_bet_transaction_information.assert_not_called()
        behaviour._record_market_skipped.assert_not_called()

    def test_error_before_the_post_retries_without_skipping(self) -> None:
        """An error that never reached the CLOB as an order never blacklists the market."""
        behaviour, payload, looked_up = _run_placement(
            {"error": "tick size lookup failed: order is invalid. Duplicated."}
        )

        assert payload.event == Event.BET_PLACEMENT_FAILED.value
        assert json.loads(payload.cached_signed_orders) == {}
        assert looked_up == []
        behaviour.update_bet_transaction_information.assert_not_called()
        behaviour._record_market_skipped.assert_not_called()

    def test_other_posted_rejection_skips_with_the_impossible_reason(self) -> None:
        """A 4xx answer that is not a kill keeps the existing can't-be-placed reason."""
        behaviour, payload, _ = _run_placement(
            {"error": "not enough balance / allowance", "posted": True}
        )

        assert payload.event == Event.BET_PLACEMENT_IMPOSSIBLE.value
        behaviour.update_bet_transaction_information.assert_not_called()
        assert behaviour._record_market_skipped.call_args[0][1] == SKIP_ORDER_IMPOSSIBLE

    def test_duplicated_and_canceled_stops_looking_and_skips(self) -> None:
        """A terminal status other than matched ends the lookup without recording."""
        behaviour, payload, looked_up = _run_placement(
            {"error": "order 0xf51b is invalid. Duplicated.", "posted": True},
            order_lookups=[{"status": "ORDER_STATUS_CANCELED"}],
        )

        assert payload.event == Event.BET_PLACEMENT_IMPOSSIBLE.value
        assert looked_up == ["0xf51b"]
        behaviour.update_bet_transaction_information.assert_not_called()
        assert behaviour._record_market_skipped.call_args[0][1] == SKIP_ORDER_NOT_FILLED

    def test_duplicated_without_an_order_id_is_skipped_unrecorded(self) -> None:
        """Without an order id to look up, the duplicate cannot be confirmed."""
        behaviour, payload, looked_up = _run_placement(
            {"error": "order is invalid. Duplicated.", "posted": True}
        )

        assert payload.event == Event.BET_PLACEMENT_IMPOSSIBLE.value
        assert looked_up == []
        behaviour.update_bet_transaction_information.assert_not_called()
        assert behaviour._record_market_skipped.call_args[0][1] == SKIP_ORDER_NOT_FILLED

    def test_duplicated_with_the_lookup_unreachable_logs_a_possible_match(self) -> None:
        """An unreachable lookup records nothing and says the order may have matched."""
        behaviour, payload, looked_up = _run_placement(
            {"error": "order 0xf51b is invalid. Duplicated.", "posted": True},
            order_lookups=[{"error": "connection reset"}]
            * len(ORDER_CONFIRM_BACKOFFS_S),
        )

        assert payload.event == Event.BET_PLACEMENT_IMPOSSIBLE.value
        assert len(looked_up) == len(ORDER_CONFIRM_BACKOFFS_S)
        behaviour.update_bet_transaction_information.assert_not_called()
        errors = [c.args[0] for c in behaviour.context.logger.error.call_args_list]
        assert any("0xf51b" in e and "may have matched" in e for e in errors)

    def test_delayed_post_is_recorded_only_once_confirmed_matched(self) -> None:
        """A delayed answer is a placed bet only after the lookup says it matched."""
        behaviour, payload, looked_up = _run_placement(
            {"success": True, "status": "delayed", "orderID": "0xd31a"},
            order_lookups=[{"status": "ORDER_STATUS_MATCHED"}],
        )

        assert payload.event == Event.BET_PLACEMENT_DONE.value
        assert looked_up == ["0xd31a"]
        behaviour.update_bet_transaction_information.assert_called_once_with()

    def test_delayed_post_the_clob_then_kills_is_not_recorded(self) -> None:
        """A delayed FOK the CLOB kills afterwards is skipped, not counted as held."""
        behaviour, payload, _ = _run_placement(
            {"success": True, "status": "delayed", "orderID": "0xd31a"},
            order_lookups=[{"status": "ORDER_STATUS_CANCELED"}],
        )

        assert payload.event == Event.BET_PLACEMENT_IMPOSSIBLE.value
        behaviour.update_bet_transaction_information.assert_not_called()
        assert behaviour._record_market_skipped.call_args[0][1] == SKIP_ORDER_NOT_FILLED

    def test_delayed_post_still_live_after_the_backoffs_is_not_recorded(
        self,
    ) -> None:
        """A delayed order the lookups never see reach a terminal status is skipped."""
        behaviour, payload, looked_up = _run_placement(
            {"success": True, "status": "delayed", "orderID": "0xd31a"},
            order_lookups=[{"status": "ORDER_STATUS_LIVE"}]
            * len(ORDER_CONFIRM_BACKOFFS_S),
        )

        assert payload.event == Event.BET_PLACEMENT_IMPOSSIBLE.value
        assert looked_up == ["0xd31a"] * len(ORDER_CONFIRM_BACKOFFS_S)
        behaviour.update_bet_transaction_information.assert_not_called()
        assert behaviour._record_market_skipped.call_args[0][1] == SKIP_ORDER_NOT_FILLED

    def test_posted_403_is_a_definite_rejection_and_drops_the_cache(self) -> None:
        """A 403/451 answer follows D11: the market is skipped, the cache dropped."""
        behaviour, payload, _ = _run_placement(
            {"error": "Forbidden", "posted": True},
            cached_orders={"v2_1_bet1_tok": '{"clob_version": "v2"}'},
        )

        assert payload.event == Event.BET_PLACEMENT_IMPOSSIBLE.value
        assert json.loads(payload.cached_signed_orders) == {}
        behaviour.update_bet_transaction_information.assert_not_called()
        assert behaviour._record_market_skipped.call_args[0][1] == SKIP_ORDER_IMPOSSIBLE

    def test_delayed_post_without_an_order_id_is_resent_not_recorded(self) -> None:
        """With no order id to confirm, the same signed order is kept for a resend."""
        behaviour, payload, looked_up = _run_placement(
            {
                "success": True,
                "status": "delayed",
                "signed_order_json": '{"clob_version": "v2"}',
            }
        )

        assert payload.event == Event.BET_PLACEMENT_FAILED.value
        assert looked_up == []
        assert json.loads(payload.cached_signed_orders) == {
            "v2_1_bet1_tok": '{"clob_version": "v2"}'
        }
        behaviour.update_bet_transaction_information.assert_not_called()
        behaviour._record_market_skipped.assert_not_called()

    def test_post_with_settlement_hashes_is_recorded_without_a_lookup(self) -> None:
        """Settlement hashes prove the match, whatever the status says."""
        behaviour, payload, looked_up = _run_placement(
            {
                "success": True,
                "status": "delayed",
                "orderID": "0xd31a",
                "transactionsHashes": ["0xtx"],
            }
        )

        assert payload.event == Event.BET_PLACEMENT_DONE.value
        assert looked_up == []
        behaviour.update_bet_transaction_information.assert_called_once_with()

    def test_unmatched_success_is_confirmed_before_recording(self) -> None:
        """An accepted but unmatched answer goes through the order lookup."""
        behaviour, payload, looked_up = _run_placement(
            {"success": True, "status": "unmatched", "orderID": "0xa11e"},
            order_lookups=[{"status": "ORDER_STATUS_CANCELED"}],
        )

        assert payload.event == Event.BET_PLACEMENT_IMPOSSIBLE.value
        assert looked_up == ["0xa11e"]
        behaviour.update_bet_transaction_information.assert_not_called()

    def test_matched_post_without_hashes_is_recorded_without_a_lookup(self) -> None:
        """A "matched" answer is placed even before its settlement hashes resolve."""
        behaviour, payload, looked_up = _run_placement(
            {"success": True, "status": "matched", "orderID": "0xm1"}
        )

        assert payload.event == Event.BET_PLACEMENT_DONE.value
        assert looked_up == []
        behaviour.update_bet_transaction_information.assert_called_once_with()


# ---------------------------------------------------------------------------
# Paper mode
# ---------------------------------------------------------------------------

PAPER_SIZE = 100_000_000
QUOTE = {"price": 0.6, "fee_usd": 1.2345671}
# Listed worst first, as the CLOB lists asks.
BOOK = {
    "asks": [
        {"price": "0.60", "size": "200"},
        {"price": "0.55", "size": "100"},
        {"price": "0.50", "size": "60"},
    ]
}
SHORT_BOOK = {
    "asks": [{"price": "0.50", "size": "60"}, {"price": "0.55", "size": "100"}]
}


def _run_paper(  # type: ignore[no-untyped-def]
    store_path,
    quote=QUOTE,
    book=BOOK,
    budget_left=10_000_000_000,
    size=PAPER_SIZE,
    paper_trading=True,
    tool="tool-a",
    period=1,
    policy=None,
    condition_id="0xc1",
    state=None,
    bet_id="bet1",
    token="tok",
    real_skip=False,
):
    """Run one placement in paper mode against a mocked CLOB.

    :param store_path: where the paper store lives.
    :param quote: the connection's answer to ``QUOTE_BUY``.
    :param book: the order book ``_fetch_orderbook`` returns.
    :param budget_left: the paper budget left, as ``check_balance`` set it.
    :param size: the bet, in pUSD base units.
    :param paper_trading: the flag.
    :param tool: the mech tool key in the synced data.
    :param period: the period the placement runs in.
    :param policy: the synced tool policy, when one is set.
    :param condition_id: the sampled bet's condition id.
    :param state: the shared state, kept across runs of the same agent.
    :param bet_id: the sampled bet's id.
    :param token: the outcome token id.
    :param real_skip: whether a skip is written as in production instead of mocked.
    :return: the behaviour, the payload sent and the requests made.
    """
    behaviour = _make_behaviour()
    behaviour.context.state = state or MagicMock(
        last_paper_trade_key=None, paper_strategy_call=None
    )
    behaviour.token_balance = budget_left
    behaviour.context.params.paper_trading = paper_trading
    behaviour.context.params.store_path = store_path
    behaviour.wait_for_condition_with_sleep = lambda condition: _noop_gen()  # type: ignore[method-assign]
    behaviour._store_utilized_tools = MagicMock()  # type: ignore[method-assign]
    if not real_skip:
        behaviour._record_market_skipped = MagicMock()  # type: ignore[method-assign]
    behaviour.update_bet_transaction_information = MagicMock()  # type: ignore[method-assign]
    behaviour._store_policy = MagicMock()  # type: ignore[method-assign]
    requests = []

    def _srr(request_type, params):  # type: ignore[no-untyped-def]
        requests.append(request_type.value)
        behaviour.quote_params = params
        return _return_gen(quote)

    def _place(payload):  # type: ignore[no-untyped-def]
        requests.append(payload["request_type"])
        return _return_gen({"status": "matched"})

    behaviour._send_polymarket_request = _srr  # type: ignore[method-assign]
    behaviour.send_polymarket_connection_request = _place  # type: ignore[method-assign]
    behaviour._fetch_orderbook = lambda token_id: _return_gen((book, True))  # type: ignore[method-assign]
    behaviour._resolve_deposit_wallet = MagicMock(return_value=None)  # type: ignore[method-assign]
    sent = []
    behaviour.finish_behaviour = lambda payload: (  # type: ignore[method-assign]
        sent.append(payload) or (yield)  # type: ignore[func-returns-value]
    )
    bet = Bet(
        id=bet_id,
        market="polymarket",
        title="Will it rain?",
        collateralToken="0xtoken",
        creator="0xcreator",
        fee=0,
        openingTimestamp=1,
        outcomeSlotCount=2,
        outcomeTokenAmounts=[10, 20],
        outcomeTokenMarginalPrices=[0.4, 0.6],
        outcomes=["Yes", "No"],
        scaledLiquidityMeasure=5.0,
        condition_id=condition_id,
        outcome_token_ids={"Yes": token},
    )
    cls = type(behaviour)
    with (
        patch.object(cls, "sampled_bet", new_callable=PropertyMock, return_value=bet),
        patch.object(cls, "outcome_index", new_callable=PropertyMock, return_value=0),
        patch.object(
            cls, "investment_amount", new_callable=PropertyMock, return_value=size
        ),
        patch.object(
            cls, "synced_timestamp", new_callable=PropertyMock, return_value=1_700
        ),
        patch.object(
            cls,
            "synchronized_data",
            new_callable=PropertyMock,
            return_value=MagicMock(
                period_count=period,
                cached_signed_orders={},
                mech_tool_key=tool,
                mech_tool="prediction-online",
                mech_responses=[],
                mechs_info=[],
                is_mech_price_set=False,
                is_policy_set=policy is not None,
                policy=policy,
            ),
        ),
        patch.object(cls, "get_active_sampled_bet", return_value=bet),
        patch(
            "packages.valory.skills.decision_maker_abci.behaviours.base.record_event"
        ),
    ):
        for _ in behaviour.async_act():
            pass
    return behaviour, sent[0], requests


def _stored(store_path):  # type: ignore[no-untyped-def]
    """The paper trades stored, or ``None`` when the store was never written."""
    file_path = store_path / PAPER_TRADES_FILE
    if not file_path.exists():
        return None
    predictions = json.loads(file_path.read_text())["predictions"]
    return [record["trade"] for record in predictions if record["trade"] is not None]


class TestPolymarketBetPlacementPaper:
    """Tests for the paper branch of the order step."""

    def test_bet_placement_paper_records_trade(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """The trade is stored with every field, never sent, and ends in MOCK_TX."""
        behaviour, payload, requests = _run_paper(tmp_path)

        assert payload.event == Event.MOCK_TX.value
        assert requests == ["quote_buy"]
        assert behaviour.quote_params == {"token_id": "tok", "amount": 100.0}
        assert _stored(tmp_path) == [
            {
                "token_id": "tok",
                "outcome_index": 0,
                "side": "Yes",
                "size": PAPER_SIZE,
                "fee": 1_234_568,
                "price": pytest.approx(100 / 185),
                "best_ask": 0.5,
                "fills": [
                    {"price": 0.5, "shares": 60.0},
                    {"price": 0.55, "shares": 100.0},
                    {"price": 0.6, "shares": pytest.approx(25.0)},
                ],
            }
        ]
        (record,) = json.loads((tmp_path / PAPER_TRADES_FILE).read_text())[
            "predictions"
        ]
        assert record["market"]["id"] == "bet1"
        assert record["market"]["condition_id"] == "0xc1"
        assert record["request"]["tool"] == "prediction-online"
        assert (record["timestamp"], record["reason"]) == (1_700, None)
        behaviour.update_bet_transaction_information.assert_called_once_with(
            record_ledger=False
        )
        assert behaviour._utilized_tools == {}
        assert payload.utilized_tools is None
        assert payload.policy is None
        assert payload.cached_signed_orders is None

    @pytest.mark.parametrize(
        "case",
        [
            {"quote": {"price": None, "fee_usd": None}},
            {"budget_left": PAPER_SIZE},
            {"size": 999_999},
            {"condition_id": None},
            {"book": SHORT_BOOK},
        ],
    )
    def test_bet_placement_paper_skip_posts_market_skipped(  # type: ignore[no-untyped-def]
        self, tmp_path, case
    ) -> None:
        """Every paper skip tells the feed, as the live path does."""
        behaviour, payload, _ = _run_paper(tmp_path, **case)

        assert payload.event == Event.BET_PLACEMENT_IMPOSSIBLE.value
        behaviour._record_market_skipped.assert_called_once()
        skipped_bet, reason = behaviour._record_market_skipped.call_args[0]
        assert skipped_bet.id == "bet1"
        assert reason == SKIP_ORDER_IMPOSSIBLE

    def test_bet_placement_paper_skip_stores_the_prediction(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """An unpriceable paper bet stores its prediction once, with the reason and the strategy call."""
        strategy = PaperStrategyCall(3, {"bankroll": 5}, {"bet_amount": PAPER_SIZE})
        state = MagicMock(
            last_paper_trade_key=None,
            last_paper_prediction_key=None,
            paper_strategy_call=strategy,
        )

        _, payload, _ = _run_paper(
            tmp_path,
            quote={"price": None, "fee_usd": None},
            period=3,
            state=state,
            real_skip=True,
        )

        assert payload.event == Event.BET_PLACEMENT_IMPOSSIBLE.value
        (record,) = json.loads((tmp_path / PAPER_TRADES_FILE).read_text())[
            "predictions"
        ]
        assert (record["trade"], record["reason"]) == (None, SKIP_ORDER_IMPOSSIBLE)
        assert record["market"]["id"] == "bet1"
        assert record["strategy_input"] == {"bankroll": 5}
        assert record["strategy_output"] == {"bet_amount": PAPER_SIZE}

    def test_bet_placement_paper_failed_write_is_not_a_skip(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """A trade whose record cannot be written posts no skip: no feed card, no skip record."""
        state = MagicMock(
            last_paper_trade_key=None,
            last_paper_prediction_key=None,
            paper_strategy_call=None,
        )
        failing = MagicMock(side_effect=ValueError("rejected"))

        with patch(
            "packages.valory.skills.decision_maker_abci.behaviours.base.record_paper_prediction",
            failing,
        ):
            behaviour, payload, _ = _run_paper(tmp_path, state=state)

        assert payload.event == Event.BET_PLACEMENT_IMPOSSIBLE.value
        failing.assert_called_once()
        assert failing.call_args[0][1]["trade"] is not None
        behaviour._record_market_skipped.assert_not_called()
        behaviour.context.logger.error.assert_called_once()

    def test_bet_placement_paper_trade_posts_no_market_skipped(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """A recorded paper trade, or a re-entered round, posts no skip."""
        state = MagicMock(last_paper_trade_key=None)
        recorded, _, _ = _run_paper(tmp_path, state=state)
        reentered, _, _ = _run_paper(tmp_path, state=state)

        recorded._record_market_skipped.assert_not_called()
        reentered._record_market_skipped.assert_not_called()

    @pytest.mark.parametrize(
        "quote, reason, outage",
        [
            (None, SKIP_ORDERBOOK_UNAVAILABLE, True),
            ({"price": None, "fee_usd": None}, SKIP_ORDER_IMPOSSIBLE, False),
            ({"price": 0.4, "fee_usd": None}, SKIP_ORDER_IMPOSSIBLE, False),
        ],
    )
    def test_bet_placement_paper_unpriceable_skips(self, tmp_path, quote, reason, outage) -> None:  # type: ignore[no-untyped-def]
        """A size the book cannot price is skipped, a failed quote as an outage: nothing stored or charged."""
        state = MagicMock(last_paper_trade_key=None, orderbook_fetch_failed=False)
        behaviour, payload, _ = _run_paper(tmp_path, quote=quote, state=state)

        assert payload.event == Event.BET_PLACEMENT_IMPOSSIBLE.value
        assert _stored(tmp_path) is None
        behaviour.update_bet_transaction_information.assert_not_called()
        assert behaviour._record_market_skipped.call_args[0][1] == reason
        assert state.orderbook_fetch_failed is outage

    def test_bet_placement_paper_budget_below_the_bet_is_insufficient_balance(  # type: ignore[no-untyped-def]
        self, tmp_path
    ) -> None:
        """Budget left under the bet, with nothing recorded yet, takes the live path's balance check."""
        behaviour, payload, requests = _run_paper(tmp_path, budget_left=PAPER_SIZE - 1)

        assert payload.event == Event.INSUFFICIENT_BALANCE.value
        assert requests == []
        assert _stored(tmp_path) is None
        behaviour._record_market_skipped.assert_not_called()

    @pytest.mark.parametrize(
        "book",
        [
            {"asks": []},
            {"bids": []},
            SHORT_BOOK,
            {"asks": [{"price": "0", "size": "1000"}, {"price": "0.5", "size": "0"}]},
        ],
    )
    def test_bet_placement_paper_book_cannot_fill_skips(self, tmp_path, book) -> None:  # type: ignore[no-untyped-def]
        """A readable book whose asks cannot cover the size gives no trade, and no outage."""
        state = MagicMock(last_paper_trade_key=None, orderbook_fetch_failed=False)
        behaviour, payload, _ = _run_paper(tmp_path, book=book, state=state)

        assert payload.event == Event.BET_PLACEMENT_IMPOSSIBLE.value
        assert _stored(tmp_path) is None
        behaviour.update_bet_transaction_information.assert_not_called()
        _, reason = behaviour._record_market_skipped.call_args[0]
        assert reason == SKIP_ORDER_IMPOSSIBLE
        assert state.orderbook_fetch_failed is False

    def test_bet_placement_paper_unreadable_book_skips_as_unavailable(  # type: ignore[no-untyped-def]
        self, tmp_path
    ) -> None:
        """A book that cannot be read is skipped as an outage, which keeps the market out of the cooldown."""
        state = MagicMock(last_paper_trade_key=None, orderbook_fetch_failed=False)
        behaviour, payload, _ = _run_paper(tmp_path, book=None, state=state)

        assert payload.event == Event.BET_PLACEMENT_IMPOSSIBLE.value
        assert _stored(tmp_path) is None
        _, reason = behaviour._record_market_skipped.call_args[0]
        assert reason == SKIP_ORDERBOOK_UNAVAILABLE
        assert state.orderbook_fetch_failed is True

    def test_bet_placement_paper_unpriced_quote_with_unreadable_book_is_an_outage(  # type: ignore[no-untyped-def]
        self, tmp_path
    ) -> None:
        """A quote left unpriced by a failed book read is an outage, not a market the order cannot be placed on."""
        state = MagicMock(last_paper_trade_key=None, orderbook_fetch_failed=False)
        behaviour, payload, _ = _run_paper(
            tmp_path, quote={"price": None, "fee_usd": None}, book=None, state=state
        )

        assert payload.event == Event.BET_PLACEMENT_IMPOSSIBLE.value
        assert _stored(tmp_path) is None
        _, reason = behaviour._record_market_skipped.call_args[0]
        assert reason == SKIP_ORDERBOOK_UNAVAILABLE
        assert state.orderbook_fetch_failed is True

    @pytest.mark.parametrize(
        "book, fills",
        [
            (
                {
                    "asks": [
                        {"price": "0.5", "size": "0"},
                        {"price": "0", "size": "50"},
                        {"price": "0.5", "size": "200"},
                    ]
                },
                [{"price": 0.5, "shares": 200.0}],
            ),
            (
                {
                    "asks": [
                        {"price": "0.5", "size": "122"},
                        {"price": "0.49", "size": "60"},
                        {"price": "0.16", "size": "60"},
                    ]
                },
                [
                    {"price": 0.16, "shares": 60.0},
                    {"price": 0.49, "shares": 60.0},
                    {"price": 0.5, "shares": pytest.approx(122.0)},
                ],
            ),
        ],
        ids=["empty_levels_skipped", "book_exactly_as_deep_as_the_size"],
    )
    def test_bet_placement_paper_fills_only_levels_with_shares(  # type: ignore[no-untyped-def]
        self, tmp_path, book, fills
    ) -> None:
        """Empty levels are not walked, and a book exactly as deep as the size fills it."""
        _, payload, _ = _run_paper(tmp_path, book=book)

        assert payload.event == Event.MOCK_TX.value
        assert _stored(tmp_path)[0]["fills"] == fills

    def test_bet_placement_paper_book_exactly_filled_at_one_level(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """A size the best ask covers exactly fills at that price, one level."""
        book = {
            "asks": [{"price": "0.8", "size": "1"}, {"price": "0.5", "size": "200"}]
        }

        _run_paper(tmp_path, book=book)

        (trade,) = _stored(tmp_path)
        assert (trade["price"], trade["fills"]) == (
            0.5,
            [{"price": 0.5, "shares": 200.0}],
        )

    def test_bet_placement_paper_write_failure_not_placed(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """An unwritable store leaves the trade unplaced and the market unmarked."""
        behaviour, payload, _ = _run_paper(tmp_path / "missing")

        assert payload.event == Event.BET_PLACEMENT_IMPOSSIBLE.value
        behaviour.update_bet_transaction_information.assert_not_called()
        behaviour.context.logger.error.assert_called_once()

    def test_bet_placement_paper_malformed_store_not_overwritten(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """A store that cannot be read is left as it is and nothing is charged."""
        (tmp_path / PAPER_TRADES_FILE).write_text("{")

        behaviour, payload, _ = _run_paper(tmp_path)

        assert payload.event == Event.BET_PLACEMENT_IMPOSSIBLE.value
        assert (tmp_path / PAPER_TRADES_FILE).read_text() == "{"
        behaviour.update_bet_transaction_information.assert_not_called()

    def test_bet_placement_paper_over_budget_skips(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """Size plus fee over the budget left is skipped, never shrunk."""
        _, payload, _ = _run_paper(tmp_path, budget_left=PAPER_SIZE + 1_234_567)

        assert payload.event == Event.BET_PLACEMENT_IMPOSSIBLE.value
        assert _stored(tmp_path) is None

    def test_bet_placement_paper_budget_exactly_covers(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """Size plus fee equal to the budget left is recorded."""
        _, payload, _ = _run_paper(tmp_path, budget_left=PAPER_SIZE + 1_234_568)

        assert payload.event == Event.MOCK_TX.value

    def test_bet_placement_paper_under_clob_minimum_skips(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """A trade under the CLOB's marketable minimum is skipped before any quote."""
        _, payload, requests = _run_paper(tmp_path, size=999_999)

        assert payload.event == Event.BET_PLACEMENT_IMPOSSIBLE.value
        assert requests == []
        assert _stored(tmp_path) is None

    def test_bet_placement_paper_reentered_round_records_once(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """A round re-entered after its trade was recorded neither records nor charges it again."""
        state = MagicMock(last_paper_trade_key=None)
        _run_paper(tmp_path, state=state)

        behaviour, payload, requests = _run_paper(tmp_path, state=state)

        assert payload.event == Event.MOCK_TX.value
        assert requests == []
        assert len(_stored(tmp_path)) == 1
        behaviour.update_bet_transaction_information.assert_not_called()

    @pytest.mark.parametrize(
        "second_run",
        [{"period": 2}, {"bet_id": "bet2"}],
    )
    def test_bet_placement_paper_other_placement_records(  # type: ignore[no-untyped-def]
        self, tmp_path, second_run
    ) -> None:
        """A later period or another market is a new prediction and trade."""
        state = MagicMock(last_paper_trade_key=None)
        _run_paper(tmp_path, state=state)

        _, payload, requests = _run_paper(tmp_path, state=state, **second_run)

        assert payload.event == Event.MOCK_TX.value
        assert requests == ["quote_buy"]
        assert len(_stored(tmp_path)) == 2

    def test_bet_placement_paper_other_outcome_same_prediction_not_recorded(  # type: ignore[no-untyped-def]
        self, tmp_path
    ) -> None:
        """Another outcome on the same market in the same period is the same prediction: not stored again."""
        state = MagicMock(last_paper_trade_key=None, last_paper_prediction_key=None)
        _run_paper(tmp_path, state=state)

        _, payload, _ = _run_paper(tmp_path, state=state, token="tok2")

        assert payload.event == Event.BET_PLACEMENT_IMPOSSIBLE.value
        assert len(_stored(tmp_path)) == 1

    def test_bet_placement_paper_reentry_after_budget_spent_is_mock_tx(  # type: ignore[no-untyped-def]
        self, tmp_path
    ) -> None:
        """A re-entered round still ends in MOCK_TX once its trade used the budget up."""
        state = MagicMock(last_paper_trade_key=None)
        _run_paper(tmp_path, state=state)

        behaviour, payload, requests = _run_paper(
            tmp_path, state=state, budget_left=PAPER_SIZE - 1
        )

        assert payload.event == Event.MOCK_TX.value
        assert requests == []
        assert len(_stored(tmp_path)) == 1
        behaviour._record_market_skipped.assert_not_called()

    def test_bet_placement_paper_same_period_after_restart_records(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """A restarted agent reusing a period number still records its new trade."""
        _run_paper(tmp_path)

        _, payload, _ = _run_paper(tmp_path)

        assert payload.event == Event.MOCK_TX.value
        assert len(_stored(tmp_path)) == 2

    def test_bet_placement_paper_failed_write_is_retried(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """A trade that could not be written is recorded when the round runs again."""
        state = MagicMock(last_paper_trade_key=None)
        _, failed, _ = _run_paper(tmp_path / "missing", state=state)

        _, retried, _ = _run_paper(tmp_path, state=state)

        assert failed.event == Event.BET_PLACEMENT_IMPOSSIBLE.value
        assert retried.event == Event.MOCK_TX.value
        assert len(_stored(tmp_path)) == 1

    def test_bet_placement_paper_without_condition_id_skips(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """A bet with no condition id is skipped before any quote."""
        _, payload, requests = _run_paper(tmp_path, condition_id=None)

        assert payload.event == Event.BET_PLACEMENT_IMPOSSIBLE.value
        assert requests == []
        assert _stored(tmp_path) is None

    def test_bet_placement_paper_leaves_policy_untouched(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """With a policy set, a paper trade neither counts the tool nor stores the policy."""
        policy = MagicMock()

        behaviour, payload, _ = _run_paper(tmp_path, policy=policy)

        assert payload.event == Event.MOCK_TX.value
        policy.tool_used.assert_not_called()
        behaviour._store_policy.assert_not_called()
        assert payload.policy is None

    def test_bet_placement_paper_at_clob_minimum_records(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """A trade of exactly the CLOB's marketable minimum is recorded."""
        _, payload, _ = _run_paper(tmp_path, size=1_000_000)

        assert payload.event == Event.MOCK_TX.value
        assert [trade["size"] for trade in _stored(tmp_path)] == [1_000_000]

    @pytest.mark.parametrize("flag", [False, MagicMock()])
    def test_paper_flag_off_takes_live_paths(self, tmp_path, flag) -> None:  # type: ignore[no-untyped-def]
        """With the flag off, or a MagicMock flag, the order is sent and nothing stored."""
        _, payload, requests = _run_paper(tmp_path, paper_trading=flag)

        assert requests == ["place_bet"]
        assert payload.event == Event.BET_PLACEMENT_DONE.value
        assert _stored(tmp_path) is None

    def test_paper_flag_off_leaves_store(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """Turning the flag off leaves the store as it is; turning it on continues it."""
        _run_paper(tmp_path)
        before = (tmp_path / PAPER_TRADES_FILE).read_text()

        _run_paper(tmp_path, paper_trading=False)
        assert (tmp_path / PAPER_TRADES_FILE).read_text() == before

        _run_paper(tmp_path)
        assert len(_stored(tmp_path)) == 2


class TestPolymarketBetPlacementLiveToolKey:
    """Tests for the live order step's tool bookkeeping."""

    def test_live_fill_without_a_tool_key_records_no_tool(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """A live fill with no mech tool key leaves utilized_tools as it was."""
        behaviour, payload, _ = _run_paper(tmp_path, paper_trading=False, tool=None)

        assert payload.event == Event.BET_PLACEMENT_DONE.value
        assert behaviour._utilized_tools == {}
        assert payload.utilized_tools is None


class TestPaperTradedMarketAfterRestart:
    """A paper-traded market is held like a placed bet, also after a restart."""

    NOW = 1_700_000_000

    def _market(self) -> Bet:
        """A Polymarket market open well beyond the safe voting range."""
        return Bet(
            id="bet1",
            market="polymarket",
            title="Will it rain?",
            collateralToken="",
            creator="0xcreator",
            fee=0,
            openingTimestamp=self.NOW + 5 * 86_400,
            outcomeSlotCount=2,
            outcomeTokenAmounts=[10, 20],
            outcomeTokenMarginalPrices=[0.4, 0.6],
            outcomes=["Yes", "No"],
            scaledLiquidityMeasure=5.0,
            condition_id="0xc1",
            queue_status=QueueStatus.TO_PROCESS,
        )

    def _book_paper_trade(self, store_path, bet: Bet) -> None:  # type: ignore[no-untyped-def]
        """Book ``bet`` as the paper path does, storing the bets under ``store_path``."""
        behaviour = _make_behaviour()
        behaviour.context.params.store_path = store_path
        behaviour.context.state.chatui_config.trading_strategy = "kelly_criterion"
        behaviour.bets = [bet]
        behaviour.multi_bets_filepath = store_path / MULTI_BETS_FILENAME
        bet.strategy_vote = 0
        cls = type(behaviour)
        with (
            patch.object(
                cls, "sampled_bet", new_callable=PropertyMock, return_value=bet
            ),
            patch.object(
                cls,
                "synced_timestamp",
                new_callable=PropertyMock,
                return_value=self.NOW,
            ),
            patch.object(
                cls,
                "synchronized_data",
                new_callable=PropertyMock,
                return_value=MagicMock(bet_amount=PAPER_SIZE),
            ),
        ):
            behaviour.update_bet_transaction_information(record_ledger=False)

    def _restarted_sampler(self, store_path):  # type: ignore[no-untyped-def]
        """A fresh sampling behaviour that read the bets back from ``store_path``."""
        sampler = object.__new__(SamplingBehaviour)
        sampler.should_rebet = False
        sampler.__dict__["_context"] = MagicMock()
        sampler.context.params = MagicMock(
            store_path=store_path,
            is_running_on_polymarket=True,
            use_multi_bets_mode=False,
            sample_bets_closing_days=60,
            opening_margin=100,
            safe_voting_range=100,
        )
        sampler.multi_bets_filepath = store_path / MULTI_BETS_FILENAME
        sampler.bets_filepath = store_path / "bets.json"
        sampler.read_bets()
        return sampler

    def test_paper_traded_market_is_not_sampled_again_after_a_restart(  # type: ignore[no-untyped-def]
        self, tmp_path
    ) -> None:
        """After the paper booking, the stored market holds the investment and is not processable."""
        self._book_paper_trade(tmp_path, self._market())

        sampler = self._restarted_sampler(tmp_path)
        (bet,) = sampler.bets
        cls = type(sampler)
        with (
            patch.object(
                cls, "kpi_is_met", new_callable=PropertyMock, return_value=False
            ),
            patch.object(
                cls,
                "review_bets_for_selling",
                new_callable=PropertyMock,
                return_value=False,
            ),
        ):
            processable = sampler.processable_bet(
                bet,
                now=self.NOW,
                multi_bets_active=sampler.params.use_multi_bets_mode,
            )
            unbooked = sampler.processable_bet(
                self._market(),
                now=self.NOW,
                multi_bets_active=sampler.params.use_multi_bets_mode,
            )

        assert (bet.id, bet.invested_amount, bet.n_bets) == ("bet1", PAPER_SIZE, 1)
        assert processable is False
        assert unbooked is True

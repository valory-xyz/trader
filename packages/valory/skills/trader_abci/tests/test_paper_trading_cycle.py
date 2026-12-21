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

"""A paper Polystrat records a trade every cycle and ends each cycle in the reset, never the sweep."""

from contextlib import ExitStack
from pathlib import Path
from typing import Any, Generator, List, Type, cast
from unittest.mock import MagicMock, PropertyMock, patch

from packages.valory.skills.abstract_round_abci.base import AbstractRound
from packages.valory.skills.agent_performance_summary_abci.paper_trades import (
    PaperBudget,
    read_paper_budget,
    read_paper_store,
)
from packages.valory.skills.chatui_abci.models import ChatuiConfig
from packages.valory.skills.check_stop_trading_abci.behaviours import (
    CheckStopTradingBehaviour,
)
from packages.valory.skills.check_stop_trading_abci.rounds import (
    CheckStopTradingRound,
)
from packages.valory.skills.check_stop_trading_abci.rounds import Event as StopEvent
from packages.valory.skills.decision_maker_abci.behaviours.polymarket_bet_placement import (
    PolymarketBetPlacementBehaviour,
)
from packages.valory.skills.decision_maker_abci.payloads import (
    PolymarketBetPlacementPayload,
)
from packages.valory.skills.decision_maker_abci.states.base import Event
from packages.valory.skills.decision_maker_abci.states.polymarket_bet_placement import (
    PolymarketBetPlacementRound,
)
from packages.valory.skills.decision_maker_abci.states.polymarket_sweep import (
    PolymarketSweepRound,
)
from packages.valory.skills.market_manager_abci.bets import Bet
from packages.valory.skills.reset_pause_abci.rounds import ResetAndPauseRound
from packages.valory.skills.staking_abci.rounds import CallCheckpointRound
from packages.valory.skills.staking_abci.rounds import Event as StakingEvent
from packages.valory.skills.staking_abci.rounds import StakingState
from packages.valory.skills.trader_abci.composition import TraderAbciApp
from packages.valory.skills.trader_abci.tests.test_no_staking_cycle import run_generator

TRANSITIONS = TraderAbciApp.transition_function
SIZE = 100_000_000
FEE_USD = 1.5
FEE = 1_500_000
MIN_BET = 1_000_000
CYCLES = 12
# The gate stops once fewer than N_BETS smallest trades fit in the budget left.
N_BETS = 2


def _returning(value: Any) -> Generator:
    """A generator that yields once and returns ``value``.

    :param value: what to return.
    :yield: once.
    :return: ``value``.
    """
    yield
    return value


def _paper_params(store_path: Path, budget: int) -> MagicMock:
    """Params of an unstaked paper Polystrat.

    :param store_path: the agent's store path.
    :param budget: the paper budget.
    :return: the params mock.
    """
    params = MagicMock()
    params.paper_trading = True
    params.paper_budget = budget
    params.paper_reinvest = False
    params.store_path = store_path
    params.is_running_on_polymarket = True
    params.disable_trading = False
    params.stop_trading_if_staking_kpi_met = False
    params.strategies_kwargs = {"absolute_min_bet_size": MIN_BET, "n_bets": N_BETS}
    return params


def _stop_vote(params: MagicMock) -> bool:
    """Run the real stop gate; the activity check must not run once it stops.

    :param params: the params mock.
    :return: the stop vote.
    """
    behaviour = object.__new__(CheckStopTradingBehaviour)
    behaviour._service_staking_state = StakingState.UNSTAKED
    cls = type(behaviour)
    activity = MagicMock(side_effect=lambda: _returning((False, False, 8, 0)))
    with (
        patch.object(
            cls,
            "context",
            new_callable=PropertyMock,
            return_value=MagicMock(
                params=params,
                state=MagicMock(
                    chatui_config=ChatuiConfig(trading_strategy="kelly_criterion")
                ),
            ),
        ),
        patch.object(
            cls,
            "_v1_mech_lookup_unanswerable",
            new_callable=PropertyMock,
            return_value=False,
        ),
        patch.object(behaviour, "_compute_activity_status", activity),
        patch.object(behaviour, "_prune_unstaked_trades"),
        patch.object(
            cls,
            "send_polymarket_connection_request",
            lambda _behaviour, _payload: _returning({"closed_ids": []}),
        ),
    ):
        stop = run_generator(behaviour._compute_stop_trading()).stop
    assert activity.called is not stop
    return stop


def _place_paper_bet(params: MagicMock, requests: List[str], period: int) -> Any:
    """Run the real bet placement behaviour against a mocked CLOB.

    :param params: the params mock.
    :param requests: collects the connection requests made.
    :param period: the period the cycle runs in.
    :return: the payload the behaviour sends.
    """
    behaviour = object.__new__(PolymarketBetPlacementBehaviour)
    behaviour.buy_amount = 0
    behaviour._utilized_tools = {}
    behaviour.token_balance = cast(
        PaperBudget,
        read_paper_budget(params.store_path, params.paper_budget, False, MagicMock()),
    ).left
    bet = Bet(
        id="m",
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
        condition_id="0xc",
        outcome_token_ids={"Yes": "tok"},
    )
    sent: List[Any] = []

    def _srr(request_type: Any, _params: Any) -> Generator[None, None, Any]:
        requests.append(request_type.value)
        yield
        return {"price": 0.5, "fee_usd": FEE_USD}

    def _place(payload: Any) -> Generator[None, None, Any]:
        requests.append(payload["request_type"])
        yield
        return {"status": "matched"}

    def _finish(payload: Any) -> Generator:
        sent.append(payload)
        yield

    cls = type(behaviour)
    patches: List[Any] = [
        patch.object(
            cls,
            "context",
            new_callable=PropertyMock,
            return_value=MagicMock(params=params, agent_address="agent_0"),
        ),
        patch.object(cls, "sampled_bet", new_callable=PropertyMock, return_value=bet),
        patch.object(cls, "outcome_index", new_callable=PropertyMock, return_value=0),
        patch.object(
            cls, "investment_amount", new_callable=PropertyMock, return_value=SIZE
        ),
        patch.object(
            cls, "synced_timestamp", new_callable=PropertyMock, return_value=1
        ),
        patch.object(
            cls,
            "synchronized_data",
            new_callable=PropertyMock,
            return_value=MagicMock(
                mech_tool_key="tool",
                mech_tool="prediction-online",
                mech_responses=[],
                mechs_info=[],
                is_mech_price_set=False,
                period_count=period,
            ),
        ),
        patch.object(behaviour, "wait_for_condition_with_sleep", lambda c: iter(())),
        patch.object(behaviour, "_send_polymarket_request", _srr),
        patch.object(behaviour, "send_polymarket_connection_request", _place),
        patch.object(behaviour, "_fetch_orderbook", lambda token_id: _book()),
        patch.object(behaviour, "update_bet_transaction_information", MagicMock()),
        patch.object(behaviour, "finish_behaviour", _finish),
    ]
    with ExitStack() as stack:
        for patcher in patches:
            stack.enter_context(patcher)
        run_generator(behaviour.async_act())
    return sent[0]


def _book() -> Generator[None, None, Any]:
    """An order book read with one ask.

    :yield: once, as the connection request would.
    :return: the book and whether the CLOB was reached.
    """
    yield
    return {"asks": [{"price": "0.49", "size": "500"}]}, True


def _placement_event(payload: PolymarketBetPlacementPayload) -> Event:
    """Run the real ``PolymarketBetPlacementRound.end_block`` on one payload.

    :param payload: the agreed payload.
    :return: the event the round ends with.
    """
    round_ = PolymarketBetPlacementRound(
        synchronized_data=MagicMock(), context=MagicMock()
    )
    synced = MagicMock()
    synced.update.return_value = synced
    with (
        patch.object(
            PolymarketBetPlacementRound.__mro__[1],
            "end_block",
            return_value=(synced, Event.INSUFFICIENT_BALANCE),
        ),
        patch.object(
            PolymarketBetPlacementRound,
            "most_voted_payload_values",
            new_callable=PropertyMock,
            return_value=payload.values,
        ),
    ):
        result = round_.end_block()
    assert result is not None
    return cast(Event, result[1])


def _route_to_reset(
    start: Type[AbstractRound], event: Any
) -> List[Type[AbstractRound]]:
    """Follow the composed transitions of an unstaked service to the reset.

    :param start: the round that ended.
    :param event: the event it ended with.
    :return: the rounds visited after ``start``.
    """
    visited = []
    current = TRANSITIONS[start][event]
    while current is not ResetAndPauseRound:
        visited.append(current)
        assert current is CallCheckpointRound, f"unexpected round {current}"
        current = TRANSITIONS[current][StakingEvent.SERVICE_NOT_STAKED]
    visited.append(current)
    return visited


def test_paper_cycles_end_in_reset_and_pause(tmp_path: Path) -> None:
    """Every paper cycle records a trade and resets; once Kelly's n_bets smallest trades plus the fee bound no longer fit, the mech requests stop.

    :param tmp_path: pytest tmp dir fixture, used as the agent's store path.
    """
    params = _paper_params(
        tmp_path, budget=CYCLES * (SIZE + FEE) + N_BETS * MIN_BET + FEE - 1
    )
    requests: List[str] = []

    for cycle in range(CYCLES):
        assert _stop_vote(params) is False, f"cycle {cycle} stopped early"
        payload = _place_paper_bet(params, requests, period=cycle)
        event = _placement_event(payload)
        assert event is Event.MOCK_TX
        visited = _route_to_reset(PolymarketBetPlacementRound, event)
        assert PolymarketSweepRound not in visited
        assert visited[-1] is ResetAndPauseRound

    assert requests == ["quote_buy"] * CYCLES
    assert len(read_paper_store(tmp_path)["predictions"]) == CYCLES
    budget = read_paper_budget(tmp_path, params.paper_budget, False, MagicMock())
    assert cast(PaperBudget, budget).left == N_BETS * MIN_BET + FEE - 1

    assert _stop_vote(params) is True
    assert TRANSITIONS[CheckStopTradingRound][StopEvent.SKIP_TRADING] is (
        CallCheckpointRound
    )

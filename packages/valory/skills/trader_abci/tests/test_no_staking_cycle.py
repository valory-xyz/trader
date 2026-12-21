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

"""A Polystrat with no staking contract and no mech keeps cycling until a withdrawal is armed."""

import json
from contextlib import ExitStack
from pathlib import Path
from typing import Any, Generator, List, cast
from unittest.mock import MagicMock, PropertyMock, patch

import pytest

from packages.valory.skills.abstract_round_abci.base import VotingRound
from packages.valory.skills.chatui_abci.models import CHATUI_PARAM_STORE
from packages.valory.skills.check_stop_trading_abci.behaviours import (
    CheckStopTradingBehaviour,
)
from packages.valory.skills.check_stop_trading_abci.payloads import (
    CheckStopTradingPayload,
)
from packages.valory.skills.check_stop_trading_abci.rounds import (
    CheckStopTradingRound,
)
from packages.valory.skills.check_stop_trading_abci.rounds import Event as StopEvent
from packages.valory.skills.decision_maker_abci.behaviours.polymarket_reedem import (
    PolymarketRedeemBehaviour,
)
from packages.valory.skills.decision_maker_abci.behaviours.storage_manager import (
    StorageManagerBehaviour,
)
from packages.valory.skills.decision_maker_abci.states.base import Event as RedeemEvent
from packages.valory.skills.decision_maker_abci.states.polymarket_redeem import (
    PolymarketRedeemRound,
)
from packages.valory.skills.decision_maker_abci.states.polymarket_withdraw_top_up import (
    PolymarketWithdrawTopUpRound,
)
from packages.valory.skills.reset_pause_abci.rounds import ResetAndPauseRound
from packages.valory.skills.staking_abci.behaviours import (
    CallCheckpointBehaviour,
    NULL_ADDRESS,
)
from packages.valory.skills.staking_abci.rounds import (
    CallCheckpointRound,
)
from packages.valory.skills.staking_abci.rounds import Event as StakingEvent
from packages.valory.skills.staking_abci.rounds import (
    StakingState,
)
from packages.valory.skills.trader_abci.composition import TraderAbciApp

TRANSITIONS = TraderAbciApp.transition_function
REAL_MECH = "0x77af31De935740567Cf4fF1986D04B2c964A786a"


def run_generator(gen: Generator[Any, None, Any]) -> Any:
    """Exhaust a generator and return its value.

    :param gen: the generator to run.
    :return: the generator's return value.
    """
    try:
        while True:
            next(gen)
    except StopIteration as stop:
        return stop.value


def _no_staking_params(store_path: Path, disable_trading: bool) -> MagicMock:
    """Params of a Polystrat on ``no_staking`` whose middleware wrote zero mech and staking addresses.

    :param store_path: the agent's store path, where the ChatUI flag lives.
    :param disable_trading: the ``DISABLE_TRADING`` value.
    :return: the params mock.
    """
    params = MagicMock()
    params.staking_contract_address = NULL_ADDRESS
    params.mech_contract_address = NULL_ADDRESS
    params.on_chain_service_id = 7
    params.disable_trading = disable_trading
    params.is_running_on_polymarket = True
    params.store_path = store_path
    params.enable_position_review = False
    params.stop_trading_if_staking_kpi_met = False
    return params


def _forbid_contract_calls(
    behaviour: Any, names: tuple = ("contract_interact", "_staking_contract_interact")
) -> List[Any]:
    """Patches that fail the test if any of the named methods runs.

    :param behaviour: the behaviour to patch.
    :param names: the methods that must not run.
    :return: the patchers.
    """
    return [
        patch.object(
            behaviour,
            name,
            MagicMock(side_effect=AssertionError(f"{name} must not run")),
        )
        for name in names
    ]


def _redeem_setup_succeeds(params: MagicMock) -> bool:
    """Run the real redeem setup on marketplace V1 with no policy, failing on any mech lookup.

    :param params: the params mock.
    :return: whether the setup let the redeem go ahead.
    """
    behaviour = object.__new__(PolymarketRedeemBehaviour)
    behaviour.__dict__["_context"] = MagicMock(params=params)
    behaviour.context.benchmarking_mode.enabled = False
    base_setup = MagicMock(side_effect=AssertionError("mech/policy setup ran"))
    with ExitStack() as stack:
        stack.enter_context(
            patch.object(
                PolymarketRedeemBehaviour,
                "synchronized_data",
                new_callable=PropertyMock,
                return_value=MagicMock(is_policy_set=False, is_marketplace_v2=False),
            )
        )
        stack.enter_context(
            patch.object(StorageManagerBehaviour, "_setup_policy_and_tools", base_setup)
        )
        for patcher in _forbid_contract_calls(
            behaviour, ("contract_interact", "_mech_contract_interact", "_get_tools")
        ):
            stack.enter_context(patcher)
        return run_generator(behaviour._setup_policy_and_tools())


def _stop_trading_vote(params: MagicMock) -> bool:
    """Run the real stop-trading computation and return its vote.

    :param params: the params mock.
    :return: the stop vote.
    """
    behaviour = object.__new__(CheckStopTradingBehaviour)
    behaviour._staking_kpi_request_count = 0
    behaviour._service_staking_state = StakingState.UNSTAKED
    synced = MagicMock()
    synced.db.get_strict.return_value = False  # marketplace V1, as on no_staking
    patches = [
        patch.object(
            type(behaviour),
            "context",
            new_callable=PropertyMock,
            return_value=MagicMock(params=params),
        ),
        patch.object(
            type(behaviour),
            "synchronized_data",
            new_callable=PropertyMock,
            return_value=synced,
        ),
        *_forbid_contract_calls(behaviour),
    ]
    with ExitStack() as stack:
        for patcher in patches:
            stack.enter_context(patcher)
        return run_generator(behaviour._compute_stop_trading()).stop


def _stop_trading_event(params: MagicMock, stop: bool) -> StopEvent:
    """Run the real ``CheckStopTradingRound.end_block`` on a single vote.

    :param params: the params mock; its store path holds the withdrawal flag.
    :param stop: the agent's stop vote.
    :return: the event the round ends with.
    """
    round_ = CheckStopTradingRound(
        synchronized_data=MagicMock(), context=MagicMock(params=params)
    )
    round_.collection = {
        "agent_0": CheckStopTradingPayload(sender="agent_0", vote=stop)
    }
    synced = MagicMock()
    synced.update.return_value = synced
    voted = StopEvent.SKIP_TRADING if stop else StopEvent.DONE
    with (
        patch.object(VotingRound, "end_block", return_value=(synced, voted)),
        patch.object(
            VotingRound,
            "positive_vote_threshold_reached",
            new_callable=PropertyMock,
            return_value=stop,
        ),
    ):
        result = round_.end_block()
    assert result is not None
    return cast(StopEvent, result[1])


def _checkpoint_payload_args(params: MagicMock) -> tuple:
    """Run the real checkpoint behaviour and return its payload's arguments.

    :param params: the params mock.
    :return: the ``CallCheckpointPayload`` positional arguments.
    """
    behaviour = object.__new__(CallCheckpointBehaviour)
    behaviour._service_staking_state = StakingState.UNSTAKED
    behaviour._next_checkpoint = 0
    behaviour._checkpoint_data = b""
    behaviour._safe_tx_hash = ""
    behaviour._checkpoint_ts = 0
    behaviour._agent_ids = "[]"
    patches = [
        patch.object(
            type(behaviour),
            "context",
            new_callable=PropertyMock,
            return_value=MagicMock(params=params, agent_address="agent_0"),
        ),
        patch.object(
            type(behaviour), "behaviour_id", new_callable=PropertyMock, return_value="t"
        ),
        *_forbid_contract_calls(behaviour),
        patch.object(behaviour, "send_a2a_transaction", lambda payload: iter(())),
        patch.object(behaviour, "wait_until_round_end", lambda: iter(())),
        patch.object(behaviour, "set_done", MagicMock()),
    ]
    with ExitStack() as stack:
        for patcher in patches:
            stack.enter_context(patcher)
        payload = stack.enter_context(
            patch(
                "packages.valory.skills.staking_abci.behaviours.CallCheckpointPayload"
            )
        )
        run_generator(behaviour.async_act())
        return payload.call_args.args


def _checkpoint_event(staking_state: int) -> StakingEvent:
    """Run the real ``CallCheckpointRound.end_block`` on the agreed staking state.

    :param staking_state: the staking state in the agreed payload.
    :return: the event the round ends with.
    """
    round_ = CallCheckpointRound(synchronized_data=MagicMock(), context=MagicMock())
    synced = MagicMock()
    synced.service_staking_state = StakingState(staking_state)
    with patch.object(
        CallCheckpointRound.__mro__[1],
        "end_block",
        return_value=(synced, StakingEvent.DONE),
    ):
        result = round_.end_block()
    assert result is not None
    return cast(StakingEvent, result[1])


@pytest.mark.parametrize("disable_trading", [True, False])
def test_withdrawal_armed_in_period_two_is_reached_in_that_period(
    tmp_path: Path, disable_trading: bool
) -> None:
    """Each period's redeem setup and stop check, and period 1's checkpoint, make no contract call, and a withdrawal armed in period two is reached in that period.

    :param tmp_path: pytest tmp dir fixture, used as the agent's store path.
    :param disable_trading: the ``DISABLE_TRADING`` value.
    """
    params = _no_staking_params(tmp_path, disable_trading)
    # A redeem with or without positions hands over to the stop-trading check.
    for redeem_event in (RedeemEvent.DONE, RedeemEvent.NO_REDEEMING):
        assert TRANSITIONS[PolymarketRedeemRound][redeem_event] is CheckStopTradingRound

    # Period 1: nothing armed, so the period ends through the checkpoint and the reset.
    assert _redeem_setup_succeeds(params) is True
    stop = _stop_trading_vote(params)
    assert stop is True
    event = _stop_trading_event(params, stop)
    assert event is StopEvent.SKIP_TRADING
    assert TRANSITIONS[CheckStopTradingRound][event] is CallCheckpointRound

    args = _checkpoint_payload_args(params)
    assert args[2] is None  # no checkpoint tx
    assert args[3] == StakingState.UNSTAKED.value
    assert args[5] is False  # is_checkpoint_reached
    assert args[6] == "[]"  # agent ids
    checkpoint_event = _checkpoint_event(args[3])
    assert checkpoint_event is StakingEvent.SERVICE_NOT_STAKED
    assert TRANSITIONS[CallCheckpointRound][checkpoint_event] is ResetAndPauseRound

    # Period 2: the user arms the withdrawal while the agent runs.
    (tmp_path / CHATUI_PARAM_STORE).write_text(
        json.dumps({"withdrawal_mode": True, "withdrawal_state": "armed"})
    )
    assert _redeem_setup_succeeds(params) is True
    stop = _stop_trading_vote(params)
    event = _stop_trading_event(params, stop)
    assert event is StopEvent.WITHDRAW_POLYMARKET
    assert TRANSITIONS[CheckStopTradingRound][event] is PolymarketWithdrawTopUpRound


@pytest.mark.parametrize(
    ("is_marketplace_v2", "mech_address", "unanswerable"),
    [
        (False, NULL_ADDRESS, True),
        (False, REAL_MECH, False),
        (True, NULL_ADDRESS, False),
        (True, REAL_MECH, False),
    ],
)
def test_stop_check_and_redeem_agree_on_an_unanswerable_mech(
    is_marketplace_v2: bool, mech_address: str, unanswerable: bool
) -> None:
    """The stop check and the redeem both find the mech lookup unanswerable only for a zero V1 mech.

    :param is_marketplace_v2: whether the synced data says marketplace V2.
    :param mech_address: the configured mech contract address.
    :param unanswerable: the expected verdict of both predicates.
    """
    params = MagicMock(mech_contract_address=mech_address)
    redeem = object.__new__(PolymarketRedeemBehaviour)
    redeem.__dict__["_context"] = MagicMock(params=params)
    redeem.context.benchmarking_mode.enabled = False
    stop_check = object.__new__(CheckStopTradingBehaviour)
    stop_synced = MagicMock()
    stop_synced.db.get_strict.return_value = is_marketplace_v2

    with (
        patch.object(
            PolymarketRedeemBehaviour,
            "synchronized_data",
            new_callable=PropertyMock,
            return_value=MagicMock(is_marketplace_v2=is_marketplace_v2),
        ),
        patch.object(
            CheckStopTradingBehaviour,
            "context",
            new_callable=PropertyMock,
            return_value=MagicMock(params=params),
        ),
        patch.object(
            CheckStopTradingBehaviour,
            "synchronized_data",
            new_callable=PropertyMock,
            return_value=stop_synced,
        ),
    ):
        assert stop_check._v1_mech_lookup_unanswerable is unanswerable
        assert redeem._v1_mech_lookup_unanswerable is unanswerable

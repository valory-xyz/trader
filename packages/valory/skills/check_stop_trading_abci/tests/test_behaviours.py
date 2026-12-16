# -*- coding: utf-8 -*-
# ------------------------------------------------------------------------------
#
#   Copyright 2024-2026 Valory AG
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

"""Tests for check_stop_trading_abci behaviours."""

import json
import logging
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, Generator, Optional, Tuple
from unittest.mock import MagicMock, PropertyMock, patch

import pytest

from packages.valory.skills.agent_performance_summary_abci.activity_goal import (
    ACTIVITY_GOAL_TRADES_FILE,
    read_trades,
    record_trade,
)
from packages.valory.skills.agent_performance_summary_abci.models import (
    AGENT_PERFORMANCE_SUMMARY_FILE,
)
from packages.valory.skills.agent_performance_summary_abci.paper_trades import (
    PAPER_TRADES_FILE,
)
from packages.valory.skills.agent_performance_summary_abci.tests.constants import (
    paper_prediction,
    paper_store,
    paper_trade,
)
from packages.valory.skills.chatui_abci.handlers import HttpHandler as ChatuiHttpHandler
from packages.valory.skills.chatui_abci.models import (
    CHATUI_PARAM_STORE,
    ChatuiConfig,
)
from packages.valory.skills.chatui_abci.models import SharedState as ChatuiSharedState
from packages.valory.skills.check_stop_trading_abci.behaviours import (
    CheckStopTradingBehaviour,
    StopTradingResult,
    strategy_min_bankroll,
)
from packages.valory.skills.check_stop_trading_abci.models import CheckStopTradingParams
from packages.valory.skills.check_stop_trading_abci.payloads import (
    CheckStopTradingPayload,
)
from packages.valory.skills.staking_abci.behaviours import (
    NULL_ADDRESS,
    StakingInteractBaseBehaviour,
)
from packages.valory.skills.staking_abci.rounds import StakingState


def _noop_gen(*args: Any, **kwargs: Any) -> Generator:
    """No-op generator for mocking yield from calls."""
    if False:
        yield  # pragma: no cover


def _return_gen(value: Any):  # type: ignore
    """Create a factory that returns a generator immediately returning a value."""

    def gen(*args: Any, **kwargs: Any) -> Generator:
        """Generator that returns value."""
        return value
        yield  # pragma: no cover  # unreachable, makes it a generator

    return gen


class TestCheckStopTradingBehaviour:
    """Tests for CheckStopTradingBehaviour."""

    def test_init(self) -> None:
        """Test __init__ sets _staking_kpi_request_count to 0."""
        with patch.object(StakingInteractBaseBehaviour, "__init__", return_value=None):
            b = CheckStopTradingBehaviour()
        assert b._staking_kpi_request_count == 0

    def test_is_first_period_true(self) -> None:
        """Is_first_period returns True when period_count is 0."""
        behaviour = object.__new__(CheckStopTradingBehaviour)
        mock_sync_data = MagicMock()
        mock_sync_data.period_count = 0
        with patch.object(
            type(behaviour),
            "synchronized_data",
            new_callable=PropertyMock,
            return_value=mock_sync_data,
        ):
            assert behaviour.is_first_period is True

    def test_is_first_period_false(self) -> None:
        """Is_first_period returns False when period_count > 0."""
        behaviour = object.__new__(CheckStopTradingBehaviour)
        mock_sync_data = MagicMock()
        mock_sync_data.period_count = 5
        with patch.object(
            type(behaviour),
            "synchronized_data",
            new_callable=PropertyMock,
            return_value=mock_sync_data,
        ):
            assert behaviour.is_first_period is False

    def test_params_property(self) -> None:
        """Params returns context.params cast to CheckStopTradingParams."""
        behaviour = object.__new__(CheckStopTradingBehaviour)
        mock_context = MagicMock()
        mock_params = MagicMock(spec=CheckStopTradingParams)
        mock_context.params = mock_params
        with patch.object(
            type(behaviour),
            "context",
            new_callable=PropertyMock,
            return_value=mock_context,
        ):
            assert behaviour.params is mock_params


class TestComputeStopTrading:
    """Tests for CheckStopTradingBehaviour._compute_stop_trading."""

    def test_disabled(self) -> None:
        """When disable_trading is True, stop is True and signals are reset."""
        behaviour = object.__new__(CheckStopTradingBehaviour)
        behaviour._staking_kpi_request_count = 0
        mock_context = MagicMock()
        mock_context.params.disable_trading = True
        with patch.object(
            type(behaviour),
            "context",
            new_callable=PropertyMock,
            return_value=mock_context,
        ):
            gen = behaviour._compute_stop_trading()
            with pytest.raises(StopIteration) as exc_info:
                next(gen)
            result = exc_info.value.value
            assert result.stop is True
            assert result.staking_kpi_met is False
            assert result.activity_target_met is False
            assert result.target == 0
            assert result.completed == 0

    def test_not_disabled_no_kpi_check(self) -> None:
        """When stop_trading_if_staking_kpi_met is False, never stop, but report signals."""
        behaviour = object.__new__(CheckStopTradingBehaviour)
        behaviour._staking_kpi_request_count = 0
        mock_context = MagicMock()
        mock_context.params.disable_trading = False
        mock_context.params.stop_trading_if_staking_kpi_met = False
        behaviour._service_staking_state = StakingState.UNSTAKED
        with (
            patch.object(
                type(behaviour),
                "context",
                new_callable=PropertyMock,
                return_value=mock_context,
            ),
            # activity target met, but the stop switch is off
            patch.object(
                behaviour, "_compute_activity_status", _return_gen((True, True, 8, 9))
            ),
        ):
            gen = behaviour._compute_stop_trading()
            with pytest.raises(StopIteration) as exc_info:
                next(gen)
            result = exc_info.value.value
            assert result.stop is False
            assert result.staking_kpi_met is True
            assert result.activity_target_met is True
            assert result.target == 8
            assert result.completed == 9

    def test_kpi_check_met(self) -> None:
        """When the switch is on and the activity target is met, stop is True."""
        behaviour = object.__new__(CheckStopTradingBehaviour)
        behaviour._staking_kpi_request_count = 0
        mock_context = MagicMock()
        mock_context.params.disable_trading = False
        mock_context.params.stop_trading_if_staking_kpi_met = True
        behaviour._service_staking_state = StakingState.UNSTAKED
        with (
            patch.object(
                type(behaviour),
                "context",
                new_callable=PropertyMock,
                return_value=mock_context,
            ),
            patch.object(
                behaviour, "_compute_activity_status", _return_gen((True, True, 8, 8))
            ),
        ):
            gen = behaviour._compute_stop_trading()
            with pytest.raises(StopIteration) as exc_info:
                next(gen)
            result = exc_info.value.value
            assert result.stop is True
            assert result.activity_target_met is True

    def test_kpi_check_not_met(self) -> None:
        """When the switch is on but the activity target is not met, stop is False.

        Models the new regime: on-chain KPI met (farming) but the off-chain
        activity target not yet reached, so the agent keeps trading.
        """
        behaviour = object.__new__(CheckStopTradingBehaviour)
        behaviour._staking_kpi_request_count = 0
        mock_context = MagicMock()
        mock_context.params.disable_trading = False
        mock_context.params.stop_trading_if_staking_kpi_met = True
        behaviour._service_staking_state = StakingState.UNSTAKED
        with (
            patch.object(
                type(behaviour),
                "context",
                new_callable=PropertyMock,
                return_value=mock_context,
            ),
            patch.object(
                behaviour, "_compute_activity_status", _return_gen((True, False, 8, 3))
            ),
        ):
            gen = behaviour._compute_stop_trading()
            with pytest.raises(StopIteration) as exc_info:
                next(gen)
            result = exc_info.value.value
            assert result.stop is False
            assert result.staking_kpi_met is True
            assert result.activity_target_met is False

    @pytest.mark.parametrize(
        ("is_marketplace_v2", "stops"), [(False, True), (True, False)]
    )
    def test_zero_mech_with_trading_on_stops_only_on_v1(
        self, is_marketplace_v2: bool, stops: bool
    ) -> None:
        """With no V1 mech to ask, trading is skipped like disable_trading, so tool selection never runs.

        :param is_marketplace_v2: whether the synced data says marketplace V2.
        :param stops: whether the zero-mech rule is expected to stop trading.
        """
        behaviour = object.__new__(CheckStopTradingBehaviour)
        behaviour._staking_kpi_request_count = 0
        behaviour._service_staking_state = StakingState.UNSTAKED
        mock_context = MagicMock()
        mock_context.params.disable_trading = False
        mock_context.params.stop_trading_if_staking_kpi_met = False
        mock_context.params.mech_contract_address = NULL_ADDRESS
        mock_sync = MagicMock()
        mock_sync.db.get_strict.return_value = is_marketplace_v2
        activity = MagicMock(side_effect=_return_gen((False, False, 0, 0)))
        with (
            patch.object(
                type(behaviour),
                "context",
                new_callable=PropertyMock,
                return_value=mock_context,
            ),
            patch.object(
                type(behaviour),
                "synchronized_data",
                new_callable=PropertyMock,
                return_value=mock_sync,
            ),
            patch.object(behaviour, "_compute_activity_status", activity),
        ):
            gen = behaviour._compute_stop_trading()
            with pytest.raises(StopIteration) as exc_info:
                next(gen)
        result = exc_info.value.value
        assert result.stop is stops
        assert activity.called is not stops
        no_mech_warnings = [
            c
            for c in mock_context.logger.warning.call_args_list
            if "No mech is configured" in str(c)
        ]
        assert bool(no_mech_warnings) is stops


PERIOD_START = 1000
NOW = 1010


class _ChatHandler(ChatuiHttpHandler):
    """Shadows the chat handler's read-only properties with plain attributes."""

    context: Any = None  # type: ignore[assignment]
    shared_state: Any = None  # type: ignore[assignment]


class TestActivityGoalGate:
    """The stop vote needs both the staking side and the activity goal met."""

    @staticmethod
    def _run(  # pylint: disable=too-many-arguments
        store_path: Path,
        *,
        completed: int,
        new_regime: bool = True,
        staked: bool = True,
        trades: int = 0,
        default_goal: int = 8,
        stored_goal: Any = None,
        store_content: Optional[bytes] = None,
        disable_trading: bool = False,
        period_start: int = PERIOD_START,
        now: int = NOW,
        staking_state: Optional[StakingState] = None,
    ) -> StopTradingResult:
        """Drive ``_compute_stop_trading`` over a real store directory.

        In the new regime the staking side is met at 8 mech requests; in the
        old regime it is met at the derived requirement of 11.

        :param store_path: the store directory.
        :param completed: mech requests made this epoch.
        :param new_regime: whether the staking contract is new-regime.
        :param staked: whether the service is staked.
        :param trades: trades placed this epoch before the evaluation.
        :param default_goal: the ``default_activity_goal`` param.
        :param stored_goal: the goal written to the chat store, if any.
        :param store_content: raw chat store content, overriding ``stored_goal``.
        :param disable_trading: the ``disable_trading`` param.
        :param period_start: the staking contract's ``tsCheckpoint``.
        :param now: the synced timestamp.
        :param staking_state: the staking state, overriding ``staked``.
        :return: the evaluation result.
        """
        for i in range(trades):
            record_trade(store_path, period_start + i, f"bet_{i}")
        if store_content is not None:
            (store_path / CHATUI_PARAM_STORE).write_bytes(store_content)
        elif stored_goal is not None:
            (store_path / CHATUI_PARAM_STORE).write_text(
                json.dumps({"activity_goal": stored_goal})
            )

        behaviour = object.__new__(CheckStopTradingBehaviour)
        behaviour._staking_kpi_request_count = 0
        if staking_state is None:
            staking_state = StakingState.STAKED if staked else StakingState.UNSTAKED
        behaviour.service_staking_state = staking_state
        behaviour.staking_kpi_request_count = completed
        behaviour.service_info = [None, None, [None, 0]]  # type: ignore[assignment]
        behaviour.ts_checkpoint = period_start
        behaviour.liveness_period = 10
        behaviour.liveness_ratio = 10**18

        mock_context = MagicMock()
        mock_context.logger = logging.getLogger("check_stop_trading_test")
        params = mock_context.params
        params.disable_trading = disable_trading
        params.stop_trading_if_staking_kpi_met = True
        params.activity_target = 8
        params.default_activity_goal = default_goal
        params.store_path = store_path

        with (
            patch.object(
                type(behaviour),
                "context",
                new_callable=PropertyMock,
                return_value=mock_context,
            ),
            patch.object(
                type(behaviour),
                "synced_timestamp",
                new_callable=PropertyMock,
                return_value=now,
            ),
            patch.object(behaviour, "wait_for_condition_with_sleep", _noop_gen),
            patch.object(behaviour, "_is_new_staking_regime", _return_gen(new_regime)),
        ):
            gen = behaviour._compute_stop_trading()
            with pytest.raises(StopIteration) as exc_info:
                next(gen)
        return exc_info.value.value

    @staticmethod
    def _block(store_path: Path) -> Any:
        """Return the ``activity_goal`` block written to the summary."""
        with open(store_path / AGENT_PERFORMANCE_SUMMARY_FILE, "r") as f:
            return json.load(f)["activity_goal"]

    @pytest.mark.parametrize("new_regime", [True, False], ids=["new", "old"])
    @pytest.mark.parametrize("staking_side_met", [True, False])
    @pytest.mark.parametrize("goal_met", [True, False])
    def test_vote_matrix(
        self,
        tmp_path: Path,
        new_regime: bool,
        staking_side_met: bool,
        goal_met: bool,
    ) -> None:
        """Only the staking side and the goal together put the agent in standby."""
        required = 8 if new_regime else 11
        result = self._run(
            tmp_path,
            completed=required if staking_side_met else 3,
            new_regime=new_regime,
            trades=8 if goal_met else 7,
        )

        assert result.stop is (staking_side_met and goal_met)
        # The payload's staking-side fields keep their meaning.
        assert result.activity_target_met is staking_side_met
        assert self._block(tmp_path)["is_met"] is goal_met

    def test_disable_trading_stops_without_writing_block(self, tmp_path: Path) -> None:
        """Disabled trading stops at once and publishes nothing."""
        result = self._run(tmp_path, completed=0, disable_trading=True)

        assert result.stop is True
        assert not (tmp_path / AGENT_PERFORMANCE_SUMMARY_FILE).exists()

    def test_unstaked_never_stops_and_writes_no_block(self, tmp_path: Path) -> None:
        """Without an epoch there is nothing to count against."""
        result = self._run(tmp_path, completed=100, staked=False, trades=100)

        assert result.stop is False
        assert not (tmp_path / AGENT_PERFORMANCE_SUMMARY_FILE).exists()

    def test_evicted_stops_and_has_no_epoch(self, tmp_path: Path) -> None:
        """An evicted service votes to skip trading whatever its goal, with no epoch."""
        result = self._run(
            tmp_path, completed=0, staking_state=StakingState.EVICTED, default_goal=8
        )

        assert result.stop is True
        assert result.epoch_start is None
        assert not (tmp_path / AGENT_PERFORMANCE_SUMMARY_FILE).exists()

    @pytest.mark.parametrize(
        "staking_state, expected",
        [
            (StakingState.STAKED, PERIOD_START),
            (StakingState.UNSTAKED, None),
            (StakingState.EVICTED, None),
        ],
    )
    def test_epoch_start_is_the_checkpoint_only_when_staked(
        self,
        tmp_path: Path,
        staking_state: StakingState,
        expected: Optional[int],
    ) -> None:
        """The epoch start is the contract's ``tsCheckpoint`` while staked."""
        result = self._run(tmp_path, completed=0, staking_state=staking_state)

        assert result.epoch_start == expected

    def test_unstaked_drops_the_ledger(self, tmp_path: Path) -> None:
        """Trades placed while unstaked do not pile up in the ledger."""
        self._run(tmp_path, completed=100, staked=False, trades=NOW - PERIOD_START)

        assert read_trades(tmp_path) == []

    def test_unstaked_with_unusable_ledger_still_votes(self, tmp_path: Path) -> None:
        """A ledger that cannot be pruned does not block the vote."""
        ledger = tmp_path / ACTIVITY_GOAL_TRADES_FILE
        ledger.write_bytes(b"{not json")

        result = self._run(tmp_path, completed=100, staked=False)

        assert result.stop is False
        assert ledger.read_bytes() == b"{not json"

    def test_trades_before_period_start_do_not_count(self, tmp_path: Path) -> None:
        """Trades from the previous epoch are not progress."""
        record_trade(tmp_path, PERIOD_START - 1, "old")

        result = self._run(tmp_path, completed=8, default_goal=1)

        assert result.stop is False
        assert self._block(tmp_path)["progress"] == 0

    def test_writes_block(self, tmp_path: Path) -> None:
        """Each staked evaluation publishes the full block."""
        self._run(tmp_path, completed=8, trades=3)

        assert self._block(tmp_path) == {
            "unit": "trades",
            "target": 8,
            "progress": 3,
            "is_met": False,
            "period_start": PERIOD_START,
            "updated_at": NOW,
            "last_met_at": None,
            "no_markets_left": False,
        }

    def test_stored_goal_overrides_default(self, tmp_path: Path) -> None:
        """The user's goal replaces the default."""
        result = self._run(tmp_path, completed=8, trades=8, stored_goal=10)

        assert result.stop is False
        assert self._block(tmp_path)["target"] == 10

    def test_lowered_goal_stops_on_same_evaluation(self, tmp_path: Path) -> None:
        """A goal lowered to or below progress stops on the next evaluation."""
        result = self._run(tmp_path, completed=8, trades=3, stored_goal=3)

        assert result.stop is True
        assert self._block(tmp_path)["last_met_at"] == NOW

    @pytest.mark.parametrize(
        "store_content, warns",
        [
            (json.dumps({"activity_goal": None}).encode(), False),
            (json.dumps({"activity_goal": True}).encode(), True),
            (json.dumps({"activity_goal": 2.0}).encode(), True),
            (json.dumps({"activity_goal": -1}).encode(), True),
            (json.dumps({"activity_goal": "3"}).encode(), True),
            (json.dumps({"trading_strategy": "kelly_criterion"}).encode(), False),
            (json.dumps(["not", "a", "dict"]).encode(), True),
            (b"{not json", True),
            (b"\xff\xfe", True),
        ],
        ids=[
            "null",
            "bool",
            "float",
            "negative",
            "string",
            "absent",
            "not_a_dict",
            "corrupt",
            "not_utf8",
        ],
    )
    def test_unusable_stored_goal_falls_back_to_default(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        store_content: bytes,
        warns: bool,
    ) -> None:
        """Anything but a valid stored goal uses the param default; only a broken one warns."""
        with caplog.at_level(logging.WARNING, logger="check_stop_trading_test"):
            self._run(
                tmp_path, completed=8, default_goal=5, store_content=store_content
            )

        assert self._block(tmp_path)["target"] == 5
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert bool(warnings) is warns

    def test_missing_store_falls_back_to_default(self, tmp_path: Path) -> None:
        """No chat store at all uses the param default."""
        self._run(tmp_path, completed=8, default_goal=5)

        assert self._block(tmp_path)["target"] == 5

    @pytest.mark.parametrize("stored_goal", [None, 2])
    def test_logs_goal_line(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        stored_goal: Optional[int],
    ) -> None:
        """One INFO line carries everything needed to diagnose a standby."""
        with caplog.at_level(logging.INFO, logger="check_stop_trading_test"):
            self._run(
                tmp_path, completed=8, trades=2, default_goal=8, stored_goal=stored_goal
            )

        lines = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
        assert len(lines) == 1
        target = 8 if stored_goal is None else stored_goal
        goal_met = stored_goal is not None
        assert lines[0] == (
            f"Activity goal: target={target} (user_goal={stored_goal}, "
            f"default_activity_goal=8), progress=2, period_start={PERIOD_START}, "
            f"goal_met={goal_met}, activity_target_met=True, stop_trading={goal_met}"
        )

    @pytest.mark.parametrize(
        "ledger",
        [b"{not json", b"\xff\xfe", b"{}"],
        ids=["corrupt", "not_utf8", "not_a_list"],
    )
    def test_unusable_ledger_keeps_trading_and_is_left_intact(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, ledger: bytes
    ) -> None:
        """A ledger that cannot be read votes to keep trading and is not overwritten."""
        (tmp_path / ACTIVITY_GOAL_TRADES_FILE).write_bytes(ledger)

        with caplog.at_level(logging.ERROR, logger="check_stop_trading_test"):
            result = self._run(tmp_path, completed=8, default_goal=0)

        assert result.stop is False
        assert (tmp_path / ACTIVITY_GOAL_TRADES_FILE).read_bytes() == ledger
        assert not (tmp_path / AGENT_PERFORMANCE_SUMMARY_FILE).exists()
        assert any(r.levelno == logging.ERROR for r in caplog.records)

    def test_failed_publish_does_not_change_the_vote(self, tmp_path: Path) -> None:
        """A block that cannot be written still drives the stop vote."""
        with patch(
            "packages.valory.skills.agent_performance_summary_abci.activity_goal.write_performance_summary_key",
            side_effect=OSError("disk full"),
        ):
            result = self._run(tmp_path, completed=8, trades=8)

        assert result.stop is True
        assert not (tmp_path / AGENT_PERFORMANCE_SUMMARY_FILE).exists()

    def test_epoch_rollover_resets_the_goal(self, tmp_path: Path) -> None:
        """A new tsCheckpoint prunes the old trades and lifts the standby."""
        first = self._run(tmp_path, completed=8, trades=8)
        assert first.stop is True
        assert self._block(tmp_path)["last_met_at"] == NOW

        next_start = PERIOD_START + 86_400
        second = self._run(
            tmp_path, completed=8, period_start=next_start, now=next_start + 10
        )

        assert second.stop is False
        block = self._block(tmp_path)
        assert block["progress"] == 0
        assert block["is_met"] is False
        assert block["period_start"] == next_start
        assert block["updated_at"] == next_start + 10
        # The last time the goal was met, which is still the previous epoch.
        assert block["last_met_at"] == NOW
        assert read_trades(tmp_path) == []

        third = self._run(
            tmp_path,
            completed=8,
            trades=8,
            period_start=next_start,
            now=next_start + 20,
        )

        assert third.stop is True
        assert self._block(tmp_path)["last_met_at"] == next_start + 20

    def test_unstaked_leaves_an_existing_block_as_it_was(self, tmp_path: Path) -> None:
        """Once unstaked the block is no longer refreshed, so a met block stays met."""
        self._run(tmp_path, completed=8, trades=8)
        before = self._block(tmp_path)
        assert before["is_met"] is True

        result = self._run(tmp_path, completed=100, staked=False, now=NOW + 3_600)

        assert result.stop is False
        assert self._block(tmp_path) == before

    @staticmethod
    def _chat_handler(store_path: Path, default_goal: int) -> "_ChatHandler":
        """Return a chat handler whose store reads and writes the real file."""
        handler = object.__new__(_ChatHandler)
        handler.context = MagicMock()
        handler.context.params.store_path = store_path
        handler.context.params.default_activity_goal = default_goal

        shared_state = MagicMock()
        shared_state.context.params.store_path = store_path
        shared_state.chatui_config = ChatuiConfig()
        shared_state.synced_timestamp = NOW
        for name in ("_get_current_json_store", "_set_json_store"):
            method = getattr(ChatuiSharedState, name)
            setattr(shared_state, name, method.__get__(shared_state))
        shared_state._set_json_store(asdict(shared_state.chatui_config))
        handler.shared_state = shared_state
        return handler

    @pytest.mark.parametrize(
        "goals, expected_target",
        [((3,), 3), ((3, None), 8)],
        ids=["set", "set_then_removed"],
    )
    def test_goal_set_through_chat_is_read_by_the_stop_check(
        self, tmp_path: Path, goals: tuple, expected_target: int
    ) -> None:
        """The key the chat handler writes is the one the stop check reads."""
        handler = self._chat_handler(tmp_path, default_goal=8)
        for goal in goals:
            handler._store_activity_goal(goal)

        result = self._run(tmp_path, completed=8, trades=3, default_goal=8)

        assert self._block(tmp_path)["target"] == expected_target
        assert result.stop is (3 >= expected_target)


class TestGetStakingKpiRequestCount:
    """Tests for CheckStopTradingBehaviour._get_staking_kpi_request_count."""

    def _run(self, use_marketplace: bool) -> None:
        """Run the generator with the given marketplace flag."""
        behaviour = object.__new__(CheckStopTradingBehaviour)
        behaviour._staking_kpi_request_count = 0
        mock_context = MagicMock()
        mock_context.params.use_mech_marketplace = use_marketplace
        mock_context.params.staking_kpi_mech_count_request_address = "0xAddr"
        mock_sync_data = MagicMock()
        mock_sync_data.safe_contract_address = "0xSafe"

        with (
            patch.object(
                type(behaviour),
                "context",
                new_callable=PropertyMock,
                return_value=mock_context,
            ),
            patch.object(
                type(behaviour),
                "synchronized_data",
                new_callable=PropertyMock,
                return_value=mock_sync_data,
            ),
            patch.object(behaviour, "contract_interact", _return_gen(True)),
        ):
            gen = behaviour._get_staking_kpi_request_count()
            with pytest.raises(StopIteration) as exc_info:
                next(gen)
            assert exc_info.value.value is True

    def test_with_marketplace(self) -> None:
        """When use_mech_marketplace=True, uses AgentMech contract."""
        self._run(use_marketplace=True)

    def test_without_marketplace(self) -> None:
        """When use_mech_marketplace=False, uses Mech contract."""
        self._run(use_marketplace=False)


class TestRequiredMechRequests:
    """Tests for CheckStopTradingBehaviour._required_mech_requests."""

    def test_pure_arithmetic(self) -> None:
        """The requirement is the livenessRatio-derived value plus the safety margin."""
        behaviour = object.__new__(CheckStopTradingBehaviour)
        with patch.object(
            type(behaviour),
            "synced_timestamp",
            new_callable=PropertyMock,
            return_value=1010,
        ):
            # ceil(max(10, 1010-1000) * 10^18 / 10^18) + 1 = 10 + 1 = 11
            assert (
                behaviour._required_mech_requests(
                    last_ts_checkpoint=1000,
                    liveness_period=10,
                    liveness_ratio=10**18,
                )
                == 11
            )


class TestComputeActivityStatus:
    """Tests for CheckStopTradingBehaviour._compute_activity_status."""

    def _make_behaviour(self) -> CheckStopTradingBehaviour:
        """Create a behaviour instance with pre-set state attributes."""
        behaviour = object.__new__(CheckStopTradingBehaviour)
        behaviour._staking_kpi_request_count = 0
        return behaviour

    def test_not_staked(self) -> None:
        """When service is not staked, returns the all-zero / all-false tuple."""
        behaviour = self._make_behaviour()
        behaviour.service_staking_state = StakingState.UNSTAKED
        mock_context = MagicMock()
        with (
            patch.object(
                type(behaviour),
                "context",
                new_callable=PropertyMock,
                return_value=mock_context,
            ),
            patch.object(behaviour, "wait_for_condition_with_sleep", _noop_gen),
        ):
            gen = behaviour._compute_activity_status()
            with pytest.raises(StopIteration) as exc_info:
                next(gen)
            assert exc_info.value.value == (False, False, 0, 0)

    def test_zero_staking_contract_reads_no_contract(self) -> None:
        """On ``no_staking`` the staking state is not read, so the activity read returns at once."""
        behaviour = self._make_behaviour()
        behaviour._service_staking_state = StakingState.UNSTAKED
        mock_context = MagicMock()
        mock_context.params.staking_contract_address = NULL_ADDRESS
        mock_context.params.on_chain_service_id = 7
        interact = MagicMock(side_effect=AssertionError("contract called"))
        with (
            patch.object(
                type(behaviour),
                "context",
                new_callable=PropertyMock,
                return_value=mock_context,
            ),
            patch.object(behaviour, "_staking_contract_interact", interact),
            patch.object(behaviour, "contract_interact", interact),
        ):
            gen = behaviour._compute_activity_status()
            with pytest.raises(StopIteration) as exc_info:
                next(gen)
        assert exc_info.value.value == (False, False, 0, 0)
        interact.assert_not_called()

    def _staked_status(self, new_regime: bool, activity_target: int) -> tuple:
        """Drive _compute_activity_status for a staked service in the given regime."""
        behaviour = self._make_behaviour()
        behaviour.service_staking_state = StakingState.STAKED
        behaviour.staking_kpi_request_count = 8
        behaviour.service_info = [None, None, [None, 5]]  # type: ignore[assignment]
        behaviour.ts_checkpoint = 1000
        behaviour.liveness_period = 10
        behaviour.liveness_ratio = 10**18
        mock_context = MagicMock()
        mock_context.params.activity_target = activity_target

        with (
            patch.object(
                type(behaviour),
                "context",
                new_callable=PropertyMock,
                return_value=mock_context,
            ),
            patch.object(
                type(behaviour),
                "synced_timestamp",
                new_callable=PropertyMock,
                return_value=1010,
            ),
            patch.object(behaviour, "wait_for_condition_with_sleep", _noop_gen),
            patch.object(behaviour, "_is_new_staking_regime", _return_gen(new_regime)),
        ):
            gen = behaviour._compute_activity_status()
            with pytest.raises(StopIteration) as exc_info:
                next(gen)
            return exc_info.value.value

    def test_old_regime_tracks_on_chain_requirement(self) -> None:
        """Old regime: target is the derived requirement and activity == KPI."""
        # completed = 8 - 5 = 3; required = ceil(max(10,10)) + 1 = 11
        staking_kpi_met, activity_target_met, target, completed = self._staked_status(
            new_regime=False, activity_target=8
        )
        assert completed == 3
        assert target == 11  # the derived on-chain requirement
        assert staking_kpi_met is False  # 3 >= 11
        assert activity_target_met is False  # mirrors the on-chain KPI

    def test_new_regime_tracks_off_chain_target(self) -> None:
        """New regime: target is the off-chain config value, independent of the KPI."""
        # completed = 8 - 5 = 3; off-chain target = 8 ⇒ not met
        staking_kpi_met, activity_target_met, target, completed = self._staked_status(
            new_regime=True, activity_target=8
        )
        assert completed == 3
        assert target == 8  # the off-chain configured target
        assert activity_target_met is False  # 3 >= 8 is False
        # on-chain KPI is still computed independently (3 >= 11 is False here)
        assert staking_kpi_met is False

    def test_new_regime_target_met(self) -> None:
        """New regime: activity target met once completed reaches the off-chain target."""
        # completed = 8 - 5 = 3; lower the target to 2 ⇒ met
        staking_kpi_met, activity_target_met, target, completed = self._staked_status(
            new_regime=True, activity_target=2
        )
        assert completed == 3
        assert target == 2
        assert activity_target_met is True  # 3 >= 2


class TestAsyncAct:
    """Tests for CheckStopTradingBehaviour.async_act."""

    def test_async_act(self) -> None:
        """Drives async_act to completion and asserts the emitted payload fields."""
        behaviour = object.__new__(CheckStopTradingBehaviour)
        behaviour._staking_kpi_request_count = 0
        mock_context = MagicMock()
        mock_context.agent_address = "agent_0"
        mock_set_done = MagicMock()

        sent_payloads = []

        def _capture_send(payload: Any, *args: Any, **kwargs: Any) -> Generator:
            """Capture the payload handed to send_a2a_transaction."""
            sent_payloads.append(payload)
            if False:
                yield  # pragma: no cover

        with (
            patch.object(
                type(behaviour),
                "context",
                new_callable=PropertyMock,
                return_value=mock_context,
            ),
            patch.object(
                type(behaviour),
                "behaviour_id",
                new_callable=PropertyMock,
                return_value="test_behaviour",
            ),
            patch.object(
                behaviour,
                "_compute_stop_trading",
                _return_gen(
                    StopTradingResult(
                        stop=True,
                        staking_kpi_met=True,
                        activity_target_met=False,
                        target=8,
                        completed=9,
                        epoch_start=PERIOD_START,
                    )
                ),
            ),
            patch.object(behaviour, "send_a2a_transaction", _capture_send),
            patch.object(behaviour, "wait_until_round_end", _noop_gen),
            patch.object(behaviour, "set_done", mock_set_done),
        ):
            gen = behaviour.async_act()
            with pytest.raises(StopIteration):
                next(gen)
            mock_set_done.assert_called_once()

        # the StopTradingResult fields must be threaded into the payload verbatim
        # and onto the right kwargs (a swapped kwarg would otherwise pass).
        assert len(sent_payloads) == 1
        payload = sent_payloads[0]
        assert isinstance(payload, CheckStopTradingPayload)
        assert payload.sender == "agent_0"
        assert payload.vote is True
        assert payload.is_staking_kpi_met is True
        assert payload.is_activity_target_met is False
        assert payload.activity_target == 8
        assert payload.activity_completed == 9
        assert payload.epoch_start == PERIOD_START


# A closed market Gamma reports with final prices.
FINAL_MARKET = {"closed": True, "outcomePrices": '["1", "0"]'}


MIN_BET = 1_000_000
# The synced time of the cycle the gate runs in.
SYNCED_AT = 1_791_500_000


class TestComputeStopTradingPaperBudget:
    """Tests for the paper budget gate in _compute_stop_trading."""

    def _compute(
        self,
        tmp_path: Path,
        paper_trading: Any,
        budget: int,
        min_bet: int = MIN_BET,
        reinvest: bool = False,
        gamma: Optional[Dict[str, Any]] = None,
        chatui: Optional[ChatuiConfig] = None,
        strategies_kwargs: Optional[Dict[str, Any]] = None,
        staking_state: StakingState = StakingState.UNSTAKED,
    ) -> Tuple[Any, MagicMock, MagicMock]:
        """Run the gate on a service whose activity check would trade.

        :param tmp_path: the agent's store path.
        :param paper_trading: the paper mode flag as configured.
        :param budget: the paper budget.
        :param min_bet: the smallest bet the strategy places.
        :param reinvest: whether payouts return to the budget.
        :param gamma: the Polymarket answers by request type; by default no market is closed.
        :param chatui: the chat UI config; by default Kelly, as configured.
        :param strategies_kwargs: strategies kwargs besides ``absolute_min_bet_size``.
        :param staking_state: the service's staking state; unstaked by default.
        :return: the gate result, the context and the activity check.
        """
        behaviour = object.__new__(CheckStopTradingBehaviour)
        behaviour._staking_kpi_request_count = 0
        behaviour._service_staking_state = staking_state
        mock_context = MagicMock()
        mock_context.params.disable_trading = False
        mock_context.params.stop_trading_if_staking_kpi_met = False
        mock_context.params.paper_trading = paper_trading
        mock_context.params.paper_budget = budget
        mock_context.params.paper_reinvest = reinvest
        mock_context.params.store_path = tmp_path
        mock_context.params.strategies_kwargs = {
            "absolute_min_bet_size": min_bet,
            **(strategies_kwargs or {}),
        }
        mock_context.state.chatui_config = chatui or ChatuiConfig(
            trading_strategy="kelly_criterion"
        )
        activity = MagicMock(side_effect=_return_gen((False, False, 8, 0)))
        answers = gamma or {"check_closed_markets": {"closed_ids": []}}

        def _send(_behaviour: Any, payload: Dict[str, Any]) -> Generator:
            yield
            return answers[payload["request_type"]]

        with (
            patch.object(type(behaviour), "send_polymarket_connection_request", _send),
            patch.object(
                type(behaviour),
                "context",
                new_callable=PropertyMock,
                return_value=mock_context,
            ),
            patch.object(
                type(behaviour),
                "_v1_mech_lookup_unanswerable",
                new_callable=PropertyMock,
                return_value=False,
            ),
            patch.object(
                type(behaviour),
                "synced_timestamp",
                new_callable=PropertyMock,
                return_value=SYNCED_AT,
            ),
            patch.object(behaviour, "_compute_activity_status", activity),
            patch.object(behaviour, "_prune_unstaked_trades"),
        ):
            gen = behaviour._compute_stop_trading()
            try:
                while True:
                    next(gen)
            except StopIteration as e:
                return e.value, mock_context, activity

    @staticmethod
    def _spend(tmp_path: Path, size: int, fee: int) -> None:
        """Store one paper trade of ``size`` plus ``fee``."""
        store = paper_store(paper_prediction(paper_trade(size=size, fee=fee)))
        (tmp_path / PAPER_TRADES_FILE).write_text(json.dumps(store))

    def test_stop_trading_paper_budget_spent(self, tmp_path: Path) -> None:
        """Below the smallest trade, the cycle stops before any mech request."""
        self._spend(tmp_path, 9_000_000, 500_001)

        result, _, activity = self._compute(tmp_path, True, 10_000_000)

        assert result.stop is True
        activity.assert_not_called()

    def test_stop_trading_paper_budget_spent_stops_a_staked_service_too(
        self, tmp_path: Path
    ) -> None:
        """A spent budget stops a staked service's mech requests as well, its activity target unread."""
        self._spend(tmp_path, 9_000_000, 500_001)

        result, _, activity = self._compute(
            tmp_path, True, 10_000_000, staking_state=StakingState.STAKED
        )

        assert result.stop is True
        assert (result.activity_target_met, result.epoch_start) == (False, None)
        activity.assert_not_called()

    @pytest.mark.parametrize("reinvest, stop", [(True, False), (False, True)])
    def test_stop_trading_paper_payout_reopens_the_gate_when_reinvesting(
        self, tmp_path: Path, reinvest: bool, stop: bool
    ) -> None:
        """A trade that resolved as a win lifts the budget left above the line with reinvest on."""
        self._spend(tmp_path, 9_600_000, 0)
        gamma = {
            "check_closed_markets": {"closed_ids": ["m1"]},
            "fetch_market": FINAL_MARKET,
        }

        result, _, activity = self._compute(
            tmp_path, True, 10_000_000, reinvest=reinvest, gamma=gamma
        )

        assert result.stop is stop
        assert activity.called is not stop
        stored = json.loads((tmp_path / PAPER_TRADES_FILE).read_text())
        resolution = stored["predictions"][0]["resolution"]
        assert resolution["payout"] == 22_857_142
        assert resolution["timestamp"] == SYNCED_AT

    def test_stop_trading_paper_budget_zero(self, tmp_path: Path) -> None:
        """The default budget of 0 stops every cycle."""
        result, _, activity = self._compute(tmp_path, True, 0)

        assert result.stop is True
        activity.assert_not_called()

    @pytest.mark.parametrize("left, stop", [(1_499_999, True), (1_500_000, False)])
    def test_stop_trading_paper_budget_below_min_bet_plus_fee_bound(
        self, tmp_path: Path, left: int, stop: bool
    ) -> None:
        """The cycle stops while the smallest trade plus the largest fee paid cannot fit."""
        self._spend(tmp_path, 10_000_000 - 500_000 - left, 500_000)

        result, _, activity = self._compute(tmp_path, True, 10_000_000)

        assert result.stop is stop
        assert activity.called is not stop

    @pytest.mark.parametrize("largest_fee, stop", [(30_000, True), (20_000, False)])
    def test_stop_trading_paper_budget_of_1_02_usd(
        self, tmp_path: Path, largest_fee: int, stop: bool
    ) -> None:
        """1.02 USD left stops only while the largest stored fee exceeds 0.02 USD."""
        self._spend(tmp_path, 10_000_000 - 1_020_000 - largest_fee, largest_fee)

        result, _, activity = self._compute(tmp_path, True, 10_000_000)

        assert result.stop is stop
        assert activity.called is not stop

    def test_paper_budget_at_smallest_trade_trades(self, tmp_path: Path) -> None:
        """Exactly the smallest trade left still trades."""
        self._spend(tmp_path, 9_000_000, 0)

        result, _, activity = self._compute(tmp_path, True, 10_000_000)

        assert result.stop is False
        activity.assert_called_once()

    @pytest.mark.parametrize("left, stop", [(2_099_999, True), (2_100_000, False)])
    def test_paper_budget_below_kelly_n_bets_min_bets_stops(
        self, tmp_path: Path, left: int, stop: bool
    ) -> None:
        """Kelly with ``n_bets`` of 2 needs two smallest trades left, plus the fee bound."""
        self._spend(tmp_path, 10_000_000 - 100_000 - left, 100_000)

        result, _, activity = self._compute(
            tmp_path,
            True,
            10_000_000,
            chatui=ChatuiConfig(trading_strategy="kelly_criterion"),
            strategies_kwargs={"n_bets": 2},
        )

        assert result.stop is stop
        assert activity.called is not stop

    @pytest.mark.parametrize("left, stop", [(2_999_999, True), (3_000_000, False)])
    def test_paper_budget_below_the_chat_ui_fixed_bet_stops(
        self, tmp_path: Path, left: int, stop: bool
    ) -> None:
        """A fixed bet needs its bet left, as the chat UI sets it."""
        self._spend(tmp_path, 10_000_000 - left, 0)

        result, _, activity = self._compute(
            tmp_path,
            True,
            10_000_000,
            chatui=ChatuiConfig(
                trading_strategy="fixed_bet",
                fixed_bet_size=3_000_000,
                max_bet_size=5_000_000,
            ),
            strategies_kwargs={"bet_amount": 1_000_000},
        )

        assert result.stop is stop
        assert activity.called is not stop

    def test_stop_trading_paper_store_unreadable(self, tmp_path: Path) -> None:
        """A malformed store stops trading, is logged and is left untouched."""
        (tmp_path / PAPER_TRADES_FILE).write_text("{")

        result, context, activity = self._compute(tmp_path, True, 10_000_000)

        assert result.stop is True
        activity.assert_not_called()
        context.logger.error.assert_called_once()
        assert (tmp_path / PAPER_TRADES_FILE).read_text() == "{"

    def test_stop_trading_paper_store_unreadable_with_no_min_bet(
        self, tmp_path: Path
    ) -> None:
        """An unreadable store stops trading even when the smallest trade is 0."""
        (tmp_path / PAPER_TRADES_FILE).write_text("{")

        result, _, activity = self._compute(tmp_path, True, 10_000_000, min_bet=0)

        assert result.stop is True
        activity.assert_not_called()

    def test_stop_trading_paper_store_cannot_be_opened(self, tmp_path: Path) -> None:
        """A store that cannot be opened (OSError) stops trading instead of crashing."""
        (tmp_path / PAPER_TRADES_FILE).mkdir()

        result, context, activity = self._compute(tmp_path, True, 10_000_000)

        assert result.stop is True
        activity.assert_not_called()
        context.logger.error.assert_called_once()

    def test_stop_trading_paper_trade_missing_a_field(self, tmp_path: Path) -> None:
        """A stored trade with no fee stops trading and is logged, instead of crashing."""
        trade = paper_trade()
        del trade["fee"]  # type: ignore[misc]
        store = json.dumps(paper_store(paper_prediction(trade)))
        (tmp_path / PAPER_TRADES_FILE).write_text(store)

        result, context, activity = self._compute(tmp_path, True, 10_000_000_000)

        assert result.stop is True
        activity.assert_not_called()
        context.logger.error.assert_called_once()
        assert (tmp_path / PAPER_TRADES_FILE).read_text() == store

    @pytest.mark.parametrize(
        "prediction",
        [
            paper_prediction(paper_trade(), market={"slug": "will-it-rain"}),
            paper_prediction(paper_trade(price=0)),
        ],
    )
    def test_stop_trading_paper_prediction_unresolvable(
        self, tmp_path: Path, prediction: Any
    ) -> None:
        """A prediction the resolution pass cannot read stops trading and is logged, instead of crashing."""
        store = json.dumps(paper_store(prediction))
        (tmp_path / PAPER_TRADES_FILE).write_text(store)

        result, context, activity = self._compute(
            tmp_path,
            True,
            10_000_000_000,
            gamma={
                "check_closed_markets": {"closed_ids": ["m1"]},
                "fetch_market": FINAL_MARKET,
            },
        )

        assert result.stop is True
        activity.assert_not_called()
        context.logger.error.assert_called_once()
        message = context.logger.error.call_args[0][0]
        assert str(tmp_path / PAPER_TRADES_FILE) in message
        assert (tmp_path / PAPER_TRADES_FILE).read_text() == store

    @pytest.mark.parametrize("flag", [False, MagicMock()])
    def test_paper_flag_off_ignores_budget(self, tmp_path: Path, flag: Any) -> None:
        """With the flag off, or a MagicMock flag, the budget is never consulted."""
        result, _, activity = self._compute(tmp_path, flag, 0)

        assert result.stop is False
        activity.assert_called_once()
        assert not (tmp_path / PAPER_TRADES_FILE).exists()

    @pytest.mark.parametrize("flag", [False, MagicMock()])
    def test_paper_flag_off_leaves_a_trial_store_unresolved(
        self, tmp_path: Path, flag: Any
    ) -> None:
        """With the flag off, a store left from a trial is never resolved or rewritten."""
        store_file = tmp_path / PAPER_TRADES_FILE
        store_file.write_text(json.dumps(paper_store(paper_prediction(paper_trade()))))
        before = store_file.read_text()

        result, _, _ = self._compute(
            tmp_path,
            flag,
            0,
            gamma={
                "check_closed_markets": {"closed_ids": ["m1"]},
                "fetch_market": FINAL_MARKET,
            },
        )

        assert result.stop is False
        assert store_file.read_text() == before


@pytest.mark.parametrize(
    ("strategy", "kwargs", "expected"),
    [
        ("kelly_criterion", {"n_bets": 2}, 2 * MIN_BET),
        ("kelly_criterion_no_conf", {"n_bets": 3}, 3 * MIN_BET),
        ("kelly_criterion", {}, MIN_BET),
        ("kelly_criterion", {"n_bets": "2"}, MIN_BET),
        ("kelly_criterion", {"n_bets": 0}, MIN_BET),
        (
            "kelly_criterion",
            {"n_bets": 2, "floor_balance": 500_000},
            2 * MIN_BET + 500_000,
        ),
        ("fixed_bet", {"bet_amount": 3 * MIN_BET, "max_bet": 2 * MIN_BET}, 2 * MIN_BET),
        ("fixed_bet", {"bet_amount": 3 * MIN_BET}, 3 * MIN_BET),
        ("bet_amount_per_threshold", {"bet_amount": 3 * MIN_BET}, 3 * MIN_BET),
        ("fixed_bet", {}, MIN_BET),
        ("fixed_bet", {"bet_amount": MIN_BET // 2}, MIN_BET),
        ("fixed_bet", {"bet_amount": 3 * MIN_BET, "floor_balance": -1}, 3 * MIN_BET),
        ("another_strategy", {"n_bets": 2, "bet_amount": 3 * MIN_BET}, MIN_BET),
        (None, {"n_bets": 2}, MIN_BET),
        (MagicMock(), {"n_bets": 2}, MIN_BET),
    ],
)
def test_strategy_min_bankroll(
    strategy: Any, kwargs: Dict[str, Any], expected: int
) -> None:
    """Kelly needs n_bets smallest trades, a fixed bet its bet; never less than one smallest trade."""
    assert (
        strategy_min_bankroll(strategy, {"absolute_min_bet_size": MIN_BET, **kwargs})
        == expected
    )

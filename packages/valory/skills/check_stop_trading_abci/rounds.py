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

"""This module contains the rounds for the check stop trading ABCI application."""

import json
from abc import ABC
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Dict, Optional, Set, Tuple, Type, cast

from packages.valory.skills.abstract_round_abci.base import (
    AbciApp,
    AbciAppTransitionFunction,
    AbstractRound,
    AppState,
    BaseSynchronizedData,
    CollectionRound,
    DegenerateRound,
    DeserializedCollection,
    VotingRound,
    get_name,
)
from packages.valory.skills.agent_performance_summary_abci.paper_trades import (
    is_paper_trading,
)
from packages.valory.skills.chatui_abci.models import (
    CHATUI_PARAM_STORE,
    WITHDRAWAL_STATE_IDLE,
    WITHDRAWAL_STATE_KEY,
)
from packages.valory.skills.check_stop_trading_abci.payloads import (
    CheckStopTradingPayload,
)


class Event(Enum):
    """Event enumeration for the check stop trading skill."""

    DONE = "done"
    NONE = "none"
    ROUND_TIMEOUT = "round_timeout"
    NO_MAJORITY = "no_majority"
    SKIP_TRADING = "skip_trading"
    REVIEW_BETS = "review_bets"
    WITHDRAW_POLYMARKET = "withdraw_polymarket"
    WITHDRAW_OMEN = "withdraw_omen"


class SynchronizedData(BaseSynchronizedData):
    """Class to represent the synchronized data.

    This data is replicated by the tendermint application.
    """

    def _get_deserialized(self, key: str) -> DeserializedCollection:
        """Strictly get a collection and return it deserialized."""
        serialized = self.db.get_strict(key)
        return CollectionRound.deserialize_collection(serialized)

    @property
    def last_review_timestamp(self) -> int:
        """Get the last review timestamp."""
        return cast(int, self.db.get("last_review_timestamp", 0))

    @property
    def is_staking_kpi_met(self) -> bool:
        """Get the status of the on-chain staking kpi."""
        return bool(self.db.get("is_staking_kpi_met", False))

    @property
    def is_activity_target_met(self) -> bool:
        """Get whether the off-chain activity target is met (the rotation signal)."""
        return bool(self.db.get("is_activity_target_met", False))

    @property
    def activity_target(self) -> int:
        """Get the per-epoch activity target."""
        activity_target = self.db.get("activity_target", 0)
        if activity_target is None:
            return 0
        return int(activity_target)

    @property
    def activity_completed(self) -> int:
        """Get the mech requests completed this epoch."""
        activity_completed = self.db.get("activity_completed", 0)
        if activity_completed is None:
            return 0
        return int(activity_completed)

    @property
    def epoch_start(self) -> Optional[int]:
        """Get the current staking epoch's checkpoint, ``None`` when unstaked."""
        epoch_start = self.db.get("epoch_start", None)
        return None if epoch_start is None else int(epoch_start)

    @property
    def review_bets_for_selling(self) -> bool:
        """Get the status of the review bets for selling."""
        db_value = self.db.get("review_bets_for_selling", None)
        if not isinstance(db_value, bool):
            return False
        return bool(db_value)


class CheckStopTradingRound(VotingRound):
    """A round for checking stop trading conditions."""

    payload_class = CheckStopTradingPayload
    synchronized_data_class = SynchronizedData
    done_event = Event.SKIP_TRADING
    negative_event = Event.DONE
    none_event = Event.NONE
    no_majority_event = Event.NO_MAJORITY
    selection_key = get_name(SynchronizedData.review_bets_for_selling)
    collection_key = get_name(SynchronizedData.participant_to_votes)

    @property
    def synchronized_data(self) -> SynchronizedData:
        """Return the synchronized data."""
        return SynchronizedData(super().synchronized_data.db)

    @property
    def synced_timestamp(self) -> int:
        """Return the synchronized timestamp across the agents."""
        try:
            return int(
                self.context.state.round_sequence.last_round_transition_timestamp.timestamp()
            )
        except ValueError as e:
            self.context.logger.warning(
                "No round transition has completed yet, e.g. after a Tendermint "
                f"period reset: {e}. Falling back to the local clock."
            )
            return int(datetime.now(timezone.utc).timestamp())

    def should_review_bets(self, is_activity_target_met: bool) -> bool:
        """Check if the bets should be reviewed."""
        if is_paper_trading(self.context.params):
            self.context.logger.info("Position review is off in paper mode")
            return False

        if not is_activity_target_met:
            self.context.logger.info("Activity target is not yet met")
            return False

        if not self.context.params.enable_position_review:
            self.context.logger.info("Position review is disabled")
            return False

        last_review = self.synchronized_data.last_review_timestamp

        return (
            self.synced_timestamp - last_review
            > self.context.params.review_period_seconds
        )

    @staticmethod
    def _read_withdrawal_flag(store_path: Path) -> Tuple[bool, str]:
        """Read the persisted withdrawal flag and state from the chat-UI JSON store.

        Defensive: returns ``(False, "idle")`` if the file is missing, unreadable,
        or contains invalid JSON. The on-disk schema is owned by
        ``chatui_abci/models.py``; this skill only reads it.

        :param store_path: directory containing ``chatui_param_store.json``.
        :return: a ``(withdrawal_mode, withdrawal_state)`` tuple.
        """
        store_file = Path(store_path) / CHATUI_PARAM_STORE
        try:
            with open(store_file, "r") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            return False, WITHDRAWAL_STATE_IDLE
        return (
            bool(data.get("withdrawal_mode", False)),
            str(data.get(WITHDRAWAL_STATE_KEY, WITHDRAWAL_STATE_IDLE)),
        )

    def end_block(self) -> Optional[Tuple[BaseSynchronizedData, Enum]]:
        """Process the end of the block."""
        res = super().end_block()

        if res is None:
            return None

        synchronized_data, event = res

        # No-consensus events flow through unchanged — withdrawal cannot
        # override NONE / NO_MAJORITY because the round needs to retry to
        # reach consensus before any decision branches. We also skip persisting
        # the activity fields below: writing them before the round converges
        # would surface partial/incomplete data on the healthcheck.
        if event in (Event.NONE, Event.NO_MAJORITY):
            return res

        # The persisted ``is_staking_kpi_met`` must come from the payload, not
        # the vote: in the new regime the vote tracks the off-chain activity
        # target while ``is_staking_kpi_met`` stays the on-chain KPI, so the two
        # can legitimately disagree. Single-agent ⇒ a representative payload is
        # authoritative.
        payload = cast(CheckStopTradingPayload, next(iter(self.collection.values())))
        is_activity_target_met = bool(payload.is_activity_target_met)
        self.synchronized_data.update(
            is_staking_kpi_met=bool(payload.is_staking_kpi_met),
            is_activity_target_met=is_activity_target_met,
            activity_target=int(payload.activity_target or 0),
            activity_completed=int(payload.activity_completed or 0),
            epoch_start=payload.epoch_start,
        )

        # Operator-armed withdrawal trumps both SKIP_TRADING and REVIEW_BETS.
        # Without this, a KPI-met agent emits SKIP_TRADING every cycle and
        # the withdrawal flag is never consulted — operator POSTs the
        # endpoint and observes nothing happening. The withdraw intent is
        # "halt and unwind", strictly stronger than "skip because KPI is
        # met" or "review for selling". Once armed, the agent stays in
        # withdrawal mode for the lifetime of the process; only a restart
        # with state==complete triggers the boot-time auto-clear.
        withdrawal_mode, _ = self._read_withdrawal_flag(self.context.params.store_path)
        if withdrawal_mode:
            self.synchronized_data.update(review_bets_for_selling=False)
            withdrawal_event = (
                Event.WITHDRAW_POLYMARKET
                if self.context.params.is_running_on_polymarket
                else Event.WITHDRAW_OMEN
            )
            return synchronized_data, withdrawal_event

        if self.should_review_bets(is_activity_target_met):
            self.context.logger.info(
                "Updating synchronized data to review bets for selling"
            )
            self.synchronized_data.update(review_bets_for_selling=True)
            return self.synchronized_data, Event.REVIEW_BETS

        self.synchronized_data.update(review_bets_for_selling=False)
        return res


class FinishedCheckStopTradingRound(DegenerateRound, ABC):
    """A round that represents check stop trading has finished."""


class FinishedWithSkipTradingRound(DegenerateRound, ABC):
    """A round that represents check stop trading has finished with skip trading."""


class FinishedWithReviewBetsRound(DegenerateRound, ABC):
    """A round that represents check stop trading has finished with review bets."""


class FinishedWithWithdrawalPolymarketRound(DegenerateRound, ABC):
    """A round that represents check stop trading is routing to Polymarket withdrawal."""


class FinishedWithWithdrawalOmenRound(DegenerateRound, ABC):
    """A round that represents check stop trading is routing to Omen withdrawal."""


class CheckStopTradingAbciApp(AbciApp[Event]):  # pylint: disable=too-few-public-methods
    """CheckStopTradingAbciApp

    Initial round: CheckStopTradingRound

    Initial states: {CheckStopTradingRound}

    Transition states:
        0. CheckStopTradingRound
            - done: 1.
            - none: 0.
            - round timeout: 0.
            - no majority: 0.
            - skip trading: 2.
            - review bets: 3.
            - withdraw polymarket: 4.
            - withdraw omen: 5.
        1. FinishedCheckStopTradingRound
        2. FinishedWithSkipTradingRound
        3. FinishedWithReviewBetsRound
        4. FinishedWithWithdrawalPolymarketRound
        5. FinishedWithWithdrawalOmenRound

    Final states: {FinishedCheckStopTradingRound, FinishedWithReviewBetsRound, FinishedWithSkipTradingRound, FinishedWithWithdrawalOmenRound, FinishedWithWithdrawalPolymarketRound}

    Timeouts:
        round timeout: 30.0
    """

    initial_round_cls: Type[AbstractRound] = CheckStopTradingRound
    transition_function: AbciAppTransitionFunction = {
        CheckStopTradingRound: {
            Event.DONE: FinishedCheckStopTradingRound,
            Event.NONE: CheckStopTradingRound,
            Event.ROUND_TIMEOUT: CheckStopTradingRound,
            Event.NO_MAJORITY: CheckStopTradingRound,
            Event.SKIP_TRADING: FinishedWithSkipTradingRound,
            Event.REVIEW_BETS: FinishedWithReviewBetsRound,
            Event.WITHDRAW_POLYMARKET: FinishedWithWithdrawalPolymarketRound,
            Event.WITHDRAW_OMEN: FinishedWithWithdrawalOmenRound,
        },
        FinishedCheckStopTradingRound: {},
        FinishedWithSkipTradingRound: {},
        FinishedWithReviewBetsRound: {},
        FinishedWithWithdrawalPolymarketRound: {},
        FinishedWithWithdrawalOmenRound: {},
    }
    final_states: Set[AppState] = {
        FinishedCheckStopTradingRound,
        FinishedWithSkipTradingRound,
        FinishedWithReviewBetsRound,
        FinishedWithWithdrawalPolymarketRound,
        FinishedWithWithdrawalOmenRound,
    }
    event_to_timeout: Dict[Event, float] = {
        Event.ROUND_TIMEOUT: 30.0,
    }
    db_pre_conditions: Dict[AppState, Set[str]] = {CheckStopTradingRound: set()}
    db_post_conditions: Dict[AppState, Set[str]] = {
        FinishedCheckStopTradingRound: set(),
        FinishedWithSkipTradingRound: set(),
        FinishedWithReviewBetsRound: set(),
        FinishedWithWithdrawalPolymarketRound: set(),
        FinishedWithWithdrawalOmenRound: set(),
    }

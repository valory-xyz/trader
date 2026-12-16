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

"""This module contains the behaviours for the check stop trading skill."""

import json
import math
from typing import (
    Any,
    Dict,
    Generator,
    NamedTuple,
    Optional,
    Set,
    Tuple,
    Type,
    cast,
)

from packages.valory.contracts.agent_mech.contract import AgentMech
from packages.valory.contracts.mech.contract import Mech as MechContract
from packages.valory.skills.abstract_round_abci.base import get_name
from packages.valory.skills.abstract_round_abci.behaviour_utils import BaseBehaviour
from packages.valory.skills.abstract_round_abci.behaviours import AbstractRoundBehaviour
from packages.valory.skills.agent_performance_summary_abci.activity_goal import (
    count_trades_since,
    effective_activity_goal,
    is_valid_activity_goal,
    update_activity_goal,
)
from packages.valory.skills.agent_performance_summary_abci.graph_tooling.predictions_helper import (
    TradingStrategy,
)
from packages.valory.skills.agent_performance_summary_abci.graph_tooling.requests import (
    PolymarketRequestMixin,
)
from packages.valory.skills.agent_performance_summary_abci.models import (
    ActivityGoal,
    is_non_negative_int,
)
from packages.valory.skills.agent_performance_summary_abci.paper_resolutions import (
    resolve_paper_predictions,
)
from packages.valory.skills.agent_performance_summary_abci.paper_trades import (
    is_paper_reinvesting,
    is_paper_trading,
    read_paper_budget,
)
from packages.valory.skills.chatui_abci.models import (
    ACTIVITY_GOAL_FIELD,
    CHATUI_PARAM_STORE,
    apply_chatui_bet_sizes,
)
from packages.valory.skills.check_stop_trading_abci.models import CheckStopTradingParams
from packages.valory.skills.check_stop_trading_abci.payloads import (
    CheckStopTradingPayload,
)
from packages.valory.skills.check_stop_trading_abci.rounds import (
    CheckStopTradingAbciApp,
    CheckStopTradingRound,
)
from packages.valory.skills.mech_interact_abci.states.base import (
    SynchronizedData as MechInteractSynchronizedData,
)
from packages.valory.skills.staking_abci.behaviours import (
    NULL_ADDRESS,
    StakingInteractBaseBehaviour,
    WaitableConditionType,
)
from packages.valory.skills.staking_abci.rounds import StakingState

# Liveness ratio from the staking contract is expressed in calls per 10**18 seconds.
LIVENESS_RATIO_SCALE_FACTOR = 10**18

# A safety margin in case there is a delay between the moment the KPI condition is
# satisfied, and the moment where the checkpoint is called.
REQUIRED_MECH_REQUESTS_SAFETY_MARGIN = 1


# Mirrors the kelly_criterion custom's ``DEFAULT_N_BETS``.
KELLY_DEFAULT_N_BETS = 1
KELLY_STRATEGIES = frozenset(
    {
        TradingStrategy.KELLY_CRITERION.value,
        TradingStrategy.KELLY_CRITERION_NO_CONF.value,
    }
)
FIXED_BET_STRATEGIES = frozenset(
    {
        TradingStrategy.FIXED_BET.value,
        TradingStrategy.BET_AMOUNT_PER_THRESHOLD.value,
    }
)


def _non_negative_int_kwarg(kwargs: Dict[str, Any], key: str, default: int) -> int:
    """Return a strategies kwarg that must be a non-negative int, else ``default``.

    :param kwargs: the strategies kwargs.
    :param key: the kwarg to read.
    :param default: the value when it is missing or not a non-negative int.
    :return: the kwarg's value.
    """
    value = kwargs.get(key, default)
    return value if is_non_negative_int(value) else default


def strategy_min_bankroll(strategy: Any, kwargs: Dict[str, Any]) -> int:
    """Return the bankroll paper mode requires before asking ``strategy`` to size a trade.

    For Kelly this is a conservative cut-off, not a limit Kelly enforces: it
    can size a trade from less.

    :param strategy: the active trading strategy's name.
    :param kwargs: the strategies kwargs, with the chat UI's bet sizes applied.
    :return: the bankroll, in the collateral's base units.
    """
    min_bet = kwargs["absolute_min_bet_size"]
    need = min_bet
    if strategy in KELLY_STRATEGIES:
        need = _non_negative_int_kwarg(kwargs, "n_bets", KELLY_DEFAULT_N_BETS) * min_bet
    elif strategy in FIXED_BET_STRATEGIES:
        bet = _non_negative_int_kwarg(kwargs, "bet_amount", min_bet)
        need = min(bet, _non_negative_int_kwarg(kwargs, "max_bet", bet))
    return _non_negative_int_kwarg(kwargs, "floor_balance", 0) + max(need, min_bet)


class StopTradingResult(NamedTuple):
    """The outcome of a stop-trading evaluation for one cycle.

    ``stop``                — the vote (drives ``SKIP_TRADING`` / ``DONE``).
    ``staking_kpi_met``     — on-chain (livenessRatio-derived) KPI; healthcheck only.
    ``activity_target_met`` — regime-aware "epoch work done"; the rotation signal.
    ``target`` / ``completed`` — per-epoch progress (target source differs by regime).
    ``epoch_start``         - the staking epoch's checkpoint, ``None`` when unstaked
                              or not read this cycle (trading disabled or no mech).
    """

    stop: bool
    staking_kpi_met: bool
    activity_target_met: bool
    target: int
    completed: int
    epoch_start: Optional[int]


class CheckStopTradingBehaviour(StakingInteractBaseBehaviour, PolymarketRequestMixin):
    """A behaviour that checks stop trading conditions."""

    matching_round = CheckStopTradingRound

    def __init__(self, **kwargs: Any) -> None:
        """Initialize the behaviour."""
        super().__init__(**kwargs)
        self._staking_kpi_request_count: int = 0

    @property
    def staking_kpi_request_count(self) -> int:
        """Get the staking KPI request count."""
        return self._staking_kpi_request_count

    @staking_kpi_request_count.setter
    def staking_kpi_request_count(self, staking_kpi_request_count: int) -> None:
        """Set the staking KPI request count."""
        self._staking_kpi_request_count = staking_kpi_request_count

    def _get_staking_kpi_request_count(self) -> WaitableConditionType:
        """Get the request count from the appropriate contract based on configuration."""
        if self.params.use_mech_marketplace:
            mech_contract_id = AgentMech.contract_id
            request_count_callable = "get_request_count"
        else:
            mech_contract_id = MechContract.contract_id
            request_count_callable = "get_requests_count"

        status = yield from self.contract_interact(
            contract_address=self.params.staking_kpi_mech_count_request_address,
            contract_public_id=mech_contract_id,
            contract_callable=request_count_callable,
            data_key="requests_count",
            placeholder=get_name(CheckStopTradingBehaviour.staking_kpi_request_count),
            address=self.synchronized_data.safe_contract_address,
        )
        return status

    @property
    def is_first_period(self) -> bool:
        """Return whether it is the first period of the service."""
        return self.synchronized_data.period_count == 0

    @property
    def params(self) -> CheckStopTradingParams:
        """Return the params."""
        return cast(CheckStopTradingParams, self.context.params)

    @property
    def _v1_mech_lookup_unanswerable(self) -> bool:
        """Whether tool selection's V1 mech lookup would query the zero address, which never answers.

        Mirrors ``StorageManagerBehaviour._v1_mech_lookup_unanswerable`` in
        ``decision_maker_abci``, minus its benchmarking clause: this skill has no
        benchmarking model.

        :return: whether the V1 mech lookup cannot answer.
        """
        is_marketplace_v2 = MechInteractSynchronizedData(
            self.synchronized_data.db
        ).is_marketplace_v2
        return (
            not is_marketplace_v2 and self.params.mech_contract_address == NULL_ADDRESS
        )

    def _required_mech_requests(
        self,
        last_ts_checkpoint: int,
        liveness_period: int,
        liveness_ratio: int,
    ) -> int:
        """The on-chain (livenessRatio-derived) requirement.

        Pure function of already-read inputs — the same arithmetic the on-chain
        KPI has always used, extracted so the reads can be shared with the
        activity-target branch.

        :param last_ts_checkpoint: timestamp of the last checkpoint.
        :param liveness_period: the staking liveness period.
        :param liveness_ratio: the staking liveness ratio.
        :return: the required number of mech requests this epoch.
        """
        return (
            math.ceil(
                max(liveness_period, (self.synced_timestamp - last_ts_checkpoint))
                * liveness_ratio
                / LIVENESS_RATIO_SCALE_FACTOR
            )
            + REQUIRED_MECH_REQUESTS_SAFETY_MARGIN
        )

    def _compute_activity_status(
        self,
    ) -> Generator[None, None, Tuple[bool, bool, int, int]]:
        """Read activity once and derive every coherent quantity for the cycle.

        Returns ``(staking_kpi_met, activity_target_met, target, completed)``:

        * ``staking_kpi_met`` — the ON-CHAIN KPI (livenessRatio-derived), both
          regimes; surfaced on ``/healthcheck`` only.
        * ``activity_target_met`` — the regime-aware "agent has done its epoch
          work" signal that drives the stop vote and Pearl auto-run rotation.
        * ``target`` / ``completed`` — per-epoch progress; ``target`` is the
          off-chain config target in the new regime, the derived on-chain
          requirement in the old.

        Every on-chain read happens exactly once here, so all derived values are
        mutually coherent even if a mech request lands mid-cycle.

        :return: the activity status tuple.
        :yield: contract-read steps.
        """
        yield from self.wait_for_condition_with_sleep(self._check_service_staked)
        self.context.logger.debug(f"{self.service_staking_state=}")
        if self.service_staking_state != StakingState.STAKED:
            return False, False, 0, 0

        # --- single read of every input (shared across KPI + activity target) ---
        yield from self.wait_for_condition_with_sleep(
            self._get_staking_kpi_request_count
        )
        yield from self.wait_for_condition_with_sleep(self._get_service_info)
        yield from self.wait_for_condition_with_sleep(self._get_ts_checkpoint)
        yield from self.wait_for_condition_with_sleep(self._get_liveness_period)
        yield from self.wait_for_condition_with_sleep(self._get_liveness_ratio)

        # ``getServiceInfo()[2]`` is the length-2 ``nonces`` field on both V1 and
        # V2 ⇒ index 1 is the mech-requests count.
        completed = self.staking_kpi_request_count - self.service_info[2][1]
        self.context.logger.debug(f"{completed=}")
        required = self._required_mech_requests(
            self.ts_checkpoint, self.liveness_period, self.liveness_ratio
        )
        self.context.logger.debug(f"{required=}")
        staking_kpi_met = completed >= required

        new_regime = yield from self._is_new_staking_regime()
        if new_regime:
            target = self.params.activity_target
            activity_target_met = completed >= target
        else:
            target = required
            activity_target_met = staking_kpi_met

        self.context.logger.debug(
            f"{staking_kpi_met=} {activity_target_met=} {target=}"
        )
        return staking_kpi_met, activity_target_met, target, completed

    def _read_stored_activity_goal(self) -> Optional[int]:
        """Read the user's goal from the chat-UI store.

        :return: the stored goal, or ``None`` if unset, invalid or unreadable.
        """
        file_path = self.params.store_path / CHATUI_PARAM_STORE
        try:
            with open(file_path, "r") as f:
                store = json.load(f)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as e:
            self.context.logger.warning(
                f"Could not read {file_path}, using the default activity goal: {e}"
            )
            return None
        if not isinstance(store, dict):
            self.context.logger.warning(
                f"{file_path} is not a JSON object, using the default activity goal."
            )
            return None
        goal = store.get(ACTIVITY_GOAL_FIELD)
        if goal is not None and not is_valid_activity_goal(goal):
            self.context.logger.warning(
                f"Invalid stored activity goal {goal!r}, using the default."
            )
            return None
        return goal

    def _evaluate_activity_goal(
        self, stored_goal: Optional[int]
    ) -> Optional[ActivityGoal]:
        """Count this epoch's trades against the effective goal and publish the block.

        :param stored_goal: the goal the user set, or ``None`` if unset.
        :return: the block built, or ``None`` if the trades ledger is unreadable.
        """
        target = effective_activity_goal(stored_goal, self.params.default_activity_goal)
        store_path = self.params.store_path
        period_start = self.ts_checkpoint
        try:
            progress = count_trades_since(store_path, period_start, self.context.logger)
        except (OSError, ValueError) as e:
            self.context.logger.error(
                f"Unusable trades ledger, treating the activity goal as not met: {e}"
            )
            return None
        return update_activity_goal(
            store_path,
            target,
            progress,
            period_start,
            self.synced_timestamp,
            self.context.logger,
        )

    def _prune_unstaked_trades(self) -> None:
        """Drop the trades ledger, which has no epoch to count against when unstaked."""
        try:
            count_trades_since(
                self.params.store_path, self.synced_timestamp, self.context.logger
            )
        except (OSError, ValueError) as e:
            self.context.logger.warning(f"Could not prune the trades ledger: {e}")

    def _paper_budget_blocks_trading(self) -> Generator[None, None, bool]:
        """Return whether the paper budget left is below the strategy's minimum bankroll plus the fee bound, or cannot tell.

        Resolutions are filled in first, so with reinvest on a payout can reopen the gate.

        :return: whether the cycle must stop before its mech request.
        :yield: framework yields around the Gamma lookups.
        """
        if not is_paper_trading(self.params):
            return False
        yield from resolve_paper_predictions(
            self.params.store_path,
            self.send_polymarket_request,
            self.synced_timestamp,
            self.context.logger,
        )
        paper_budget = read_paper_budget(
            self.params.store_path,
            self.params.paper_budget,
            is_paper_reinvesting(self.params),
            self.context.logger,
        )
        if paper_budget is None:
            return True
        chatui_config = self.context.state.chatui_config
        strategy = chatui_config.trading_strategy
        min_bankroll = strategy_min_bankroll(
            strategy,
            apply_chatui_bet_sizes(
                self.context.params.strategies_kwargs, chatui_config
            ),
        )
        if paper_budget.left < min_bankroll + paper_budget.fee_bound:
            self.context.logger.info(
                f"Paper budget left ({paper_budget.left}) is below the minimum "
                f"bankroll for {strategy} ({min_bankroll}) plus the fee bound "
                f"({paper_budget.fee_bound}): skipping trading."
            )
            return True
        return False

    def _compute_stop_trading(self) -> Generator[None, None, StopTradingResult]:
        """Compute the stop-trading decision and the activity signals for the cycle.

        :return: the :class:`StopTradingResult` for this cycle.
        :yield: contract-read steps.
        """
        self.context.logger.debug(f"{self.params.disable_trading=}")
        no_mech = not self.params.disable_trading and self._v1_mech_lookup_unanswerable
        if no_mech:
            self.context.logger.warning(
                "No mech is configured (mech_contract_address="
                f"{self.params.mech_contract_address}): skipping trading."
            )
        if (
            self.params.disable_trading
            or no_mech
            or (yield from self._paper_budget_blocks_trading())
        ):
            return StopTradingResult(
                stop=True,
                staking_kpi_met=False,
                activity_target_met=False,
                target=0,
                completed=0,
                epoch_start=None,
            )

        (
            staking_kpi_met,
            activity_target_met,
            target,
            completed,
        ) = yield from self._compute_activity_status()
        self.context.logger.debug(f"{self.params.stop_trading_if_staking_kpi_met=}")
        # NOTE: gates on activity_target_met (not the on-chain KPI) and, when
        # staked, the activity goal. See StopTradingResult.
        stop = self.params.stop_trading_if_staking_kpi_met and activity_target_met

        # An evicted service only redeems while it is evicted.
        if self.service_staking_state == StakingState.EVICTED:
            self.context.logger.warning("Service is evicted: skipping trading.")
            stop = True

        epoch_start = None
        # Unstaked services have no epoch to count trades against.
        if self.service_staking_state != StakingState.STAKED:
            self._prune_unstaked_trades()
        else:
            epoch_start = self.ts_checkpoint
            stored_goal = self._read_stored_activity_goal()
            goal = self._evaluate_activity_goal(stored_goal)
            stop = stop and goal is not None and goal.is_met
            if goal is not None:
                self.context.logger.info(
                    f"Activity goal: target={goal.target} (user_goal={stored_goal}, "
                    f"default_activity_goal={self.params.default_activity_goal}), "
                    f"progress={goal.progress}, period_start={goal.period_start}, "
                    f"goal_met={goal.is_met}, {activity_target_met=}, "
                    f"stop_trading={stop}"
                )

        return StopTradingResult(
            stop, staking_kpi_met, activity_target_met, target, completed, epoch_start
        )

    def async_act(self) -> Generator:
        """Do the action."""
        with self.context.benchmark_tool.measure(self.behaviour_id).local():
            result = yield from self._compute_stop_trading()
            stop_trading = result.stop
            self.context.logger.info(f"Computed {stop_trading=}")
            payload = CheckStopTradingPayload(
                self.context.agent_address,
                result.stop,
                is_staking_kpi_met=result.staking_kpi_met,
                is_activity_target_met=result.activity_target_met,
                activity_target=result.target,
                activity_completed=result.completed,
                epoch_start=result.epoch_start,
            )

        with self.context.benchmark_tool.measure(self.behaviour_id).consensus():
            yield from self.send_a2a_transaction(payload)
            yield from self.wait_until_round_end()
            self.set_done()


class CheckStopTradingRoundBehaviour(AbstractRoundBehaviour):
    """This behaviour manages the consensus stages for the check stop trading behaviour."""

    initial_behaviour_cls = CheckStopTradingBehaviour
    abci_app_cls = CheckStopTradingAbciApp
    behaviours: Set[Type[BaseBehaviour]] = {CheckStopTradingBehaviour}  # type: ignore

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

"""This module contains the models for the skill."""

import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from string import Template
from typing import (
    Any,
    Callable,
    Dict,
    FrozenSet,
    List,
    NamedTuple,
    Optional,
    Set,
    Tuple,
    Type,
    Union,
    cast,
)

from aea.exceptions import enforce
from aea.skills.base import Model, SkillContext
from hexbytes import HexBytes
from web3.constants import HASH_ZERO
from web3.types import BlockIdentifier

from packages.valory.connections.polymarket_client.request_types import (
    CLOB_UNREACHABLE,
)
from packages.valory.contracts.multisend.contract import MultiSendOperation
from packages.valory.skills.abstract_round_abci.base import AbciApp
from packages.valory.skills.abstract_round_abci.models import (
    ApiSpecs,
)
from packages.valory.skills.abstract_round_abci.models import (
    BenchmarkTool as BaseBenchmarkTool,
)
from packages.valory.skills.abstract_round_abci.models import Requests as BaseRequests
from packages.valory.skills.abstract_round_abci.models import (
    TypeCheckMixin,
)
from packages.valory.skills.agent_performance_summary_abci.feed import Field
from packages.valory.skills.agent_performance_summary_abci.models import (
    AgentPerformanceSummaryParams,
)
from packages.valory.skills.chatui_abci.models import RowsKey
from packages.valory.skills.chatui_abci.models import SharedState as ChatUISharedState
from packages.valory.skills.decision_maker_abci.policy import EGreedyPolicy
from packages.valory.skills.decision_maker_abci.redeem_info import (
    INVALID_MARKET_ANSWER,
    Trade,
)
from packages.valory.skills.decision_maker_abci.rounds import DecisionMakerAbciApp
from packages.valory.skills.market_manager_abci.bets import Bet
from packages.valory.skills.market_manager_abci.graph_tooling.utils import (
    WithdrawablePosition,
)
from packages.valory.skills.market_manager_abci.models import (
    MarketManagerParams,
    Subgraph,
)
from packages.valory.skills.mech_interact_abci.models import (
    Params as MechInteractParams,
)
from packages.valory.skills.mech_interact_abci.models import (
    SharedState as MechInteractSharedState,
)

FromBlockMappingType = Dict[HexBytes, Union[int, str]]
ClaimParamsType = Tuple[List[bytes], List[str], List[int], List[bytes]]


RE_CONTENT_IN_BRACKETS = r"\{([^}]*)\}"
REQUIRED_BET_TEMPLATE_KEYS = {"yes", "no", "question"}
DEFAULT_FROM_BLOCK = "earliest"
ZERO_HEX = HASH_ZERO[2:]
ZERO_BYTES = bytes.fromhex(ZERO_HEX)
STRATEGY_KELLY_CRITERION = "kelly_criterion"
L0_START_FIELD = "l0_start"
L1_START_FIELD = "l1_start"
L0_END_FIELD = "l0_end"
L1_END_FIELD = "l1_end"
YES = "yes"
NO = "no"
MAX_AGENT_RELEASE_VERSION_LEN = 64


class PromptTemplate(Template):
    """A prompt template."""

    delimiter = "@"


Requests = BaseRequests
BenchmarkTool = BaseBenchmarkTool


@dataclass
class LiquidityInfo:
    """The structure to have liquidity information before and after a bet is done"""

    # Liquidity of tokens for option 0, before placing the bet
    l0_start: Optional[int] = None
    # Liquidity of tokens for option 1, before placing the bet
    l1_start: Optional[int] = None
    # Liquidity of tokens for option 0, after placing the bet
    l0_end: Optional[int] = None
    # Liquidity of tokens for option 1, after placing the bet
    l1_end: Optional[int] = None

    def validate_start_information(self) -> Tuple[int, int]:
        """Check if the start liquidity information is complete, otherwise raise an error."""
        if self.l0_start is None or self.l1_start is None:
            raise ValueError("The liquidity information is incomplete!")
        # return the values for type checking purposes (`mypy` would complain that they might be `None` otherwise)
        return self.l0_start, self.l1_start

    def validate_end_information(self) -> Tuple[int, int]:
        """Check if the end liquidity information is complete, otherwise raise an error."""
        if self.l0_end is None or self.l1_end is None:
            raise ValueError("The liquidity information is incomplete!")
        # return the values for type checking purposes (`mypy` would complain that they might be `None` otherwise)
        return self.l0_end, self.l1_end

    def get_new_prices(self, liquidity_constants: List[float]) -> List[float]:
        """Calculate and return the new prices based on the end liquidity and the liquidity constants of the market."""
        l0_end, l1_end = self.validate_end_information()
        new_p0 = liquidity_constants[0] / l0_end
        new_p1 = liquidity_constants[1] / l1_end
        return [new_p0, new_p1]

    def get_end_liquidity(self) -> List[int]:
        """Return the end liquidity."""
        l0_end, l1_end = self.validate_end_information()
        return [l0_end, l1_end]


@dataclass
class RedeemingProgress:
    """A structure to keep track of the redeeming check progress."""

    trades: Set[Trade] = field(default_factory=set)
    utilized_tools: Dict[str, str] = field(default_factory=dict)
    policy: Optional[EGreedyPolicy] = None
    claimable_amounts: Dict[HexBytes, int] = field(default_factory=dict)
    earliest_block_number: int = 0
    event_filtering_batch_size: int = 0
    check_started: bool = False
    check_from_block: BlockIdentifier = "earliest"
    check_to_block: BlockIdentifier = "latest"
    cleaned: bool = False
    payouts: Dict[str, int] = field(default_factory=dict)
    unredeemed_trades: Dict[str, int] = field(default_factory=dict)
    claim_started: bool = False
    claim_from_block: BlockIdentifier = "earliest"
    claim_to_block: BlockIdentifier = "latest"
    answered: list = field(default_factory=list)
    claiming_condition_ids: List[str] = field(default_factory=list)
    claimed_condition_ids: List[str] = field(default_factory=list)
    # the trades fetch gave up, so the check may have missed positions
    trades_fetch_failed: bool = False

    @property
    def check_finished(self) -> bool:
        """Whether the check has finished."""
        return self.check_started and self.check_from_block == self.check_to_block

    @property
    def claim_finished(self) -> bool:
        """Whether the claiming has finished."""
        return self.claim_started and self.claim_from_block == self.claim_to_block

    @property
    def claiming_payouts(self) -> List[Tuple[str, int]]:
        """Get the question and the payout, in wei, of each market being claimed."""
        claiming = set(self.claiming_condition_ids)
        payouts = []
        for trade in self.trades:
            condition = trade.fpmm.condition
            if condition.id.to_0x_hex() not in claiming:
                continue
            amount = self.claimable_amounts.get(condition.id, 0)
            # An invalid market pays each outcome an equal share.
            if trade.fpmm.current_answer_index == INVALID_MARKET_ANSWER:
                amount //= condition.outcomeSlotCount
            payouts.append((trade.fpmm.title, amount))
        return payouts

    @property
    def claim_params(self) -> Optional[ClaimParamsType]:
        """The claim parameters, prepared for the `claimWinnings` call."""
        history_hashes = []
        addresses = []
        bonds = []
        answers = []
        try:
            for i, answer in enumerate(reversed(self.answered)):
                # history_hashes second-last-to-first, the hash of each history entry, calculated as described here:
                # https://realitio.github.io/docs/html/contract_explanation.html#answer-history-entries.
                if i == len(self.answered) - 1:
                    history_hashes.append(ZERO_BYTES)
                else:
                    history_hashes.append(self.answered[i + 1]["args"]["history_hash"])

                # last-to-first, the address of each answerer or commitment sender
                addresses.append(answer["args"]["user"])
                # last-to-first, the bond supplied with each answer or commitment
                bonds.append(answer["args"]["bond"])
                # last-to-first, each answer supplied, or commitment ID if the answer was supplied with commit->reveal
                answers.append(answer["args"]["answer"])
        except KeyError:
            return None

        return history_hashes, addresses, bonds, answers


class PaperStrategyCall(NamedTuple):
    """A sizing call's period, input kwargs and result, as the paper store keeps them."""

    period: int
    kwargs: Dict[str, Any]
    results: Dict[str, Any]


@dataclass
class UnresolvedOrder:
    """A Polymarket sell order whose outcome is not known yet."""

    token_id: str
    shares: float
    order_id: str
    # Shares that this order or earlier sells may have sold without a recorded fill.
    unrecorded: float


class SharedState(ChatUISharedState, MechInteractSharedState):
    """Keep the current shared state of the skill."""

    abci_app_cls: Type[AbciApp] = DecisionMakerAbciApp  # type: ignore

    def __init__(self, *args: Any, skill_context: SkillContext, **kwargs: Any) -> None:
        """Initialize the state."""
        super().__init__(*args, skill_context=skill_context, **kwargs)
        self.redeeming_progress: RedeemingProgress = RedeemingProgress()
        # Process-lifetime cache for the staking-regime detection seam
        # (``staking_abci.behaviours.StakingInteractBaseBehaviour._is_new_staking_regime``).
        # Lives here, NOT on ``staking_abci``'s SharedState: in the composed agent
        # there is exactly one live ``context.state`` instance shared by every
        # sub-skill — ``trader_abci.SharedState`` (MRO includes
        # ``decision_maker_abci.models.SharedState``). The sub-skill SharedState
        # subclasses are never instantiated as the live state, so a field placed
        # there would ``AttributeError`` on the live instance. ``None`` = not yet
        # detected; set once per process (Pearl restarts on a contract switch).
        self.staking_regime_is_new: Optional[bool] = None
        # The feed cards of a Polymarket redeem tx, written once it settles.
        self.polymarket_payouts_to_record: List[List[Field]] = []
        # The positions a builder redeem was sent for, by condition id, until
        # the positions API stops listing them as redeemable.
        self.polymarket_builder_redeems_pending: Dict[str, List[Dict[str, Any]]] = {}
        # Whether this withdrawal's one feed card was written.
        self.positions_sold_recorded: bool = False
        # The positions API can list just-moved positions in neither wallet for a while.
        self.position_move_submitted: bool = False
        # Token ids the withdrawal has moved for selling and not sold yet.
        self.withdrawal_unsold_positions: FrozenSet[str] = frozenset()
        # Whether the withdrawal's last read of the Safe had a row it could not read.
        self.withdrawal_has_unreadable_position: bool = False
        # The withdrawal's fills and errors that could not be saved yet, by store key.
        self.withdrawal_unsaved_records: Dict[RowsKey, List[Dict[str, Any]]] = {}
        self.polymarket_unresolved_orders: List[UnresolvedOrder] = []
        # Shares, by token id, that may be sold without a recorded fill; noted before each sell.
        self.polymarket_unanswered_sells: Dict[str, float] = {}
        # Settled Omen sweeps whose sales are not recorded yet, by tx hash.
        self.omen_unread_sales: List[str] = []
        # Positions of Omen sweeps that have not reached their settlement step, by token id.
        self.omen_unsettled_positions: Dict[str, WithdrawablePosition] = {}
        # Omen positions that a sweep may have sold without settling, by token id.
        self.omen_lost_sales: Dict[str, WithdrawablePosition] = {}
        # Keys of the last paper trade (period_count, bet id, token id), prediction
        # (period_count, bet id) and ranking (period_count, request id) this run
        # recorded, so a re-entered round records none twice. In memory: the period
        # count restarts with the agent but the store does not.
        self.last_paper_trade_key: Optional[Tuple[int, str, str]] = None
        self.last_paper_prediction_key: Optional[Tuple[int, str]] = None
        self.last_paper_ranking_key: Optional[Tuple[int, Optional[str]]] = None
        # The last sizing call, for the paper store.
        self.paper_strategy_call: Optional[PaperStrategyCall] = None
        self.strategy_to_filehash: Dict[str, str] = {}
        self.strategies_executables: Dict[str, Tuple[str, str]] = {}
        self.in_flight_req: bool = False
        self.req_to_callback: Dict[str, Callable] = {}
        self.mock_data: Optional[BenchmarkingMockData] = None
        # a mapping from market id to scaled liquidity measure
        # also used for the benchmarking mode
        self.liquidity_cache: Dict[str, float] = {}
        # list with the simulated timestamps for the benchmarking mode
        self.simulated_days: List[int] = []
        self.simulated_days_idx: int = 0
        # latest liquidity information (only relevant to the benchmarking mode)
        self.liquidity_amounts: Dict[str, List[int]] = {}
        self.liquidity_prices: Dict[str, List[float]] = {}
        # whether this is the last run of the benchmarking mode
        self.last_benchmarking_has_run: bool = False
        # the mapping from bet id to the row number in the dataset
        # the key is the market id/question_id
        self.bet_id_row_manager: Dict[str, List[int]] = {}
        # mech call counter for benchmarking behaviour
        self.benchmarking_mech_calls: int = 0
        # whether the mech response round timed out
        self.mech_timed_out: bool = False
        # consecutive failed order-book fetches, and when the run of failures began
        self.orderbook_failures: int = 0
        self.orderbook_failing_since: Optional[int] = None
        # set when a decision could not reach the CLOB; cleared by BlacklistingBehaviour
        self.orderbook_fetch_failed: bool = False
        # final_tx_hash of the most recent tx whose post-bet bookkeeping
        # was already applied by `PostBetUpdateBehaviour`. Guards against
        # double-mutation when `PostBetUpdateRound` self-loops on
        # NO_MAJORITY / ROUND_TIMEOUT: the local bet mutations
        # (queue_status, invested_amount, processed_timestamp) are not
        # consensus-replicated, so re-running the behaviour would advance
        # them twice.
        self.post_bet_update_applied_tx_hash: Optional[str] = None

    def record_orderbook_fetch(self, reached: bool, timestamp: int) -> None:
        """Count a fetch that could not reach the CLOB; one that did resets the count.

        :param reached: False when the connection flagged the CLOB unreachable.
        :param timestamp: when the fetch was made, in unix seconds.
        """
        if reached:
            self.orderbook_failures = 0
            self.orderbook_failing_since = None
            return
        if self.orderbook_failures == 0:
            self.orderbook_failing_since = timestamp
        self.orderbook_failures += 1

    def record_orderbook_response(
        self, response: Any, timestamp: int
    ) -> Tuple[Optional[str], bool]:
        """Count an order-book response towards the CLOB's status.

        :param response: the connection's response to the fetch.
        :param timestamp: when the fetch was made, in unix seconds.
        :return: why the book is unreadable (None when it was read), and whether
            the CLOB was reached (not flagged unreachable).
        """
        if isinstance(response, dict):
            reached = not response.get(CLOB_UNREACHABLE)
            error = response.get("error")
            error = str(error) if error else None
        else:
            reached = response is not None
            error = "no response" if response is None else f"unexpected {response!r}"
        self.record_orderbook_fetch(reached, timestamp)
        return error, reached

    def is_orderbook_unavailable(self, threshold: int) -> bool:
        """Whether enough consecutive book fetches failed to call the CLOB unreachable.

        :param threshold: the number of consecutive failures that make it unreachable.
        :return: whether the order books are unavailable.
        """
        return self.orderbook_failures >= threshold

    @property
    def mock_question_id(self) -> Any:
        """Get the mock question id."""
        mock_data = self.mock_data
        if mock_data is None:
            raise ValueError("The mock data have not been set!")
        return mock_data.id

    def _get_liquidity_info(
        self, liquidity_data: Union[Dict[str, List[int]], Dict[str, List[float]]]
    ) -> Any:
        """Get the current liquidity information from the given data."""
        _id = self.mock_question_id
        if _id not in liquidity_data:
            raise ValueError(
                f"There are no liquidity information for benchmarking mock data with question id {_id!r}."
            )
        return liquidity_data[_id]

    @property
    def current_liquidity_prices(self) -> List[float]:
        """Return the current liquidity prices."""
        return self._get_liquidity_info(self.liquidity_prices)

    @current_liquidity_prices.setter
    def current_liquidity_prices(self, value: List[float]) -> None:
        """Set the current liquidity prices."""
        self.liquidity_prices[self.mock_question_id] = value

    @property
    def current_liquidity_amounts(self) -> List[int]:
        """Return the current liquidity amounts."""
        return self._get_liquidity_info(self.liquidity_amounts)

    @current_liquidity_amounts.setter
    def current_liquidity_amounts(self, value: List[int]) -> None:
        """Set the current liquidity amounts."""
        self.liquidity_amounts[self.mock_question_id] = value

    def _initialize_simulated_now_timestamps(
        self, bets: List[Bet], safe_voting_range: int
    ) -> None:
        """Creates the list of simulated days for the benchmarking mode"""
        self.simulated_days_idx = 0
        # Find the maximum timestamp from openingTimestamp field
        max_timestamp = max(bet.openingTimestamp for bet in bets)
        # adding some time range to allow voting
        # in the sampling round the within_safe condition is designed to check
        # the openingtimestamp of the market strickly less than the safe voting range
        # so we need to create a timestamp that passes this condition for the max openingtimestamp
        max_timestamp = max_timestamp - safe_voting_range - 1

        # Get current timestamp
        now_timestamp = int(time.time())
        max_date = datetime.fromtimestamp(max_timestamp, tz=timezone.utc)
        current_date = datetime.fromtimestamp(now_timestamp, tz=timezone.utc)
        self.context.logger.info(
            f"Simulating timestamps between {current_date} and {max_date}"
        )
        # Generate list of timestamps with one day intervals
        timestamps = list(range(now_timestamp, max_timestamp + 1, 24 * 60 * 60))
        self.context.logger.info(f"Simulated timestamps: {timestamps}")
        self.simulated_days = timestamps

    def increase_one_day_simulation(self) -> None:
        """Increased the index used for the current simulated day."""
        self.simulated_days_idx += 1

    def check_benchmarking_finished(self) -> bool:
        """Checks if we simulated already all days."""
        return self.simulated_days_idx >= len(self.simulated_days)

    def get_simulated_now_timestamp(
        self, bets: List[Bet], safe_voting_range: int
    ) -> int:
        """Gets the current simulated day timestamp."""
        if len(self.simulated_days) == 0:
            self._initialize_simulated_now_timestamps(bets, safe_voting_range)

        return self.simulated_days[self.simulated_days_idx]

    def setup(self) -> None:
        """Set up the model."""
        super().setup()
        params = self.context.params
        self.redeeming_progress.event_filtering_batch_size = (
            params.event_filtering_batch_size
        )
        self.strategy_to_filehash = {
            value: key
            for key, values in params.file_hash_to_strategies.items()
            for value in values
        }
        selected_strategy = params.trading_strategy
        strategy_exec = self.strategy_to_filehash.keys()
        if selected_strategy not in strategy_exec:
            raise ValueError(
                f"The selected trading strategy {selected_strategy} "
                f"is not in the strategies' executables {strategy_exec}."
            )


def extract_keys_from_template(delimiter: str, template: str) -> Set[str]:
    """Extract the keys from a string template, given the delimiter."""
    # matches the placeholders of the template's keys
    pattern = re.escape(delimiter) + RE_CONTENT_IN_BRACKETS
    keys = re.findall(pattern, template)
    return set(keys)


def check_prompt_template(bet_prompt_template: PromptTemplate) -> None:
    """Check if the keys required for a bet are given in the provided prompt's template."""
    delimiter = bet_prompt_template.delimiter
    template_keys = extract_keys_from_template(delimiter, bet_prompt_template.template)
    if template_keys != REQUIRED_BET_TEMPLATE_KEYS:
        example_key = (REQUIRED_BET_TEMPLATE_KEYS - template_keys).pop()
        n_found = len(template_keys)
        found = "no keys" if n_found == 0 else f"keys {template_keys}"
        raise ValueError(
            f"The bet's template should contain exclusively the following keys: {REQUIRED_BET_TEMPLATE_KEYS}.\n"
            f"Found {found} instead in the given template:\n{bet_prompt_template.template!r}\n"
            f"Please make sure that you are using the right delimiter {delimiter!r} for the prompt's template.\n"
            f"For example, to parametrize {example_key!r} you may use "
            f"'{delimiter}{{{example_key}}}'"
        )


def usable_agent_release_version(value: Any) -> Optional[str]:
    """Return the stripped release tag when it is usable, else ``None``."""
    if not isinstance(value, str):
        return None
    tag = value.strip()
    return tag if tag and len(tag) <= MAX_AGENT_RELEASE_VERSION_LEN else None


def _raise_incorrect_config(key: str, values: Any) -> None:
    """Raise a `ValueError` for incorrect configuration of a nested_list workaround."""
    raise ValueError(
        f"The given configuration for {key!r} is incorrectly formatted: {values}!"
        "The value is expected to be a list of lists that can be represented as a dictionary."
    )


class DecisionMakerParams(
    MarketManagerParams, MechInteractParams, AgentPerformanceSummaryParams
):
    """Decision maker's parameters."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Initialize the parameters' object."""

        # do not pop the registry and metadata addresses, because they are also required for the `MechInteractParams`
        agent_registry_address: Optional[str] = kwargs.get(
            "agent_registry_address", None
        )
        enforce(
            agent_registry_address is not None,
            "Agent registry address not specified!",
        )
        agent_registry_address = cast(str, agent_registry_address)

        # V1-only operator allowlist applied in `_get_mech_tools`. On the V2
        # marketplace path the suitability classifier in
        # `behaviours/tool_selection.py::_fetch_mech_manifests` replaces it
        # and this set is loaded but unused.
        self.mech_marketplace_v1_suitable_tools: FrozenSet[str] = frozenset(
            str(tool).lower()
            for tool in self._ensure(
                "mech_marketplace_v1_suitable_tools", kwargs, List[str]
            )
        )

        # the number of days to sample bets from
        self.sample_bets_closing_days: int = self._ensure(
            "sample_bets_closing_days", kwargs, int
        )
        if self.sample_bets_closing_days <= 0:
            msg = "The number of days to sample bets from must be positive!"
            raise ValueError(msg)

        self.declined_market_cooldown: int = self._ensure(
            "declined_market_cooldown", kwargs, int
        )
        if self.declined_market_cooldown < 0:
            msg = "The declined market cooldown must not be negative!"
            raise ValueError(msg)

        self.orderbook_unavailable_threshold: int = self._ensure(
            "orderbook_unavailable_threshold", kwargs, int
        )
        if self.orderbook_unavailable_threshold < 1:
            msg = "The order book unavailable threshold must be at least 1!"
            raise ValueError(msg)

        # Optional, Polymarket-only live-CLOB bid-ask spread band. Defaults
        # 0.0 / 1.0 widen the band to the full [0, 1] range = no-op.
        self.polymarket_spread_min: float = self._ensure(
            "polymarket_spread_min", kwargs, float
        )
        self.polymarket_spread_max: float = self._ensure(
            "polymarket_spread_max", kwargs, float
        )
        if self.polymarket_spread_min > self.polymarket_spread_max:
            msg = (
                f"polymarket_spread_min ({self.polymarket_spread_min}) must be "
                f"<= polymarket_spread_max ({self.polymarket_spread_max})"
            )
            raise ValueError(msg)

        # the trading strategy to use for placing bets
        self.trading_strategy: str = self._ensure("trading_strategy", kwargs, str)
        self.use_fallback_strategy: bool = self._ensure(
            "use_fallback_strategy", kwargs, bool
        )
        self.tools_accuracy_hash: str = self._ensure("tools_accuracy_hash", kwargs, str)
        self._prompt_template: str = self._ensure("prompt_template", kwargs, str)
        check_prompt_template(self.prompt_template)
        self.dust_threshold: int = self._ensure("dust_threshold", kwargs, int)
        self.conditional_tokens_address: str = self._ensure(
            "conditional_tokens_address", kwargs, str
        )
        self.realitio_proxy_address: str = self._ensure(
            "realitio_proxy_address", kwargs, str
        )
        self.realitio_address: str = self._ensure("realitio_address", kwargs, str)
        # this is the maximum batch size that will be used when filtering blocks for events.
        # increasing this number allows for faster filtering operations,
        # but also increases the chances of getting a timeout error from the RPC
        self.event_filtering_batch_size: int = self._ensure(
            "event_filtering_batch_size", kwargs, int
        )
        self.reduce_factor: float = self._ensure("reduce_factor", kwargs, float)
        # the minimum batch size for redeeming operations, this is added to avoid the batch size to be too small
        self.minimum_batch_size: int = self._ensure("minimum_batch_size", kwargs, int)
        self.max_filtering_retries: int = self._ensure(
            "max_filtering_retries", kwargs, int
        )
        # this is the max number of redeeming operations that will be batched on a single multisend transaction.
        # increasing this number equals fewer fees but more chances for the transaction to fail
        self.redeeming_batch_size: int = self._ensure(
            "redeeming_batch_size", kwargs, int
        )
        self.redeem_round_timeout: float = self._ensure(
            "redeem_round_timeout", kwargs, float
        )
        self.withdrawal_round_timeout: float = self._ensure(
            "withdrawal_round_timeout", kwargs, float
        )
        # a slippage in the range of [0, 1] to apply to the `minOutcomeTokensToBuy` when buying shares on a fpmm
        self._slippage: float = 0.0
        self.slippage: float = self._ensure("slippage", kwargs, float)
        # Omenstrat withdrawal sweep parameters.
        # `withdrawal_slippage`: extra headroom on `maxOutcomeTokensToSell` for
        # sells through FPMM.sell (ceiling-direction; see omen_withdraw.py).
        # `withdrawal_return_buffer`: shrink `n_estimate` when sizing the
        # returnAmount to stay below the headroom-cap (avoids step-2 halving
        # loops in calcSellAmount).
        # `dust_epsilon_wxdai`: positions whose `balance * marginal_price`
        # (wxDAI wei) falls below this are skipped as dust.
        self.withdrawal_slippage: float = self._ensure(
            "withdrawal_slippage", kwargs, float
        )
        self.withdrawal_return_buffer: float = self._ensure(
            "withdrawal_return_buffer", kwargs, float
        )
        self.dust_epsilon_wxdai: int = self._ensure("dust_epsilon_wxdai", kwargs, int)
        self.epsilon: float = self._ensure("policy_epsilon", kwargs, float)
        self.tool_accuracy_prior_requests: int = self._ensure(
            "tool_accuracy_prior_requests", kwargs, int
        )
        if self.tool_accuracy_prior_requests < 0:
            raise ValueError(
                "`tool_accuracy_prior_requests` must not be negative, "
                f"got {self.tool_accuracy_prior_requests}."
            )
        EGreedyPolicy.prior_requests = self.tool_accuracy_prior_requests
        self.agent_registry_address: str = agent_registry_address
        self.tool_punishment_multiplier: int = self._ensure(
            "tool_punishment_multiplier", kwargs, int
        )
        self.contract_timeout: float = self._ensure("contract_timeout", kwargs, float)
        self.file_hash_to_strategies: Dict[str, List[str]] = self._ensure(
            "file_hash_to_strategies", kwargs, Dict[str, List[str]]
        )
        self.strategies_kwargs: Dict[str, Any] = self._ensure(
            "strategies_kwargs", kwargs, Dict[str, Any]
        )
        self.use_subgraph_for_redeeming = self._ensure(
            "use_subgraph_for_redeeming",
            kwargs,
            bool,
        )
        self.rpc_sleep_time: int = self._ensure("rpc_sleep_time", kwargs, int)
        self.service_endpoint = self._ensure("service_endpoint", kwargs, str)
        self.safe_voting_range = self._ensure("safe_voting_range", kwargs, int)
        self.rebet_chance = self._ensure("rebet_chance", kwargs, float)
        self.policy_store_update_offset = self._ensure(
            "policy_store_update_offset", kwargs, int
        )
        self.expected_mech_response_time = self._ensure(
            "expected_mech_response_time", kwargs, int
        )
        self.mech_invalid_response: str = self._ensure(
            "mech_invalid_response", kwargs, str
        )
        self.policy_threshold: int = self._ensure(
            "mech_consecutive_failures_threshold", kwargs, int
        )
        self.tool_quarantine_duration: int = self._ensure(
            "tool_quarantine_duration", kwargs, int
        )
        self.enable_position_review: bool = self._ensure(
            "enable_position_review", kwargs, bool
        )
        self.review_period_seconds: int = self._ensure(
            "review_period_seconds", kwargs, int
        )
        self.withdrawal_max_fak_attempts: int = self._ensure(
            "withdrawal_max_fak_attempts", kwargs, int
        )
        self.withdrawal_fak_backoff_s: List[int] = self._ensure(
            "withdrawal_fak_backoff_s", kwargs, List[int]
        )
        # ``withdrawal_fak_backoff_s`` is the schedule of inter-attempt
        # sleeps, so it has one fewer entry than the attempt count: with
        # ``max_attempts=3`` and ``backoff=[10, 30]``, the loop tries,
        # sleeps 10s, retries, sleeps 30s, retries — 3 attempts, 2 gaps.
        expected = self.withdrawal_max_fak_attempts - 1
        if len(self.withdrawal_fak_backoff_s) != expected:
            raise ValueError(
                "withdrawal_fak_backoff_s length "
                f"({len(self.withdrawal_fak_backoff_s)}) must equal "
                f"withdrawal_max_fak_attempts - 1 ({expected})"
            )
        self.min_confidence_for_selling: float = 0.5
        self.polymarket_builder_program_enabled: bool = self._ensure(
            "polymarket_builder_program_enabled", kwargs, bool
        )
        self.polymarket_collateral_address: str = self._ensure(
            "polymarket_collateral_address", kwargs, str
        )
        self.polymarket_usdc_e_address: str = self._ensure(
            "polymarket_usdc_e_address", kwargs, str
        )
        self.polymarket_collateral_onramp_address: str = self._ensure(
            "polymarket_collateral_onramp_address", kwargs, str
        )
        self.polymarket_usdc_e_wrap_dust_threshold: int = self._ensure(
            "polymarket_usdc_e_wrap_dust_threshold", kwargs, int
        )
        self.polymarket_ctf_address: str = self._ensure(
            "polymarket_ctf_address", kwargs, str
        )
        self.polymarket_ctf_exchange_address: str = self._ensure(
            "polymarket_ctf_exchange_address", kwargs, str
        )
        self.polymarket_neg_risk_ctf_exchange_address: str = self._ensure(
            "polymarket_neg_risk_ctf_exchange_address", kwargs, str
        )
        self.polymarket_neg_risk_adapter_address: str = self._ensure(
            "polymarket_neg_risk_adapter_address", kwargs, str
        )
        self.polymarket_ctf_collateral_adapter_address: str = self._ensure(
            "polymarket_ctf_collateral_adapter_address", kwargs, str
        )
        self.polymarket_neg_risk_ctf_collateral_adapter_address: str = self._ensure(
            "polymarket_neg_risk_ctf_collateral_adapter_address", kwargs, str
        )
        self.polymarket_exchange_v3_address: str = self._ensure(
            "polymarket_exchange_v3_address", kwargs, str
        )
        self.polymarket_position_manager_address: str = self._ensure(
            "polymarket_position_manager_address", kwargs, str
        )
        self.polymarket_router_address: str = self._ensure(
            "polymarket_router_address", kwargs, str
        )
        self.pol_threshold_for_swap: int = self._ensure(
            "pol_threshold_for_swap", kwargs, int
        )
        self.slippages_for_swap: Dict[str, float] = self._ensure(
            "slippages_for_swap", kwargs, Dict[str, float]
        )
        self.is_outcome_side_threshold_filter_enabled: bool = self._ensure(
            "is_outcome_side_threshold_filter_enabled", kwargs, bool
        )
        self.outcome_side_threshold_filter_threshold: float = self._ensure(
            "outcome_side_threshold_filter_threshold", kwargs, float
        )
        self.exclude_neg_risk_markets: bool = self._ensure(
            "exclude_neg_risk_markets", kwargs, bool
        )
        self.enable_market_ranking: bool = self._ensure(
            "enable_market_ranking", kwargs, bool
        )
        self.ranking_min_score: float = self._ensure("ranking_min_score", kwargs, float)
        # `CheckStopTradingParams` pops the same key first when both are composed
        if not hasattr(self, "disable_trading"):
            self.disable_trading: bool = self._ensure("disable_trading", kwargs, bool)
        if not hasattr(self, "paper_trading"):
            self.paper_trading: bool = self._ensure("paper_trading", kwargs, bool)
            self.paper_budget: int = self._ensure("paper_budget", kwargs, int)
            self.paper_reinvest: bool = self._ensure("paper_reinvest", kwargs, bool)
        configured_version = kwargs.pop("agent_release_version", None)
        self.agent_release_version: Optional[str] = usable_agent_release_version(
            configured_version
        )
        if configured_version is not None and self.agent_release_version is None:
            shown = str(configured_version)
            kwargs["skill_context"].logger.warning(
                f"agent_release_version {shown[:MAX_AGENT_RELEASE_VERSION_LEN]!r} "
                f"({type(configured_version).__name__}, {len(shown)} chars) is not "
                "a usable release tag; mech requests will carry no agent_release_version."
            )
        super().__init__(*args, **kwargs)
        # Omen's bet placement has no paper branch, so it would trade for real.
        enforce(
            not self.paper_trading or self.is_running_on_polymarket,
            "'paper_trading' is only supported when running on Polymarket",
        )

    @property
    def prompt_template(self) -> PromptTemplate:
        """Get the prompt template as a string `PromptTemplate`."""
        return PromptTemplate(self._prompt_template)

    @property
    def slippage(self) -> float:
        """Get the slippage."""
        return self._slippage

    @slippage.setter
    def slippage(self, slippage: float) -> None:
        """Set the slippage."""
        if slippage < 0 or slippage > 1:
            raise ValueError(
                f"The configured slippage {slippage!r} is not in the range [0, 1]."
            )
        self._slippage = slippage


class AccuracyInfoFields(Model, TypeCheckMixin):
    """Configuration which holds the accuracy information file's fieldnames."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Initialize the `AccuracyInfoFields` object."""
        self.tool: str = self._ensure("tool", kwargs, str)
        self.requests: str = self._ensure("requests", kwargs, str)
        self.accuracy: str = self._ensure("accuracy", kwargs, str)
        self.sep: str = self._ensure("sep", kwargs, str)
        self.max: str = self._ensure("max", kwargs, str)
        self.datetime_format: str = self._ensure("datetime_format", kwargs, str)
        super().__init__(*args, **kwargs)


class AgentToolsSpecs(ApiSpecs):
    """A model that wraps ApiSpecs for the Mech agent's tools specifications."""


@dataclass
class MultisendBatch:
    """A structure representing a single transaction of a multisend."""

    to: str
    data: HexBytes
    value: int = 0
    operation: MultiSendOperation = MultiSendOperation.CALL


@dataclass
class BenchmarkingMockData:
    """The mock data for a `BenchmarkingMode`."""

    id: str
    question: str
    answer: str
    p_yes: float

    @property
    def is_winning(self) -> bool:
        """Whether the current position is winning."""
        return (self.answer == YES and self.p_yes > 0.5) or (
            self.answer == NO and self.p_yes < 0.5
        )


class TradesSubgraph(Subgraph):
    """A model that wraps ApiSpecs for the OMEN's subgraph specifications for trades."""


class ConditionalTokensSubgraph(Subgraph):
    """A model that wraps ApiSpecs for the Conditional Tokens' subgraph specifications."""


class RealitioSubgraph(Subgraph):
    """A model that wraps ApiSpecs for the Realitio's subgraph specifications."""

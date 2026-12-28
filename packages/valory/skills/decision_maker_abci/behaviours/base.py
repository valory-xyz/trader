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

"""This module contains the base behaviour for the 'decision_maker_abci' skill."""

import dataclasses
import json
import os
from abc import ABC
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import (
    Any,
    Callable,
    Dict,
    Generator,
    List,
    Optional,
    Set,
    Tuple,
    Union,
    cast,
)

from aea.configurations.data_types import PublicId
from aea.protocols.base import Message
from aea.protocols.dialogue.base import Dialogue
from hexbytes import HexBytes

from packages.valory.connections.polymarket_client.request_types import RequestType
from packages.valory.contracts.erc20.contract import ERC20TokenContract as ERC20
from packages.valory.contracts.gnosis_safe.contract import (
    GnosisSafeContract,
    SafeOperation,
)
from packages.valory.contracts.market_maker.contract import (
    FixedProductMarketMakerContract,
)
from packages.valory.contracts.mech.contract import Mech
from packages.valory.contracts.multisend.contract import MultiSendContract
from packages.valory.protocols.contract_api import ContractApiMessage
from packages.valory.protocols.ipfs import IpfsMessage
from packages.valory.skills.abstract_round_abci.base import BaseTxPayload
from packages.valory.skills.abstract_round_abci.behaviour_utils import TimeoutException
from packages.valory.skills.agent_performance_summary_abci.activity_goal import (
    record_trade,
)
from packages.valory.skills.agent_performance_summary_abci.feed import (
    EventType,
    Field,
)
from packages.valory.skills.agent_performance_summary_abci.feed import (
    field as feed_field,
)
from packages.valory.skills.agent_performance_summary_abci.feed import (
    format_amount,
    format_percent,
    market_url,
    record_event,
)
from packages.valory.skills.agent_performance_summary_abci.paper_trades import (
    PaperPrediction,
    PaperTrade,
    is_paper_reinvesting,
    is_paper_trading,
    read_paper_budget,
    record_paper_prediction,
)
from packages.valory.skills.chatui_abci.models import apply_chatui_bet_sizes
from packages.valory.skills.decision_maker_abci.io_.loader import ComponentPackageLoader
from packages.valory.skills.decision_maker_abci.models import (
    AccuracyInfoFields,
    BenchmarkingMockData,
    DecisionMakerParams,
    L0_END_FIELD,
    L0_START_FIELD,
    L1_END_FIELD,
    L1_START_FIELD,
    LiquidityInfo,
    MultisendBatch,
    PaperStrategyCall,
    SharedState,
)
from packages.valory.skills.decision_maker_abci.policy import EGreedyPolicy
from packages.valory.skills.decision_maker_abci.states.base import SynchronizedData
from packages.valory.skills.market_manager_abci.behaviours.base import (
    BetsManagerBehaviour,
)
from packages.valory.skills.market_manager_abci.bets import (
    Bet,
    BetsEncoder,
    CONFIDENCE_FIELD,
    P_NO_FIELD,
    P_YES_FIELD,
    PredictionResponse,
)
from packages.valory.skills.mech_interact_abci.payment_types import (
    PAYMENT_ASSETS,
    PaymentType,
)
from packages.valory.skills.mech_interact_abci.states.base import (
    MechInfo,
    MechInteractionResponse,
)
from packages.valory.skills.mech_interact_abci.utils import loads_bounded
from packages.valory.skills.transaction_settlement_abci.payload_tools import (
    hash_payload_to_hex,
)
from packages.valory.skills.transaction_settlement_abci.rounds import TX_HASH_LENGTH

WaitableConditionType = Generator[None, None, bool]

# setting the safe gas to 0 means that all available gas will be used
# which is what we want in most cases
# more info here: https://safe-docs.dev.gnosisdev.com/safe/docs/contracts_tx_execution/
SAFE_GAS = 0
CID_PREFIX = "f01701220"
WXDAI = "0xe91D153E0b41518A2Ce8Dd3D7944Fa863463a97d"
USDC_E_POLYGON = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"
USDC_POLYGON = "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359"
PUSD_POLYGON = "0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB"  # Polymarket v2 collateral
PUSD_UNITS = 10**6
BET_AMOUNT_FIELD = "bet_amount"
SUPPORTED_STRATEGY_LOG_LEVELS = ("info", "warning", "error")
ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"
# The asset ``PAYMENT_ASSETS`` names for a mech paid in the chain's native token.
NATIVE_ASSET = "native"
NEW_LINE = "\n"
QUOTE = '"'
TWO_QUOTES = '""'
INIT_LIQUIDITY_INFO = LiquidityInfo()

# Why the agent skipped a market, as the feed shows it.
SKIP_NO_MECH_RESPONSE = "The AI mech gave no usable prediction"
SKIP_NO_TRADE = "The trading strategy found no trade worth placing"
SKIP_SPREAD = "The market's price spread is outside the allowed range"
SKIP_REBET_NOT_ALLOWED = "The conditions to trade this market again are not met"
SKIP_ORDER_IMPOSSIBLE = "The order can't be placed on this market"
SKIP_ORDER_NOT_FILLED = (
    "The market couldn't fill the whole order at the current price, "
    "so no trade was placed"
)
SKIP_ORDERBOOK_UNAVAILABLE = (
    "Couldn't read the market's order book, so no trade was considered"
)


class TradingOperation(str, Enum):
    """Trading operation."""

    BUY = "buy"
    SELL = "sell"


def with_agent_release_version(
    request_context: Optional[Dict[str, Any]], agent_release_version: Optional[str]
) -> Optional[Dict[str, Any]]:
    """Return a copy of request_context with agent_release_version appended when set; None stays None without one."""
    if not agent_release_version:
        return None if request_context is None else dict(request_context)
    return {**(request_context or {}), "agent_release_version": agent_release_version}


def remove_fraction_wei(amount: int, fraction: float) -> int:
    """Removes the given fraction from the given integer amount and returns the value as an integer."""
    if 0 <= fraction <= 1:
        keep_percentage = 1 - fraction
        return int(amount * keep_percentage)
    raise ValueError(f"The given fraction {fraction!r} is not in the range [0, 1].")


class DecisionMakerBaseBehaviour(BetsManagerBehaviour, ABC):
    """Represents the base class for the decision-making FSM behaviour."""

    def __init__(self, **kwargs: Any) -> None:
        """Initialize the bet placement behaviour."""
        super().__init__(**kwargs)
        self.token_balance = 0
        self.wallet_balance = 0
        self.multisend_batches: List[MultisendBatch] = []
        self.multisend_data = b""
        self._safe_tx_hash = ""
        self._policy: Optional[EGreedyPolicy] = None
        self._inflight_strategy_req: Optional[str] = None

        self.sell_amount: int = 0
        self.buy_amount: int = 0
        self._last_strategy_result: Dict[str, Any] = {}

    def _latest_ranked_at(self) -> int:
        """Get the stamp of the latest ranked list, 0 when none was requested."""
        return max((bet.ranked_at for bet in self.bets), default=0)

    @property
    def market_maker_contract_address(self) -> str:
        """Get the contract address of the market maker on which the service is going to place the bet."""
        return self.sampled_bet.id

    @property
    def investment_amount(self) -> int:
        """Get the investment amount of the bet."""
        return self.synchronized_data.bet_amount

    @property
    def return_amount(self) -> int:
        """Get the return amount."""
        return self.sampled_bet.get_vote_amount(self.outcome_index)

    @property
    def outcome_index(self) -> int:
        """Get the index of the outcome that the service is going to place a bet on."""
        return cast(int, self.synchronized_data.vote)

    def strategy_exec(self, strategy: str) -> Optional[Tuple[str, str]]:
        """Get the executable strategy file's content."""
        return self.shared_state.strategies_executables.get(strategy, None)

    def execute_strategy(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        """Execute the strategy and return the results."""
        trading_strategy = kwargs.pop("trading_strategy", None)
        if trading_strategy is None:
            self.context.logger.error(f"No trading strategy was given in {kwargs=}!")
            return {BET_AMOUNT_FIELD: 0}

        strategy = self.strategy_exec(trading_strategy)
        if strategy is None:
            self.context.logger.error(
                f"No executable was found for {trading_strategy=}!"
            )
            return {BET_AMOUNT_FIELD: 0}

        strategy_exec, callable_method = strategy
        if callable_method in globals():
            del globals()[callable_method]

        exec(strategy_exec, globals())  # pylint: disable=W0122  # nosec
        method = globals().get(callable_method, None)
        if method is None:
            self.context.logger.error(
                f"No {callable_method!r} method was found in {trading_strategy} strategy's executable."
            )
            return {BET_AMOUNT_FIELD: 0}

        return method(*args, **kwargs)

    @property
    def params(self) -> DecisionMakerParams:
        """Return the params."""
        return cast(DecisionMakerParams, self.context.params)

    @property
    def mock_data(self) -> BenchmarkingMockData:
        """Return the mock data for the benchmarking mode."""
        mock_data = self.shared_state.mock_data
        if mock_data is None:
            raise ValueError("Attempted to access the mock data while being empty!")
        return mock_data

    @property
    def acc_info_fields(self) -> AccuracyInfoFields:
        """Return the accuracy information fieldnames."""
        return cast(AccuracyInfoFields, self.context.acc_info_fields)

    @property
    def shared_state(self) -> SharedState:
        """Get the shared state."""
        return cast(SharedState, self.context.state)

    @property
    def synchronized_data(self) -> SynchronizedData:
        """Return the synchronized data."""
        return SynchronizedData(super().synchronized_data.db)

    @property
    def synced_timestamp(self) -> int:
        """Return the synchronized timestamp across the agents."""
        try:
            return int(self.round_sequence.last_round_transition_timestamp.timestamp())
        except ValueError as e:
            self.context.logger.warning(
                "No round transition has completed yet, e.g. after a Tendermint "
                f"period reset: {e}. Falling back to the local clock."
            )
            return int(datetime.now(timezone.utc).timestamp())

    def _fetch_orderbook(
        self, token_id: str
    ) -> Generator[None, None, Tuple[Optional[Dict[str, Any]], bool]]:
        """Fetch a CLOB token's order book, counting the fetch towards the CLOB's status.

        :param token_id: The CLOB token ID.
        :yield: None
        :return: the book with "asks" and "bids" keys (None on failure), and
            whether the CLOB was reached (not flagged unreachable).
        """
        payload = {
            "request_type": RequestType.FETCH_ORDER_BOOK.value,
            "params": {"token_id": token_id},
        }
        response = yield from self.send_polymarket_connection_request(payload)
        error, reached = self.shared_state.record_orderbook_response(
            response, self.synced_timestamp
        )
        if error:
            self.context.logger.warning(f"Failed to fetch orderbook: {error}")
            return None, reached
        return response, reached

    @property
    def safe_tx_hash(self) -> str:
        """Get the safe_tx_hash."""
        return self._safe_tx_hash

    @safe_tx_hash.setter
    def safe_tx_hash(self, safe_hash: str) -> None:
        """Set the safe_tx_hash."""
        length = len(safe_hash)
        if length != TX_HASH_LENGTH:
            raise ValueError(
                f"Incorrect length {length} != {TX_HASH_LENGTH} detected "
                f"when trying to assign a safe transaction hash: {safe_hash}"
            )
        self._safe_tx_hash = safe_hash[2:]

    @property
    def multi_send_txs(self) -> List[dict]:
        """Get the multisend transactions as a list of dictionaries."""
        return [dataclasses.asdict(batch) for batch in self.multisend_batches]

    @property
    def txs_value(self) -> int:
        """Get the total value of the transactions."""
        return sum(batch.value for batch in self.multisend_batches)

    @property
    def tx_hex(self) -> Optional[str]:
        """Serialize the safe tx to a hex string."""
        if self.safe_tx_hash == "":
            self.context.logger.error(
                "Cannot prepare a transaction without a transaction hash."
            )
            return None
        return hash_payload_to_hex(
            self.safe_tx_hash,
            self.txs_value,
            SAFE_GAS,
            self.params.multisend_address,
            self.multisend_data,
            SafeOperation.DELEGATE_CALL.value,
        )

    @property
    def creditable_tool_key(self) -> Optional[str]:
        """Get `SynchronizedData.mech_tool_key`, warning when the deliverer is not eligible."""
        key = self.synchronized_data.mech_tool_key
        if key is None:
            self.context.logger.warning(
                f"Not recording the outcome: it was delivered by "
                f"{self.synchronized_data.delivering_mech}, which was not eligible "
                f"to serve {self.synchronized_data.mech_tool!r}."
            )
        return key

    @property
    def policy(self) -> EGreedyPolicy:
        """Get the policy."""
        if self._policy is None:
            raise ValueError(
                "Attempting to retrieve the policy before it has been established."
            )
        return self._policy

    @property
    def is_first_period(self) -> bool:
        """Return whether it is the first period of the service."""
        if self.benchmarking_mode.enabled:
            return self.shared_state.mock_data is None
        return self.synchronized_data.period_count == 0

    @property
    def sampled_bet(self) -> Bet:
        """Get the sampled bet and reset the bets list."""
        self.read_bets()
        bet_index = self.synchronized_data.sampled_bet_index
        return self.bets[bet_index]

    @property
    def collateral_token(self) -> str:
        """Get the contract address of the collateral token.

        On Polymarket v2 collateral is a protocol-level invariant (pUSD) — the
        param is the single source of truth. On Omen collateral is per-market,
        so it is read from the sampled bet.

        :return: the contract address of the collateral token.
        """
        if self.params.is_running_on_polymarket:
            return self.params.polymarket_collateral_address
        return self.sampled_bet.collateralToken

    @property
    def is_wxdai(self) -> bool:
        """Get whether the collateral address is wxDAI."""
        return self.collateral_token.lower() == WXDAI.lower()

    def _is_usdc(self, collateral_token: str) -> bool:
        """Get whether the collateral address is a USD-pegged Polygon token.

        Treats pUSD as USDC-equivalent since it is 1:1 backed and 6-decimal.

        :param collateral_token: the collateral token contract address to check.
        :return: True if the address is one of USDC, USDC.e, or pUSD on Polygon.
        """
        return collateral_token.lower() in [
            USDC_POLYGON.lower(),
            USDC_E_POLYGON.lower(),
            PUSD_POLYGON.lower(),
        ]

    @property
    def is_usdc(self) -> bool:
        """Get whether the collateral address is USDC (Polygon)."""
        return self._is_usdc(self.collateral_token)

    @staticmethod
    def wei_to_native(wei: int) -> float:
        """Convert WEI to native token (18 decimals for MATIC/xDAI)."""
        return wei / 10**18

    @staticmethod
    def usdc_to_native(usdc_wei: int) -> float:
        """Convert USDC wei to native token (6 decimals)."""
        return usdc_wei / PUSD_UNITS

    @staticmethod
    def best_ask(asks: List[Dict[str, Any]]) -> Optional[float]:
        """Lowest ask price; None when there are no asks."""
        return min((float(a["price"]) for a in asks), default=None)

    @classmethod
    def bid_ask_spread(
        cls, asks: List[Dict[str, Any]], bids: List[Dict[str, Any]]
    ) -> float:
        """Best ask minus best bid; asks and bids must be non-empty."""
        best_ask = cls.best_ask(asks)
        if best_ask is None:
            raise ValueError("The book has no asks.")
        return best_ask - max(float(b["price"]) for b in bids)

    def convert_unit_to_wei(self, amount: float) -> int:
        """Convert an amount in the token's unit to its WEI equivalent based on collateral token type."""
        return int(self.get_token_precision() * amount)

    def get_token_precision(self) -> int:
        """Get the token precision based on the collateral token type."""
        if self.is_usdc:
            return 10**6
        return 10**18

    def convert_to_native(self, amount: int) -> float:
        """Convert token amount to native representation based on collateral token type."""
        if self.is_usdc:
            return self.usdc_to_native(amount)
        return self.wei_to_native(amount)

    def get_token_name(self) -> str:
        """Get the token name based on the collateral token type."""
        if self.is_usdc:
            return "USDC"
        return "xDAI"

    def get_active_sampled_bet(self) -> Bet:
        """Function to get the selected bet that is active without reseting self.bets."""
        bet_index = self.synchronized_data.sampled_bet_index
        if len(self.bets) == 0:
            msg = "The length of self.bets is 0"
            self.context.logger.info(msg)
            self.read_bets()

        return self.bets[bet_index]

    def _collateral_amount_info(self, amount: int) -> str:
        """Get a description of the collateral token's amount."""
        if self.benchmarking_mode.enabled or self.is_wxdai:
            return f"{self.wei_to_native(amount):.6f} wxDAI"
        elif self.is_usdc:
            token = self.collateral_token.lower()
            if token == PUSD_POLYGON.lower():
                label = "pUSD"
            elif token == USDC_E_POLYGON.lower():
                label = "USDC.e"
            else:
                label = "USDC"
            return f"{self.usdc_to_native(amount):.6f} {label}"
        else:
            return f"{amount} WEI of the collateral token with address {self.collateral_token}"

    def _report_balance(self) -> None:
        """Report the balances of the native and the collateral tokens."""
        native = self.wei_to_native(self.wallet_balance)
        # Determine native token name based on collateral token
        native_token_name = "POL" if self.is_usdc else "xDAI"
        collateral = self._collateral_amount_info(self.token_balance)
        if self.is_paper_trading:
            self.context.logger.info(
                f"The safe has {native:.6f} {native_token_name}. "
                f"Paper budget left: {collateral}."
            )
            return
        self.context.logger.info(
            f"The safe has {native:.6f} {native_token_name} and {collateral}."
        )

    def _mock_balance_check(self) -> None:
        """Mock the balance of the native and the collateral tokens."""
        self.token_balance = self.benchmarking_mode.collateral_balance
        self.wallet_balance = self.benchmarking_mode.native_balance
        self._report_balance()

    def check_balance(self) -> WaitableConditionType:
        """Check the safe's balance; in paper mode the collateral is the paper budget left."""
        if self.benchmarking_mode.enabled:
            self._mock_balance_check()
            return True

        response_msg = yield from self.get_contract_api_response(
            performative=ContractApiMessage.Performative.GET_RAW_TRANSACTION,  # type: ignore
            contract_address=self.collateral_token,
            contract_id=str(ERC20.contract_id),
            contract_callable="check_balance",
            account=self.synchronized_data.safe_contract_address,
            chain_id=self.params.mech_chain_id,
        )
        if response_msg.performative != ContractApiMessage.Performative.RAW_TRANSACTION:
            self.context.logger.error(
                f"Could not calculate the balance of the safe: {response_msg}"
            )
            return False

        token = response_msg.raw_transaction.body.get("token", None)
        wallet = response_msg.raw_transaction.body.get("wallet", None)
        if token is None or wallet is None:
            self.context.logger.error(
                f"Something went wrong while trying to get the balance of the safe: {response_msg}"
            )
            return False

        self.token_balance = int(token)
        self.wallet_balance = int(wallet)
        if self.is_paper_trading:
            paper_budget = read_paper_budget(
                self.params.store_path,
                self.params.paper_budget,
                is_paper_reinvesting(self.params),
                self.context.logger,
            )
            self.token_balance = 0 if paper_budget is None else paper_budget.left
        self._report_balance()
        return True

    @property
    def is_paper_trading(self) -> bool:
        """Whether orders are recorded to the paper store instead of sent."""
        return is_paper_trading(self.params)

    def update_bet_transaction_information(self, record_ledger: bool = True) -> None:
        """Update the bet's invested amount and timestamp after placing a bet.

        :param record_ledger: whether to count the bet towards the activity goal.
        """
        sampled_bet = self.sampled_bet
        # Update bet transaction timestamp
        sampled_bet.processed_timestamp = self.synced_timestamp
        # Update Queue number for priority logic
        sampled_bet.queue_status = sampled_bet.queue_status.next_status()

        # Update the bet's invested amount
        updated = sampled_bet.update_investments(self.synchronized_data.bet_amount)
        if not updated:
            self.context.logger.error("Could not update the investments!")

        # Update strategy for the bet that was just placed
        self._update_bet_strategy(sampled_bet)

        if record_ledger and not self.benchmarking_mode.enabled:
            # Bet is already on-chain; a ledger failure must not skip store_bets below.
            try:
                record_trade(
                    self.params.store_path, self.synced_timestamp, sampled_bet.id
                )
            except (OSError, ValueError) as e:
                self.context.logger.error(
                    f"Could not record trade for bet {sampled_bet.id}, leaving the "
                    f"trades ledger untouched: {e}"
                )

        # the bets are stored here, but we do not update the hash in the synced db in the redeeming round
        # this will need to change if this sovereign agent is ever converted to a multi-agent service
        self.store_bets()

        if record_ledger:
            self._record_trade_placed(sampled_bet)

    def _market_field(self, bet: Bet) -> Field:
        """Build an event card's market field, linked to the market's page."""
        url = market_url(self.params.is_running_on_polymarket, bet.id, bet.slug)
        return feed_field("Market", bet.title, url)

    def _format_collateral(self, amount: int) -> str:
        """Format an amount of the collateral token, given in its smallest unit."""
        return format_amount(
            self.convert_to_native(amount), self.params.is_running_on_polymarket
        )

    def _record_feed_event(self, event_type: EventType, fields: List[Field]) -> None:
        """Append an event to the feed; benchmarking runs trade nothing real."""
        if self.benchmarking_mode.enabled:
            return
        record_event(self.params.store_path, event_type, fields, self.context.logger)

    def _record_market_skipped(self, bet: Bet, reason: str) -> None:
        """Tell the feed that the agent decided not to trade a market, and why."""
        self._record_feed_event(
            EventType.MARKET_SKIPPED,
            [self._market_field(bet), feed_field("Reason", reason)],
        )
        if self.is_paper_trading:
            self._record_paper_prediction(bet, reason)

    def _record_paper_prediction(
        self, bet: Bet, outcome: Union[PaperTrade, str]
    ) -> bool:
        """Write this cycle's prediction to the paper store, with its trade or skip reason.

        :param bet: the market the prediction was for.
        :param outcome: the trade placed, or why none was.
        :return: whether the record was written.
        """
        period = self.synchronized_data.period_count
        if self.shared_state.last_paper_prediction_key == (period, bet.id):
            self.context.logger.warning(
                f"Paper prediction on market {bet.id} was already recorded by this period."
            )
            return False
        strategy_call = self.shared_state.paper_strategy_call
        if strategy_call is not None and strategy_call.period != period:
            strategy_call = None
        responses = self.synchronized_data.mech_responses
        response = responses[0] if responses else None
        record = PaperPrediction(
            timestamp=self.synced_timestamp,
            request=self._paper_request(response),
            market=_json_safe(bet),
            prediction=_paper_prediction(response),
            strategy_input=strategy_call.kwargs if strategy_call else None,
            strategy_output=strategy_call.results if strategy_call else None,
            trade=None if isinstance(outcome, str) else outcome,
            reason=outcome if isinstance(outcome, str) else None,
            resolution=None,
        )
        try:
            record_paper_prediction(self.params.store_path, record)
        except (OSError, ValueError) as e:
            self.context.logger.error(
                f"Could not write the paper prediction on market {bet.id}: {e}"
            )
            return False
        self.shared_state.last_paper_prediction_key = (period, bet.id)
        self.shared_state.paper_strategy_call = None
        return True

    def _paper_request(
        self, response: Optional[MechInteractionResponse]
    ) -> Dict[str, Any]:
        """Return the paper record of the mech request behind ``response``.

        :param response: the mech's response, or ``None`` when there was none.
        :return: the request's id, tool, price, mech_address, raw result and payment token.
        """
        try:
            tool: Optional[str] = self.synchronized_data.mech_tool
        except ValueError:
            tool = None
        mech_address = response.mech_address if response is not None else None
        mech = None
        if response is not None:
            # Price the mech the Safe paid; a marketplace failover can answer from another.
            paid = self._paper_mech_info(self.shared_state.last_called_mech)
            mech = paid or self._paper_mech_info(mech_address)
        return {
            "id": _paper_request_id(response),
            "tool": tool,
            "price": self._paper_price(response, mech),
            "mech_address": mech_address,
            "result": response.result if response is not None else None,
            "payment_token": self._paper_payment_token(mech),
        }

    def _paper_mech_info(self, mech_address: Optional[str]) -> Optional[MechInfo]:
        """Return the marketplace entry of the mech at ``mech_address``, if listed.

        :param mech_address: the mech to look up in ``mechs_info``.
        :return: its entry in ``mechs_info``, or ``None``.
        """
        if mech_address is None:
            return None
        return next(
            (
                mech
                for mech in self.synchronized_data.mechs_info
                if mech.address.lower() == mech_address.lower()
            ),
            None,
        )

    def _paper_price(
        self, response: Optional[MechInteractionResponse], mech: Optional[MechInfo]
    ) -> Optional[int]:
        """Return what the request was charged, in base units of its payment token.

        :param response: the mech's response, or ``None`` when there was none.
        :param mech: the marketplace entry of the mech the request was paid to.
        :return: the charged amount, or ``None`` when unknown.
        """
        if response is None:
            return None
        if response.charged_delivery_rate is not None:
            return response.charged_delivery_rate
        if self.params.use_offchain is not True:
            if mech is not None and mech.max_delivery_rate > 0:
                return mech.max_delivery_rate
            synced = self.synchronized_data
            if synced.is_mech_price_set and synced.mech_price > 0:
                return synced.mech_price
        self.context.logger.warning(
            f"No price known for paper request {_paper_request_id(response)} "
            f"to mech {self.shared_state.last_called_mech or response.mech_address}; "
            "storing null."
        )
        return None

    def _paper_payment_token(self, mech: Optional[MechInfo]) -> Optional[str]:
        """Return the address of the token ``mech`` is paid in.

        :param mech: the marketplace entry of the mech the request was paid to.
        :return: the price token for token payment, the zero address for native
            payment, else ``None``.
        """
        if mech is None:
            return None
        try:
            asset = PAYMENT_ASSETS[PaymentType(mech.payment_type)]
        except (KeyError, ValueError):
            self.context.logger.warning(
                f"Unknown payment type {mech.payment_type!r} of mech {mech.address}; "
                "storing a null payment token."
            )
            return None
        return ZERO_ADDRESS if asset == NATIVE_ASSET else self.params.price_token

    @staticmethod
    def _swept_position(record: Dict[str, Any]) -> Optional[Tuple[Any, ...]]:
        """Return the position a sweep's fill or error is for; None for a whole-sweep error.

        :param record: a fill or error the withdrawal sweep stored.
        :return: Omen's market and outcome, else Polymarket's token id.
        """
        if record.get("fpmm"):
            return (str(record["fpmm"]).lower(), record.get("outcome_index"))
        if record.get("token_id"):
            return (record["token_id"],)
        return None

    def _record_positions_sold(
        self,
        fills: List[Dict[str, Any]],
        errors: List[Dict[str, Any]],
        complete: bool,
    ) -> None:
        """Tell the feed how the withdrawal's sell-off went, once per withdrawal.

        A position counts once, and as sold if any retry sold it.

        :param fills: the withdrawal's fills so far.
        :param errors: the latest sweep's errors.
        :param complete: whether the withdrawal is finished.
        """
        if self.shared_state.positions_sold_recorded:
            return
        if not complete and not fills:
            # An errored sweep that sold nothing is retried the next cycle,
            # so leave the card to the sweep that does the selling.
            return
        try:
            sold = {self._swept_position(fill) for fill in fills}
            unsold = {self._swept_position(error) for error in errors} - sold
            unsold.discard(None)
            received = sum(
                float(fill.get("shares_sold") or 0) * float(fill.get("fill_price") or 0)
                for fill in fills
            )
        except (AttributeError, TypeError, ValueError) as e:
            self.context.logger.error(f"Could not read the withdrawal's result: {e}")
            return
        self.shared_state.positions_sold_recorded = True
        self._record_feed_event(
            EventType.POSITIONS_SOLD,
            [
                feed_field("Positions sold", str(len(sold))),
                feed_field(
                    "Amount received",
                    format_amount(received, self.params.is_running_on_polymarket),
                ),
                feed_field("Positions that couldn't be sold", str(len(unsold))),
            ],
        )

    def _record_trade_placed(self, bet: Bet) -> None:
        """Tell the feed about the trade just placed on the bet's market."""
        try:
            amount = self.synchronized_data.bet_amount
            vote = self.synchronized_data.vote
            prediction = bet.get_outcome(vote) if vote is not None else "Unknown"
            fields = [
                self._market_field(bet),
                feed_field("Prediction", prediction),
                feed_field("Amount", self._format_collateral(amount)),
                feed_field(
                    "AI confidence", format_percent(self.synchronized_data.confidence)
                ),
                feed_field(
                    "Potential payout", self._potential_payout(bet, amount, vote)
                ),
            ]
        except (IndexError, TypeError, ValueError) as e:
            self.context.logger.error(
                f"Could not build the trade_placed event for bet {bet.id}: {e}"
            )
            return
        self._record_feed_event(EventType.TRADE_PLACED, fields)

    def _potential_payout(self, bet: Bet, amount: int, vote: Optional[int]) -> str:
        """Format what the trade pays if its prediction is right, at the market price."""
        prices = bet.outcomeTokenMarginalPrices
        if vote is None or not 0 <= vote < len(prices) or not prices[vote] > 0:
            return "Unknown"
        # Each winning share pays one collateral token.
        return self._format_collateral(int(amount / prices[vote]))

    def update_sell_transaction_information(self) -> None:
        """Get whether the bet's invested amount should be updated."""
        sampled_bet = self.sampled_bet
        # Update bet transaction timestamp
        sampled_bet.processed_timestamp = self.synced_timestamp
        # Update Queue number for priority logic
        sampled_bet.queue_status = sampled_bet.queue_status.next_status()

        updated = sampled_bet.update_investments(0)
        if not updated:
            self.context.logger.error("Could not update the investments!")
        elif sampled_bet.invested_amount == 0:
            sampled_bet.decline_in_epoch(self.synchronized_data.epoch_start)

        # the bets are stored here, but we do not update the hash in the synced db in the redeeming round
        # this will need to change if this sovereign agent is ever converted to a multi-agent service
        self.store_bets()

    def send_message(
        self, msg: Message, dialogue: Dialogue, callback: Callable
    ) -> None:
        """Send a message."""
        self.context.outbox.put_message(message=msg)
        nonce = dialogue.dialogue_label.dialogue_reference[0]
        self.shared_state.req_to_callback[nonce] = callback
        self.shared_state.in_flight_req = True

    def _handle_get_strategy(self, message: IpfsMessage, _: Dialogue) -> None:
        """Handle get strategy response."""
        strategy_req = self._inflight_strategy_req
        if strategy_req is None:
            self.context.logger.error(f"No strategy request to handle for {message=}.")
            return

        # store the executable and remove the hash from the mapping because we have downloaded it
        _component_yaml, strategy_exec, callable_method = ComponentPackageLoader.load(
            message.files
        )

        self.shared_state.strategies_executables[strategy_req] = (
            strategy_exec,
            callable_method,
        )
        self.shared_state.strategy_to_filehash.pop(strategy_req)
        self._inflight_strategy_req = None

    def download_next_strategy(self) -> None:
        """Download the strategies one by one.

        The next strategy in the list is downloaded each time this method is called.

        We download all the strategies,
        because in the future we will perform some complicated logic,
        where we utilize more than one, e.g., in case the default fails
        or is weaker than another depending on the situation.

        :return: None
        """
        if self._inflight_strategy_req is not None:
            # there already is a req in flight
            return
        if len(self.shared_state.strategy_to_filehash) == 0:
            # no strategies pending to be fetched
            return
        for (
            strategy,
            file_hash,
        ) in self.shared_state.strategy_to_filehash.items():  # pragma: no branch
            self.context.logger.info(f"Fetching {strategy} strategy...")
            ipfs_msg, message = self._build_ipfs_get_file_req(file_hash)
            self._inflight_strategy_req = strategy
            self.send_message(ipfs_msg, message, self._handle_get_strategy)
            return

    def download_strategies(self) -> Generator:
        """Download all the strategies, if not yet downloaded."""
        while len(self.shared_state.strategy_to_filehash) > 0:
            self.download_next_strategy()
            yield from self.sleep(self.params.sleep_time)

    def _update_with_values_from_chatui(
        self, strategies_kwargs: Dict[str, Any]
    ) -> Dict:
        """Set the chatui values in the strategies kwargs."""
        return apply_chatui_bet_sizes(
            strategies_kwargs, self.shared_state.chatui_config
        )

    def _get_decimals_for_token(self, collateral_token: str) -> int:
        """Get the decimals for the given collateral token."""
        return (
            6
            if collateral_token.lower()
            in [
                USDC_POLYGON.lower(),
                USDC_E_POLYGON.lower(),
                PUSD_POLYGON.lower(),
            ]
            else 18
        )

    def get_bet_amount(  # pylint: disable=too-many-arguments,too-many-locals
        self,
        p_yes: float,
        confidence: float,
        outcome_token_amounts: List[int],
        bet_fee: int,
        collateral_token: str,
        market_type: str = "fpmm",
        price_yes: float = 0.0,
        price_no: float = 0.0,
        orderbook_asks_yes: Optional[List[Dict[str, str]]] = None,
        orderbook_asks_no: Optional[List[Dict[str, str]]] = None,
        min_order_shares: float = 0.0,
        researchability: Optional[float] = None,
    ) -> Generator[None, None, int]:
        """Get the bet amount given a specified trading strategy."""
        yield from self.download_strategies()
        yield from self.wait_for_condition_with_sleep(self.check_balance)

        # accessing `self.shared_state.chatui_config` calls `self._ensure_chatui_store()` which ensures `trading_strategy` can never be `None`
        next_strategy: str = self.shared_state.chatui_config.trading_strategy  # type: ignore[assignment]

        tried_strategies: Set[str] = set()
        while True:
            self.context.logger.info(f"Used trading strategy: {next_strategy}")

            # the following are always passed to a strategy script, which may choose to ignore any
            kwargs: Dict[str, Any] = self._update_with_values_from_chatui(
                self.params.strategies_kwargs
            )

            kwargs["token_decimals"] = 6 if self._is_usdc(collateral_token) else 18
            kwargs["min_bet"] = self.params.strategies_kwargs["absolute_min_bet_size"]

            bankroll = (
                self.token_balance
                if self.params.is_running_on_polymarket
                else self.token_balance + self.wallet_balance
            )
            kwargs.update(
                {
                    "trading_strategy": next_strategy,
                    "bankroll": bankroll,
                    "p_yes": p_yes,
                    "confidence": confidence,
                    "researchability": researchability,
                    "tokens_yes": (
                        outcome_token_amounts[0] if outcome_token_amounts else 0
                    ),
                    "tokens_no": (
                        outcome_token_amounts[1]
                        if len(outcome_token_amounts) > 1
                        else 0
                    ),
                    "bet_fee": bet_fee,
                    "market_type": market_type,
                    "price_yes": price_yes,
                    "price_no": price_no,
                    "orderbook_asks_yes": orderbook_asks_yes,
                    "orderbook_asks_no": orderbook_asks_no,
                    "min_order_shares": min_order_shares,
                }
            )
            results = self.execute_strategy(**kwargs)
            self._last_strategy_result = results
            if self.is_paper_trading:
                self.shared_state.paper_strategy_call = PaperStrategyCall(
                    self.synchronized_data.period_count,
                    _json_safe(kwargs),
                    _json_safe(results),
                )
            for level in SUPPORTED_STRATEGY_LOG_LEVELS:
                logger = getattr(self.context.logger, level, None)
                if logger is not None:
                    for log in results.get(level, []):
                        logger(log)
            bet_amount = results.get(BET_AMOUNT_FIELD, None)
            if bet_amount is None:
                self.context.logger.error(
                    f"Required field {BET_AMOUNT_FIELD!r} was not returned by {next_strategy} strategy."
                    "Setting bet amount to 0."
                )
                bet_amount = 0

            tried_strategies.update({next_strategy})
            strategies_names = set(self.shared_state.strategies_executables)
            remaining_strategies = strategies_names - tried_strategies
            if (
                bet_amount > 0
                or len(remaining_strategies) == 0
                or not self.params.use_fallback_strategy
            ):
                break

            next_strategy = remaining_strategies.pop()
            self.context.logger.warning(
                f"Using fallback strategy {next_strategy} as the previous one returned {bet_amount}."
            )

        return bet_amount

    def default_error(
        self, contract_id: str, contract_callable: str, response_msg: ContractApiMessage
    ) -> None:
        """Return a default contract interaction error message."""
        self.context.logger.error(
            f"Could not successfully interact with the {contract_id} contract "
            f"using {contract_callable!r}: {response_msg}"
        )

    def _propagate_contract_messages(self, response_msg: ContractApiMessage) -> bool:
        """Propagate the contract's message to the logger, if exists.

        Contracts can only return one message at a time.

        :param response_msg: the response message from the contract method.
        :return: whether a message has been propagated.
        """
        for level in ("info", "warning", "error"):
            msg = response_msg.raw_transaction.body.get(level, None)
            if msg is not None:
                logger = getattr(self.context.logger, level)
                logger(msg)
                return True
        return False

    def contract_interact(
        self,
        performative: ContractApiMessage.Performative,
        contract_address: str,
        contract_public_id: PublicId,
        contract_callable: str,
        data_key: str,
        placeholder: str,
        **kwargs: Any,
    ) -> WaitableConditionType:
        """Interact with a contract."""
        contract_id = str(contract_public_id)

        self.context.logger.info(
            f"Interacting with contract {contract_id} at address {contract_address}\n"
            f"Calling method {contract_callable} with parameters: {kwargs}"
        )

        response_msg = yield from self.get_contract_api_response(
            performative,
            contract_address,
            contract_id,
            contract_callable,
            chain_id=self.params.mech_chain_id,
            **kwargs,
        )
        if response_msg.performative != ContractApiMessage.Performative.RAW_TRANSACTION:
            self.default_error(contract_id, contract_callable, response_msg)
            return False

        propagated = self._propagate_contract_messages(response_msg)
        data = response_msg.raw_transaction.body.get(data_key, None)
        if data is None:
            if not propagated:
                self.default_error(contract_id, contract_callable, response_msg)
            return False

        setattr(self, placeholder, data)
        return True

    def _mech_contract_interact(
        self, contract_callable: str, data_key: str, placeholder: str, **kwargs: Any
    ) -> WaitableConditionType:
        """Interact with the mech contract."""
        status = yield from self.contract_interact(
            performative=ContractApiMessage.Performative.GET_RAW_TRANSACTION,  # type: ignore
            contract_address=self.params.mech_contract_address,
            contract_public_id=Mech.contract_id,
            contract_callable=contract_callable,
            data_key=data_key,
            placeholder=placeholder,
            **kwargs,
        )
        return status

    def _build_multisend_data(
        self,
    ) -> WaitableConditionType:
        """Get the multisend tx."""
        response_msg = yield from self.get_contract_api_response(
            performative=ContractApiMessage.Performative.GET_RAW_TRANSACTION,  # type: ignore
            contract_address=self.params.multisend_address,
            contract_id=str(MultiSendContract.contract_id),
            contract_callable="get_tx_data",
            multi_send_txs=self.multi_send_txs,
            chain_id=self.params.mech_chain_id,
        )
        expected_performative = ContractApiMessage.Performative.RAW_TRANSACTION
        if response_msg.performative != expected_performative:
            self.context.logger.error(
                "Couldn't compile the multisend tx. "  # type: ignore
                f"Expected response performative {expected_performative.value}, "  # type: ignore
                f"received {response_msg.performative.value}: {response_msg}"
            )
            return False

        multisend_data_str = response_msg.raw_transaction.body.get("data", None)
        if multisend_data_str is None:
            self.context.logger.error(
                f"Something went wrong while trying to prepare the multisend data: {response_msg}"
            )
            return False

        # strip "0x" from the response
        multisend_data_str = str(response_msg.raw_transaction.body["data"])[2:]
        self.multisend_data = bytes.fromhex(multisend_data_str)
        return True

    def _build_multisend_safe_tx_hash(self) -> WaitableConditionType:
        """Prepares and returns the safe tx hash for a multisend tx."""
        response_msg = yield from self.get_contract_api_response(
            performative=ContractApiMessage.Performative.GET_STATE,  # type: ignore
            contract_address=self.synchronized_data.safe_contract_address,
            contract_id=str(GnosisSafeContract.contract_id),
            contract_callable="get_raw_safe_transaction_hash",
            to_address=self.params.multisend_address,
            value=self.txs_value,
            data=self.multisend_data,
            safe_tx_gas=SAFE_GAS,
            operation=SafeOperation.DELEGATE_CALL.value,
            chain_id=self.params.mech_chain_id,
        )

        if response_msg.performative != ContractApiMessage.Performative.STATE:
            self.context.logger.error(
                "Couldn't get safe tx hash. Expected response performative "  # type: ignore
                f"{ContractApiMessage.Performative.STATE.value}, "  # type: ignore
                f"received {response_msg.performative.value}: {response_msg}."
            )
            return False

        tx_hash = response_msg.state.body.get("tx_hash", None)
        if tx_hash is None or len(tx_hash) != TX_HASH_LENGTH:
            self.context.logger.error(
                "Something went wrong while trying to get the buy transaction's hash. "
                f"Invalid hash {tx_hash!r} was returned."
            )
            return False

        # strip "0x" from the response hash
        self.safe_tx_hash = tx_hash
        return True

    def wait_for_condition_with_sleep(
        self,
        condition_gen: Callable[[], WaitableConditionType],
        timeout: Optional[float] = None,
        sleep_time_override: Optional[int] = None,
    ) -> Generator[None, None, None]:
        """Wait for a condition to happen and sleep in-between checks.

        This is a modified version of the base `wait_for_condition` method which:
            1. accepts a generator that creates the condition instead of a callable
            2. sleeps in-between checks

        :param condition_gen: a generator of the condition to wait for
        :param timeout: the maximum amount of time to wait
        :param sleep_time_override: override for the sleep time.
            If None is given, the default value is used, which is the RPC timeout set in the configuration.
        :yield: None
        """

        deadline = (
            datetime.now() + timedelta(0, timeout)
            if timeout is not None
            else datetime.max
        )

        sleep_time = sleep_time_override or self.params.rpc_sleep_time
        while True:
            condition_satisfied = yield from condition_gen()
            if condition_satisfied:
                break
            if timeout is not None and datetime.now() > deadline:
                raise TimeoutException()
            self.context.logger.info(f"Retrying in {sleep_time} seconds.")
            yield from self.sleep(sleep_time)

    def _write_benchmark_results(
        self,
        prediction_response: PredictionResponse,
        bet_amount: Optional[float] = None,
        liquidity_info: LiquidityInfo = INIT_LIQUIDITY_INFO,
    ) -> None:
        """Write the results to the benchmarking file."""
        add_headers = False
        results_path = self.params.store_path / self.benchmarking_mode.results_filename
        if not os.path.isfile(results_path):
            add_headers = True

        with open(results_path, "a") as results_file:
            if add_headers:
                headers = (
                    self.benchmarking_mode.question_id_field,
                    self.benchmarking_mode.question_field,
                    self.benchmarking_mode.answer_field,
                    P_YES_FIELD,
                    P_NO_FIELD,
                    CONFIDENCE_FIELD,
                    self.benchmarking_mode.bet_amount_field,
                    L0_START_FIELD,
                    L1_START_FIELD,
                    L0_END_FIELD,
                    L1_END_FIELD,
                )
                row = ",".join(headers) + NEW_LINE
                results_file.write(row)

            results = (
                self.mock_data.id,
                # reintroduce duplicate quotes and quote the question
                # as it may contain commas which are also used as separators
                QUOTE + self.mock_data.question.replace(QUOTE, TWO_QUOTES) + QUOTE,
                self.mock_data.answer,
                prediction_response.p_yes,
                prediction_response.p_no,
                prediction_response.confidence,
                bet_amount,
                liquidity_info.l0_start,
                liquidity_info.l1_start,
                liquidity_info.l0_end,
                liquidity_info.l1_end,
            )
            results_text = tuple(str(res) for res in results)
            row = ",".join(results_text) + NEW_LINE
            results_file.write(row)

    def _calc_token_amount(
        self,
        operation: TradingOperation,
        amount_field: str,
        amount_param_name: str,
    ) -> WaitableConditionType:
        """Calculate the token amount for buying/selling."""

        response_msg = yield from self.get_contract_api_response(
            performative=ContractApiMessage.Performative.GET_RAW_TRANSACTION,  # type: ignore
            contract_address=self.market_maker_contract_address,
            contract_id=str(FixedProductMarketMakerContract.contract_id),
            contract_callable=f"calc_{operation.value}_amount",
            outcome_index=self.outcome_index,
            chain_id=self.params.mech_chain_id,
            **{
                amount_param_name: self.investment_amount,
            },  # type: ignore
        )
        if response_msg.performative != ContractApiMessage.Performative.RAW_TRANSACTION:
            self.context.logger.error(
                f"Could not calculate the {operation} amount: {response_msg}"
            )
            return False

        token_amount = response_msg.raw_transaction.body.get(amount_field, None)
        if token_amount is None:
            self.context.logger.error(
                f"Something went wrong while trying to get the {amount_field} for the conditional token: {response_msg}"
            )
            return False

        if operation == TradingOperation.BUY:
            self.buy_amount = remove_fraction_wei(token_amount, self.params.slippage)
        else:
            # LATENT BUG (kept as-is — dead code path, see decision_receive.py
            # "Selling flow is currently not supported in production").
            # remove_fraction_wei REDUCES token_amount, which is correct for buy
            # minOutcomeTokensToBuy (a floor) but WRONG for sell
            # maxOutcomeTokensToSell (a ceiling): capping below the AMM's
            # required count would revert under any adverse pool movement.
            # Correct direction would inflate (1 + slippage). The Omenstrat
            # withdrawal feature uses a separate `inflate_for_slippage` helper
            # to avoid this.
            self.sell_amount = remove_fraction_wei(token_amount, self.params.slippage)

        return True

    def _calc_buy_amount(self) -> WaitableConditionType:
        """Calculate the buy amount of the conditional token."""
        return self._calc_token_amount(
            operation=TradingOperation.BUY,
            amount_field="amount",
            amount_param_name="investment_amount",
        )

    def _calc_sell_amount(self) -> WaitableConditionType:
        """Calculate the sell amount of the conditional token."""
        return self._calc_token_amount(
            operation=TradingOperation.SELL,
            amount_field="amount",
            amount_param_name="return_amount",
        )

    def _build_token_tx(self, operation: TradingOperation) -> WaitableConditionType:
        """Get the tx data encoded for buying or selling tokens."""
        params: Dict[str, Any] = {
            "performative": ContractApiMessage.Performative.GET_STATE,  # type: ignore
            "contract_address": self.market_maker_contract_address,
            "contract_id": str(FixedProductMarketMakerContract.contract_id),
            "contract_callable": f"get_{operation.value}_data",
            "outcome_index": self.outcome_index,
            "chain_id": self.params.mech_chain_id,
        }

        if operation == TradingOperation.BUY:
            params.update(
                {
                    "investment_amount": self.investment_amount,
                    "min_outcome_tokens_to_buy": self.buy_amount,
                }
            )
        else:
            params.update(
                {
                    "return_amount": self.return_amount,
                    "max_outcome_tokens_to_sell": self.sell_amount,
                }
            )

        response_msg = yield from self.get_contract_api_response(**params)

        if response_msg.performative != ContractApiMessage.Performative.STATE:
            self.context.logger.error(
                f"Could not get the data for the {operation} transaction: {response_msg}"
            )
            return False

        tx_data = response_msg.state.body.get("data", None)
        if tx_data is None:
            self.context.logger.error(
                f"Something went wrong while trying to encode the {operation} data: {response_msg}"
            )
            return False

        batch = MultisendBatch(
            to=self.market_maker_contract_address,
            data=HexBytes(tx_data),
        )
        self.multisend_batches.append(batch)
        return True

    def _build_buy_tx(self) -> WaitableConditionType:
        """Get the buy tx data encoded."""
        return self._build_token_tx(TradingOperation.BUY)

    def _build_sell_tx(self) -> WaitableConditionType:
        """Get the sell tx data encoded."""
        return self._build_token_tx(TradingOperation.SELL)

    def build_approval_tx(
        self, amount: int, spender: str, token: str
    ) -> WaitableConditionType:
        """Build an ERC20 approve transaction."""
        response_msg = yield from self.get_contract_api_response(
            performative=ContractApiMessage.Performative.GET_STATE,  # type: ignore
            contract_address=self.collateral_token,
            contract_id=str(ERC20.contract_id),
            contract_callable="build_approval_tx",
            spender=spender,
            amount=amount,
        )

        if response_msg.performative != ContractApiMessage.Performative.STATE:
            self.context.logger.info(f"Could not build approval tx: {response_msg}")
            return False

        approval_data = response_msg.state.body.get("data")
        if approval_data is None:
            self.context.logger.info(f"Could not build approval tx: {response_msg}")
            return False

        batch = MultisendBatch(
            to=token,
            data=HexBytes(approval_data),
        )
        self.multisend_batches.append(batch)
        return True

    def finish_behaviour(self, payload: BaseTxPayload) -> Generator:
        """Finish the behaviour."""
        with self.context.benchmark_tool.measure(self.behaviour_id).consensus():
            yield from self.send_a2a_transaction(payload)
            yield from self.wait_until_round_end()

        self.set_done()

    def _update_bet_strategy(self, bet: Bet) -> None:
        """Update the strategy for the bet that was just placed."""
        try:
            # Get current trading strategy and store it directly
            trading_strategy = self.shared_state.chatui_config.trading_strategy

            # Update strategy for the bet
            bet.strategy = trading_strategy

            self.context.logger.info(
                f"Updated strategy for bet {bet.id}: {trading_strategy}"
            )

        except Exception as e:
            self.context.logger.warning(f"Could not update bet strategy: {e}")


def _paper_request_id(response: Optional[MechInteractionResponse]) -> Optional[str]:
    """Return the id of the request behind ``response``: an integer id as 32-byte hex, a string id as given.

    :param response: the mech's response, or ``None``.
    :return: the request id, or ``None`` when there is none.
    """
    if response is None:
        return None
    # The marketplace leaves ``requestId`` at 0.
    raw = response.requestIds[0] if response.requestIds else response.requestId
    if isinstance(raw, int):
        return f"0x{raw:064x}" if raw else None
    return str(raw) or None


def _json_safe(value: Any) -> Any:
    """Return ``value`` as plain JSON data, serializing bets and dataclasses as stored.

    :param value: the value to convert.
    :return: the JSON-compatible value.
    """
    return json.loads(json.dumps(value, cls=_PaperEncoder))


class _PaperEncoder(BetsEncoder):
    """Encode bets as the market store does, and anything else unknown as text."""

    def default(self, o: Any) -> Any:
        """Encode ``o``.

        :param o: the object to encode.
        :return: a JSON-compatible value.
        """
        try:
            return super().default(o)
        except TypeError:
            return str(o)


def _paper_prediction(
    response: Optional[MechInteractionResponse],
) -> Optional[Dict[str, Any]]:
    """Return the forecast in ``response`` as the paper store keeps it.

    :param response: the mech's response, or ``None``.
    :return: ``p_yes``, ``p_no``, ``confidence`` and ``info_utility``, or ``None`` when unusable.
    """
    if response is None or response.result is None:
        return None
    try:
        return dataclasses.asdict(PredictionResponse(**loads_bounded(response.result)))
    except (KeyError, TypeError, ValueError, OverflowError):  # mech-supplied
        return None

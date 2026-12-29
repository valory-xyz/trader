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

"""Tests for the models module of decision_maker_abci."""

import time
from typing import Any, Generator, Optional
from unittest.mock import MagicMock, patch

import pytest
from aea.exceptions import AEAEnforceError
from hexbytes import HexBytes
from web3.constants import HASH_ZERO

from packages.valory.connections.polymarket_client.request_types import (
    CLOB_UNREACHABLE,
)
from packages.valory.skills.decision_maker_abci.models import (
    AccuracyInfoFields,
    BenchmarkingMockData,
    DecisionMakerParams,
    LiquidityInfo,
    MAX_AGENT_RELEASE_VERSION_LEN,
    MultisendBatch,
    PromptTemplate,
    REQUIRED_BET_TEMPLATE_KEYS,
    RedeemingProgress,
    SharedState,
    ZERO_BYTES,
    ZERO_HEX,
    _raise_incorrect_config,
    check_prompt_template,
    extract_keys_from_template,
)
from packages.valory.skills.decision_maker_abci.policy import EGreedyPolicy
from packages.valory.skills.decision_maker_abci.redeem_info import (
    Condition,
    FPMM,
    Question,
    Trade,
)


@pytest.fixture
def london_tz(monkeypatch: pytest.MonkeyPatch) -> Generator[None, None, None]:
    """Run the test with the local timezone set to Europe/London.

    :param monkeypatch: the pytest monkeypatch fixture.
    :yield: nothing; the timezone is restored afterwards.
    """
    monkeypatch.setenv("TZ", "Europe/London")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


class TestPromptTemplate:
    """Tests for the PromptTemplate class."""

    def test_template_substitution(self) -> None:
        """Test that PromptTemplate performs substitution with '@' delimiter."""
        template = PromptTemplate("Will @{question} happen? Yes: @{yes}, No: @{no}")
        result = template.safe_substitute(
            question="it rain", yes="likely", no="unlikely"
        )
        assert result == "Will it rain happen? Yes: likely, No: unlikely"


class TestLiquidityInfo:
    """Tests for the LiquidityInfo dataclass."""

    def test_default_values(self) -> None:
        """Test that default values are None."""
        info = LiquidityInfo()
        assert info.l0_start is None
        assert info.l1_start is None
        assert info.l0_end is None
        assert info.l1_end is None

    def test_validate_start_information_success(self) -> None:
        """Test validate_start_information with valid data."""
        info = LiquidityInfo(l0_start=100, l1_start=200)
        result = info.validate_start_information()
        assert result == (100, 200)

    def test_validate_start_information_missing_l0(self) -> None:
        """Test validate_start_information raises when l0_start is None."""
        info = LiquidityInfo(l1_start=200)
        with pytest.raises(ValueError, match="incomplete"):
            info.validate_start_information()

    def test_validate_start_information_missing_l1(self) -> None:
        """Test validate_start_information raises when l1_start is None."""
        info = LiquidityInfo(l0_start=100)
        with pytest.raises(ValueError, match="incomplete"):
            info.validate_start_information()

    def test_validate_end_information_success(self) -> None:
        """Test validate_end_information with valid data."""
        info = LiquidityInfo(l0_end=300, l1_end=400)
        result = info.validate_end_information()
        assert result == (300, 400)

    def test_validate_end_information_missing_l0(self) -> None:
        """Test validate_end_information raises when l0_end is None."""
        info = LiquidityInfo(l1_end=400)
        with pytest.raises(ValueError, match="incomplete"):
            info.validate_end_information()

    def test_validate_end_information_missing_l1(self) -> None:
        """Test validate_end_information raises when l1_end is None."""
        info = LiquidityInfo(l0_end=300)
        with pytest.raises(ValueError, match="incomplete"):
            info.validate_end_information()

    def test_get_new_prices(self) -> None:
        """Test get_new_prices calculation."""
        info = LiquidityInfo(l0_end=200, l1_end=400)
        liquidity_constants = [1000.0, 2000.0]
        prices = info.get_new_prices(liquidity_constants)
        assert prices == [5.0, 5.0]

    def test_get_end_liquidity(self) -> None:
        """Test get_end_liquidity returns end liquidity values."""
        info = LiquidityInfo(l0_end=300, l1_end=400)
        result = info.get_end_liquidity()
        assert result == [300, 400]


class TestRedeemingProgress:
    """Tests for the RedeemingProgress dataclass."""

    def test_default_values(self) -> None:
        """Test that default values are set correctly."""
        progress = RedeemingProgress()
        assert progress.trades == set()
        assert progress.utilized_tools == {}
        assert progress.policy is None
        assert progress.claimable_amounts == {}
        assert progress.earliest_block_number == 0
        assert progress.event_filtering_batch_size == 0
        assert progress.check_started is False
        assert progress.check_from_block == "earliest"
        assert progress.check_to_block == "latest"
        assert progress.cleaned is False
        assert progress.payouts == {}
        assert progress.unredeemed_trades == {}
        assert progress.claim_started is False
        assert progress.claim_from_block == "earliest"
        assert progress.claim_to_block == "latest"
        assert progress.answered == []
        assert progress.claiming_condition_ids == []
        assert progress.claimed_condition_ids == []

    @staticmethod
    def _trade(condition_byte: bytes, title: str, answer: str) -> Trade:
        """Return a trade on a binary market with the given answer."""
        return Trade(
            fpmm=FPMM(
                answerFinalizedTimestamp=1000,
                collateralToken="0xtoken",
                condition=Condition(
                    id=HexBytes(condition_byte * 32), outcomeSlotCount=2
                ),
                creator="0xcreator",
                creationTimestamp=900,
                currentAnswer=answer,
                question=Question(id=condition_byte * 32, data=f"{title}\u241fYes"),
                templateId=2,
            ),
            outcomeIndex=0,
            outcomeTokenMarginalPrice=0.5,
            outcomeTokensTraded=10,
            transactionHash="0xhash",
        )

    def test_claiming_payouts(self) -> None:
        """Each market being claimed pays its claimable amount; an invalid one an equal share."""
        won = self._trade(b"\x01", "Won market", "0x" + "0" * 64)
        invalid = self._trade(b"\x02", "Invalid market", "0x" + "f" * 64)
        not_claiming = self._trade(b"\x03", "Later", "0x" + "0" * 64)
        progress = RedeemingProgress(
            trades={won, invalid, not_claiming},
            claimable_amounts={
                won.fpmm.condition.id: 3 * 10**18,
                invalid.fpmm.condition.id: 4 * 10**18,
                not_claiming.fpmm.condition.id: 10**18,
            },
            claiming_condition_ids=[
                won.fpmm.condition.id.to_0x_hex(),
                invalid.fpmm.condition.id.to_0x_hex(),
            ],
        )

        assert sorted(progress.claiming_payouts) == [
            ("Invalid market", 2 * 10**18),
            ("Won market", 3 * 10**18),
        ]

    def test_check_finished_not_started(self) -> None:
        """Test check_finished when check has not started."""
        progress = RedeemingProgress()
        assert progress.check_finished is False

    def test_check_finished_in_progress(self) -> None:
        """Test check_finished when check is in progress."""
        progress = RedeemingProgress(
            check_started=True, check_from_block=0, check_to_block=100
        )
        assert progress.check_finished is False

    def test_check_finished_completed(self) -> None:
        """Test check_finished when check is completed."""
        progress = RedeemingProgress(
            check_started=True, check_from_block=100, check_to_block=100
        )
        assert progress.check_finished is True

    def test_claim_finished_not_started(self) -> None:
        """Test claim_finished when claim has not started."""
        progress = RedeemingProgress()
        assert progress.claim_finished is False

    def test_claim_finished_in_progress(self) -> None:
        """Test claim_finished when claim is in progress."""
        progress = RedeemingProgress(
            claim_started=True, claim_from_block=0, claim_to_block=100
        )
        assert progress.claim_finished is False

    def test_claim_finished_completed(self) -> None:
        """Test claim_finished when claim is completed."""
        progress = RedeemingProgress(
            claim_started=True, claim_from_block=100, claim_to_block=100
        )
        assert progress.claim_finished is True

    def test_claim_params_empty(self) -> None:
        """Test claim_params when answered is empty."""
        progress = RedeemingProgress()
        result = progress.claim_params
        assert result == ([], [], [], [])

    def test_claim_params_with_answers(self) -> None:
        """Test claim_params with valid answers."""
        progress = RedeemingProgress(
            answered=[
                {
                    "args": {
                        "history_hash": b"\x00" * 32,
                        "user": "0xuser1",
                        "bond": 100,
                        "answer": b"\x01",
                    }
                },
                {
                    "args": {
                        "history_hash": b"\x01" * 32,
                        "user": "0xuser2",
                        "bond": 200,
                        "answer": b"\x02",
                    }
                },
            ]
        )
        result = progress.claim_params
        assert result is not None
        history_hashes, addresses, bonds, answers = result
        assert len(history_hashes) == 2
        assert len(addresses) == 2
        assert len(bonds) == 2
        assert len(answers) == 2
        # Last entry in reversed iteration gets ZERO_BYTES
        assert history_hashes[1] == ZERO_BYTES
        # First entry in reversed iteration gets history_hash from self.answered[i+1]
        # reversed: [answer2, answer1], i=0: self.answered[1] = answer2
        assert history_hashes[0] == b"\x01" * 32

    def test_claim_params_with_key_error(self) -> None:
        """Test claim_params returns None when KeyError is raised."""
        progress = RedeemingProgress(
            answered=[
                {"args": {"missing_key": "value"}},
            ]
        )
        result = progress.claim_params
        assert result is None


class TestExtractKeysFromTemplate:
    """Tests for the extract_keys_from_template function."""

    def test_extract_keys_at_delimiter(self) -> None:
        """Test extracting keys with '@' delimiter."""
        keys = extract_keys_from_template("@", "@{yes} and @{no} and @{question}")
        assert keys == {"yes", "no", "question"}

    def test_extract_keys_dollar_delimiter(self) -> None:
        """Test extracting keys with '$' delimiter."""
        keys = extract_keys_from_template("$", "${key1} ${key2}")
        assert keys == {"key1", "key2"}

    def test_extract_keys_no_match(self) -> None:
        """Test extracting keys when no keys are present."""
        keys = extract_keys_from_template("@", "no keys here")
        assert keys == set()


class TestCheckPromptTemplate:
    """Tests for the check_prompt_template function."""

    def test_valid_template(self) -> None:
        """Test that a valid template passes the check."""
        template = PromptTemplate("@{yes} @{no} @{question}")
        check_prompt_template(template)

    def test_missing_key_raises(self) -> None:
        """Test that a template missing required keys raises ValueError."""
        template = PromptTemplate("@{yes} @{no}")
        with pytest.raises(ValueError, match="should contain exclusively"):
            check_prompt_template(template)

    def test_extra_key_raises(self) -> None:
        """Test that a template with extra keys raises an error (KeyError from pop on empty set)."""
        template = PromptTemplate("@{yes} @{no} @{question} @{extra}")
        with pytest.raises(KeyError):
            check_prompt_template(template)

    def test_no_keys_raises(self) -> None:
        """Test that a template with no keys raises ValueError."""
        template = PromptTemplate("no keys at all")
        with pytest.raises(ValueError, match="should contain exclusively"):
            check_prompt_template(template)


class TestRaiseIncorrectConfig:
    """Tests for the _raise_incorrect_config function."""

    def test_raises_value_error(self) -> None:
        """Test that _raise_incorrect_config raises ValueError."""
        with pytest.raises(ValueError, match="incorrectly formatted"):
            _raise_incorrect_config("test_key", [1, 2, 3])


class TestMultisendBatch:
    """Tests for the MultisendBatch dataclass."""

    def test_creation(self) -> None:
        """Test creating a MultisendBatch."""
        batch = MultisendBatch(to="0xaddress", data=HexBytes(b"\x01"))
        assert batch.to == "0xaddress"
        assert batch.data == HexBytes(b"\x01")
        assert batch.value == 0

    def test_custom_value(self) -> None:
        """Test creating a MultisendBatch with custom value."""
        batch = MultisendBatch(to="0xaddress", data=HexBytes(b"\x01"), value=100)
        assert batch.value == 100


class TestBenchmarkingMockData:
    """Tests for the BenchmarkingMockData dataclass."""

    def test_creation(self) -> None:
        """Test creating a BenchmarkingMockData instance."""
        data = BenchmarkingMockData(
            id="test_id", question="Will it rain?", answer="yes", p_yes=0.8
        )
        assert data.id == "test_id"
        assert data.question == "Will it rain?"
        assert data.answer == "yes"
        assert data.p_yes == 0.8

    def test_is_winning_yes_high_pyes(self) -> None:
        """Test is_winning when answer is yes and p_yes > 0.5."""
        data = BenchmarkingMockData(id="1", question="q", answer="yes", p_yes=0.7)
        assert data.is_winning is True

    def test_is_winning_yes_low_pyes(self) -> None:
        """Test is_winning when answer is yes and p_yes < 0.5."""
        data = BenchmarkingMockData(id="1", question="q", answer="yes", p_yes=0.3)
        assert data.is_winning is False

    def test_is_winning_no_low_pyes(self) -> None:
        """Test is_winning when answer is no and p_yes < 0.5."""
        data = BenchmarkingMockData(id="1", question="q", answer="no", p_yes=0.3)
        assert data.is_winning is True

    def test_is_winning_no_high_pyes(self) -> None:
        """Test is_winning when answer is no and p_yes > 0.5."""
        data = BenchmarkingMockData(id="1", question="q", answer="no", p_yes=0.7)
        assert data.is_winning is False


class TestConstants:
    """Tests for module-level constants."""

    def test_zero_hex(self) -> None:
        """Test ZERO_HEX constant."""
        assert ZERO_HEX == HASH_ZERO[2:]

    def test_zero_bytes(self) -> None:
        """Test ZERO_BYTES constant."""
        assert ZERO_BYTES == bytes.fromhex(HASH_ZERO[2:])

    def test_required_bet_template_keys(self) -> None:
        """Test REQUIRED_BET_TEMPLATE_KEYS constant."""
        assert REQUIRED_BET_TEMPLATE_KEYS == {"yes", "no", "question"}


def _make_shared_state_via_init() -> SharedState:
    """Create a SharedState by calling __init__ with mocked super().__init__."""
    mock_context = MagicMock()
    with patch.object(SharedState.__mro__[1], "__init__", return_value=None):
        state = SharedState(skill_context=mock_context)
    state._context = mock_context
    return state


class TestSharedStateInit:
    """Tests for the SharedState.__init__ method."""

    def test_init_sets_default_attributes(self) -> None:
        """Test that __init__ sets all expected default attributes."""
        state = _make_shared_state_via_init()
        assert isinstance(state.redeeming_progress, RedeemingProgress)
        assert state.strategy_to_filehash == {}
        assert state.strategies_executables == {}
        assert state.in_flight_req is False
        assert state.req_to_callback == {}
        assert state.mock_data is None
        assert state.liquidity_cache == {}
        assert state.simulated_days == []
        assert state.simulated_days_idx == 0
        assert state.liquidity_amounts == {}
        assert state.liquidity_prices == {}
        assert state.last_benchmarking_has_run is False
        assert state.bet_id_row_manager == {}
        assert state.benchmarking_mech_calls == 0
        assert state.mech_timed_out is False
        assert state.orderbook_failures == 0
        assert state.orderbook_failing_since is None
        assert state.orderbook_fetch_failed is False
        # Must default to None, not False: the staking-regime cache distinguishes
        # "never computed" (None ⇒ read on-chain) from a computed OLD verdict
        # (False ⇒ cache hit). A False default would suppress the first read.
        assert state.staking_regime_is_new is None
        assert state.position_move_submitted is False
        assert state.withdrawal_unsold_positions == frozenset()
        assert state.withdrawal_unsaved_records == {}
        assert state.polymarket_unresolved_orders == []
        assert state.polymarket_unanswered_sells == {}
        assert state.withdrawal_has_unreadable_position is False
        assert state.omen_unread_sales == []
        assert state.omen_unsettled_positions == {}
        assert state.omen_lost_sales == {}


class TestOrderbookFailures:
    """Tests for the count of consecutive failed order-book fetches."""

    @staticmethod
    def _state() -> SharedState:
        state = object.__new__(SharedState)
        state.orderbook_failures = 0
        state.orderbook_failing_since = None
        return state

    def test_failures_count_from_the_first_one(self) -> None:
        """Consecutive failures add up and keep the time of the first."""
        state = self._state()
        for timestamp in (100, 200, 300):
            state.record_orderbook_fetch(False, timestamp)
        assert state.orderbook_failures == 3
        assert state.orderbook_failing_since == 100

    def test_reached_fetch_resets_the_count(self) -> None:
        """A fetch that reaches the CLOB ends the run of failures."""
        state = self._state()
        state.record_orderbook_fetch(False, 100)
        state.record_orderbook_fetch(True, 200)
        assert state.orderbook_failures == 0
        assert state.orderbook_failing_since is None
        state.record_orderbook_fetch(False, 300)
        assert state.orderbook_failing_since == 300

    @pytest.mark.parametrize(
        "response, error, reached",
        [
            ({"asks": [], "bids": []}, None, True),
            ({"error": "404"}, "404", True),
            ({"error": "reset", CLOB_UNREACHABLE: True}, "reset", False),
            (None, "no response", False),
            ("odd", "unexpected 'odd'", True),
        ],
    )
    def test_response_is_counted_by_reach(
        self, response: Any, error: Optional[str], reached: bool
    ) -> None:
        """A response counts as a failure only when the CLOB could not be reached."""
        state = self._state()
        state.orderbook_failures = 2
        assert state.record_orderbook_response(response, 100) == (error, reached)
        assert state.orderbook_failures == (0 if reached else 3)

    @pytest.mark.parametrize(
        "failures, expected", [(0, False), (4, False), (5, True), (6, True)]
    )
    def test_unavailable_from_the_threshold(
        self, failures: int, expected: bool
    ) -> None:
        """The order books are unavailable from the threshold on."""
        state = self._state()
        state.orderbook_failures = failures
        assert state.is_orderbook_unavailable(5) is expected


class TestSharedState:
    """Tests for the SharedState model class."""

    def setup_method(self) -> None:
        """Set up the SharedState instance bypassing __init__."""
        self.state = object.__new__(SharedState)
        self.state.mock_data = None
        self.state.liquidity_prices = {}
        self.state.liquidity_amounts = {}
        self.state.simulated_days = []
        self.state.simulated_days_idx = 0
        self.state._context = MagicMock()
        self.state.redeeming_progress = MagicMock()
        self.state.strategy_to_filehash = {}
        self.state.strategies_executables = {}

    def test_mock_question_id_raises_when_no_mock_data(self) -> None:
        """Test mock_question_id raises ValueError when mock_data is None."""
        with pytest.raises(ValueError, match="mock data have not been set"):
            _ = self.state.mock_question_id

    def test_mock_question_id_returns_id(self) -> None:
        """Test mock_question_id returns the id from mock_data."""
        self.state.mock_data = BenchmarkingMockData(
            id="test_id", question="q", answer="yes", p_yes=0.5
        )
        assert self.state.mock_question_id == "test_id"

    def test_get_liquidity_info_raises_when_id_not_found(self) -> None:
        """Test _get_liquidity_info raises ValueError when id is not in the data."""
        self.state.mock_data = BenchmarkingMockData(
            id="missing_id", question="q", answer="yes", p_yes=0.5
        )
        with pytest.raises(ValueError, match="no liquidity information"):
            self.state._get_liquidity_info({})

    def test_get_liquidity_info_returns_data(self) -> None:
        """Test _get_liquidity_info returns data when id is found."""
        self.state.mock_data = BenchmarkingMockData(
            id="test_id", question="q", answer="yes", p_yes=0.5
        )
        data = {"test_id": [100, 200]}
        result = self.state._get_liquidity_info(data)
        assert result == [100, 200]

    def test_current_liquidity_prices_getter(self) -> None:
        """Test current_liquidity_prices getter."""
        self.state.mock_data = BenchmarkingMockData(
            id="test_id", question="q", answer="yes", p_yes=0.5
        )
        self.state.liquidity_prices = {"test_id": [0.6, 0.4]}
        result = self.state.current_liquidity_prices
        assert result == [0.6, 0.4]

    def test_current_liquidity_prices_setter(self) -> None:
        """Test current_liquidity_prices setter."""
        self.state.mock_data = BenchmarkingMockData(
            id="test_id", question="q", answer="yes", p_yes=0.5
        )
        self.state.current_liquidity_prices = [0.7, 0.3]
        assert self.state.liquidity_prices["test_id"] == [0.7, 0.3]

    def test_current_liquidity_amounts_getter(self) -> None:
        """Test current_liquidity_amounts getter."""
        self.state.mock_data = BenchmarkingMockData(
            id="test_id", question="q", answer="yes", p_yes=0.5
        )
        self.state.liquidity_amounts = {"test_id": [1000, 2000]}
        result = self.state.current_liquidity_amounts
        assert result == [1000, 2000]

    def test_current_liquidity_amounts_setter(self) -> None:
        """Test current_liquidity_amounts setter."""
        self.state.mock_data = BenchmarkingMockData(
            id="test_id", question="q", answer="yes", p_yes=0.5
        )
        self.state.current_liquidity_amounts = [3000, 4000]
        assert self.state.liquidity_amounts["test_id"] == [3000, 4000]

    @pytest.mark.skipif(not hasattr(time, "tzset"), reason="needs time.tzset")
    @pytest.mark.parametrize(
        "now_ts",
        [
            1768478400,  # 2026-01-15T12:00:00Z, no clock change in the window
            1792756800,  # 2026-10-23T12:00:00Z, window crosses the UK clock change
        ],
        ids=["january", "october_dst"],
    )
    @pytest.mark.parametrize(
        "extra, days",
        # The last day is simulated only while the latest bet opens more than
        # the safe voting range after it.
        [(1, 6), (0, 5)],
        ids=["last_day_in", "last_day_out"],
    )
    @pytest.mark.usefixtures("london_tz")
    def test_initialize_simulated_now_timestamps(
        self, now_ts: int, extra: int, days: int
    ) -> None:
        """Simulated days are exactly one day apart in any local timezone."""
        safe_voting_range = 60

        # Create mock bets with openingTimestamp in the future
        mock_bet1 = MagicMock()
        mock_bet1.openingTimestamp = now_ts + 86400 * 3 + safe_voting_range + 1
        mock_bet2 = MagicMock()
        mock_bet2.openingTimestamp = now_ts + 86400 * 5 + safe_voting_range + extra
        bets = [mock_bet1, mock_bet2]

        with patch(
            "packages.valory.skills.decision_maker_abci.models.time.time",
            return_value=float(now_ts),
        ):
            self.state._initialize_simulated_now_timestamps(bets, safe_voting_range)  # type: ignore[arg-type]

        assert self.state.simulated_days_idx == 0
        assert self.state.simulated_days == [now_ts + i * 86400 for i in range(days)]

    def test_increase_one_day_simulation(self) -> None:
        """Test increase_one_day_simulation increments the index."""
        self.state.simulated_days_idx = 2
        self.state.increase_one_day_simulation()
        assert self.state.simulated_days_idx == 3

    def test_check_benchmarking_finished_false(self) -> None:
        """Test check_benchmarking_finished returns False when not all days simulated."""
        self.state.simulated_days = [1, 2, 3]
        self.state.simulated_days_idx = 1
        assert self.state.check_benchmarking_finished() is False

    def test_check_benchmarking_finished_true(self) -> None:
        """Test check_benchmarking_finished returns True when all days simulated."""
        self.state.simulated_days = [1, 2, 3]
        self.state.simulated_days_idx = 3
        assert self.state.check_benchmarking_finished() is True

    def test_get_simulated_now_timestamp_initializes_when_empty(self) -> None:
        """Test get_simulated_now_timestamp initializes simulated_days when empty."""
        now_ts = int(time.time())
        safe_voting_range = 60

        mock_bet = MagicMock()
        mock_bet.openingTimestamp = now_ts + 86400 * 2 + safe_voting_range + 1
        bets = [mock_bet]

        result = self.state.get_simulated_now_timestamp(bets, safe_voting_range)  # type: ignore[arg-type]

        assert len(self.state.simulated_days) > 0
        assert result == self.state.simulated_days[0]

    def test_get_simulated_now_timestamp_returns_current_day(self) -> None:  # type: ignore[arg-type]
        """Test get_simulated_now_timestamp returns the timestamp at the current index."""
        self.state.simulated_days = [100, 200, 300]
        self.state.simulated_days_idx = 1
        result = self.state.get_simulated_now_timestamp([], 60)
        assert result == 200

    def test_setup(self) -> None:
        """Test the setup method of SharedState."""
        mock_params = MagicMock()
        mock_params.event_filtering_batch_size = 100
        mock_params.file_hash_to_strategies = {
            "hash1": ["strategy_a", "strategy_b"],
            "hash2": ["strategy_c"],
        }
        mock_params.trading_strategy = "strategy_a"
        self.state.context.params = mock_params
        self.state.redeeming_progress = MagicMock()

        with patch.object(type(self.state).__mro__[1], "setup", return_value=None):  # type: ignore[arg-type]
            self.state.setup()

        assert self.state.strategy_to_filehash == {
            "strategy_a": "hash1",
            "strategy_b": "hash1",
            "strategy_c": "hash2",
        }
        assert self.state.redeeming_progress.event_filtering_batch_size == 100

    def test_setup_raises_for_invalid_strategy(self) -> None:
        """Test setup raises ValueError when selected strategy is not in executables."""
        mock_params = MagicMock()
        mock_params.event_filtering_batch_size = 100
        mock_params.file_hash_to_strategies = {
            "hash1": ["strategy_a"],
        }
        mock_params.trading_strategy = "nonexistent_strategy"
        self.state.context.params = mock_params
        self.state.redeeming_progress = MagicMock()

        with (
            patch.object(
                type(self.state).__mro__[1], "setup", return_value=None  # type: ignore[arg-type]
            ),
            pytest.raises(ValueError, match="not in the strategies"),
        ):
            self.state.setup()


def _build_decision_maker_params_kwargs() -> dict:
    """Build a complete kwargs dict suitable for DecisionMakerParams.__init__."""
    mock_context = MagicMock()
    return {
        "skill_context": mock_context,
        "name": "params",
        "agent_registry_address": "0xaddr",
        "mech_marketplace_v1_suitable_tools": [],
        "sample_bets_closing_days": 7,
        "declined_market_cooldown": 3600,
        "orderbook_unavailable_threshold": 5,
        "polymarket_spread_min": 0.0,
        "polymarket_spread_max": 1.0,
        "trading_strategy": "kelly_criterion",
        "use_fallback_strategy": False,
        "tools_accuracy_hash": "hash123",
        "prompt_template": "@{yes} @{no} @{question}",
        "dust_threshold": 100,
        "conditional_tokens_address": "0xcond",
        "realitio_proxy_address": "0xproxy",
        "realitio_address": "0xrealitio",
        "event_filtering_batch_size": 500,
        "reduce_factor": 0.5,
        "minimum_batch_size": 10,
        "max_filtering_retries": 3,
        "redeeming_batch_size": 5,
        "redeem_round_timeout": 30.0,
        "withdrawal_round_timeout": 1800.0,
        "slippage": 0.1,
        "policy_epsilon": 0.2,
        "tool_accuracy_prior_requests": 10,
        "tool_punishment_multiplier": 2,
        "contract_timeout": 10.0,
        "file_hash_to_strategies": {"hash1": ["kelly_criterion"]},
        "strategies_kwargs": {"kelly_criterion": {}},
        "use_subgraph_for_redeeming": True,
        "rpc_sleep_time": 5,
        "service_endpoint": "http://localhost:8080",
        "safe_voting_range": 86400,
        "rebet_chance": 0.5,
        "policy_store_update_offset": 10,
        "expected_mech_response_time": 600,
        "mech_invalid_response": "invalid",
        "mech_consecutive_failures_threshold": 3,
        "tool_quarantine_duration": 10800,
        "enable_position_review": False,
        "review_period_seconds": 3600,
        "withdrawal_max_fak_attempts": 3,
        "withdrawal_fak_backoff_s": [10, 30],
        "withdrawal_slippage": 0.01,
        "withdrawal_return_buffer": 0.05,
        "dust_epsilon_wxdai": 10**16,
        "polymarket_builder_program_enabled": False,
        "polymarket_collateral_address": "0xpusd",
        "polymarket_usdc_e_address": "0xusdce",
        "polymarket_collateral_onramp_address": "0xonramp",
        "polymarket_usdc_e_wrap_dust_threshold": 1000000,
        "polymarket_ctf_address": "0xctf",
        "polymarket_ctf_exchange_address": "0xexch",
        "polymarket_neg_risk_ctf_exchange_address": "0xnegexch",
        "polymarket_neg_risk_adapter_address": "0xnegadapt",
        "polymarket_ctf_collateral_adapter_address": "0xctfcoladapt",
        "polymarket_neg_risk_ctf_collateral_adapter_address": "0xnegctfcoladapt",
        "polymarket_exchange_v3_address": "0xexchv3",
        "polymarket_position_manager_address": "0xposmgr",
        "polymarket_router_address": "0xrouter",
        "pol_threshold_for_swap": 1000,
        "slippages_for_swap": {"ETH": 0.01},
        "is_outcome_side_threshold_filter_enabled": False,
        "outcome_side_threshold_filter_threshold": 0.5,
        "exclude_neg_risk_markets": False,
        "enable_market_ranking": False,
        "ranking_min_score": 0.5,
        "disable_trading": False,
        "paper_trading": False,
        "paper_budget": 0,
        "paper_reinvest": False,
        "agent_release_version": "v0.43.1",
    }


class TestDecisionMakerParams:
    """Tests for the DecisionMakerParams model class."""

    def test_sample_bets_closing_days_zero_raises(self) -> None:
        """Test that sample_bets_closing_days <= 0 raises ValueError via __init__."""

        # Mock _ensure to return 0 for sample_bets_closing_days
        def mock_ensure(key: str, kwargs: dict, type_: Any) -> Any:
            """Return controlled values for _ensure calls."""
            if key == "sample_bets_closing_days":
                return 0
            return MagicMock()

        with (
            patch.object(DecisionMakerParams, "_ensure", side_effect=mock_ensure),
            pytest.raises(ValueError, match="must be positive"),
        ):
            DecisionMakerParams(
                skill_context=MagicMock(),
                agent_registry_address="0xaddr",
                sample_bets_closing_days=0,
            )

    def test_negative_declined_market_cooldown_raises(self) -> None:
        """Test that a negative declined_market_cooldown raises ValueError."""
        kwargs = _build_decision_maker_params_kwargs()
        kwargs["declined_market_cooldown"] = -1
        with (
            patch.object(DecisionMakerParams.__mro__[1], "__init__", return_value=None),
            pytest.raises(ValueError, match="must not be negative"),
        ):
            DecisionMakerParams(**kwargs)

    def test_zero_declined_market_cooldown_is_allowed(self) -> None:
        """Test that 0, the off switch, is accepted."""
        kwargs = _build_decision_maker_params_kwargs()
        kwargs["declined_market_cooldown"] = 0
        with patch.object(
            DecisionMakerParams.__mro__[1], "__init__", return_value=None
        ):
            params = DecisionMakerParams(**kwargs)
        assert params.declined_market_cooldown == 0

    def test_zero_orderbook_unavailable_threshold_raises(self) -> None:
        """Test that a threshold below one failed fetch raises ValueError."""
        kwargs = _build_decision_maker_params_kwargs()
        kwargs["orderbook_unavailable_threshold"] = 0
        with (
            patch.object(DecisionMakerParams.__mro__[1], "__init__", return_value=None),
            pytest.raises(ValueError, match="must be at least 1"),
        ):
            DecisionMakerParams(**kwargs)

    def test_disable_trading_read_from_kwargs(self) -> None:
        """Test that a standalone decision maker reads ``disable_trading`` itself."""
        kwargs = _build_decision_maker_params_kwargs()
        kwargs["disable_trading"] = True
        with patch.object(
            DecisionMakerParams.__mro__[1], "__init__", return_value=None
        ):
            params = DecisionMakerParams(**kwargs)
        assert params.disable_trading is True

    def test_disable_trading_kept_when_already_set(self) -> None:
        """Test that a value set earlier in a composed params MRO is kept."""
        kwargs = _build_decision_maker_params_kwargs()
        del kwargs["disable_trading"]
        params = object.__new__(DecisionMakerParams)
        params.disable_trading = True  # type: ignore[misc]
        with patch.object(
            DecisionMakerParams.__mro__[1], "__init__", return_value=None
        ):
            params.__init__(**kwargs)  # type: ignore[misc]
        assert params.disable_trading is True

    @staticmethod
    def _init_on_venue(kwargs: dict, on_polymarket: bool) -> DecisionMakerParams:
        """Build the params with the parent init only setting the venue flag."""

        def _set_venue(self: DecisionMakerParams, *_: Any, **__: Any) -> None:
            self.is_running_on_polymarket = on_polymarket

        with patch.object(DecisionMakerParams.__mro__[1], "__init__", _set_venue):
            return DecisionMakerParams(**kwargs)

    def test_paper_trading_read_from_kwargs(self) -> None:
        """A standalone decision maker reads the paper settings itself."""
        kwargs = _build_decision_maker_params_kwargs()
        kwargs["paper_trading"] = True
        kwargs["paper_budget"] = 10_000_000_000
        kwargs["paper_reinvest"] = True
        params = self._init_on_venue(kwargs, on_polymarket=True)
        assert params.paper_trading is True
        assert params.paper_budget == 10_000_000_000
        assert params.paper_reinvest is True

    def test_paper_trading_kept_when_already_set(self) -> None:
        """Paper settings read earlier in a composed params MRO are kept."""
        kwargs = _build_decision_maker_params_kwargs()
        del kwargs["paper_trading"], kwargs["paper_budget"], kwargs["paper_reinvest"]
        params = object.__new__(DecisionMakerParams)
        params.paper_trading = True  # type: ignore[misc]
        params.paper_budget = 5  # type: ignore[misc]
        params.paper_reinvest = True  # type: ignore[misc]

        def _set_venue(self: DecisionMakerParams, *_: Any, **__: Any) -> None:
            self.is_running_on_polymarket = True

        with patch.object(DecisionMakerParams.__mro__[1], "__init__", _set_venue):
            params.__init__(**kwargs)  # type: ignore[misc]
        assert params.paper_trading is True
        assert params.paper_budget == 5
        assert params.paper_reinvest is True

    def test_params_reject_paper_trading_off_polymarket(self) -> None:
        """The agent refuses to start in paper mode on Omen."""
        kwargs = _build_decision_maker_params_kwargs()
        kwargs["paper_trading"] = True
        with pytest.raises(AEAEnforceError, match="paper_trading"):
            self._init_on_venue(kwargs, on_polymarket=False)

    @pytest.mark.parametrize(
        "version",
        ["v0.43.1", "v0.44.0-rc1", "v" + "1" * (MAX_AGENT_RELEASE_VERSION_LEN - 1)],
    )
    def test_agent_release_version_read_as_is(self, version: str) -> None:
        """A usable release tag, final or rc, up to the length cap, is kept."""
        kwargs = _build_decision_maker_params_kwargs()
        kwargs["agent_release_version"] = version
        params = self._init_on_venue(kwargs, on_polymarket=True)
        assert params.agent_release_version == version

    @pytest.mark.parametrize(
        ("version", "type_name"),
        [
            ("", "str"),
            ("   ", "str"),
            ("v" + "1" * MAX_AGENT_RELEASE_VERSION_LEN, "str"),
            (43, "int"),
            (["v0.43.1"], "list"),
        ],
        ids=["empty", "blank", "too-long", "int", "list"],
    )
    def test_unusable_agent_release_version_is_none_and_warns(
        self, version: Any, type_name: str
    ) -> None:
        """Anything that is not a usable tag reads as no version, with a warning."""
        kwargs = _build_decision_maker_params_kwargs()
        kwargs["agent_release_version"] = version
        params = self._init_on_venue(kwargs, on_polymarket=True)
        assert params.agent_release_version is None
        kwargs["skill_context"].logger.warning.assert_called_once()
        message = kwargs["skill_context"].logger.warning.call_args[0][0]
        assert "no agent_release_version" in message
        assert f"({type_name}, " in message

    def test_length_cap_applies_to_the_stripped_tag(self) -> None:
        """A tag at the cap is kept when padded, and one past the cap is rejected."""
        at_cap = "v" + "1" * (MAX_AGENT_RELEASE_VERSION_LEN - 1)
        past_cap = "v" + "1" * MAX_AGENT_RELEASE_VERSION_LEN
        kept = _build_decision_maker_params_kwargs()
        kept["agent_release_version"] = f" {at_cap} "
        rejected = _build_decision_maker_params_kwargs()
        rejected["agent_release_version"] = f" {past_cap} "

        assert (
            self._init_on_venue(kept, on_polymarket=True).agent_release_version
            == at_cap
        )
        assert (
            self._init_on_venue(rejected, on_polymarket=True).agent_release_version
            is None
        )

    def test_agent_release_version_is_sent_stripped(self) -> None:
        """Spaces around a tag are dropped, and the stripped tag is not warned about."""
        kwargs = _build_decision_maker_params_kwargs()
        kwargs["agent_release_version"] = " v0.43.1 "
        params = self._init_on_venue(kwargs, on_polymarket=True)
        assert params.agent_release_version == "v0.43.1"
        kwargs["skill_context"].logger.warning.assert_not_called()

    def test_agent_release_version_length_cap(self) -> None:
        """The cap the mech-request readers rely on."""
        assert MAX_AGENT_RELEASE_VERSION_LEN == 64

    def test_too_long_agent_release_version_warning_names_its_length(self) -> None:
        """A rejected long tag is logged cut to the cap, with its real length."""
        version = "v" + "1" * MAX_AGENT_RELEASE_VERSION_LEN
        kwargs = _build_decision_maker_params_kwargs()
        kwargs["agent_release_version"] = version
        self._init_on_venue(kwargs, on_polymarket=True)
        message = kwargs["skill_context"].logger.warning.call_args[0][0]
        assert repr(version[:MAX_AGENT_RELEASE_VERSION_LEN]) in message
        assert repr(version) not in message
        assert f"{len(version)} chars" in message

    @pytest.mark.parametrize("version", ["v0.43.1", None])
    def test_usable_or_missing_agent_release_version_logs_no_warning(
        self, version: Optional[str]
    ) -> None:
        """Only a rejected value is worth a warning."""
        kwargs = _build_decision_maker_params_kwargs()
        kwargs["agent_release_version"] = version
        self._init_on_venue(kwargs, on_polymarket=True)
        kwargs["skill_context"].logger.warning.assert_not_called()

    def test_missing_agent_release_version_is_none(self) -> None:
        """A config without the setting reads as no version."""
        kwargs = _build_decision_maker_params_kwargs()
        del kwargs["agent_release_version"]
        params = self._init_on_venue(kwargs, on_polymarket=True)
        assert params.agent_release_version is None

    def test_params_allow_omen_with_paper_trading_off(self) -> None:
        """Omen starts as before while the flag is off."""
        kwargs = _build_decision_maker_params_kwargs()
        params = self._init_on_venue(kwargs, on_polymarket=False)
        assert params.paper_trading is False

    def test_full_init(self) -> None:
        """Test DecisionMakerParams.__init__ with all required kwargs."""
        kwargs = _build_decision_maker_params_kwargs()
        with patch.object(
            DecisionMakerParams.__mro__[1], "__init__", return_value=None
        ):
            params = DecisionMakerParams(**kwargs)
        assert params.sample_bets_closing_days == 7
        assert params.declined_market_cooldown == 3600
        assert params.orderbook_unavailable_threshold == 5
        assert params.trading_strategy == "kelly_criterion"
        assert params.slippage == 0.1
        assert params.epsilon == 0.2
        assert params.agent_registry_address == "0xaddr"
        assert params.dust_threshold == 100
        assert params.event_filtering_batch_size == 500
        assert params.reduce_factor == 0.5
        assert params.minimum_batch_size == 10
        assert params.max_filtering_retries == 3
        assert params.redeeming_batch_size == 5
        assert params.redeem_round_timeout == 30.0
        assert params.withdrawal_round_timeout == 1800.0
        assert params.tool_punishment_multiplier == 2
        assert params.contract_timeout == 10.0
        assert params.use_subgraph_for_redeeming is True
        assert params.rpc_sleep_time == 5
        assert params.service_endpoint == "http://localhost:8080"
        assert params.safe_voting_range == 86400
        assert params.rebet_chance == 0.5
        assert params.policy_store_update_offset == 10
        assert params.expected_mech_response_time == 600
        assert params.mech_invalid_response == "invalid"
        assert params.policy_threshold == 3
        assert params.tool_quarantine_duration == 10800
        assert params.enable_position_review is False
        assert params.review_period_seconds == 3600
        assert params.withdrawal_max_fak_attempts == 3
        assert params.withdrawal_fak_backoff_s == [10, 30]
        assert params.withdrawal_slippage == 0.01
        assert params.withdrawal_return_buffer == 0.05
        assert params.dust_epsilon_wxdai == 10**16
        assert params.min_confidence_for_selling == 0.5
        assert params.polymarket_builder_program_enabled is False
        assert params.polymarket_collateral_address == "0xpusd"
        assert params.polymarket_usdc_e_address == "0xusdce"
        assert params.polymarket_collateral_onramp_address == "0xonramp"
        assert params.polymarket_usdc_e_wrap_dust_threshold == 1000000
        assert params.polymarket_ctf_address == "0xctf"
        assert params.polymarket_ctf_exchange_address == "0xexch"
        assert params.polymarket_neg_risk_ctf_exchange_address == "0xnegexch"
        assert params.polymarket_neg_risk_adapter_address == "0xnegadapt"
        assert params.polymarket_ctf_collateral_adapter_address == "0xctfcoladapt"
        assert (
            params.polymarket_neg_risk_ctf_collateral_adapter_address
            == "0xnegctfcoladapt"
        )
        assert params.polymarket_exchange_v3_address == "0xexchv3"
        assert params.polymarket_position_manager_address == "0xposmgr"
        assert params.polymarket_router_address == "0xrouter"
        assert params.pol_threshold_for_swap == 1000
        assert params.slippages_for_swap == {"ETH": 0.01}
        assert params.is_outcome_side_threshold_filter_enabled is False
        assert params.outcome_side_threshold_filter_threshold == 0.5
        assert params.exclude_neg_risk_markets is False
        assert params.enable_market_ranking is False
        assert params.ranking_min_score == 0.5
        assert params.polymarket_spread_min == 0.0
        assert params.polymarket_spread_max == 1.0

    def test_inverted_spread_band_raises(self) -> None:
        """polymarket_spread_min > polymarket_spread_max raises at init.

        An inverted band makes ``not lo <= spread <= hi`` unsatisfiable, which
        would otherwise silently skip every CLOB bet with no startup error.
        """
        kwargs = _build_decision_maker_params_kwargs()
        kwargs["polymarket_spread_min"] = 0.5
        kwargs["polymarket_spread_max"] = 0.1
        with (
            patch.object(DecisionMakerParams.__mro__[1], "__init__", return_value=None),
            pytest.raises(ValueError, match="polymarket_spread_min"),
        ):
            DecisionMakerParams(**kwargs)

    def test_tool_accuracy_prior_requests_sets_the_policy_prior(self) -> None:
        """The param is what every policy in the process ranks with."""
        kwargs = _build_decision_maker_params_kwargs()
        kwargs["tool_accuracy_prior_requests"] = 20
        with patch.object(
            DecisionMakerParams.__mro__[1], "__init__", return_value=None
        ):
            params = DecisionMakerParams(**kwargs)

        assert params.tool_accuracy_prior_requests == 20
        assert EGreedyPolicy.prior_requests == 20

    def test_negative_tool_accuracy_prior_requests_raises(self) -> None:
        """A negative prior would rank short records above their own accuracy."""
        kwargs = _build_decision_maker_params_kwargs()
        kwargs["tool_accuracy_prior_requests"] = -1
        with (
            patch.object(DecisionMakerParams.__mro__[1], "__init__", return_value=None),
            pytest.raises(ValueError, match="tool_accuracy_prior_requests"),
        ):
            DecisionMakerParams(**kwargs)

    def test_prompt_template_property(self) -> None:
        """Test prompt_template property returns a PromptTemplate."""
        params = object.__new__(DecisionMakerParams)
        params._prompt_template = "@{yes} @{no} @{question}"
        result = params.prompt_template
        assert isinstance(result, PromptTemplate)
        assert result.template == "@{yes} @{no} @{question}"

    def test_withdrawal_backoff_length_mismatch_raises(self) -> None:
        """Length mismatch between attempts count and backoff list raises ValueError.

        Contract: ``len(backoff) == max_attempts - 1`` because the schedule
        represents inter-attempt sleeps (no sleep after the final attempt).
        """
        kwargs = _build_decision_maker_params_kwargs()
        kwargs["withdrawal_max_fak_attempts"] = 3
        kwargs["withdrawal_fak_backoff_s"] = [10, 30, 60]  # one entry too many
        with (
            patch.object(DecisionMakerParams.__mro__[1], "__init__", return_value=None),
            pytest.raises(ValueError, match="withdrawal_fak_backoff_s length"),
        ):
            DecisionMakerParams(**kwargs)

    def test_withdrawal_backoff_length_n_minus_one_accepted(self) -> None:
        """``len(backoff) == max_attempts - 1`` is the canonical accepted length."""
        kwargs = _build_decision_maker_params_kwargs()
        kwargs["withdrawal_max_fak_attempts"] = 3
        kwargs["withdrawal_fak_backoff_s"] = [10, 30]
        with patch.object(
            DecisionMakerParams.__mro__[1], "__init__", return_value=None
        ):
            params = DecisionMakerParams(**kwargs)
        assert params.withdrawal_fak_backoff_s == [10, 30]
        assert params.withdrawal_max_fak_attempts == 3

    def test_slippage_getter(self) -> None:
        """Test slippage getter returns the private _slippage value."""
        params = object.__new__(DecisionMakerParams)
        params._slippage = 0.5
        assert params.slippage == 0.5

    def test_slippage_setter_valid(self) -> None:
        """Test slippage setter with valid value."""
        params = object.__new__(DecisionMakerParams)
        params._slippage = 0.0
        params.slippage = 0.5
        assert params.slippage == 0.5

    def test_slippage_setter_invalid_negative(self) -> None:
        """Test slippage setter raises ValueError for negative value."""
        params = object.__new__(DecisionMakerParams)
        params._slippage = 0.0
        with pytest.raises(ValueError, match="not in the range"):
            params.slippage = -0.1

    def test_slippage_setter_invalid_above_one(self) -> None:
        """Test slippage setter raises ValueError for value above 1."""
        params = object.__new__(DecisionMakerParams)
        params._slippage = 0.0
        with pytest.raises(ValueError, match="not in the range"):
            params.slippage = 1.1


class TestAccuracyInfoFields:
    """Tests for the AccuracyInfoFields model class."""

    def test_init(self) -> None:
        """Test AccuracyInfoFields.__init__ sets all fields."""
        mock_context = MagicMock()
        with patch.object(AccuracyInfoFields.__mro__[1], "__init__", return_value=None):
            fields = AccuracyInfoFields(
                skill_context=mock_context,
                name="accuracy_info_fields",
                tool="tool_field",
                requests="requests_field",
                accuracy="accuracy_field",
                sep=",",
                max="max_field",
                datetime_format="%Y-%m-%d",
            )
        assert fields.tool == "tool_field"
        assert fields.requests == "requests_field"
        assert fields.accuracy == "accuracy_field"
        assert fields.sep == ","
        assert fields.max == "max_field"
        assert fields.datetime_format == "%Y-%m-%d"

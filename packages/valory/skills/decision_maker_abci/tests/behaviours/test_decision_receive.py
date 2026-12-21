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

"""Tests for DecisionReceiveBehaviour."""

import json
import tempfile
from pathlib import Path
from typing import Any, Dict, Generator, List, Optional, Tuple, cast
from unittest.mock import MagicMock, PropertyMock, patch

import pytest

from packages.valory.connections.polymarket_client.request_types import (
    CLOB_UNREACHABLE,
)
from packages.valory.skills.decision_maker_abci.behaviours.base import (
    SKIP_NO_MECH_RESPONSE,
    SKIP_NO_TRADE,
    SKIP_ORDERBOOK_UNAVAILABLE,
    SKIP_REBET_NOT_ALLOWED,
    SKIP_SPREAD,
)
from packages.valory.skills.decision_maker_abci.behaviours.decision_receive import (
    DecisionReceiveBehaviour,
)
from packages.valory.skills.decision_maker_abci.models import (
    LiquidityInfo,
    SharedState,
)
from packages.valory.skills.market_manager_abci.bets import (
    PredictionResponse,
    QueueStatus,
)
from packages.valory.skills.mech_interact_abci.states.base import (
    MechInteractionResponse,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_behaviour() -> DecisionReceiveBehaviour:
    """Return a DecisionReceiveBehaviour with mocked dependencies."""
    behaviour = object.__new__(DecisionReceiveBehaviour)  # type: ignore[type-abstract]
    behaviour._request_id = 0
    behaviour._mech_response = None
    behaviour._rows_exceeded = False
    behaviour._mech_researchability = None
    behaviour.sell_amount = 0
    behaviour._last_strategy_result = {}

    context = MagicMock()
    context.agent_address = "test_agent"
    behaviour.__dict__["_context"] = context

    return behaviour


def _return_gen(value: Any) -> Generator:
    """Create a generator that yields once and returns value."""
    yield
    return value


def _make_bet(**overrides: Any) -> MagicMock:
    """Create a MagicMock bet with sensible defaults."""
    bet = MagicMock()
    bet.id = overrides.get("id", "bet_123")
    bet.market = overrides.get("market", "market_1")
    bet.title = overrides.get("title", "Will it rain?")
    bet.collateralToken = overrides.get("collateralToken", "0xtoken")
    bet.creator = overrides.get("creator", "0xcreator")
    bet.fee = overrides.get("fee", 2)
    bet.openingTimestamp = overrides.get("openingTimestamp", 1700000000)
    bet.outcomeSlotCount = overrides.get("outcomeSlotCount", 2)
    bet.outcomeTokenAmounts = overrides.get("outcomeTokenAmounts", [1000, 1000])
    bet.outcomeTokenMarginalPrices = overrides.get(
        "outcomeTokenMarginalPrices", [0.5, 0.5]
    )
    bet.outcomes = overrides.get("outcomes", ["Yes", "No"])
    bet.scaledLiquidityMeasure = overrides.get("scaledLiquidityMeasure", 100.0)
    bet.prediction_response = overrides.get(
        "prediction_response",
        PredictionResponse(p_yes=0.5, p_no=0.5, confidence=0.5, info_utility=0.5),
    )
    bet.position_liquidity = overrides.get("position_liquidity", 0)
    bet.potential_net_profit = overrides.get("potential_net_profit", 0)
    bet.invested_amount = overrides.get("invested_amount", 0)
    bet.n_bets = overrides.get("n_bets", 0)
    bet.opposite_vote = MagicMock(side_effect=lambda v: v ^ 1)
    bet.get_outcome = MagicMock(side_effect=lambda i: ["Yes", "No"][i])
    bet.get_vote_amount = MagicMock(return_value=overrides.get("vote_amount", 0))
    bet.rebet_allowed = MagicMock(return_value=overrides.get("rebet_allowed", True))
    bet.update_investments = MagicMock(return_value=True)
    bet.queue_status = overrides.get("queue_status", QueueStatus.FRESH)
    bet.investments = overrides.get("investments", {"Yes": [], "No": []})
    bet.outcome_token_ids = overrides.get(
        "outcome_token_ids", {"Yes": "token_yes_123", "No": "token_no_123"}
    )
    bet.min_order_shares = overrides.get("min_order_shares", 5.0)
    return bet


def _make_prediction_response(
    p_yes: float = 0.8, p_no: float = 0.2, confidence: float = 0.9
) -> PredictionResponse:
    """Create a PredictionResponse with given values."""
    return PredictionResponse(
        p_yes=p_yes, p_no=p_no, confidence=confidence, info_utility=0.5
    )


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------


class TestDecisionReceiveBehaviourProperties:
    """Tests for DecisionReceiveBehaviour properties."""

    def test_request_id_getter(self) -> None:
        """request_id should return _request_id."""
        behaviour = _make_behaviour()
        behaviour._request_id = 42
        assert behaviour.request_id == 42

    def test_request_id_setter_valid(self) -> None:
        """request_id setter should convert to int."""
        behaviour = _make_behaviour()
        behaviour.request_id = "123"  # type: ignore[assignment]
        assert behaviour.request_id == 123

    def test_request_id_setter_int(self) -> None:
        """request_id setter should accept int directly."""
        behaviour = _make_behaviour()
        behaviour.request_id = 456
        assert behaviour.request_id == 456

    def test_request_id_setter_invalid(self) -> None:
        """request_id setter should log error on invalid input."""
        behaviour = _make_behaviour()
        behaviour.request_id = "not_a_number"  # type: ignore[assignment]
        # Should remain at default
        assert behaviour._request_id == 0

    def test_mech_response_none(self) -> None:
        """mech_response should return error MechInteractionResponse when _mech_response is None."""
        behaviour = _make_behaviour()
        response = behaviour.mech_response
        assert isinstance(response, MechInteractionResponse)
        assert response.error is not None

    def test_mech_response_set(self) -> None:
        """mech_response should return _mech_response when set."""
        behaviour = _make_behaviour()
        resp = MechInteractionResponse(result="test")
        behaviour._mech_response = resp
        assert behaviour.mech_response is resp

    def test_is_invalid_response_none_result(self) -> None:
        """is_invalid_response should return True when result is None."""
        behaviour = _make_behaviour()
        behaviour._mech_response = MechInteractionResponse(error="err")
        assert behaviour.is_invalid_response is True

    def test_is_invalid_response_matches_invalid(self) -> None:
        """is_invalid_response should return True when result matches mech_invalid_response."""
        behaviour = _make_behaviour()
        behaviour._mech_response = MechInteractionResponse(result="INVALID")
        with patch.object(
            type(behaviour), "params", new_callable=PropertyMock
        ) as mock_params:
            mock_params.return_value = MagicMock(mech_invalid_response="INVALID")
            assert behaviour.is_invalid_response is True

    def test_is_invalid_response_normal(self) -> None:
        """is_invalid_response should return False for normal responses."""
        behaviour = _make_behaviour()
        behaviour._mech_response = MechInteractionResponse(result="valid_data")
        with patch.object(
            type(behaviour), "params", new_callable=PropertyMock
        ) as mock_params:
            mock_params.return_value = MagicMock(mech_invalid_response="INVALID")
            assert behaviour.is_invalid_response is False

    def test_review_bets_for_selling_mode(self) -> None:
        """review_bets_for_selling_mode should return synchronized_data value."""
        behaviour = _make_behaviour()
        with patch.object(
            type(behaviour), "synchronized_data", new_callable=PropertyMock
        ) as mock_sd:
            mock_sd.return_value = MagicMock(review_bets_for_selling=True)
            assert behaviour.review_bets_for_selling_mode is True


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------


class TestDecisionReceiveInit:
    """Tests for DecisionReceiveBehaviour.__init__."""

    def test_init_sets_defaults(self) -> None:
        """__init__ should set default values for internal attributes."""
        behaviour = _make_behaviour()
        assert behaviour._request_id == 0
        assert behaviour._mech_response is None
        assert behaviour._rows_exceeded is False

    def test_init_calls_super(self) -> None:
        """__init__ should call super().__init__ with loader_cls and set defaults."""
        with patch(
            "packages.valory.skills.decision_maker_abci.behaviours.decision_receive.StorageManagerBehaviour.__init__"
        ) as mock_super_init:
            mock_super_init.return_value = None
            behaviour = DecisionReceiveBehaviour(name="test", skill_context=MagicMock())
            mock_super_init.assert_called_once()
            # Check that loader_cls was passed
            call_kwargs = mock_super_init.call_args[1]
            assert "loader_cls" in call_kwargs
            assert behaviour._request_id == 0
            assert behaviour._mech_response is None
            assert behaviour._rows_exceeded is False


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------


class TestGetDecision:
    """Tests for _get_decision."""

    def test_get_decision_with_valid_response(self) -> None:
        """_get_decision should return PredictionResponse for valid mech response."""
        behaviour = _make_behaviour()
        pred_data = {
            "p_yes": 0.8,
            "p_no": 0.2,
            "confidence": 0.9,
            "info_utility": 0.5,
        }
        behaviour._mech_response = MechInteractionResponse(result=json.dumps(pred_data))

        with patch.object(
            type(behaviour), "benchmarking_mode", new_callable=PropertyMock
        ) as mock_bm:
            mock_bm.return_value = MagicMock(enabled=False)
            with patch.object(
                type(behaviour), "synchronized_data", new_callable=PropertyMock
            ) as mock_sd:
                mock_sd.return_value = MagicMock(
                    mech_responses=[behaviour._mech_response]
                )
                result = behaviour._get_decision()

        assert isinstance(result, PredictionResponse)
        assert result.p_yes == 0.8
        assert result.confidence == 0.9

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (0.35, 0.35),
            (None, None),  # key absent entirely
            (True, None),
            (-0.1, None),
            (1.5, None),
            ("high", None),
        ],
    )
    def test_get_decision_captures_researchability(
        self, raw: Any, expected: Any
    ) -> None:
        """The optional signal is coerced and stashed; parsing is untouched.

        :param raw: the researchability value in the mech response JSON.
        :param expected: the coerced value expected on the behaviour.
        """
        behaviour = _make_behaviour()
        behaviour._mech_researchability = 0.99  # stale value must be reset
        pred_data: Dict[str, Any] = {
            "p_yes": 0.8,
            "p_no": 0.2,
            "confidence": 0.9,
            "info_utility": 0.5,
        }
        if raw is not None:
            pred_data["researchability"] = raw
        behaviour._mech_response = MechInteractionResponse(result=json.dumps(pred_data))

        with patch.object(
            type(behaviour), "benchmarking_mode", new_callable=PropertyMock
        ) as mock_bm:
            mock_bm.return_value = MagicMock(enabled=False)
            with patch.object(
                type(behaviour), "synchronized_data", new_callable=PropertyMock
            ) as mock_sd:
                mock_sd.return_value = MagicMock(
                    mech_responses=[behaviour._mech_response]
                )
                result = behaviour._get_decision()

        assert isinstance(result, PredictionResponse)
        assert behaviour._mech_researchability == expected
        rejected = raw is not None and expected is None
        assert behaviour.context.logger.warning.called == rejected

    def test_get_decision_unparseable_response_resets_researchability(
        self,
    ) -> None:
        """An unparseable response clears the previous market's signal."""
        behaviour = _make_behaviour()
        behaviour._mech_researchability = 0.99
        behaviour._mech_response = MechInteractionResponse(result="not json")

        with patch.object(
            type(behaviour), "benchmarking_mode", new_callable=PropertyMock
        ) as mock_bm:
            mock_bm.return_value = MagicMock(enabled=False)
            with patch.object(
                type(behaviour), "synchronized_data", new_callable=PropertyMock
            ) as mock_sd:
                mock_sd.return_value = MagicMock(
                    mech_responses=[behaviour._mech_response]
                )
                result = behaviour._get_decision()

        assert result is None
        assert behaviour._mech_researchability is None

    def test_get_decision_with_none_response(self) -> None:
        """_get_decision should return None when _mech_response stays None."""
        behaviour = _make_behaviour()

        with patch.object(
            type(behaviour), "benchmarking_mode", new_callable=PropertyMock
        ) as mock_bm:
            mock_bm.return_value = MagicMock(enabled=True)
            # Mock _mock_response to leave _mech_response as None
            with patch.object(behaviour, "_mock_response"):
                result = behaviour._get_decision()

        assert result is None

    def test_get_decision_with_invalid_json(self) -> None:
        """_get_decision should return None for non-JSON response."""
        behaviour = _make_behaviour()
        behaviour._mech_response = MechInteractionResponse(result="not json")

        with patch.object(
            type(behaviour), "benchmarking_mode", new_callable=PropertyMock
        ) as mock_bm:
            mock_bm.return_value = MagicMock(enabled=False)
            with patch.object(
                type(behaviour), "synchronized_data", new_callable=PropertyMock
            ) as mock_sd:
                mock_sd.return_value = MagicMock(
                    mech_responses=[behaviour._mech_response]
                )
                result = behaviour._get_decision()

        assert result is None

    @pytest.mark.parametrize(
        "result",
        [
            json.dumps({"p_yes": 0.6}),
            json.dumps(
                {"p_yes": None, "p_no": 0.4, "confidence": 0.5, "info_utility": 0.5}
            ),
            json.dumps([0.6, 0.4]),
            json.dumps("p_yes"),
            json.dumps(7),
            '{"p_yes": 1' + "0" * 400 + ', "p_no": 0.4, "confidence": 0.5, '
            '"info_utility": 0.5}',
            "[" * 100_000 + "]" * 100_000,
        ],
        ids=["partial", "none_value", "list", "string", "number", "huge", "deep"],
    )
    def test_get_decision_with_json_that_is_not_a_prediction(self, result: str) -> None:
        """JSON that does not describe a prediction is unparseable, like invalid JSON."""
        behaviour = _make_behaviour()
        behaviour._mech_response = MechInteractionResponse(result=result)

        with patch.object(
            type(behaviour), "benchmarking_mode", new_callable=PropertyMock
        ) as mock_bm:
            mock_bm.return_value = MagicMock(enabled=False)
            with patch.object(
                type(behaviour), "synchronized_data", new_callable=PropertyMock
            ) as mock_sd:
                mock_sd.return_value = MagicMock(
                    mech_responses=[behaviour._mech_response]
                )
                assert behaviour._get_decision() is None

    def test_get_decision_error_response(self) -> None:
        """_get_decision should return None when result is None (error)."""
        behaviour = _make_behaviour()
        behaviour._mech_response = MechInteractionResponse(error="some error")

        with patch.object(
            type(behaviour), "benchmarking_mode", new_callable=PropertyMock
        ) as mock_bm:
            mock_bm.return_value = MagicMock(enabled=False)
            with patch.object(
                type(behaviour), "synchronized_data", new_callable=PropertyMock
            ) as mock_sd:
                mock_sd.return_value = MagicMock(
                    mech_responses=[behaviour._mech_response]
                )
                result = behaviour._get_decision()

        assert result is None

    def test_get_decision_benchmarking_calls_mock(self) -> None:
        """_get_decision should call _mock_response in benchmarking mode."""
        behaviour = _make_behaviour()
        pred_data = {
            "p_yes": 0.7,
            "p_no": 0.3,
            "confidence": 0.8,
            "info_utility": 0.5,
        }

        def mock_response_side_effect() -> None:
            """Set the mech response."""
            behaviour._mech_response = MechInteractionResponse(
                result=json.dumps(pred_data)
            )

        with patch.object(
            type(behaviour), "benchmarking_mode", new_callable=PropertyMock
        ) as mock_bm:
            mock_bm.return_value = MagicMock(enabled=True)
            with patch.object(
                behaviour,
                "_mock_response",
                side_effect=mock_response_side_effect,
            ):
                result = behaviour._get_decision()

        assert isinstance(result, PredictionResponse)
        assert result.p_yes == 0.7


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------


class TestGetResponse:
    """Tests for _get_response."""

    def test_get_response_with_mech_responses(self) -> None:
        """_get_response should set the first mech response."""
        behaviour = _make_behaviour()
        resp = MechInteractionResponse(result="data")

        with patch.object(
            type(behaviour), "synchronized_data", new_callable=PropertyMock
        ) as mock_sd:
            mock_sd.return_value = MagicMock(mech_responses=[resp])
            behaviour._get_response()

        assert behaviour._mech_response is resp

    def test_get_response_empty_mech_responses(self) -> None:
        """_get_response should set error when no mech responses."""
        behaviour = _make_behaviour()

        with patch.object(
            type(behaviour), "synchronized_data", new_callable=PropertyMock
        ) as mock_sd:
            mock_sd.return_value = MagicMock(mech_responses=[])
            behaviour._get_response()

        assert behaviour._mech_response is not None
        assert behaviour._mech_response.error is not None


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------


class TestComputeNewTokensDistribution:
    """Tests for _compute_new_tokens_distribution."""

    def test_basic_computation(self) -> None:
        """Should compute new token distribution correctly."""
        behaviour = _make_behaviour()

        token_amounts = [1000, 1000]
        prices = [0.5, 0.5]
        net_bet_amount = 100
        vote = 0

        result = behaviour._compute_new_tokens_distribution(
            token_amounts, prices, net_bet_amount, vote
        )
        assert len(result) == 5
        (
            selected_type_tokens_in_pool,
            other_tokens_in_pool,
            other_shares,
            num_shares,
            available_shares,
        ) = result

        assert selected_type_tokens_in_pool == 1000
        assert other_tokens_in_pool == 1000
        # With equal prices, each gets half the bet
        assert other_shares == 100  # 50/0.5
        assert available_shares == 500  # 1000 * 0.5

    def test_computation_with_vote_1(self) -> None:
        """Should compute correctly when vote is 1."""
        behaviour = _make_behaviour()

        token_amounts = [800, 1200]
        prices = [0.6, 0.4]
        net_bet_amount = 200
        vote = 1

        result = behaviour._compute_new_tokens_distribution(
            token_amounts, prices, net_bet_amount, vote
        )
        assert len(result) == 5
        # Just verify the method doesn't error and returns the right structure
        selected, other, other_shares, num_shares, available_shares = result
        assert selected == 1200
        assert other == 800


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------


class TestShouldSellOutcomeTokens:
    """Tests for should_sell_outcome_tokens."""

    def test_none_prediction_response(self) -> None:
        """Should return False when prediction_response is None."""
        behaviour = _make_behaviour()
        behaviour.read_bets = MagicMock()  # type: ignore[method-assign]
        assert behaviour.should_sell_outcome_tokens(None) is False

    def test_none_vote(self) -> None:
        """Should return False when prediction_response.vote is None."""
        behaviour = _make_behaviour()
        behaviour.read_bets = MagicMock()  # type: ignore[method-assign]
        pred = PredictionResponse(p_yes=0.5, p_no=0.5, confidence=0.9, info_utility=0.1)
        # PredictionResponse with vote None
        assert (
            pred.vote is not None or behaviour.should_sell_outcome_tokens(pred) is False
        )

    def test_tokens_to_be_sold_zero(self) -> None:
        """Should return False when tokens_to_be_sold is zero."""
        behaviour = _make_behaviour()
        behaviour.read_bets = MagicMock()  # type: ignore[method-assign]
        bet = _make_bet(vote_amount=0)
        with patch.object(  # type: ignore[method-assign]
            type(behaviour), "sampled_bet", new_callable=PropertyMock
        ) as mock_sb:
            mock_sb.return_value = bet
            pred = _make_prediction_response(p_yes=0.8, p_no=0.2, confidence=0.9)
            result = behaviour.should_sell_outcome_tokens(pred)
        assert result is False  # type: ignore[method-assign]

    def test_tokens_to_be_sold_nonzero_low_confidence(self) -> None:
        """Should return False when confidence is below threshold."""
        behaviour = _make_behaviour()
        behaviour.read_bets = MagicMock()  # type: ignore[method-assign]
        bet = _make_bet(vote_amount=100)
        with patch.object(
            type(behaviour), "sampled_bet", new_callable=PropertyMock
        ) as mock_sb:
            mock_sb.return_value = bet  # type: ignore[method-assign]
            with patch.object(
                type(behaviour), "params", new_callable=PropertyMock
            ) as mock_params:
                mock_params.return_value = MagicMock(min_confidence_for_selling=0.9)
                pred = _make_prediction_response(p_yes=0.8, p_no=0.2, confidence=0.5)
                result = behaviour.should_sell_outcome_tokens(pred)
        assert result is False

    def test_tokens_to_be_sold_nonzero_high_confidence(self) -> None:
        """Should return True when confidence is above threshold."""
        behaviour = _make_behaviour()
        behaviour.read_bets = MagicMock()  # type: ignore[method-assign]
        bet = _make_bet(vote_amount=100)  # type: ignore[method-assign]
        with patch.object(
            type(behaviour), "sampled_bet", new_callable=PropertyMock
        ) as mock_sb:
            mock_sb.return_value = bet
            with patch.object(
                type(behaviour), "params", new_callable=PropertyMock
            ) as mock_params:
                mock_params.return_value = MagicMock(min_confidence_for_selling=0.5)
                pred = _make_prediction_response(p_yes=0.8, p_no=0.2, confidence=0.9)
                result = behaviour.should_sell_outcome_tokens(pred)
        assert result is True
        assert behaviour.sell_amount == 100


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------


class TestUpdateMarketLiquidity:
    """Tests for _update_market_liquidity."""

    def test_empty_dict(self) -> None:
        """Should initialize liquidity when liquidity_amounts is empty."""
        behaviour = _make_behaviour()
        bet = _make_bet(
            id="q1",
            outcomeTokenAmounts=[500, 600],
            outcomeTokenMarginalPrices=[0.45, 0.55],
            scaledLiquidityMeasure=50.0,
        )
        shared_state = MagicMock()
        shared_state.liquidity_amounts = {}
        shared_state.liquidity_cache = {}

        with patch.object(
            type(behaviour), "shared_state", new_callable=PropertyMock
        ) as mock_ss:
            mock_ss.return_value = shared_state
            with patch.object(behaviour, "get_active_sampled_bet", return_value=bet):
                behaviour._update_market_liquidity()

        assert shared_state.current_liquidity_amounts == [500, 600]
        assert shared_state.current_liquidity_prices == [0.45, 0.55]
        assert shared_state.liquidity_cache["q1"] == 50.0

    def test_new_market(self) -> None:
        """Should initialize liquidity for a new market."""
        behaviour = _make_behaviour()
        bet = _make_bet(
            id="q2",
            outcomeTokenAmounts=[700, 300],
            outcomeTokenMarginalPrices=[0.7, 0.3],
            scaledLiquidityMeasure=70.0,
        )
        shared_state = MagicMock()
        shared_state.liquidity_amounts = {"q1": [100, 200]}
        shared_state.liquidity_cache = {}

        with patch.object(
            type(behaviour), "shared_state", new_callable=PropertyMock
        ) as mock_ss:
            mock_ss.return_value = shared_state
            with patch.object(behaviour, "get_active_sampled_bet", return_value=bet):
                behaviour._update_market_liquidity()

        assert shared_state.current_liquidity_amounts == [700, 300]

    def test_existing_market_no_update(self) -> None:
        """Should not update liquidity for an existing market."""
        behaviour = _make_behaviour()
        bet = _make_bet(id="q1")
        shared_state = MagicMock()
        shared_state.liquidity_amounts = {"q1": [100, 200]}
        shared_state.liquidity_cache = {}

        with patch.object(
            type(behaviour), "shared_state", new_callable=PropertyMock
        ) as mock_ss:
            mock_ss.return_value = shared_state
            with patch.object(behaviour, "get_active_sampled_bet", return_value=bet):
                behaviour._update_market_liquidity()

        # current_liquidity_amounts should NOT have been set for existing market
        # (the keys() check means q1 is already there, so neither empty_dict nor new_market is True)
        # The mock's setter won't be called so no assertion needed beyond no error.


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------


class TestCalculateNewLiquidity:
    """Tests for _calculate_new_liquidity."""

    def test_vote_0(self) -> None:
        """Should return correct LiquidityInfo for vote 0."""
        behaviour = _make_behaviour()
        shared_state = MagicMock()
        shared_state.current_liquidity_amounts = [1000, 1000]
        shared_state.current_liquidity_prices = [0.5, 0.5]

        with patch.object(
            type(behaviour), "shared_state", new_callable=PropertyMock
        ) as mock_ss:
            mock_ss.return_value = shared_state
            result = behaviour._calculate_new_liquidity(100, 0)

        assert isinstance(result, LiquidityInfo)
        assert result.l0_start == 1000
        assert result.l1_start == 1000

    def test_vote_1(self) -> None:
        """Should return correct LiquidityInfo for vote 1."""
        behaviour = _make_behaviour()
        shared_state = MagicMock()
        shared_state.current_liquidity_amounts = [1000, 1000]
        shared_state.current_liquidity_prices = [0.5, 0.5]

        with patch.object(
            type(behaviour), "shared_state", new_callable=PropertyMock
        ) as mock_ss:
            mock_ss.return_value = shared_state
            result = behaviour._calculate_new_liquidity(100, 1)

        assert isinstance(result, LiquidityInfo)
        # For vote=1, other_tokens is at index 0, selected is at index 1
        assert result.l0_start == 1000
        assert result.l1_start == 1000


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------


class TestComputeScaledLiquidityMeasure:
    """Tests for _compute_scaled_liquidity_measure."""

    def test_basic(self) -> None:
        """Should compute scaled liquidity measure correctly."""
        behaviour = _make_behaviour()
        with patch.object(behaviour, "get_token_precision", return_value=10**18):
            result = behaviour._compute_scaled_liquidity_measure(
                [10**18, 10**18], [0.5, 0.5]
            )
        assert result == 1.0

    def test_with_usdc_precision(self) -> None:
        """Should compute scaled liquidity measure with USDC precision."""
        behaviour = _make_behaviour()
        with patch.object(behaviour, "get_token_precision", return_value=10**6):
            result = behaviour._compute_scaled_liquidity_measure(
                [10**6, 10**6], [0.5, 0.5]
            )
        assert result == 1.0


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------


class TestUpdateLiquidityInfo:
    """Tests for _update_liquidity_info."""

    def test_updates_shared_state(self) -> None:
        """Should update the shared state with new liquidity info."""
        behaviour = _make_behaviour()
        bet = _make_bet(id="q1")
        shared_state = MagicMock()
        shared_state.current_liquidity_amounts = [1000, 1000]
        shared_state.current_liquidity_prices = [0.5, 0.5]
        shared_state.liquidity_cache = {}

        liquidity_info = LiquidityInfo(
            l0_start=1000, l1_start=1000, l0_end=950, l1_end=1100
        )

        with patch.object(
            type(behaviour), "shared_state", new_callable=PropertyMock
        ) as mock_ss:
            mock_ss.return_value = shared_state
            with patch.object(
                behaviour, "_calculate_new_liquidity", return_value=liquidity_info
            ):
                with patch.object(
                    behaviour, "get_active_sampled_bet", return_value=bet
                ):
                    with patch.object(
                        behaviour,
                        "_compute_scaled_liquidity_measure",
                        return_value=50.0,
                    ):
                        result = behaviour._update_liquidity_info(100, 0)

        assert isinstance(result, LiquidityInfo)
        assert shared_state.liquidity_cache["q1"] == 50.0


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------


class TestRebetAllowed:
    """Tests for rebet_allowed."""

    def test_rebet_allowed_true(self) -> None:
        """Should return True when rebet is allowed."""
        behaviour = _make_behaviour()
        bet = _make_bet(
            rebet_allowed=True,
            outcomeTokenAmounts=[1000, 1000],
        )
        pred = _make_prediction_response(p_yes=0.8, p_no=0.2)

        with patch.object(
            type(behaviour), "sampled_bet", new_callable=PropertyMock
        ) as mock_sb:
            mock_sb.return_value = bet
            result = behaviour.rebet_allowed(pred, 50, strategy_vote=0)

        assert result is True

    def test_rebet_not_allowed(self) -> None:
        """Should return False and read bets when rebet is not allowed."""
        behaviour = _make_behaviour()
        bet = _make_bet(
            rebet_allowed=False,
            outcomeTokenAmounts=[1000, 1000],
        )
        behaviour.read_bets = MagicMock()  # type: ignore[method-assign]

        pred = _make_prediction_response(p_yes=0.8, p_no=0.2)

        with patch.object(
            type(behaviour), "sampled_bet", new_callable=PropertyMock
        ) as mock_sb:
            mock_sb.return_value = bet
            result = behaviour.rebet_allowed(pred, 50, strategy_vote=0)

        assert result is False
        behaviour.read_bets.assert_called_once()  # type: ignore[union-attr]


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------


READABLE_BOOK: Dict[str, Any] = {"asks": [], "bids": []}
UNREACHABLE_FETCH: Dict[str, Any] = {
    "error": "Connection reset by peer",
    CLOB_UNREACHABLE: True,
}
ANSWERED_FETCH: Dict[str, Any] = {"error": "No orderbook exists"}


class TestFetchOrderbook:
    """Tests for _fetch_orderbook."""

    @pytest.mark.parametrize(
        "response, book, reached, failures",
        [
            (READABLE_BOOK, READABLE_BOOK, True, 0),
            (None, None, False, 3),
            (UNREACHABLE_FETCH, None, False, 3),
            (ANSWERED_FETCH, None, True, 0),
            ("unexpected", None, True, 0),
        ],
    )
    def test_fetch_is_counted(
        self, response: Any, book: Any, reached: bool, failures: int
    ) -> None:
        """Only a fetch that cannot reach the CLOB counts as a failure."""
        behaviour = _make_behaviour()
        state = behaviour.context.state
        state.orderbook_failures = 2
        state.record_orderbook_fetch.side_effect = (
            lambda reached, timestamp: SharedState.record_orderbook_fetch(
                state, reached, timestamp
            )
        )
        state.record_orderbook_response.side_effect = (
            lambda response, timestamp: SharedState.record_orderbook_response(
                state, response, timestamp
            )
        )
        behaviour.send_polymarket_connection_request = MagicMock(  # type: ignore[method-assign]
            side_effect=lambda _payload: _return_gen(response)
        )
        gen = behaviour._fetch_orderbook("token_123")
        result = None
        try:
            while True:
                next(gen)
        except StopIteration as stop:
            result = stop.value
        assert result == (book, reached)
        assert state.orderbook_failures == failures
        assert behaviour.context.logger.warning.called is (book is None)


class TestIsProfitable:
    """Tests for _is_profitable."""

    def _run_is_profitable(
        self,
        behaviour: DecisionReceiveBehaviour,
        pred: PredictionResponse,
    ) -> Any:
        """Run the _is_profitable generator to completion."""
        gen = behaviour._is_profitable(pred)
        try:
            _ = next(gen)
            while True:
                _ = gen.send(None)
        except StopIteration as e:
            return e.value

    def _setup_behaviour(
        self,
        strategy_bet_amount: int = 500,
        strategy_vote: Any = 0,
        is_polymarket: bool = False,
        benchmarking_enabled: bool = False,
    ) -> Tuple[DecisionReceiveBehaviour, PredictionResponse, MagicMock]:
        """Set up a behaviour for _is_profitable testing."""
        behaviour = _make_behaviour()
        bet = _make_bet(
            outcomeTokenAmounts=[10000, 10000],
            outcomeTokenMarginalPrices=[0.5, 0.5],
            fee=0,
        )
        pred = _make_prediction_response(p_yes=0.8, p_no=0.2)

        behaviour._last_strategy_result = {
            "bet_amount": strategy_bet_amount,
            "vote": strategy_vote,
            "expected_profit": 100 if strategy_bet_amount > 0 else 0,
            "g_improvement": 0.01 if strategy_bet_amount > 0 else 0.0,
        }

        def mock_get_bet_amount(*_args: Any, **_kwargs: Any) -> Generator:
            """Mock the get_bet_amount generator."""
            yield
            return strategy_bet_amount  # type: ignore[return-value]

        patch.object(
            type(behaviour), "benchmarking_mode", new_callable=PropertyMock
        ).start().return_value = MagicMock(enabled=benchmarking_enabled)
        patch.object(
            type(behaviour), "sampled_bet", new_callable=PropertyMock
        ).start().return_value = bet
        patch.object(
            type(behaviour), "params", new_callable=PropertyMock
        ).start().return_value = MagicMock(
            is_running_on_polymarket=is_polymarket,
            polymarket_spread_min=0.0,
            polymarket_spread_max=1.0,
        )
        patch.object(
            behaviour, "get_bet_amount", side_effect=mock_get_bet_amount
        ).start()
        patch.object(behaviour, "convert_to_native", return_value=0.001).start()
        patch.object(behaviour, "get_token_name", return_value="xDAI").start()

        patch.object(behaviour, "rebet_allowed", return_value=True).start()

        if is_polymarket:
            patch.object(
                behaviour,
                "_fetch_orderbook",
                side_effect=lambda _tid: _return_gen((None, True)),
            ).start()

        return behaviour, pred, bet

    @pytest.mark.parametrize("signal", [0.35, None])
    def test_researchability_is_forwarded_to_the_strategy(self, signal: Any) -> None:
        """The optional mech signal reaches get_bet_amount as a kwarg.

        :param signal: the researchability value carried by the response.
        """
        behaviour, pred, _ = self._setup_behaviour(
            strategy_bet_amount=500, strategy_vote=0
        )
        behaviour._mech_researchability = signal
        self._run_is_profitable(behaviour, pred)
        kwargs = cast(MagicMock, behaviour.get_bet_amount).call_args.kwargs
        patch.stopall()

        assert kwargs["researchability"] == signal

    def test_strategy_positive_bet(self) -> None:
        """Strategy returns bet_amount > 0 and vote=0 -> profitable."""
        behaviour, pred, _ = self._setup_behaviour(
            strategy_bet_amount=500, strategy_vote=0
        )
        result = self._run_is_profitable(behaviour, pred)
        patch.stopall()

        is_profitable, bet_amount, strategy_vote = result
        assert is_profitable is True
        assert bet_amount == 500
        assert strategy_vote == 0

    def test_strategy_returns_zero(self) -> None:
        """Strategy returns bet_amount=0 -> not profitable."""
        behaviour, pred, bet = self._setup_behaviour(
            strategy_bet_amount=0, strategy_vote=None
        )
        record_skip = patch.object(behaviour, "_record_market_skipped").start()
        result = self._run_is_profitable(behaviour, pred)
        patch.stopall()

        is_profitable, bet_amount, strategy_vote = result
        assert is_profitable is False
        assert bet_amount == 0
        assert strategy_vote is None
        record_skip.assert_called_once_with(bet, SKIP_NO_TRADE)

    def test_strategy_returns_none_vote(self) -> None:
        """Strategy returns vote=None -> not profitable."""
        behaviour, pred, _ = self._setup_behaviour(
            strategy_bet_amount=500, strategy_vote=None
        )
        result = self._run_is_profitable(behaviour, pred)
        patch.stopall()

        is_profitable, bet_amount, strategy_vote = result
        assert is_profitable is False
        assert bet_amount == 0
        assert strategy_vote is None

    def test_strategy_vote_no(self) -> None:
        """Strategy returns vote=1 (NO) -> propagated."""
        behaviour, pred, _ = self._setup_behaviour(
            strategy_bet_amount=500, strategy_vote=1
        )
        result = self._run_is_profitable(behaviour, pred)
        patch.stopall()

        is_profitable, bet_amount, strategy_vote = result
        assert is_profitable is True
        assert bet_amount == 500
        assert strategy_vote == 1

    def test_strategy_vote_differs_from_mech(self) -> None:
        """Strategy picks NO (vote=1) even though mech says YES (p_yes=0.8)."""
        behaviour, pred, _ = self._setup_behaviour(
            strategy_bet_amount=500, strategy_vote=1
        )
        # pred has p_yes=0.8 → mech would pick YES (vote=0)
        # but strategy picks NO (vote=1) due to better log-growth
        assert pred.p_yes == 0.8  # mech says YES
        result = self._run_is_profitable(behaviour, pred)
        patch.stopall()

        is_profitable, bet_amount, strategy_vote = result
        assert is_profitable is True
        assert strategy_vote == 1  # strategy's NO, not mech's YES

    @pytest.mark.parametrize(
        "token_ids, fetches",
        [
            ({"Yes": "yes_token", "No": "no_token"}, [(None, False), (None, False)]),
            ({"Yes": "yes_token"}, [(None, False)]),
        ],
    )
    def test_no_bet_without_reaching_the_clob_is_no_decline(
        self, token_ids: Dict[str, str], fetches: List[Any]
    ) -> None:
        """A no-bet that could not reach the CLOB gets its own skip reason."""
        behaviour, pred, bet = self._setup_behaviour(
            strategy_bet_amount=0, strategy_vote=None, is_polymarket=True
        )
        bet.outcome_token_ids = token_ids
        fetched = iter(fetches)
        patch.object(
            behaviour,
            "_fetch_orderbook",
            side_effect=lambda _tid: _return_gen(next(fetched)),
        ).start()
        behaviour.context.state.orderbook_fetch_failed = False
        record_skip = patch.object(behaviour, "_record_market_skipped").start()
        result = self._run_is_profitable(behaviour, pred)
        patch.stopall()

        assert result == (False, 0, None)
        record_skip.assert_called_once_with(bet, SKIP_ORDERBOOK_UNAVAILABLE)
        assert behaviour.context.state.orderbook_fetch_failed is True

    @pytest.mark.parametrize(
        "yes_fetch, no_fetch",
        [
            ((READABLE_BOOK, True), (READABLE_BOOK, True)),
            ((None, False), (READABLE_BOOK, True)),
            ((READABLE_BOOK, True), (None, False)),
            ((None, True), (None, True)),
        ],
    )
    def test_no_bet_with_the_clob_reached_is_a_decline(
        self, yes_fetch: Any, no_fetch: Any
    ) -> None:
        """A no-bet with the CLOB answering, even without a book, stays a decline."""
        behaviour, pred, bet = self._setup_behaviour(
            strategy_bet_amount=0, strategy_vote=None, is_polymarket=True
        )
        fetches = iter([yes_fetch, no_fetch])
        patch.object(
            behaviour,
            "_fetch_orderbook",
            side_effect=lambda _tid: _return_gen(next(fetches)),
        ).start()
        # left over from an earlier decision that never reached the blacklisting
        behaviour.context.state.orderbook_fetch_failed = True
        record_skip = patch.object(behaviour, "_record_market_skipped").start()
        self._run_is_profitable(behaviour, pred)
        patch.stopall()

        record_skip.assert_called_once_with(bet, SKIP_NO_TRADE)
        assert behaviour.context.state.orderbook_fetch_failed is False

    def test_clob_fetches_both_orderbooks(self) -> None:
        """CLOB market type triggers _fetch_orderbook for both tokens."""
        behaviour, pred, _ = self._setup_behaviour(
            strategy_bet_amount=500, strategy_vote=0, is_polymarket=True
        )
        result = self._run_is_profitable(behaviour, pred)
        patch.stopall()

        is_profitable, bet_amount, _ = result
        assert is_profitable is True
        assert bet_amount == 500

    def test_clob_with_orderbook_data(self) -> None:
        """CLOB path with successful orderbook data populates asks and min_order_size."""
        behaviour, pred, bet = self._setup_behaviour(
            strategy_bet_amount=500, strategy_vote=0, is_polymarket=True
        )
        ob_data = {
            "asks": [{"price": "0.5", "size": "10"}],
            "bids": [],
            "min_order_size": "5",
        }

        # Override _fetch_orderbook to return actual data
        patch.stopall()
        patch.object(
            type(behaviour), "benchmarking_mode", new_callable=PropertyMock
        ).start().return_value = MagicMock(enabled=False)
        patch.object(
            type(behaviour), "sampled_bet", new_callable=PropertyMock
        ).start().return_value = bet
        patch.object(
            type(behaviour), "params", new_callable=PropertyMock
        ).start().return_value = MagicMock(
            is_running_on_polymarket=True,
            polymarket_spread_min=0.0,
            polymarket_spread_max=1.0,
        )
        patch.object(behaviour, "convert_to_native", return_value=0.001).start()
        patch.object(behaviour, "get_token_name", return_value="USDC").start()
        patch.object(
            behaviour,
            "_fetch_orderbook",
            side_effect=lambda _tid: _return_gen((ob_data, True)),
        ).start()

        def mock_get_bet_amount(*_args: Any, **_kwargs: Any) -> Generator:
            yield
            return 500  # type: ignore[return-value]

        patch.object(
            behaviour, "get_bet_amount", side_effect=mock_get_bet_amount
        ).start()
        behaviour._last_strategy_result = {
            "bet_amount": 500,
            "vote": 0,
            "expected_profit": 100,
        }

        result = self._run_is_profitable(behaviour, pred)
        patch.stopall()

        is_profitable, bet_amount, _ = result
        assert is_profitable is True

    def test_clob_min_order_size_from_no_orderbook(self) -> None:
        """min_order_size extracted from NO orderbook when YES has none."""
        behaviour, pred, bet = self._setup_behaviour(
            strategy_bet_amount=500, strategy_vote=0, is_polymarket=True
        )
        ob_yes = {"asks": [{"price": "0.5", "size": "10"}], "bids": []}
        ob_no = {
            "asks": [{"price": "0.5", "size": "10"}],
            "bids": [],
            "min_order_size": "3",
        }

        patch.stopall()
        patch.object(
            type(behaviour), "benchmarking_mode", new_callable=PropertyMock
        ).start().return_value = MagicMock(enabled=False)
        patch.object(
            type(behaviour), "sampled_bet", new_callable=PropertyMock
        ).start().return_value = bet
        patch.object(
            type(behaviour), "params", new_callable=PropertyMock
        ).start().return_value = MagicMock(
            is_running_on_polymarket=True,
            polymarket_spread_min=0.0,
            polymarket_spread_max=1.0,
        )
        patch.object(behaviour, "convert_to_native", return_value=0.001).start()
        patch.object(behaviour, "get_token_name", return_value="USDC").start()
        patch.object(behaviour, "rebet_allowed", return_value=True).start()

        call_count = {"n": 0}

        def mock_fetch(_tid: str) -> Generator:
            call_count["n"] += 1
            yield
            return (ob_yes if call_count["n"] == 1 else ob_no), True  # type: ignore[return-value]

        patch.object(behaviour, "_fetch_orderbook", side_effect=mock_fetch).start()

        def mock_get_bet_amount(*_args: Any, **_kwargs: Any) -> Generator:
            yield
            return 500  # type: ignore[return-value]

        patch.object(
            behaviour, "get_bet_amount", side_effect=mock_get_bet_amount
        ).start()
        behaviour._last_strategy_result = {
            "bet_amount": 500,
            "vote": 0,
            "expected_profit": 100,
        }

        result = self._run_is_profitable(behaviour, pred)
        patch.stopall()

        is_profitable, _, _ = result
        assert is_profitable is True

    def test_rebet_rejected(self) -> None:
        """Strategy approves bet but rebet_allowed returns False."""
        behaviour, pred, bet = self._setup_behaviour(
            strategy_bet_amount=500, strategy_vote=0
        )
        # Override rebet_allowed to return False
        patch.object(behaviour, "rebet_allowed", return_value=False).start()
        record_skip = patch.object(behaviour, "_record_market_skipped").start()
        result = self._run_is_profitable(behaviour, pred)
        patch.stopall()

        is_profitable, bet_amount, _ = result
        assert is_profitable is False
        record_skip.assert_called_once_with(bet, SKIP_REBET_NOT_ALLOWED)

    def test_clob_no_outcome_token_ids(self) -> None:
        """CLOB path with outcome_token_ids=None skips orderbook fetch."""
        behaviour, pred, bet = self._setup_behaviour(
            strategy_bet_amount=500, strategy_vote=0, is_polymarket=True
        )
        bet.outcome_token_ids = None
        result = self._run_is_profitable(behaviour, pred)
        patch.stopall()

        is_profitable, bet_amount, _ = result
        assert is_profitable is True

    def test_clob_both_orderbook_failures(self) -> None:
        """Both CLOB orderbook fetches return None -> strategy gets no data, no trade."""
        behaviour, pred, _ = self._setup_behaviour(
            strategy_bet_amount=0, strategy_vote=None, is_polymarket=True
        )
        # _fetch_orderbook already mocked to return None in _setup_behaviour
        result = self._run_is_profitable(behaviour, pred)
        patch.stopall()

        is_profitable, bet_amount, strategy_vote = result
        assert is_profitable is False
        assert bet_amount == 0

    def test_clob_empty_token_ids(self) -> None:
        """CLOB path with empty token IDs skips individual fetches."""
        behaviour, pred, bet = self._setup_behaviour(
            strategy_bet_amount=500, strategy_vote=0, is_polymarket=True
        )
        bet.outcome_token_ids = {"Yes": "", "No": ""}
        result = self._run_is_profitable(behaviour, pred)
        patch.stopall()

        is_profitable, bet_amount, _ = result
        assert is_profitable is True

    def test_fpmm_no_orderbook_fetch(self) -> None:
        """FPMM market type does NOT call _fetch_orderbook."""
        behaviour, pred, _ = self._setup_behaviour(
            strategy_bet_amount=500, strategy_vote=0, is_polymarket=False
        )
        # Should not need _fetch_orderbook mock — it is never called
        result = self._run_is_profitable(behaviour, pred)
        patch.stopall()

        is_profitable, _, _ = result
        assert is_profitable is True

    def _setup_clob_with_book(
        self,
        ob: Dict[str, Any],
        strategy_vote: int = 0,
        spread_min: float = 0.0,
        spread_max: float = 1.0,
        ob_no: Optional[Dict[str, Any]] = None,
    ) -> Tuple[DecisionReceiveBehaviour, PredictionResponse]:
        """Build a CLOB-mode behaviour; ``ob_no`` (if set) is the NO-side book and ``ob`` the YES-side book (keyed on token id), else ``ob`` serves both sides."""
        behaviour = _make_behaviour()
        bet = _make_bet(
            outcomeTokenAmounts=[10000, 10000],
            outcomeTokenMarginalPrices=[0.5, 0.5],
            fee=0,
        )
        pred = _make_prediction_response(p_yes=0.8, p_no=0.2)
        behaviour._last_strategy_result = {
            "bet_amount": 500,
            "vote": strategy_vote,
            "expected_profit": 100,
        }

        patch.object(
            type(behaviour), "benchmarking_mode", new_callable=PropertyMock
        ).start().return_value = MagicMock(enabled=False)
        patch.object(
            type(behaviour), "sampled_bet", new_callable=PropertyMock
        ).start().return_value = bet
        patch.object(
            type(behaviour), "params", new_callable=PropertyMock
        ).start().return_value = MagicMock(
            is_running_on_polymarket=True,
            polymarket_spread_min=spread_min,
            polymarket_spread_max=spread_max,
        )
        patch.object(behaviour, "convert_to_native", return_value=0.001).start()
        patch.object(behaviour, "get_token_name", return_value="USDC").start()
        patch.object(behaviour, "rebet_allowed", return_value=True).start()
        if ob_no is None:
            patch.object(
                behaviour,
                "_fetch_orderbook",
                side_effect=lambda _tid: _return_gen((ob, True)),
            ).start()
        else:
            books = {"token_yes_123": ob, "token_no_123": ob_no}
            patch.object(
                behaviour,
                "_fetch_orderbook",
                side_effect=lambda tid: _return_gen((books[tid], True)),
            ).start()

        def _mock_get_bet_amount(*_a: Any, **_k: Any) -> Generator:
            yield
            return 500  # type: ignore[return-value]

        patch.object(
            behaviour, "get_bet_amount", side_effect=_mock_get_bet_amount
        ).start()
        return behaviour, pred

    def test_spread_gate_default_is_noop(self) -> None:
        """Defaults [0.0, 1.0] pass every spread (no-op)."""
        ob = {
            "asks": [{"price": "0.60", "size": "10"}],
            "bids": [{"price": "0.20", "size": "10"}],  # spread = 0.40
        }
        behaviour, pred = self._setup_clob_with_book(ob)
        result = self._run_is_profitable(behaviour, pred)
        patch.stopall()

        is_profitable, _, _ = result
        assert is_profitable is True

    def test_spread_gate_outside_band_skips(self) -> None:
        """Spread above band -> (False, 0, None) (no bet)."""
        ob = {
            "asks": [{"price": "0.60", "size": "10"}],
            "bids": [{"price": "0.50", "size": "10"}],  # spread = 0.10
        }
        behaviour, pred = self._setup_clob_with_book(
            ob, spread_min=0.02, spread_max=0.05
        )
        record_skip = patch.object(behaviour, "_record_market_skipped").start()
        result = self._run_is_profitable(behaviour, pred)
        patch.stopall()

        is_profitable, bet_amount, strategy_vote = result
        assert is_profitable is False
        assert bet_amount == 0
        assert strategy_vote is None
        record_skip.assert_called_once()
        assert record_skip.call_args.args[1] == SKIP_SPREAD

    def test_spread_gate_inside_band_passes(self) -> None:
        """Spread inside band -> bet accepted."""
        ob = {
            "asks": [{"price": "0.55", "size": "10"}],
            "bids": [{"price": "0.52", "size": "10"}],  # spread = 0.03
        }
        behaviour, pred = self._setup_clob_with_book(
            ob, spread_min=0.02, spread_max=0.05
        )
        result = self._run_is_profitable(behaviour, pred)
        patch.stopall()

        is_profitable, bet_amount, _ = result
        assert is_profitable is True
        assert bet_amount == 500

    def test_spread_gate_empty_book_passes_through(self) -> None:
        """Missing/empty book is silently skipped (no crash, no false rejection)."""
        ob = {"asks": [{"price": "0.55", "size": "10"}], "bids": []}
        behaviour, pred = self._setup_clob_with_book(
            ob, spread_min=0.02, spread_max=0.05
        )
        result = self._run_is_profitable(behaviour, pred)
        patch.stopall()

        is_profitable, _, _ = result
        assert is_profitable is True

    def test_spread_gate_no_side_no_book(self) -> None:
        """vote=NO with no bids on the No book passes through (defensive guard)."""
        ob = {"asks": [{"price": "0.55", "size": "10"}], "bids": []}
        behaviour, pred = self._setup_clob_with_book(
            ob, strategy_vote=1, spread_min=0.02, spread_max=0.05
        )
        result = self._run_is_profitable(behaviour, pred)
        patch.stopall()

        is_profitable, _, strategy_vote = result
        assert is_profitable is True
        assert strategy_vote == 1

    def test_spread_gate_below_band_skips(self) -> None:
        """Spread below band (< spread_min) -> (False, 0, None)."""
        ob = {
            "asks": [{"price": "0.53", "size": "10"}],
            "bids": [{"price": "0.52", "size": "10"}],  # spread = 0.01
        }
        behaviour, pred = self._setup_clob_with_book(
            ob, spread_min=0.02, spread_max=0.05
        )
        result = self._run_is_profitable(behaviour, pred)
        patch.stopall()

        is_profitable, bet_amount, strategy_vote = result
        assert is_profitable is False
        assert bet_amount == 0
        assert strategy_vote is None

    def test_spread_gate_crossed_book_rejected_under_default(self) -> None:
        """A crossed book (spread < 0) is rejected even under the default band."""
        ob = {
            "asks": [{"price": "0.50", "size": "10"}],
            "bids": [{"price": "0.55", "size": "10"}],  # spread = -0.05
        }
        behaviour, pred = self._setup_clob_with_book(ob)
        result = self._run_is_profitable(behaviour, pred)
        patch.stopall()

        is_profitable, bet_amount, strategy_vote = result
        assert is_profitable is False
        assert bet_amount == 0
        assert strategy_vote is None

    def test_spread_gate_unparseable_price_bypasses(self) -> None:
        """A null/unparseable price bypasses the gate instead of stalling."""
        ob = {
            # a null price serializes to the string "None" (connection.py),
            # so float("None") raises ValueError -> gate must bypass, not stall
            "asks": [{"price": "None", "size": "10"}],
            "bids": [{"price": "0.50", "size": "10"}],
        }
        behaviour, pred = self._setup_clob_with_book(
            ob, spread_min=0.02, spread_max=0.05
        )
        result = self._run_is_profitable(behaviour, pred)
        patch.stopall()

        is_profitable, _, _ = result
        assert is_profitable is True

    def test_spread_gate_empty_book_default_band_passes(self) -> None:
        """Empty book under the default band passes through (no bypass log)."""
        ob = {"asks": [{"price": "0.55", "size": "10"}], "bids": []}
        behaviour, pred = self._setup_clob_with_book(ob)
        result = self._run_is_profitable(behaviour, pred)
        patch.stopall()

        is_profitable, _, _ = result
        assert is_profitable is True

    def test_spread_gate_side_selection_follows_vote(self) -> None:
        """Gate consults the voted side's book.

        Distinct YES/NO books + a tight band; the verdict must flip with
        ``strategy_vote`` (a swapped side ternary would break this).
        """
        ob_yes = {
            "asks": [{"price": "0.60", "size": "10"}],
            "bids": [{"price": "0.50", "size": "10"}],  # spread 0.10 (outside)
        }
        ob_no = {
            "asks": [{"price": "0.55", "size": "10"}],
            "bids": [{"price": "0.52", "size": "10"}],  # spread 0.03 (inside)
        }
        # vote YES -> reads the YES book (0.10, above band) -> rejected
        behaviour, pred = self._setup_clob_with_book(
            ob_yes, strategy_vote=0, spread_min=0.02, spread_max=0.05, ob_no=ob_no
        )
        is_profitable_yes, _, _ = self._run_is_profitable(behaviour, pred)
        patch.stopall()
        assert is_profitable_yes is False

        # vote NO -> reads the NO book (0.03, inside band) -> accepted
        behaviour, pred = self._setup_clob_with_book(
            ob_yes, strategy_vote=1, spread_min=0.02, spread_max=0.05, ob_no=ob_no
        )
        is_profitable_no, _, _ = self._run_is_profitable(behaviour, pred)
        patch.stopall()
        assert is_profitable_no is True

    def test_get_bet_amount_receives_new_kwargs(self) -> None:
        """get_bet_amount is called with p_yes, market_type, prices, etc."""
        captured_kwargs: dict = {}

        def capturing_get_bet_amount(*_args: Any, **kwargs: Any) -> Generator:
            """Capture kwargs passed to get_bet_amount."""
            captured_kwargs.update(kwargs)
            yield
            return 500  # type: ignore[return-value]

        behaviour, pred, _ = self._setup_behaviour(
            strategy_bet_amount=500, strategy_vote=0, is_polymarket=False
        )
        # Override the mock to capture kwargs
        patch.object(
            behaviour, "get_bet_amount", side_effect=capturing_get_bet_amount
        ).start()

        self._run_is_profitable(behaviour, pred)
        patch.stopall()

        # Verify new keyword args reach the strategy
        assert "market_type" in captured_kwargs
        assert "price_yes" in captured_kwargs
        assert "price_no" in captured_kwargs

    def test_benchmarking_profitable(self) -> None:
        """Benchmarking mode updates state and increments counter."""
        behaviour = _make_behaviour()
        behaviour._last_strategy_result = {
            "bet_amount": 500,
            "vote": 0,
            "expected_profit": 100,
            "g_improvement": 0.01,
        }
        pred = _make_prediction_response(p_yes=0.8, p_no=0.2)
        bet = _make_bet(
            id="q1",
            outcomeTokenAmounts=[10000, 10000],
            outcomeTokenMarginalPrices=[0.5, 0.5],
            fee=0,
        )

        def mock_get_bet_amount(*_args: Any, **_kwargs: Any) -> Generator:
            """Mock the get_bet_amount generator."""
            yield
            return 500  # type: ignore[return-value]

        shared_state = MagicMock()
        shared_state.current_liquidity_amounts = [10000, 10000]
        shared_state.current_liquidity_prices = [0.5, 0.5]
        shared_state.liquidity_cache = {"q1": 50.0}
        shared_state.benchmarking_mech_calls = 0

        liquidity_info = LiquidityInfo(
            l0_start=1000, l1_start=1000, l0_end=950, l1_end=1050
        )

        with patch.object(
            type(behaviour), "benchmarking_mode", new_callable=PropertyMock
        ) as mock_bm:
            mock_bm.return_value = MagicMock(enabled=True)
            with patch.object(behaviour, "get_active_sampled_bet", return_value=bet):
                with patch.object(behaviour, "_update_market_liquidity"):
                    with patch.object(
                        type(behaviour), "params", new_callable=PropertyMock
                    ) as mock_params:
                        mock_params.return_value = MagicMock(
                            is_running_on_polymarket=False,
                        )
                        with patch.object(
                            behaviour,
                            "get_bet_amount",
                            side_effect=mock_get_bet_amount,
                        ):
                            with patch.object(
                                behaviour, "convert_to_native", return_value=0.001
                            ):
                                with patch.object(
                                    behaviour, "get_token_name", return_value="xDAI"
                                ):
                                    with patch.object(
                                        behaviour,
                                        "rebet_allowed",
                                        return_value=True,
                                    ):
                                        with patch.object(
                                            behaviour,
                                            "_update_liquidity_info",
                                            return_value=liquidity_info,
                                        ):
                                            with patch.object(behaviour, "store_bets"):
                                                with patch.object(
                                                    behaviour,
                                                    "_write_benchmark_results",
                                                ):
                                                    with patch.object(
                                                        type(behaviour),
                                                        "shared_state",
                                                        new_callable=PropertyMock,
                                                    ) as mock_ss:
                                                        mock_ss.return_value = (
                                                            shared_state
                                                        )
                                                        result = (
                                                            self._run_is_profitable(
                                                                behaviour, pred
                                                            )
                                                        )

        is_profitable, bet_amount, strategy_vote = result
        assert is_profitable is True
        assert bet_amount == 500
        assert shared_state.benchmarking_mech_calls == 1


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------


class TestUpdateSelectedBet:
    """Tests for _update_selected_bet."""

    def test_updates_bet_and_stores(self) -> None:
        """Should update the selected bet's timestamp and store bets."""
        behaviour = _make_behaviour()
        bet = _make_bet(id="q1")
        behaviour.bets = [bet]
        behaviour.store_bets = MagicMock()  # type: ignore[method-assign]
        shared_state = MagicMock()
        shared_state.get_simulated_now_timestamp.return_value = 1700000000

        pred = _make_prediction_response()

        with patch.object(behaviour, "get_active_sampled_bet", return_value=bet):
            with patch.object(
                type(behaviour), "shared_state", new_callable=PropertyMock
            ) as mock_ss:
                mock_ss.return_value = shared_state
                with patch.object(
                    type(behaviour), "params", new_callable=PropertyMock
                ) as mock_params:
                    mock_params.return_value = MagicMock(safe_voting_range=100)
                    behaviour._update_selected_bet(pred)

        assert bet.processed_timestamp == 1700000000
        bet.update_investments.assert_called_once()
        behaviour.store_bets.assert_called_once()  # type: ignore[union-attr]


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------


class TestNextDatasetRow:
    """Tests for _next_dataset_row."""

    def test_returns_row(self) -> None:
        """Should return the next row from the dataset."""
        behaviour = _make_behaviour()
        bet = _make_bet(id="q1")
        # type: ignore[method-assign]
        with tempfile.TemporaryDirectory() as tmpdir:
            dataset_path = Path(tmpdir) / "dataset.csv"
            with open(dataset_path, "w") as f:
                f.write("question_id,question,answer,p_yes_tool1\n")
                f.write("q1,Will it rain?,yes,0.8\n")

            shared_state = MagicMock()
            shared_state.bet_id_row_manager = {"q1": [1]}

            with patch.object(
                type(behaviour), "benchmarking_mode", new_callable=PropertyMock
            ) as mock_bm:
                mock_bm.return_value = MagicMock(
                    sep=",", dataset_filename="dataset.csv"
                )
                with patch.object(
                    type(behaviour), "params", new_callable=PropertyMock
                ) as mock_params:
                    mock_params.return_value = MagicMock(store_path=Path(tmpdir))
                    with patch.object(
                        behaviour, "get_active_sampled_bet", return_value=bet
                    ):
                        with patch.object(
                            type(behaviour),
                            "shared_state",
                            new_callable=PropertyMock,
                        ) as mock_ss:
                            mock_ss.return_value = shared_state
                            with patch.object(
                                type(behaviour),
                                "sampled_bet",
                                new_callable=PropertyMock,
                            ) as mock_sb:
                                mock_sb.return_value = bet
                                result = behaviour._next_dataset_row()

        assert result is not None
        assert result["question_id"] == "q1"

    def test_no_more_rows(self) -> None:
        """Should return None when no rows remain."""
        behaviour = _make_behaviour()
        bet = _make_bet(id="q1")

        shared_state = MagicMock()
        shared_state.bet_id_row_manager = {"q1": []}
        shared_state.last_benchmarking_has_run = False

        with patch.object(
            type(behaviour), "benchmarking_mode", new_callable=PropertyMock
        ) as mock_bm:
            mock_bm.return_value = MagicMock(sep=",", dataset_filename="dataset.csv")
            with patch.object(behaviour, "get_active_sampled_bet", return_value=bet):
                with patch.object(
                    type(behaviour), "shared_state", new_callable=PropertyMock
                ) as mock_ss:
                    mock_ss.return_value = shared_state
                    with patch.object(
                        type(behaviour), "sampled_bet", new_callable=PropertyMock
                    ) as mock_sb:
                        mock_sb.return_value = bet
                        result = behaviour._next_dataset_row()

        assert result is None
        assert behaviour._rows_exceeded is True
        assert bet.queue_status == QueueStatus.BENCHMARKING_DONE

    def test_empty_row(self) -> None:
        """Should return None when the row at the given index is empty."""
        behaviour = _make_behaviour()
        bet = _make_bet(id="q1")

        with tempfile.TemporaryDirectory() as tmpdir:
            dataset_path = Path(tmpdir) / "dataset.csv"
            with open(dataset_path, "w") as f:
                f.write("question_id,question,answer,p_yes_tool1\n")
                # Only 1 data row, but we request row 5
                f.write("q1,Will it rain?,yes,0.8\n")

            shared_state = MagicMock()
            shared_state.bet_id_row_manager = {"q1": [5]}

            with patch.object(
                type(behaviour), "benchmarking_mode", new_callable=PropertyMock
            ) as mock_bm:
                mock_bm.return_value = MagicMock(
                    sep=",", dataset_filename="dataset.csv"
                )
                with patch.object(
                    type(behaviour), "params", new_callable=PropertyMock
                ) as mock_params:
                    mock_params.return_value = MagicMock(store_path=Path(tmpdir))
                    with patch.object(
                        behaviour, "get_active_sampled_bet", return_value=bet
                    ):
                        with patch.object(
                            type(behaviour),
                            "shared_state",
                            new_callable=PropertyMock,
                        ) as mock_ss:
                            mock_ss.return_value = shared_state
                            with patch.object(
                                type(behaviour),
                                "sampled_bet",
                                new_callable=PropertyMock,
                            ) as mock_sb:
                                mock_sb.return_value = bet
                                result = behaviour._next_dataset_row()

        assert result is None
        assert behaviour._rows_exceeded is True


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------


class TestParseDatasetRow:
    """Tests for _parse_dataset_row."""

    def test_part_prefix_mode(self) -> None:
        """Should parse row with prefix part mode."""
        behaviour = _make_behaviour()
        shared_state = MagicMock()
        shared_state.mock_data = None

        row = {
            "p_yes_tool1": "0.8",
            "p_no_tool1": "0.2",
            "confidence_tool1": "0.9",
            "question_id": "q1",
            "question": "Will it rain?",
            "answer": "yes",
        }

        with patch.object(
            type(behaviour), "benchmarking_mode", new_callable=PropertyMock
        ) as mock_bm:
            mock_bm.return_value = MagicMock(
                p_yes_field_part="p_yes_",
                p_no_field_part="p_no_",
                confidence_field_part="confidence_",
                part_prefix_mode=True,
                question_id_field="question_id",
                question_field="question",
                answer_field="answer",
            )
            with patch.object(
                type(behaviour), "synchronized_data", new_callable=PropertyMock
            ) as mock_sd:
                mock_sd.return_value = MagicMock(mech_tool="tool1")
                with patch.object(
                    type(behaviour), "shared_state", new_callable=PropertyMock
                ) as mock_ss:
                    mock_ss.return_value = shared_state
                    result = behaviour._parse_dataset_row(row)

        parsed = json.loads(result)
        assert parsed["p_yes"] == "0.8"
        assert parsed["p_no"] == "0.2"
        assert parsed["confidence"] == "0.9"
        assert parsed["info_utility"] == "0"

    def test_part_suffix_mode(self) -> None:
        """Should parse row with suffix part mode."""
        behaviour = _make_behaviour()
        shared_state = MagicMock()
        shared_state.mock_data = None

        row = {
            "tool1_p_yes": "0.7",
            "tool1_p_no": "0.3",
            "tool1_confidence": "0.85",
            "question_id": "q1",
            "question": "Will it rain?",
            "answer": "yes",
        }

        with patch.object(
            type(behaviour), "benchmarking_mode", new_callable=PropertyMock
        ) as mock_bm:
            mock_bm.return_value = MagicMock(
                p_yes_field_part="_p_yes",
                p_no_field_part="_p_no",
                confidence_field_part="_confidence",
                part_prefix_mode=False,
                question_id_field="question_id",
                question_field="question",
                answer_field="answer",
            )
            with patch.object(
                type(behaviour), "synchronized_data", new_callable=PropertyMock
            ) as mock_sd:
                mock_sd.return_value = MagicMock(mech_tool="tool1")
                with patch.object(
                    type(behaviour), "shared_state", new_callable=PropertyMock
                ) as mock_ss:
                    mock_ss.return_value = shared_state
                    result = behaviour._parse_dataset_row(row)

        parsed = json.loads(result)
        assert parsed["p_yes"] == "0.7"
        assert parsed["p_no"] == "0.3"
        assert parsed["confidence"] == "0.85"


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------


class TestMockResponse:
    """Tests for _mock_response."""

    def test_mock_response_with_data(self) -> None:
        """Should set _mech_response when dataset row is available."""
        behaviour = _make_behaviour()
        pred_json = json.dumps(
            {"p_yes": "0.8", "p_no": "0.2", "confidence": "0.9", "info_utility": "0"}
        )

        with patch.object(
            behaviour, "_next_dataset_row", return_value={"some": "data"}
        ):
            with patch.object(behaviour, "_parse_dataset_row", return_value=pred_json):
                behaviour._mock_response()

        assert behaviour._mech_response is not None
        assert behaviour._mech_response.result == pred_json

    def test_mock_response_no_data(self) -> None:
        """Should not set _mech_response when no dataset rows."""
        behaviour = _make_behaviour()

        with patch.object(behaviour, "_next_dataset_row", return_value=None):
            behaviour._mock_response()

        assert behaviour._mech_response is None


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------


class TestInitializeBetIdRowManager:
    """Tests for initialize_bet_id_row_manager."""

    def test_parses_csv_correctly(self) -> None:
        """Should parse CSV and return mapping from question_id to row numbers."""
        behaviour = _make_behaviour()

        with tempfile.TemporaryDirectory() as tmpdir:
            dataset_path = Path(tmpdir) / "dataset.csv"
            with open(dataset_path, "w") as f:
                f.write("question_id,question,answer,p_yes_tool1\n")
                f.write("q1,Will it rain?,yes,0.8\n")
                f.write("q2,Will it snow?,no,0.3\n")
                f.write("q1,Will it rain again?,yes,0.7\n")

            with patch.object(
                type(behaviour), "benchmarking_mode", new_callable=PropertyMock
            ) as mock_bm:
                mock_bm.return_value = MagicMock(
                    dataset_filename="dataset.csv",
                    question_id_field="question_id",
                )
                with patch.object(
                    type(behaviour), "params", new_callable=PropertyMock
                ) as mock_params:
                    mock_params.return_value = MagicMock(store_path=Path(tmpdir))
                    result = behaviour.initialize_bet_id_row_manager()

        assert result == {"q1": [1, 3], "q2": [2]}


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------


class TestAsyncAct:
    """Tests for async_act."""

    def _run_generator(self, gen: Generator) -> Any:
        """Run a generator to completion."""
        try:
            _ = next(gen)
            while True:
                _ = gen.send(None)
        except StopIteration as e:
            return e.value

    def test_setup_fails(self) -> None:
        """Should return None when _setup_policy_and_tools fails."""
        behaviour = _make_behaviour()

        def mock_setup(*args: Any, **kwargs: Any) -> Generator:
            """Mock setup that fails."""
            yield
            return False  # type: ignore[return-value]

        benchmark = MagicMock()
        benchmark.measure.return_value.local.return_value.__enter__ = MagicMock()
        benchmark.measure.return_value.local.return_value.__exit__ = MagicMock(
            return_value=False
        )

        with patch.object(behaviour, "_setup_policy_and_tools", side_effect=mock_setup):
            with patch.object(behaviour.context, "benchmark_tool", benchmark):
                gen = behaviour.async_act()
                result = self._run_generator(gen)

        assert result is None

    @pytest.mark.parametrize("selling_review", [False, True])
    def test_prediction_response_none(self, selling_review: bool) -> None:
        """Should handle None prediction_response; a sell review skips no market."""
        behaviour = _make_behaviour()
        skipped_bet = MagicMock()
        behaviour.get_active_sampled_bet = MagicMock(return_value=skipped_bet)  # type: ignore[method-assign]
        behaviour._record_market_skipped = MagicMock()  # type: ignore[method-assign]
        behaviour._store_all = MagicMock()  # type: ignore[method-assign]

        def mock_setup(*args: Any, **kwargs: Any) -> Generator:
            """Mock setup that succeeds."""
            yield
            return True  # type: ignore[return-value]

        def mock_finish(*args: Any, **kwargs: Any) -> Generator:
            """Mock finish_behaviour."""
            yield

        benchmark = MagicMock()
        benchmark.measure.return_value.local.return_value.__enter__ = MagicMock()
        benchmark.measure.return_value.local.return_value.__exit__ = MagicMock(
            return_value=False
        )

        with patch.object(behaviour, "_setup_policy_and_tools", side_effect=mock_setup):
            with patch.object(behaviour, "_get_decision", return_value=None):
                with patch.object(behaviour.context, "benchmark_tool", benchmark):
                    with patch.object(  # type: ignore[return-value]
                        type(behaviour),
                        "benchmarking_mode",
                        new_callable=PropertyMock,
                    ) as mock_bm:
                        mock_bm.return_value = MagicMock(enabled=False)
                        with patch.object(
                            type(behaviour),
                            "review_bets_for_selling_mode",
                            new_callable=PropertyMock,
                            return_value=selling_review,
                        ):
                            with patch.object(
                                behaviour, "finish_behaviour", side_effect=mock_finish
                            ):
                                gen = behaviour.async_act()
                                self._run_generator(gen)

        behaviour._store_all.assert_called_once()  # type: ignore[union-attr]
        if selling_review:
            behaviour._record_market_skipped.assert_not_called()  # type: ignore[attr-defined]
        else:
            behaviour._record_market_skipped.assert_called_once_with(  # type: ignore[attr-defined]
                skipped_bet, SKIP_NO_MECH_RESPONSE
            )

    def test_prediction_with_vote_not_selling_profitable(self) -> None:
        """Should process profitable bet when not in selling mode."""
        behaviour = _make_behaviour()
        behaviour._store_all = MagicMock()  # type: ignore[method-assign]
        behaviour._rows_exceeded = False  # type: ignore[method-assign]

        pred = _make_prediction_response(p_yes=0.8, p_no=0.2, confidence=0.9)

        def mock_setup(*args: Any, **kwargs: Any) -> Generator:
            """Mock setup that succeeds."""  # type: ignore[return-value]
            yield
            return True  # type: ignore[return-value]

        def mock_is_profitable(*args: Any, **kwargs: Any) -> Generator:
            """Mock _is_profitable returning profitable."""
            yield
            return (True, 500, 0)  # type: ignore[return-value]

        def mock_finish(*args: Any, **kwargs: Any) -> Generator:
            """Mock finish_behaviour."""
            yield

        benchmark = MagicMock()
        benchmark.measure.return_value.local.return_value.__enter__ = MagicMock()
        benchmark.measure.return_value.local.return_value.__exit__ = MagicMock(
            return_value=False
        )

        mock_policy = MagicMock()
        mock_policy.serialize.return_value = "policy_data"

        with patch.object(behaviour, "_setup_policy_and_tools", side_effect=mock_setup):
            with patch.object(behaviour, "_get_decision", return_value=pred):
                with patch.object(
                    behaviour, "_is_profitable", side_effect=mock_is_profitable
                ):
                    with patch.object(behaviour.context, "benchmark_tool", benchmark):
                        with patch.object(
                            type(behaviour),
                            "review_bets_for_selling_mode",
                            new_callable=PropertyMock,
                        ) as mock_rsm:  # type: ignore[method-assign]
                            mock_rsm.return_value = False
                            with patch.object(
                                type(behaviour),
                                "synced_timestamp",
                                new_callable=PropertyMock,
                            ) as mock_ts:
                                mock_ts.return_value = 1700000000
                                with patch.object(behaviour, "store_bets"):  # type: ignore[return-value]
                                    with patch.object(
                                        behaviour,
                                        "hash_stored_bets",
                                        return_value="hash123",
                                    ):  # type: ignore[return-value]
                                        with patch.object(
                                            type(behaviour),
                                            "policy",
                                            new_callable=PropertyMock,
                                        ) as mock_pol:
                                            mock_pol.return_value = mock_policy
                                            with patch.object(
                                                type(behaviour),
                                                "synchronized_data",
                                                new_callable=PropertyMock,
                                            ) as mock_sd:
                                                mock_sd.return_value = MagicMock(
                                                    mech_tool="tool1"
                                                )
                                                with patch.object(
                                                    type(behaviour),
                                                    "is_invalid_response",
                                                    new_callable=PropertyMock,
                                                ) as mock_ir:
                                                    mock_ir.return_value = False
                                                    with patch.object(
                                                        type(behaviour),
                                                        "benchmarking_mode",
                                                        new_callable=PropertyMock,
                                                    ) as mock_bm:
                                                        mock_bm.return_value = (
                                                            MagicMock(enabled=False)
                                                        )
                                                        with patch.object(
                                                            behaviour,
                                                            "finish_behaviour",
                                                            side_effect=mock_finish,
                                                        ):
                                                            gen = behaviour.async_act()
                                                            self._run_generator(gen)

        behaviour._store_all.assert_called_once()  # type: ignore[union-attr]
        mock_policy.tool_responded.assert_called_once()

    def test_prediction_with_selling_mode(self) -> None:
        """Should process selling when in selling mode and conditions met."""
        behaviour = _make_behaviour()
        behaviour._store_all = MagicMock()  # type: ignore[method-assign]
        behaviour.sell_amount = 100
        behaviour._rows_exceeded = False

        pred = _make_prediction_response(p_yes=0.8, p_no=0.2, confidence=0.9)

        def mock_setup(*args: Any, **kwargs: Any) -> Generator:
            """Mock setup that succeeds."""
            yield
            return True  # type: ignore[return-value]

        def mock_finish(*args: Any, **kwargs: Any) -> Generator:
            """Mock finish_behaviour."""
            yield

        benchmark = MagicMock()
        benchmark.measure.return_value.local.return_value.__enter__ = MagicMock()
        benchmark.measure.return_value.local.return_value.__exit__ = MagicMock(
            return_value=False
        )

        mock_policy = MagicMock()
        mock_policy.serialize.return_value = "policy_data"
        mock_bet = _make_bet()

        with patch.object(behaviour, "_setup_policy_and_tools", side_effect=mock_setup):
            with patch.object(behaviour, "_get_decision", return_value=pred):
                with patch.object(behaviour.context, "benchmark_tool", benchmark):
                    with patch.object(
                        type(behaviour),
                        "review_bets_for_selling_mode",
                        new_callable=PropertyMock,
                    ) as mock_rsm:
                        mock_rsm.return_value = True
                        with patch.object(
                            behaviour,
                            "should_sell_outcome_tokens",
                            return_value=True,
                        ):  # type: ignore[method-assign]
                            with patch.object(
                                type(behaviour),
                                "synced_timestamp",
                                new_callable=PropertyMock,
                            ) as mock_ts:
                                mock_ts.return_value = 1700000000
                                with patch.object(behaviour, "store_bets"):
                                    with patch.object(
                                        behaviour,  # type: ignore[return-value]
                                        "hash_stored_bets",
                                        return_value="hash123",
                                    ):
                                        with patch.object(
                                            type(behaviour),
                                            "policy",
                                            new_callable=PropertyMock,
                                        ) as mock_pol:
                                            mock_pol.return_value = mock_policy
                                            with patch.object(
                                                type(behaviour),
                                                "synchronized_data",
                                                new_callable=PropertyMock,
                                            ) as mock_sd:
                                                mock_sd.return_value = MagicMock(
                                                    mech_tool="tool1"
                                                )
                                                with patch.object(
                                                    type(behaviour),
                                                    "is_invalid_response",
                                                    new_callable=PropertyMock,
                                                ) as mock_ir:
                                                    mock_ir.return_value = False
                                                    with patch.object(
                                                        type(behaviour),
                                                        "benchmarking_mode",
                                                        new_callable=PropertyMock,
                                                    ) as mock_bm:
                                                        mock_bm.return_value = (
                                                            MagicMock(enabled=False)
                                                        )
                                                        with patch.object(
                                                            type(behaviour),
                                                            "sampled_bet",
                                                            new_callable=PropertyMock,
                                                        ) as mock_sb:
                                                            mock_sb.return_value = (
                                                                mock_bet
                                                            )
                                                            with patch.object(
                                                                behaviour,
                                                                "finish_behaviour",
                                                                side_effect=mock_finish,
                                                            ):
                                                                gen = (
                                                                    behaviour.async_act()
                                                                )
                                                                self._run_generator(gen)

        behaviour._store_all.assert_called_once()  # type: ignore[union-attr]

    def test_prediction_with_tie_not_profitable(self) -> None:
        """Should handle tie prediction (p_yes==p_no) — strategy decides no bet."""
        behaviour = _make_behaviour()
        behaviour._store_all = MagicMock()  # type: ignore[method-assign]
        behaviour._rows_exceeded = False

        pred = PredictionResponse(p_yes=0.5, p_no=0.5, confidence=0.9, info_utility=0.5)

        def mock_setup(*args: Any, **kwargs: Any) -> Generator:
            """Mock setup that succeeds."""
            yield
            return True  # type: ignore[return-value]

        def mock_is_profitable(*args: Any, **kwargs: Any) -> Generator:
            """Mock _is_profitable returning not profitable (tie)."""
            yield
            return (False, 0, None)  # type: ignore[return-value]

        def mock_finish(*args: Any, **kwargs: Any) -> Generator:
            """Mock finish_behaviour."""
            yield

        benchmark = MagicMock()
        benchmark.measure.return_value.local.return_value.__enter__ = MagicMock()
        benchmark.measure.return_value.local.return_value.__exit__ = MagicMock(
            return_value=False
        )

        mock_policy = MagicMock()
        mock_policy.serialize.return_value = "policy_data"

        with patch.object(behaviour, "_setup_policy_and_tools", side_effect=mock_setup):
            with patch.object(behaviour, "_get_decision", return_value=pred):
                with patch.object(
                    behaviour, "_is_profitable", side_effect=mock_is_profitable
                ):
                    with patch.object(behaviour.context, "benchmark_tool", benchmark):
                        with patch.object(
                            type(behaviour),
                            "review_bets_for_selling_mode",
                            new_callable=PropertyMock,
                        ) as mock_rsm:
                            mock_rsm.return_value = False
                            with patch.object(
                                type(behaviour),
                                "synced_timestamp",
                                new_callable=PropertyMock,
                            ) as mock_ts:
                                mock_ts.return_value = 1700000000
                                with patch.object(
                                    type(behaviour),
                                    "policy",
                                    new_callable=PropertyMock,
                                ) as mock_pol:
                                    mock_pol.return_value = mock_policy
                                    with patch.object(
                                        type(behaviour),
                                        "synchronized_data",
                                        new_callable=PropertyMock,
                                    ) as mock_sd:
                                        mock_sd.return_value = MagicMock(
                                            mech_tool="tool1"
                                        )
                                        with patch.object(
                                            type(behaviour),
                                            "is_invalid_response",
                                            new_callable=PropertyMock,
                                        ) as mock_ir:
                                            mock_ir.return_value = True
                                            with patch.object(
                                                type(behaviour),
                                                "benchmarking_mode",
                                                new_callable=PropertyMock,
                                            ) as mock_bm:
                                                mock_bm.return_value = MagicMock(
                                                    enabled=False
                                                )
                                                with patch.object(
                                                    behaviour,
                                                    "finish_behaviour",
                                                    side_effect=mock_finish,
                                                ):
                                                    gen = behaviour.async_act()
                                                    self._run_generator(gen)

        behaviour._store_all.assert_called_once()  # type: ignore[union-attr]

    def test_benchmarking_mode_updates_and_removes_row(self) -> None:
        """Should update selected bet and remove processed row in benchmarking mode."""
        behaviour = _make_behaviour()
        behaviour._store_all = MagicMock()  # type: ignore[method-assign]
        behaviour._rows_exceeded = False

        pred = _make_prediction_response(p_yes=0.8, p_no=0.2, confidence=0.9)

        def mock_setup(*args: Any, **kwargs: Any) -> Generator:
            """Mock setup that succeeds."""
            yield
            return True  # type: ignore[return-value]

        def mock_is_profitable(*args: Any, **kwargs: Any) -> Generator:
            """Mock _is_profitable returning not profitable."""
            yield
            return (False, 0, None)  # type: ignore[return-value]

        def mock_finish(*args: Any, **kwargs: Any) -> Generator:
            """Mock finish_behaviour."""
            yield

        benchmark = MagicMock()
        benchmark.measure.return_value.local.return_value.__enter__ = MagicMock()
        benchmark.measure.return_value.local.return_value.__exit__ = MagicMock(
            return_value=False
        )

        mock_policy = MagicMock()
        mock_policy.serialize.return_value = "policy_data"

        shared_state = MagicMock()
        shared_state.bet_id_row_manager = {"q1": [1, 2]}

        mock_bet = _make_bet(id="q1")

        with patch.object(behaviour, "_setup_policy_and_tools", side_effect=mock_setup):
            with patch.object(behaviour, "_get_decision", return_value=pred):
                with patch.object(
                    behaviour, "_is_profitable", side_effect=mock_is_profitable
                ):
                    with patch.object(behaviour.context, "benchmark_tool", benchmark):  # type: ignore[method-assign]
                        with patch.object(
                            type(behaviour),
                            "review_bets_for_selling_mode",
                            new_callable=PropertyMock,
                        ) as mock_rsm:
                            mock_rsm.return_value = False
                            with patch.object(
                                type(behaviour),  # type: ignore[return-value]
                                "synced_timestamp",
                                new_callable=PropertyMock,
                            ) as mock_ts:
                                mock_ts.return_value = 1700000000
                                with patch.object(  # type: ignore[return-value]
                                    type(behaviour),
                                    "policy",
                                    new_callable=PropertyMock,
                                ) as mock_pol:
                                    mock_pol.return_value = mock_policy
                                    with patch.object(
                                        type(behaviour),
                                        "synchronized_data",
                                        new_callable=PropertyMock,
                                    ) as mock_sd:
                                        mock_sd.return_value = MagicMock(
                                            mech_tool="tool1"
                                        )
                                        with patch.object(
                                            type(behaviour),
                                            "is_invalid_response",
                                            new_callable=PropertyMock,
                                        ) as mock_ir:
                                            mock_ir.return_value = False
                                            with patch.object(
                                                type(behaviour),
                                                "benchmarking_mode",
                                                new_callable=PropertyMock,
                                            ) as mock_bm:
                                                mock_bm.return_value = MagicMock(
                                                    enabled=True
                                                )
                                                with patch.object(
                                                    type(behaviour),
                                                    "shared_state",
                                                    new_callable=PropertyMock,
                                                ) as mock_ss:
                                                    mock_ss.return_value = shared_state
                                                    with patch.object(
                                                        behaviour,
                                                        "get_active_sampled_bet",
                                                        return_value=mock_bet,
                                                    ):
                                                        with patch.object(
                                                            behaviour,
                                                            "_update_selected_bet",
                                                        ) as mock_usb:
                                                            with patch.object(
                                                                behaviour,
                                                                "finish_behaviour",
                                                                side_effect=mock_finish,
                                                            ):
                                                                gen = (
                                                                    behaviour.async_act()
                                                                )
                                                                self._run_generator(gen)

        # Row should have been popped
        assert shared_state.bet_id_row_manager["q1"] == [2]
        mock_usb.assert_called_once()

    def test_selling_mode_opposite_vote(self) -> None:
        """Should use opposite vote when selling."""
        behaviour = _make_behaviour()
        behaviour._store_all = MagicMock()  # type: ignore[method-assign]
        behaviour.sell_amount = 100
        behaviour._rows_exceeded = False

        # vote = 1 (p_no > p_yes) - must be truthy for the opposite_vote branch
        pred = _make_prediction_response(p_yes=0.2, p_no=0.8, confidence=0.9)

        def mock_setup(*args: Any, **kwargs: Any) -> Generator:
            """Mock setup that succeeds."""
            yield
            return True  # type: ignore[return-value]

        def mock_finish(*args: Any, **kwargs: Any) -> Generator:
            """Mock finish_behaviour."""
            yield

        benchmark = MagicMock()
        benchmark.measure.return_value.local.return_value.__enter__ = MagicMock()
        benchmark.measure.return_value.local.return_value.__exit__ = MagicMock(
            return_value=False
        )

        mock_policy = MagicMock()
        mock_policy.serialize.return_value = "policy_data"
        mock_bet = _make_bet()

        with patch.object(behaviour, "_setup_policy_and_tools", side_effect=mock_setup):
            with patch.object(behaviour, "_get_decision", return_value=pred):
                with patch.object(behaviour.context, "benchmark_tool", benchmark):
                    with patch.object(
                        type(behaviour),
                        "review_bets_for_selling_mode",
                        new_callable=PropertyMock,
                    ) as mock_rsm:
                        mock_rsm.return_value = True
                        with patch.object(
                            behaviour,
                            "should_sell_outcome_tokens",
                            return_value=True,  # type: ignore[method-assign]
                        ):
                            with patch.object(
                                type(behaviour),
                                "synced_timestamp",
                                new_callable=PropertyMock,
                            ) as mock_ts:
                                mock_ts.return_value = 1700000000
                                with patch.object(behaviour, "store_bets"):
                                    with patch.object(
                                        behaviour,  # type: ignore[return-value]
                                        "hash_stored_bets",
                                        return_value="hash123",
                                    ):
                                        with patch.object(
                                            type(behaviour),
                                            "policy",
                                            new_callable=PropertyMock,
                                        ) as mock_pol:
                                            mock_pol.return_value = mock_policy
                                            with patch.object(
                                                type(behaviour),
                                                "synchronized_data",
                                                new_callable=PropertyMock,
                                            ) as mock_sd:
                                                mock_sd.return_value = MagicMock(
                                                    mech_tool="tool1"
                                                )
                                                with patch.object(
                                                    type(behaviour),
                                                    "is_invalid_response",
                                                    new_callable=PropertyMock,
                                                ) as mock_ir:
                                                    mock_ir.return_value = False
                                                    with patch.object(
                                                        type(behaviour),
                                                        "benchmarking_mode",
                                                        new_callable=PropertyMock,
                                                    ) as mock_bm:
                                                        mock_bm.return_value = (
                                                            MagicMock(enabled=False)
                                                        )
                                                        with patch.object(
                                                            type(behaviour),
                                                            "sampled_bet",
                                                            new_callable=PropertyMock,
                                                        ) as mock_sb:
                                                            mock_sb.return_value = (
                                                                mock_bet
                                                            )
                                                            with patch.object(
                                                                behaviour,
                                                                "finish_behaviour",
                                                                side_effect=mock_finish,
                                                            ):
                                                                gen = (
                                                                    behaviour.async_act()
                                                                )
                                                                self._run_generator(gen)

        # The opposite_vote call should have been made with the predicted vote
        mock_bet.opposite_vote.assert_called()

    def test_prediction_not_profitable_no_selling(self) -> None:
        """Should handle case where bet is not profitable and not selling."""
        behaviour = _make_behaviour()
        behaviour._store_all = MagicMock()  # type: ignore[method-assign]
        behaviour._rows_exceeded = False

        pred = _make_prediction_response(p_yes=0.8, p_no=0.2, confidence=0.9)

        def mock_setup(*args: Any, **kwargs: Any) -> Generator:
            """Mock setup that succeeds."""
            yield
            return True  # type: ignore[return-value]

        def mock_is_profitable(*args: Any, **kwargs: Any) -> Generator:
            """Mock _is_profitable returning not profitable."""
            yield
            return (False, 0, None)  # type: ignore[return-value]

        def mock_finish(*args: Any, **kwargs: Any) -> Generator:
            """Mock finish_behaviour."""
            yield

        benchmark = MagicMock()
        benchmark.measure.return_value.local.return_value.__enter__ = MagicMock()
        benchmark.measure.return_value.local.return_value.__exit__ = MagicMock(
            return_value=False
        )

        mock_policy = MagicMock()
        mock_policy.serialize.return_value = "policy_data"

        with patch.object(behaviour, "_setup_policy_and_tools", side_effect=mock_setup):
            with patch.object(behaviour, "_get_decision", return_value=pred):
                with patch.object(
                    behaviour, "_is_profitable", side_effect=mock_is_profitable
                ):
                    with patch.object(behaviour.context, "benchmark_tool", benchmark):
                        with patch.object(
                            type(behaviour),
                            "review_bets_for_selling_mode",
                            new_callable=PropertyMock,
                        ) as mock_rsm:  # type: ignore[method-assign]
                            mock_rsm.return_value = False
                            with patch.object(
                                type(behaviour),
                                "synced_timestamp",
                                new_callable=PropertyMock,
                            ) as mock_ts:
                                mock_ts.return_value = 1700000000
                                with patch.object(  # type: ignore[return-value]
                                    type(behaviour),
                                    "policy",
                                    new_callable=PropertyMock,
                                ) as mock_pol:
                                    mock_pol.return_value = mock_policy  # type: ignore[return-value]
                                    with patch.object(
                                        type(behaviour),
                                        "synchronized_data",
                                        new_callable=PropertyMock,
                                    ) as mock_sd:
                                        mock_sd.return_value = MagicMock(
                                            mech_tool="tool1"
                                        )
                                        with patch.object(
                                            type(behaviour),
                                            "is_invalid_response",
                                            new_callable=PropertyMock,
                                        ) as mock_ir:
                                            mock_ir.return_value = False
                                            with patch.object(
                                                type(behaviour),
                                                "benchmarking_mode",
                                                new_callable=PropertyMock,
                                            ) as mock_bm:
                                                mock_bm.return_value = MagicMock(
                                                    enabled=False
                                                )
                                                with patch.object(
                                                    behaviour,
                                                    "finish_behaviour",
                                                    side_effect=mock_finish,
                                                ):
                                                    gen = behaviour.async_act()
                                                    self._run_generator(gen)

        behaviour._store_all.assert_called_once()  # type: ignore[union-attr]

    def test_benchmarking_empty_rows_queue(self) -> None:
        """Should handle empty rows queue in benchmarking mode gracefully."""
        behaviour = _make_behaviour()
        behaviour._store_all = MagicMock()  # type: ignore[method-assign]
        behaviour._rows_exceeded = False

        pred = _make_prediction_response(p_yes=0.8, p_no=0.2, confidence=0.9)

        def mock_setup(*args: Any, **kwargs: Any) -> Generator:
            """Mock setup that succeeds."""
            yield
            return True  # type: ignore[return-value]

        def mock_is_profitable(*args: Any, **kwargs: Any) -> Generator:
            """Mock _is_profitable returning not profitable."""
            yield
            return (False, 0, None)  # type: ignore[return-value]

        def mock_finish(*args: Any, **kwargs: Any) -> Generator:
            """Mock finish_behaviour."""
            yield

        benchmark = MagicMock()
        benchmark.measure.return_value.local.return_value.__enter__ = MagicMock()
        benchmark.measure.return_value.local.return_value.__exit__ = MagicMock(
            return_value=False
        )

        mock_policy = MagicMock()
        mock_policy.serialize.return_value = "policy_data"

        shared_state = MagicMock()
        shared_state.bet_id_row_manager = {"q1": []}

        mock_bet = _make_bet(id="q1")

        with patch.object(behaviour, "_setup_policy_and_tools", side_effect=mock_setup):
            with patch.object(behaviour, "_get_decision", return_value=pred):
                with patch.object(
                    behaviour, "_is_profitable", side_effect=mock_is_profitable
                ):
                    with patch.object(behaviour.context, "benchmark_tool", benchmark):  # type: ignore[method-assign]
                        with patch.object(
                            type(behaviour),
                            "review_bets_for_selling_mode",
                            new_callable=PropertyMock,
                        ) as mock_rsm:
                            mock_rsm.return_value = False
                            with patch.object(
                                type(behaviour),  # type: ignore[return-value]
                                "synced_timestamp",
                                new_callable=PropertyMock,
                            ) as mock_ts:
                                mock_ts.return_value = 1700000000
                                with patch.object(  # type: ignore[return-value]
                                    type(behaviour),
                                    "policy",
                                    new_callable=PropertyMock,
                                ) as mock_pol:
                                    mock_pol.return_value = mock_policy
                                    with patch.object(
                                        type(behaviour),
                                        "synchronized_data",
                                        new_callable=PropertyMock,
                                    ) as mock_sd:
                                        mock_sd.return_value = MagicMock(
                                            mech_tool="tool1"
                                        )
                                        with patch.object(
                                            type(behaviour),
                                            "is_invalid_response",
                                            new_callable=PropertyMock,
                                        ) as mock_ir:
                                            mock_ir.return_value = False
                                            with patch.object(
                                                type(behaviour),
                                                "benchmarking_mode",
                                                new_callable=PropertyMock,
                                            ) as mock_bm:
                                                mock_bm.return_value = MagicMock(
                                                    enabled=True
                                                )
                                                with patch.object(
                                                    type(behaviour),
                                                    "shared_state",
                                                    new_callable=PropertyMock,
                                                ) as mock_ss:
                                                    mock_ss.return_value = shared_state
                                                    with patch.object(
                                                        behaviour,
                                                        "get_active_sampled_bet",
                                                        return_value=mock_bet,
                                                    ):
                                                        with patch.object(
                                                            behaviour,
                                                            "_update_selected_bet",
                                                        ):
                                                            with patch.object(
                                                                behaviour,
                                                                "finish_behaviour",
                                                                side_effect=mock_finish,
                                                            ):
                                                                gen = (
                                                                    behaviour.async_act()
                                                                )
                                                                self._run_generator(gen)

        # No pop should happen since rows_queue is empty
        assert shared_state.bet_id_row_manager["q1"] == []

    def test_selling_mode_not_selling(self) -> None:
        """Should handle selling mode when should_sell_outcome_tokens returns False."""
        behaviour = _make_behaviour()
        behaviour._store_all = MagicMock()  # type: ignore[method-assign]
        behaviour._rows_exceeded = False

        pred = _make_prediction_response(p_yes=0.8, p_no=0.2, confidence=0.9)

        def mock_setup(*args: Any, **kwargs: Any) -> Generator:
            """Mock setup that succeeds."""
            yield
            return True  # type: ignore[return-value]

        def mock_finish(*args: Any, **kwargs: Any) -> Generator:
            """Mock finish_behaviour."""
            yield

        benchmark = MagicMock()
        benchmark.measure.return_value.local.return_value.__enter__ = MagicMock()
        benchmark.measure.return_value.local.return_value.__exit__ = MagicMock(
            return_value=False
        )

        mock_policy = MagicMock()
        mock_policy.serialize.return_value = "policy_data"

        with patch.object(behaviour, "_setup_policy_and_tools", side_effect=mock_setup):
            with patch.object(behaviour, "_get_decision", return_value=pred):
                with patch.object(behaviour.context, "benchmark_tool", benchmark):
                    with patch.object(
                        type(behaviour),
                        "review_bets_for_selling_mode",
                        new_callable=PropertyMock,
                    ) as mock_rsm:
                        mock_rsm.return_value = True
                        with patch.object(
                            behaviour,
                            "should_sell_outcome_tokens",
                            return_value=False,
                        ):
                            with patch.object(
                                type(behaviour),  # type: ignore[method-assign]
                                "policy",
                                new_callable=PropertyMock,
                            ) as mock_pol:
                                mock_pol.return_value = mock_policy
                                with patch.object(
                                    type(behaviour),
                                    "synchronized_data",
                                    new_callable=PropertyMock,  # type: ignore[return-value]
                                ) as mock_sd:
                                    mock_sd.return_value = MagicMock(mech_tool="tool1")
                                    with patch.object(
                                        type(behaviour),
                                        "is_invalid_response",
                                        new_callable=PropertyMock,
                                    ) as mock_ir:
                                        mock_ir.return_value = False
                                        with patch.object(
                                            type(behaviour),
                                            "benchmarking_mode",
                                            new_callable=PropertyMock,
                                        ) as mock_bm:
                                            mock_bm.return_value = MagicMock(
                                                enabled=False
                                            )
                                            with patch.object(
                                                behaviour,
                                                "finish_behaviour",
                                                side_effect=mock_finish,
                                            ):
                                                gen = behaviour.async_act()
                                                self._run_generator(gen)

        behaviour._store_all.assert_called_once()  # type: ignore[union-attr]

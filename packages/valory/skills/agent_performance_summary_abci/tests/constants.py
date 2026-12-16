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

"""Shared constants and fixtures for the AgentPerformanceSummary ABCI tests."""

from typing import Any, Dict, Optional, Sequence, cast

from packages.valory.skills.agent_performance_summary_abci.paper_trades import (
    PaperPrediction,
    PaperTrade,
)

# The synced time of the cycle that found a paper prediction resolved.
RESOLVED_AT = 1_791_400_000
SAFE_ADDRESS = "0xSafeAddress"
SAFE_ADDRESS_LOWER = "0xsafeaddress"


def paper_trade(**overrides: Any) -> PaperTrade:
    """Build a paper trade with sensible defaults.

    :param overrides: the fields to set instead of the defaults.
    :return: the trade.
    """
    trade: PaperTrade = {
        "token_id": "123",
        "outcome_index": 0,
        "side": "Yes",
        "size": 100_000_000,
        "fee": 1_500_000,
        "price": 0.42,
        "best_ask": 0.41,
        "fills": [
            {"price": 0.41, "shares": 100 / 0.84},
            {"price": 0.43, "shares": 100 / 0.84},
        ],
    }
    trade.update(overrides)  # type: ignore[typeddict-item]
    return trade


def paper_prediction(
    trade: Optional[PaperTrade] = None, **overrides: Any
) -> PaperPrediction:
    """Build a stored prediction record with sensible defaults.

    :param trade: the trade the prediction led to, if any.
    :param overrides: the fields to set instead of the defaults.
    :return: the record.
    """
    record: Dict[str, Any] = {
        "timestamp": 1_791_331_200,
        "request": {
            "id": 7,
            "tool": "prediction-online",
            "price": 10_000,
            "mech_address": "0xmech",
            "result": '{"p_yes": 0.7}',
            "payment_token": "0xusdc",
        },
        "market": {"id": "m1", "slug": "will-it-rain"},
        "prediction": {
            "p_yes": 0.7,
            "p_no": 0.3,
            "confidence": 0.8,
            "info_utility": 0.5,
        },
        "strategy_input": None,
        "strategy_output": None,
        "trade": trade,
        "reason": None if trade is not None else "no trade",
        "resolution": None,
    }
    record.update(overrides)
    return cast(PaperPrediction, record)


def paper_store(*predictions: Any, rankings: Sequence[Any] = ()) -> Dict[str, Any]:
    """Build a paper store holding ``predictions`` and ``rankings``.

    :param predictions: the prediction records, malformed ones included.
    :param rankings: the ranking records.
    :return: the store.
    """
    return {"predictions": list(predictions), "rankings": list(rankings)}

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

from typing import Any

from packages.valory.skills.agent_performance_summary_abci.paper_trades import (
    PaperTrade,
)

SAFE_ADDRESS = "0xSafeAddress"
SAFE_ADDRESS_LOWER = "0xsafeaddress"


def paper_trade(**overrides: Any) -> PaperTrade:
    """Build a stored paper trade with sensible defaults.

    :param overrides: the fields to set instead of the defaults.
    :return: the trade.
    """
    trade: PaperTrade = {
        "market_id": "m1",
        "condition_id": "0xc1",
        "token_id": "123",
        "outcome_index": 0,
        "side": "Yes",
        "size": 100_000_000,
        "fee": 1_500_000,
        "price": 0.42,
        "best_ask": 0.41,
        "mech_tool": "tool-a",
        "p_yes": 0.7,
        "confidence": 0.8,
        "timestamp": 1_791_331_200,
    }
    trade.update(overrides)  # type: ignore[typeddict-item]
    return trade

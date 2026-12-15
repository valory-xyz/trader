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

"""Tests for the paper trades store."""

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from packages.valory.skills.agent_performance_summary_abci.paper_trades import (
    PAPER_TRADES_FILE,
    PaperTrade,
    is_paper_trade_recorded,
    is_paper_trading,
    paper_budget_left,
    read_paper_budget_left,
    read_paper_trades,
    record_paper_trade,
)


def _trade(**overrides: Any) -> PaperTrade:
    """Build a paper trade with sensible defaults."""
    values: PaperTrade = {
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
        "period_count": 3,
    }
    values.update(overrides)  # type: ignore[typeddict-item]
    return values


def _write(tmp_path: Path, content: str) -> None:
    """Write raw content as the store."""
    (tmp_path / PAPER_TRADES_FILE).write_text(content)


def test_read_paper_trades_missing_file_is_empty(tmp_path: Path) -> None:
    """A store not written yet reads as no trades."""
    assert read_paper_trades(tmp_path) == []


def test_record_paper_trade_appends_every_field(tmp_path: Path) -> None:
    """Recorded trades are appended in order, with every field kept."""
    first, second = _trade(), _trade(market_id="m2", best_ask=None, mech_tool=None)

    record_paper_trade(tmp_path, first)
    record_paper_trade(tmp_path, second)

    stored = json.loads((tmp_path / PAPER_TRADES_FILE).read_text())
    assert stored == [first, second]
    assert read_paper_trades(tmp_path) == [first, second]


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        json.dumps({"size": 1, "fee": 1}),
        json.dumps([{"size": 1}]),
        json.dumps([{"size": 1, "fee": 0}]),
        json.dumps([{**_trade(), "fee": True}]),
        json.dumps([{**_trade(), "size": 1.5}]),
        json.dumps([{**_trade(), "size": -1}]),
        json.dumps(["trade"]),
    ],
)
def test_record_paper_trade_malformed_file_raises(tmp_path: Path, content: str) -> None:
    """A store that cannot be read raises and is never overwritten."""
    _write(tmp_path, content)

    with pytest.raises(ValueError):
        record_paper_trade(tmp_path, _trade())

    assert (tmp_path / PAPER_TRADES_FILE).read_text() == content


def test_paper_budget_left_sums_size_and_fee(tmp_path: Path) -> None:
    """The budget left is recomputed from the store, so a restart loses nothing."""
    record_paper_trade(tmp_path, _trade(size=100_000_000, fee=1_500_000))
    record_paper_trade(tmp_path, _trade(size=40_000_000, fee=0))

    assert paper_budget_left(tmp_path, 10_000_000_000) == 9_858_500_000


def test_paper_budget_left_without_trades_is_the_budget(tmp_path: Path) -> None:
    """Nothing is spent before the first trade."""
    assert paper_budget_left(tmp_path, 10_000_000_000) == 10_000_000_000


def test_paper_budget_left_malformed_store_raises(tmp_path: Path) -> None:
    """An unreadable store never reads as an unspent budget."""
    _write(tmp_path, "[{]")

    with pytest.raises(ValueError):
        paper_budget_left(tmp_path, 10_000_000_000)


@pytest.mark.parametrize(
    ("period_count", "market_id", "token_id", "expected"),
    [
        (3, "m1", "123", True),
        (4, "m1", "123", False),
        (3, "m2", "123", False),
        (3, "m1", "456", False),
    ],
)
def test_is_paper_trade_recorded_matches_period_market_and_token(
    tmp_path: Path, period_count: int, market_id: str, token_id: str, expected: bool
) -> None:
    """Only the same period, market and outcome token count as already recorded."""
    record_paper_trade(tmp_path, _trade())

    assert (
        is_paper_trade_recorded(tmp_path, period_count, market_id, token_id) is expected
    )


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        (MagicMock(paper_trading=True), True),
        (MagicMock(paper_trading=False), False),
        (MagicMock(), False),
        (object(), False),
    ],
)
def test_is_paper_trading_needs_exactly_true(params: Any, expected: bool) -> None:
    """A MagicMock or missing flag reads as off."""
    assert is_paper_trading(params) is expected


def test_read_paper_budget_left_logs_the_budget(tmp_path: Path) -> None:
    """A readable store gives the budget left."""
    record_paper_trade(tmp_path, _trade(size=100_000_000, fee=1_500_000))
    logger = MagicMock()

    assert read_paper_budget_left(tmp_path, 200_000_000, logger) == 98_500_000
    logger.error.assert_not_called()


@pytest.mark.parametrize("unreadable", ["malformed", "directory"])
def test_read_paper_budget_left_unreadable_store_is_no_budget(
    tmp_path: Path, unreadable: str
) -> None:
    """A malformed store, or one that cannot be opened, leaves no budget and is logged."""
    if unreadable == "malformed":
        _write(tmp_path, "{")
    else:
        (tmp_path / PAPER_TRADES_FILE).mkdir()
    logger = MagicMock()

    assert read_paper_budget_left(tmp_path, 10_000_000_000, logger) == 0
    logger.error.assert_called_once()

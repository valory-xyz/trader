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
    PAPER_TRADE_FIELD_CHECKS,
    PaperTrade,
    is_paper_trading,
    paper_budget_left,
    read_paper_budget_left,
    read_paper_fee_bound,
    read_paper_trades,
    read_paper_trades_text,
    record_paper_trade,
)
from packages.valory.skills.agent_performance_summary_abci.tests.constants import (
    paper_trade,
)


def _write(tmp_path: Path, content: str) -> None:
    """Write raw content as the store."""
    (tmp_path / PAPER_TRADES_FILE).write_text(content)


def test_read_paper_trades_missing_file_is_empty(tmp_path: Path) -> None:
    """A store not written yet reads as no trades."""
    assert read_paper_trades(tmp_path) == []


WRONG_TYPES = {
    "market_id": 1,
    "condition_id": None,
    "token_id": 123,
    "outcome_index": "1",
    "side": 0,
    "size": 1.5,
    "fee": True,
    "price": "0.4",
    "best_ask": True,
    "mech_tool": 3,
    "p_yes": True,
    "confidence": None,
    "timestamp": "1",
}


def test_every_paper_trade_field_is_checked() -> None:
    """A field added to ``PaperTrade`` cannot go unvalidated."""
    assert PAPER_TRADE_FIELD_CHECKS.keys() == PaperTrade.__annotations__.keys()
    assert WRONG_TYPES.keys() == PaperTrade.__annotations__.keys()


@pytest.mark.parametrize("field", sorted(WRONG_TYPES))
def test_read_paper_trades_rejects_a_missing_field(tmp_path: Path, field: str) -> None:
    """A trade missing any field makes the store malformed."""
    trade = {key: value for key, value in paper_trade().items() if key != field}
    _write(tmp_path, json.dumps([trade]))

    with pytest.raises(ValueError):
        read_paper_trades(tmp_path)


@pytest.mark.parametrize("field", sorted(WRONG_TYPES))
def test_read_paper_trades_rejects_a_wrong_type(tmp_path: Path, field: str) -> None:
    """A trade with any field of the wrong type makes the store malformed."""
    _write(tmp_path, json.dumps([{**paper_trade(), field: WRONG_TYPES[field]}]))

    with pytest.raises(ValueError):
        read_paper_trades(tmp_path)


def test_read_paper_trades_accepts_optional_fields_unset(tmp_path: Path) -> None:
    """A trade with no best ask, no tool and integer prices is well typed."""
    trade = paper_trade(best_ask=None, mech_tool=None, price=1, p_yes=1, confidence=0)
    _write(tmp_path, json.dumps([trade]))

    assert read_paper_trades(tmp_path) == [trade]


def test_record_paper_trade_appends_every_field(tmp_path: Path) -> None:
    """Recorded trades are appended in order, with every field kept."""
    first = paper_trade()
    second = paper_trade(market_id="m2", best_ask=None, mech_tool=None)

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
        json.dumps([{**paper_trade(), "fee": True}]),
        json.dumps([{**paper_trade(), "size": 1.5}]),
        json.dumps([{**paper_trade(), "size": -1}]),
        json.dumps([{**paper_trade(), "condition_id": None}]),
        json.dumps([{**paper_trade(), "outcome_index": "1"}]),
        json.dumps([{**paper_trade(), "price": "0.4"}]),
        json.dumps([{**paper_trade(), "best_ask": True}]),
        json.dumps([{**paper_trade(), "mech_tool": 3}]),
        json.dumps(["trade"]),
    ],
)
def test_record_paper_trade_malformed_file_raises(tmp_path: Path, content: str) -> None:
    """A store that cannot be read raises and is never overwritten."""
    _write(tmp_path, content)

    with pytest.raises(ValueError):
        record_paper_trade(tmp_path, paper_trade())

    assert (tmp_path / PAPER_TRADES_FILE).read_text() == content


def test_paper_budget_left_sums_size_and_fee(tmp_path: Path) -> None:
    """The budget left is recomputed from the store, so a restart loses nothing."""
    record_paper_trade(tmp_path, paper_trade(size=100_000_000, fee=1_500_000))
    record_paper_trade(tmp_path, paper_trade(size=40_000_000, fee=0))

    assert paper_budget_left(tmp_path, 10_000_000_000) == 9_858_500_000


def test_paper_budget_left_without_trades_is_the_budget(tmp_path: Path) -> None:
    """Nothing is spent before the first trade."""
    assert paper_budget_left(tmp_path, 10_000_000_000) == 10_000_000_000


def test_paper_budget_left_malformed_store_raises(tmp_path: Path) -> None:
    """An unreadable store never reads as an unspent budget."""
    _write(tmp_path, "[{]")

    with pytest.raises(ValueError):
        paper_budget_left(tmp_path, 10_000_000_000)


def test_read_paper_trades_text_missing_store_is_an_empty_list(tmp_path: Path) -> None:
    """Before the first trade the store reads as ``[]``."""
    assert read_paper_trades_text(tmp_path) == "[]"


def test_read_paper_trades_text_is_the_store_as_stored(tmp_path: Path) -> None:
    """The content comes back unchanged, unvalidated."""
    _write(tmp_path, '[{"market_id": "m1"}]')

    assert read_paper_trades_text(tmp_path) == '[{"market_id": "m1"}]'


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
    record_paper_trade(tmp_path, paper_trade(size=100_000_000, fee=1_500_000))
    logger = MagicMock()

    assert read_paper_budget_left(tmp_path, 200_000_000, logger) == 98_500_000
    logger.error.assert_not_called()
    assert "98500000" in logger.info.call_args[0][0]


@pytest.mark.parametrize("unreadable", ["malformed", "directory"])
def test_read_paper_budget_left_unreadable_store_is_unknown(
    tmp_path: Path, unreadable: str
) -> None:
    """A malformed store, or one that cannot be opened, reads as unknown and is logged."""
    if unreadable == "malformed":
        _write(tmp_path, "{")
    else:
        (tmp_path / PAPER_TRADES_FILE).mkdir()
    logger = MagicMock()

    assert read_paper_budget_left(tmp_path, 10_000_000_000, logger) is None
    logger.error.assert_called_once()


def test_read_paper_fee_bound_is_the_largest_fee_paid(tmp_path: Path) -> None:
    """The bound is the largest fee among the stored trades."""
    record_paper_trade(tmp_path, paper_trade(fee=1_500_000))
    record_paper_trade(tmp_path, paper_trade(fee=2_000_000))
    record_paper_trade(tmp_path, paper_trade(fee=0))

    assert read_paper_fee_bound(tmp_path, MagicMock()) == 2_000_000


def test_read_paper_fee_bound_before_the_first_trade_is_zero(tmp_path: Path) -> None:
    """With nothing stored there is no fee to allow for."""
    assert read_paper_fee_bound(tmp_path, MagicMock()) == 0


def test_read_paper_fee_bound_unreadable_store_is_unknown(tmp_path: Path) -> None:
    """A malformed store reads as unknown and is logged."""
    _write(tmp_path, "{")
    logger = MagicMock()

    assert read_paper_fee_bound(tmp_path, logger) is None
    logger.error.assert_called_once()

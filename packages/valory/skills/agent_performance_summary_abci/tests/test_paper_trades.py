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

"""Tests for the paper store: records, resolutions applied and the budget left."""

import json
from pathlib import Path
from typing import Any, Dict
from unittest.mock import MagicMock

import pytest

from packages.valory.skills.agent_performance_summary_abci.paper_trades import (
    PAPER_TRADES_FILE,
    PAPER_TRADE_FIELD_CHECKS,
    PaperBudget,
    PaperRanking,
    PaperTrade,
    apply_resolutions,
    is_paper_reinvesting,
    is_paper_trading,
    read_paper_budget,
    read_paper_budget_left,
    read_paper_store,
    read_paper_store_text,
    record_paper_prediction,
    record_paper_ranking,
)
from packages.valory.skills.agent_performance_summary_abci.tests.constants import (
    RESOLVED_AT,
    paper_prediction,
    paper_store,
    paper_trade,
)


def _write(tmp_path: Path, content: Any) -> None:
    """Write a store, raw text as is and anything else as JSON."""
    text = content if isinstance(content, str) else json.dumps(content)
    (tmp_path / PAPER_TRADES_FILE).write_text(text)


def _stored(tmp_path: Path) -> Dict[str, Any]:
    """The store as written."""
    return json.loads((tmp_path / PAPER_TRADES_FILE).read_text())


WRONG_TYPES = {
    "token_id": 123,
    "outcome_index": "1",
    "side": 0,
    "size": 1.5,
    "fee": True,
    "price": 0,
    "best_ask": True,
    "fills": [{"price": 0.5, "shares": "10"}],
}


def test_every_paper_trade_field_is_checked() -> None:
    """A field added to ``PaperTrade`` cannot go unvalidated."""
    assert PAPER_TRADE_FIELD_CHECKS.keys() == PaperTrade.__annotations__.keys()
    assert WRONG_TYPES.keys() == PaperTrade.__annotations__.keys()


def test_read_paper_store_missing_file_is_empty(tmp_path: Path) -> None:
    """A store not written yet holds no predictions and no rankings."""
    assert read_paper_store(tmp_path) == paper_store()


@pytest.mark.parametrize("field", sorted(WRONG_TYPES))
def test_read_paper_store_rejects_a_trade_missing_a_field(
    tmp_path: Path, field: str
) -> None:
    """A stored trade missing any field makes the store malformed."""
    trade = {key: value for key, value in paper_trade().items() if key != field}
    _write(tmp_path, paper_store(paper_prediction(trade)))  # type: ignore[arg-type]

    with pytest.raises(ValueError):
        read_paper_store(tmp_path)


@pytest.mark.parametrize("field", sorted(WRONG_TYPES))
def test_read_paper_store_rejects_a_trade_field_of_the_wrong_type(
    tmp_path: Path, field: str
) -> None:
    """A stored trade with any field of the wrong type makes the store malformed."""
    trade = {**paper_trade(), field: WRONG_TYPES[field]}
    _write(tmp_path, paper_store(paper_prediction(trade)))  # type: ignore[arg-type]

    with pytest.raises(ValueError):
        read_paper_store(tmp_path)


@pytest.mark.parametrize(
    "fills",
    [
        [],
        [{"price": 0.5}],
        [{"price": 0.5, "shares": 10, "cost": 5}],
        [{"price": 0, "shares": 10}],
        [{"price": 0.5, "shares": -1}],
        [{"price": 0.5, "shares": True}],
        [{"price": 0.5, "shares": 10}, "level"],
        {"price": 0.5, "shares": 10},
    ],
)
def test_read_paper_store_rejects_malformed_fills(tmp_path: Path, fills: Any) -> None:
    """A trade's fills must be a non-empty list of levels with a positive price and shares."""
    _write(tmp_path, paper_store(paper_prediction(paper_trade(fills=fills))))

    with pytest.raises(ValueError):
        read_paper_store(tmp_path)


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        [],
        {"predictions": []},
        {"predictions": {}, "rankings": []},
        paper_store({"market": {"id": "m1"}}),
        paper_store(paper_prediction(market={"id": 1})),
        paper_store(paper_prediction(market="m1")),
        paper_store(paper_prediction(resolution={"payout": 1})),
        paper_store(
            paper_prediction(
                paper_trade(),
                resolution={
                    "timestamp": RESOLVED_AT,
                    "outcome_prices": [1, 0],
                    "payout": -1,
                },
            )
        ),
        paper_store(
            paper_prediction(
                resolution={
                    "timestamp": RESOLVED_AT,
                    "outcome_prices": [1, 0],
                    "payout": 1,
                }
            )
        ),
        paper_store(
            paper_prediction(
                paper_trade(),
                resolution={"timestamp": RESOLVED_AT, "outcome_prices": [1, 0]},
            )
        ),
        paper_store(
            paper_prediction(
                paper_trade(), resolution={"outcome_prices": [1, 0], "payout": 1}
            )
        ),
        *(
            paper_store(
                paper_prediction(
                    paper_trade(),
                    resolution={
                        "timestamp": timestamp,
                        "outcome_prices": [1, 0],
                        "payout": 1,
                    },
                )
            )
            for timestamp in (str(RESOLVED_AT), True)
        ),
        paper_store(paper_prediction(paper_trade(), reason="no trade")),
        paper_store(paper_prediction(reason=None)),
        paper_store(paper_prediction(reason=3)),
        paper_store({k: v for k, v in paper_prediction().items() if k != "prediction"}),
    ],
)
def test_record_paper_prediction_on_a_malformed_store_raises(
    tmp_path: Path, content: Any
) -> None:
    """A store that cannot be read raises and is never overwritten."""
    _write(tmp_path, content)
    before = (tmp_path / PAPER_TRADES_FILE).read_text()

    with pytest.raises(ValueError):
        record_paper_prediction(tmp_path, paper_prediction())

    assert (tmp_path / PAPER_TRADES_FILE).read_text() == before


def test_record_paper_prediction_appends_with_and_without_a_trade(
    tmp_path: Path,
) -> None:
    """Predictions are appended in order, a trade inside the one that placed it."""
    traded = paper_prediction(paper_trade(best_ask=None))
    skipped = paper_prediction(market={"id": "m2", "slug": "s2"}, reason="no trade")

    record_paper_prediction(tmp_path, traded)
    record_paper_prediction(tmp_path, skipped)

    assert _stored(tmp_path) == paper_store(traded, skipped)
    assert read_paper_store(tmp_path) == paper_store(traded, skipped)


@pytest.mark.parametrize(
    "record",
    [
        paper_prediction(paper_trade(fee=-1)),
        paper_prediction(market={"slug": "s"}),
        {"market": {"id": "m1"}},
    ],
)
def test_record_paper_prediction_rejects_a_malformed_record(
    tmp_path: Path, record: Dict[str, Any]
) -> None:
    """A record that would make the store unreadable is never written."""
    record_paper_prediction(tmp_path, paper_prediction())
    before = (tmp_path / PAPER_TRADES_FILE).read_text()

    with pytest.raises(ValueError):
        record_paper_prediction(tmp_path, record)  # type: ignore[arg-type]

    assert (tmp_path / PAPER_TRADES_FILE).read_text() == before


def test_record_paper_ranking_appends_beside_the_predictions(tmp_path: Path) -> None:
    """A ranking request is kept in its own list."""
    record_paper_prediction(tmp_path, paper_prediction())
    ranking = PaperRanking(timestamp=1, request={"id": 9}, markets=["m1"], scores=None)

    record_paper_ranking(tmp_path, ranking)

    assert _stored(tmp_path) == paper_store(paper_prediction(), rankings=[ranking])


def test_record_paper_ranking_missing_a_field_raises(tmp_path: Path) -> None:
    """A ranking record without every field is refused and nothing is written."""
    with pytest.raises(ValueError):
        record_paper_ranking(tmp_path, {"timestamp": 1, "markets": []})  # type: ignore[typeddict-item]

    assert not (tmp_path / PAPER_TRADES_FILE).exists()


def test_read_paper_store_text_missing_store_is_an_empty_store(tmp_path: Path) -> None:
    """Before the first record the route serves an empty store."""
    assert read_paper_store_text(tmp_path) == '{"predictions": [], "rankings": []}'


def test_store_is_read_as_utf_8_whatever_the_locale(tmp_path: Path) -> None:
    """Non-ASCII text in the store reads back as written, not in the locale's encoding."""
    store = paper_store(
        paper_prediction(market={"id": "m1", "slug": "s", "title": "Caf\u00e9?"})
    )
    text = json.dumps(store, ensure_ascii=False)
    (tmp_path / PAPER_TRADES_FILE).write_bytes(text.encode("utf-8"))

    assert read_paper_store_text(tmp_path) == text
    assert (
        read_paper_store(tmp_path)["predictions"][0]["market"]["title"] == "Caf\u00e9?"
    )


def test_read_paper_store_text_is_the_store_as_stored(tmp_path: Path) -> None:
    """The content comes back unchanged, unvalidated."""
    _write(tmp_path, '{"predictions": 1}')

    assert read_paper_store_text(tmp_path) == '{"predictions": 1}'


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


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        (MagicMock(paper_reinvest=True), True),
        (MagicMock(paper_reinvest=False), False),
        (MagicMock(), False),
        (object(), False),
    ],
)
def test_is_paper_reinvesting_needs_exactly_true(params: Any, expected: bool) -> None:
    """A MagicMock or missing setting reads as off."""
    assert is_paper_reinvesting(params) is expected


def _resolved(payout: int) -> Dict[str, Any]:
    """A resolution paying ``payout``."""
    return {"timestamp": RESOLVED_AT, "outcome_prices": [1.0, 0.0], "payout": payout}


@pytest.mark.parametrize(
    ("reinvest", "left"),
    [(False, 10_000_000_000 - 141_500_000), (True, 10_000_000_000 - 141_500_000 + 50)],
)
def test_read_paper_budget_charges_trades_and_returns_payouts_when_reinvesting(
    tmp_path: Path, reinvest: bool, left: int
) -> None:
    """Size plus fee is charged; payouts come back only with reinvest on."""
    _write(
        tmp_path,
        paper_store(
            paper_prediction(paper_trade(size=100_000_000, fee=1_500_000)),
            paper_prediction(
                paper_trade(size=40_000_000, fee=0), resolution=_resolved(50)
            ),
            paper_prediction(),
            paper_prediction(
                resolution={"timestamp": RESOLVED_AT, "outcome_prices": [0.0, 1.0]}
            ),
        ),
    )
    logger = MagicMock()

    budget = read_paper_budget(tmp_path, 10_000_000_000, reinvest, logger)

    assert budget == PaperBudget(left=left, fee_bound=1_500_000)
    assert str(left) in logger.info.call_args[0][0]


def test_read_paper_budget_before_the_first_prediction(tmp_path: Path) -> None:
    """With nothing stored the whole budget is left and there is no fee to allow for."""
    assert read_paper_budget(tmp_path, 10_000_000, True, MagicMock()) == PaperBudget(
        left=10_000_000, fee_bound=0
    )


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

    assert read_paper_budget_left(tmp_path, 10_000_000_000, False, logger) is None
    logger.error.assert_called_once()


def test_read_paper_budget_left_is_the_budget_left(tmp_path: Path) -> None:
    """The budget left alone, as sizing reads it."""
    _write(tmp_path, paper_store(paper_prediction(paper_trade(size=10, fee=1))))

    assert read_paper_budget_left(tmp_path, 100, False, MagicMock()) == 89


def test_resolved_predictions_with_and_without_a_trade_are_read(tmp_path: Path) -> None:
    """A resolved trade carries its payout; a resolved prediction with no trade carries none."""
    store = paper_store(
        paper_prediction(paper_trade(), resolution=_resolved(5)),
        paper_prediction(
            resolution={"timestamp": RESOLVED_AT, "outcome_prices": [1.0, 0.0]}
        ),
    )
    _write(tmp_path, store)

    assert read_paper_store(tmp_path) == store


def test_apply_resolutions_pays_shares_at_the_final_price() -> None:
    """A trade pays its shares at its side's price, no trade gets prices only, an unpriced side waits."""
    store = paper_store(
        paper_prediction(paper_trade(size=40_000_000, price=0.4, outcome_index=0)),
        paper_prediction(paper_trade(size=40_000_000, price=0.4, outcome_index=1)),
        paper_prediction(),
        paper_prediction(paper_trade(), market={"id": "m2", "slug": "s2"}),
        paper_prediction(paper_trade(), resolution=_resolved(7)),
        paper_prediction(paper_trade(outcome_index=2)),
        paper_prediction(paper_trade(outcome_index=-1)),
    )

    resolved, unpriced = apply_resolutions(store, {"m1": [1.0, 0.0]}, RESOLVED_AT)  # type: ignore[arg-type]

    assert (resolved, unpriced) == (3, ["m1", "m1"])
    resolutions = [record["resolution"] for record in store["predictions"]]
    assert resolutions == [
        {"timestamp": RESOLVED_AT, "outcome_prices": [1.0, 0.0], "payout": 100_000_000},
        {"timestamp": RESOLVED_AT, "outcome_prices": [1.0, 0.0], "payout": 0},
        {"timestamp": RESOLVED_AT, "outcome_prices": [1.0, 0.0]},
        None,
        _resolved(7),
        None,
        None,
    ]

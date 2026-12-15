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

"""Tests for the paper store: records, resolutions and the budget left."""

import json
from pathlib import Path
from typing import Any, Dict, Generator, List
from unittest.mock import MagicMock

import pytest

from packages.valory.skills.agent_performance_summary_abci.paper_trades import (
    EMPTY_STORE_TEXT,
    PAPER_TRADES_FILE,
    PAPER_TRADE_FIELD_CHECKS,
    PaperBudget,
    PaperTrade,
    apply_resolutions,
    final_outcome_prices,
    is_paper_trading,
    read_paper_budget,
    read_paper_budget_left,
    read_paper_store,
    read_paper_trades_text,
    record_paper_prediction,
    record_paper_ranking,
    resolve_paper_predictions,
)
from packages.valory.skills.agent_performance_summary_abci.tests.constants import (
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
            paper_prediction(resolution={"outcome_prices": [1, 0], "payout": -1})
        ),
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
        record_paper_prediction(tmp_path, record)

    assert (tmp_path / PAPER_TRADES_FILE).read_text() == before


def test_record_paper_ranking_appends_beside_the_predictions(tmp_path: Path) -> None:
    """A ranking request is kept in its own list."""
    record_paper_prediction(tmp_path, paper_prediction())
    ranking = {"timestamp": 1, "request": {"id": 9}, "markets": ["m1"], "scores": None}

    record_paper_ranking(tmp_path, ranking)

    assert _stored(tmp_path) == paper_store(paper_prediction(), rankings=[ranking])


def test_read_paper_trades_text_missing_store_is_an_empty_store(tmp_path: Path) -> None:
    """Before the first record the route serves an empty store."""
    assert read_paper_trades_text(tmp_path) == EMPTY_STORE_TEXT
    assert json.loads(EMPTY_STORE_TEXT) == paper_store()


def test_read_paper_trades_text_is_the_store_as_stored(tmp_path: Path) -> None:
    """The content comes back unchanged, unvalidated."""
    _write(tmp_path, '{"predictions": 1}')

    assert read_paper_trades_text(tmp_path) == '{"predictions": 1}'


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


def _resolved(payout: int) -> Dict[str, Any]:
    """A resolution paying ``payout``."""
    return {"outcome_prices": [1.0, 0.0], "payout": payout}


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
            paper_prediction(resolution={"outcome_prices": [0.0, 1.0]}),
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


@pytest.mark.parametrize(
    ("market", "expected"),
    [
        ({"closed": True, "outcomePrices": '["1", "0"]'}, [1.0, 0.0]),
        ({"closed": True, "outcomePrices": '["0.5", "0.5"]'}, [0.5, 0.5]),
        ({"closed": True, "outcomePrices": '["0.97", "0.03"]'}, None),
        ({"closed": False, "outcomePrices": '["1", "0"]'}, None),
        ({"closed": True, "outcomePrices": "[]"}, None),
        ({"closed": True, "outcomePrices": "oops"}, None),
        ({"closed": True}, None),
        ({"error": "not found"}, None),
        (None, None),
    ],
)
def test_final_outcome_prices(market: Any, expected: Any) -> None:
    """Only a closed market with final prices counts as resolved."""
    assert final_outcome_prices(market) == expected


def test_apply_resolutions_pays_shares_at_the_final_price() -> None:
    """A trade pays its shares at its side's final price; a prediction without one gets prices only."""
    store = paper_store(
        paper_prediction(paper_trade(size=40_000_000, price=0.4, outcome_index=0)),
        paper_prediction(paper_trade(size=40_000_000, price=0.4, outcome_index=1)),
        paper_prediction(),
        paper_prediction(paper_trade(), market={"id": "m2", "slug": "s2"}),
        paper_prediction(resolution=_resolved(7)),
    )

    resolved = apply_resolutions(store, {"m1": [1.0, 0.0]})  # type: ignore[arg-type]

    assert resolved == 3
    resolutions = [record["resolution"] for record in store["predictions"]]
    assert resolutions == [
        {"outcome_prices": [1.0, 0.0], "payout": 100_000_000},
        {"outcome_prices": [1.0, 0.0], "payout": 0},
        {"outcome_prices": [1.0, 0.0]},
        None,
        _resolved(7),
    ]


def _sender(answers: Dict[str, Any], sent: List[Dict[str, Any]]) -> Any:
    """A Polymarket sender answering by request type, recording what it sent."""

    def send(payload: Dict[str, Any]) -> Generator[None, None, Any]:
        sent.append(payload)
        yield
        answer = answers[payload["request_type"]]
        return answer(payload) if callable(answer) else answer

    return send


def _run(gen: Generator[None, None, Any]) -> Any:
    """Exhaust a generator and return its value."""
    try:
        while True:
            next(gen)
    except StopIteration as stop:
        return stop.value


def test_resolve_paper_predictions_fills_in_resolved_markets(tmp_path: Path) -> None:
    """Closed markets with final prices are resolved; the rest stay open."""
    _write(
        tmp_path,
        paper_store(
            paper_prediction(paper_trade(size=40_000_000, price=0.4)),
            paper_prediction(market={"id": "m2", "slug": "s2"}),
            paper_prediction(market={"id": "m3", "slug": "s3"}),
            paper_prediction(market={"id": "m4", "slug": None}),
        ),
    )
    markets = {
        "will-it-rain": {"closed": True, "outcomePrices": '["1", "0"]'},
        "s2": {"closed": True, "outcomePrices": '["0.9", "0.1"]'},
    }
    sent: List[Dict[str, Any]] = []
    send = _sender(
        {
            "check_closed_markets": {"closed_ids": ["m1", "m2", "m4"]},
            "fetch_market": lambda payload: markets[payload["params"]["slug"]],
        },
        sent,
    )

    _run(resolve_paper_predictions(tmp_path, send, MagicMock()))

    assert sent[0]["params"] == {"market_ids": ["m1", "m2", "m3", "m4"]}
    assert [payload["params"] for payload in sent[1:]] == [
        {"slug": "will-it-rain"},
        {"slug": "s2"},
    ]
    resolutions = [record["resolution"] for record in _stored(tmp_path)["predictions"]]
    assert resolutions == [
        {"outcome_prices": [1.0, 0.0], "payout": 100_000_000},
        None,
        None,
        None,
    ]


@pytest.mark.parametrize("answer", [None, {"error": "down"}, "oops"])
def test_resolve_paper_predictions_failed_check_changes_nothing(
    tmp_path: Path, answer: Any
) -> None:
    """A failed closed-market check leaves the store as it was."""
    _write(tmp_path, paper_store(paper_prediction(paper_trade())))
    before = (tmp_path / PAPER_TRADES_FILE).read_text()
    logger = MagicMock()

    _run(
        resolve_paper_predictions(
            tmp_path, _sender({"check_closed_markets": answer}, []), logger
        )
    )

    assert (tmp_path / PAPER_TRADES_FILE).read_text() == before
    logger.warning.assert_called_once()


def test_resolve_paper_predictions_failed_lookup_changes_nothing(
    tmp_path: Path,
) -> None:
    """A market lookup that fails leaves its prediction unresolved."""
    _write(tmp_path, paper_store(paper_prediction(paper_trade())))
    before = (tmp_path / PAPER_TRADES_FILE).read_text()
    send = _sender(
        {
            "check_closed_markets": {"closed_ids": ["m1"]},
            "fetch_market": {"error": "timeout"},
        },
        [],
    )

    _run(resolve_paper_predictions(tmp_path, send, MagicMock()))

    assert (tmp_path / PAPER_TRADES_FILE).read_text() == before


@pytest.mark.parametrize(
    "content", [None, "{", paper_store(paper_prediction(resolution=_resolved(1)))]
)
def test_resolve_paper_predictions_has_nothing_to_ask(
    tmp_path: Path, content: Any
) -> None:
    """No store, an unreadable one, or nothing unresolved: no request is sent."""
    if content is not None:
        _write(tmp_path, content)
    sent: List[Dict[str, Any]] = []

    _run(resolve_paper_predictions(tmp_path, _sender({}, sent), MagicMock()))

    assert sent == []


def test_resolve_paper_predictions_failed_write_is_logged(tmp_path: Path) -> None:
    """A resolution that cannot be written is logged; the cycle goes on."""
    _write(tmp_path, paper_store(paper_prediction(paper_trade())))
    send = _sender(
        {
            "check_closed_markets": {"closed_ids": ["m1"]},
            "fetch_market": {"closed": True, "outcomePrices": '["1", "0"]'},
        },
        [],
    )
    logger = MagicMock()
    failing_write = MagicMock(side_effect=OSError("disk full"))

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(
            "packages.valory.skills.agent_performance_summary_abci.paper_trades.write_paper_store",
            failing_write,
        )
        _run(resolve_paper_predictions(tmp_path, send, logger))

    logger.error.assert_called_once()

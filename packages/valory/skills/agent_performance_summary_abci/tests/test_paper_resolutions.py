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

"""Tests for resolving paper predictions from the markets' Gamma state."""

import json
from pathlib import Path
from typing import Any, Dict, Generator, List
from unittest.mock import MagicMock

import pytest

from packages.valory.skills.agent_performance_summary_abci.paper_resolutions import (
    MAX_MARKET_LOOKUPS,
    final_outcome_prices,
    resolve_paper_predictions,
)
from packages.valory.skills.agent_performance_summary_abci.paper_trades import (
    PAPER_TRADES_FILE,
)
from packages.valory.skills.agent_performance_summary_abci.tests.constants import (
    RESOLVED_AT,
    paper_prediction,
    paper_store,
    paper_trade,
)

FINAL = {"closed": True, "outcomePrices": '["1", "0"]'}


def _write(tmp_path: Path, content: Any) -> None:
    """Write a store, raw text as is and anything else as JSON."""
    text = content if isinstance(content, str) else json.dumps(content)
    (tmp_path / PAPER_TRADES_FILE).write_text(text)


def _stored(tmp_path: Path) -> Dict[str, Any]:
    """The store as written."""
    return json.loads((tmp_path / PAPER_TRADES_FILE).read_text())


@pytest.mark.parametrize(
    ("market", "expected"),
    [
        ({"closed": True, "outcomePrices": '["1", "0"]'}, [1.0, 0.0]),
        ({"closed": True, "outcomePrices": '["0.5", "0.5"]'}, [0.5, 0.5]),
        ({"closed": True, "outcomePrices": '["0", "1", "0"]'}, [0.0, 1.0, 0.0]),
        ({"closed": True, "outcomePrices": '["0.97", "0.03"]'}, None),
        ({"closed": True, "outcomePrices": '["0", "0"]'}, None),
        ({"closed": True, "outcomePrices": '["1", "1"]'}, None),
        ({"closed": True, "outcomePrices": '["0.5", "1"]'}, None),
        ({"closed": False, "outcomePrices": '["1", "0"]'}, None),
        ({"closed": True, "outcomePrices": "[]"}, None),
        ({"closed": False, "outcomePrices": "oops"}, None),
        ({"error": "not found"}, None),
    ],
)
def test_final_outcome_prices(market: Any, expected: Any) -> None:
    """Only a closed market with final prices adding up to 1 counts as resolved."""
    assert final_outcome_prices(market) == expected


@pytest.mark.parametrize(
    "market",
    [
        {"closed": True, "outcomePrices": "oops"},
        {"closed": True},
        {"closed": True, "outcomePrices": None},
        {"closed": True, "outcomePrices": ["1", "0"]},
        {"closed": True, "outcomePrices": '["yes", "no"]'},
    ],
)
def test_final_outcome_prices_unreadable_raises(market: Any) -> None:
    """A closed market whose prices cannot be read is not mistaken for one still settling."""
    with pytest.raises(ValueError, match="unreadable outcomePrices"):
        final_outcome_prices(market)


def test_resolve_paper_predictions_unreadable_prices_warn(tmp_path: Path) -> None:
    """Unreadable final prices are logged as a warning with the raw value, and resolve nothing."""
    _write(tmp_path, paper_store(paper_prediction(paper_trade())))
    before = (tmp_path / PAPER_TRADES_FILE).read_text()
    logger = MagicMock()
    send = _sender(
        {
            "check_closed_markets": {"closed_ids": ["m1"]},
            "fetch_market": {"closed": True, "outcomePrices": ["1", "0"]},
        },
        [],
    )

    _run(resolve_paper_predictions(tmp_path, send, RESOLVED_AT, logger))

    assert (tmp_path / PAPER_TRADES_FILE).read_text() == before
    warning = logger.warning.call_args[0][0]
    assert "m1 (will-it-rain) has unreadable outcomePrices ['1', '0']" in warning
    logger.info.assert_not_called()


def test_resolve_paper_predictions_samples_past_markets_still_settling(
    tmp_path: Path,
) -> None:
    """Markets closed but not final, listed first, do not keep a later market from resolving."""
    ids = [f"m{i}" for i in range(MAX_MARKET_LOOKUPS + 1)]
    _write(
        tmp_path,
        paper_store(
            *(paper_prediction(market={"id": id_, "slug": id_}) for id_ in ids)
        ),
    )
    settling = {"closed": True, "outcomePrices": '["0.9", "0.1"]'}

    def fetch(payload: Dict[str, Any]) -> Dict[str, Any]:
        """Answer the last market as final, the others as still settling."""
        return FINAL if payload["params"]["slug"] == ids[-1] else settling

    send = _sender(
        {"check_closed_markets": {"closed_ids": ids}, "fetch_market": fetch}, []
    )

    for _ in range(20):
        _run(resolve_paper_predictions(tmp_path, send, RESOLVED_AT, MagicMock()))

    last = _stored(tmp_path)["predictions"][-1]
    assert last["resolution"] is not None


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
    """Closed markets with final prices are resolved; the rest stay open, and each is logged."""
    _write(
        tmp_path,
        paper_store(
            paper_prediction(paper_trade(size=40_000_000, price=0.4)),
            paper_prediction(market={"id": "m2", "slug": "s2"}),
            paper_prediction(market={"id": "m3", "slug": "s3"}),
            paper_prediction(market={"id": "m4", "slug": None}),
            paper_prediction(
                paper_trade(outcome_index=2), market={"id": "m5", "slug": "s5"}
            ),
        ),
    )
    markets = {
        "will-it-rain": FINAL,
        "s2": {"closed": True, "outcomePrices": '["0.9", "0.1"]'},
        "s5": FINAL,
    }
    sent: List[Dict[str, Any]] = []
    send = _sender(
        {
            "check_closed_markets": {"closed_ids": ["m1", "m2", "m4", "m5", "gone"]},
            "fetch_market": lambda payload: markets[payload["params"]["slug"]],
        },
        sent,
    )
    logger = MagicMock()

    _run(resolve_paper_predictions(tmp_path, send, RESOLVED_AT, logger))

    assert sent[0]["params"] == {"market_ids": ["m1", "m2", "m3", "m4", "m5"]}
    assert sorted(payload["params"]["slug"] for payload in sent[1:]) == [
        "s2",
        "s5",
        "will-it-rain",
    ]
    resolutions = [record["resolution"] for record in _stored(tmp_path)["predictions"]]
    assert resolutions == [
        {"timestamp": RESOLVED_AT, "outcome_prices": [1.0, 0.0], "payout": 100_000_000},
        None,
        None,
        None,
        None,
    ]
    warnings = " ".join(str(call) for call in logger.warning.call_args_list)
    assert "m4 has no slug" in warnings
    assert "m5's final prices miss the traded outcome" in warnings
    assert "m2 (s2) has no final prices yet" in str(logger.info.call_args_list)


def test_resolve_paper_predictions_caps_the_lookups_per_pass(tmp_path: Path) -> None:
    """A pass looks up at most ``MAX_MARKET_LOOKUPS`` closed markets; later passes reach the rest."""
    ids = [f"m{i}" for i in range(MAX_MARKET_LOOKUPS + 3)]
    _write(
        tmp_path,
        paper_store(
            *(paper_prediction(market={"id": id_, "slug": id_}) for id_ in ids)
        ),
    )
    sent: List[Dict[str, Any]] = []
    send = _sender(
        {"check_closed_markets": {"closed_ids": ids}, "fetch_market": FINAL}, sent
    )

    _run(resolve_paper_predictions(tmp_path, send, RESOLVED_AT, MagicMock()))

    assert len(sent) == 1 + MAX_MARKET_LOOKUPS
    unresolved = [
        record["market"]["id"]
        for record in _stored(tmp_path)["predictions"]
        if record["resolution"] is None
    ]
    assert len(unresolved) == len(ids) - MAX_MARKET_LOOKUPS

    for _ in range(len(ids)):
        _run(resolve_paper_predictions(tmp_path, send, RESOLVED_AT, MagicMock()))

    assert all(record["resolution"] for record in _stored(tmp_path)["predictions"])


@pytest.mark.parametrize("answer", [None, {"error": "down"}, "oops"])
def test_resolve_paper_predictions_failed_check_changes_nothing(
    tmp_path: Path, answer: Any
) -> None:
    """A failed closed-market check leaves the store as it was."""
    _write(tmp_path, paper_store(paper_prediction(paper_trade())))
    before = (tmp_path / PAPER_TRADES_FILE).read_text()
    logger = MagicMock()

    store_readable = _run(
        resolve_paper_predictions(
            tmp_path,
            _sender({"check_closed_markets": answer}, []),
            RESOLVED_AT,
            logger,
        )
    )

    assert store_readable is True
    assert (tmp_path / PAPER_TRADES_FILE).read_text() == before
    logger.warning.assert_called_once()


@pytest.mark.parametrize("answer", [{"error": "timeout"}, None])
def test_resolve_paper_predictions_failed_lookup_changes_nothing(
    tmp_path: Path, answer: Any
) -> None:
    """A market lookup that fails leaves its prediction unresolved and is warned about."""
    _write(tmp_path, paper_store(paper_prediction(paper_trade())))
    before = (tmp_path / PAPER_TRADES_FILE).read_text()
    send = _sender(
        {"check_closed_markets": {"closed_ids": ["m1"]}, "fetch_market": answer},
        [],
    )
    logger = MagicMock()

    _run(resolve_paper_predictions(tmp_path, send, RESOLVED_AT, logger))

    assert (tmp_path / PAPER_TRADES_FILE).read_text() == before
    assert "lookup of market m1 (will-it-rain) failed" in str(logger.warning.call_args)
    logger.info.assert_not_called()


@pytest.mark.parametrize(
    "content",
    [
        None,
        "{",
        paper_store(
            paper_prediction(
                resolution={"timestamp": RESOLVED_AT, "outcome_prices": [1.0, 0.0]}
            )
        ),
    ],
)
def test_resolve_paper_predictions_has_nothing_to_ask(
    tmp_path: Path, content: Any
) -> None:
    """No store, an unreadable one, or nothing unresolved: no request is sent."""
    if content is not None:
        _write(tmp_path, content)
    sent: List[Dict[str, Any]] = []

    _run(
        resolve_paper_predictions(tmp_path, _sender({}, sent), RESOLVED_AT, MagicMock())
    )

    assert sent == []


def test_resolve_paper_predictions_failed_write_is_logged(tmp_path: Path) -> None:
    """A resolution that cannot be written is logged; the cycle goes on."""
    _write(tmp_path, paper_store(paper_prediction(paper_trade())))
    send = _sender(
        {
            "check_closed_markets": {"closed_ids": ["m1"]},
            "fetch_market": FINAL,
        },
        [],
    )
    logger = MagicMock()
    failing_write = MagicMock(side_effect=OSError("disk full"))

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(
            "packages.valory.skills.agent_performance_summary_abci.paper_resolutions.write_paper_store",
            failing_write,
        )
        _run(resolve_paper_predictions(tmp_path, send, RESOLVED_AT, logger))

    logger.error.assert_called_once()

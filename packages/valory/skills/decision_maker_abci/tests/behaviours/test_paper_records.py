# -*- coding: utf-8 -*-
# ------------------------------------------------------------------------------
#
#   Copyright 2021-2026 Valory AG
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

"""Tests for the paper store records written by the decision maker."""

import json
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from unittest.mock import MagicMock, PropertyMock, patch

import pytest

from packages.valory.skills.agent_performance_summary_abci.paper_trades import (
    PAPER_TRADES_FILE,
)
from packages.valory.skills.agent_performance_summary_abci.tests.constants import (
    paper_trade,
)
from packages.valory.skills.decision_maker_abci.behaviours.base import (
    SKIP_NO_TRADE,
    ZERO_ADDRESS,
    _json_safe,
)
from packages.valory.skills.decision_maker_abci.behaviours.blacklisting import (
    BlacklistingBehaviour,
)
from packages.valory.skills.decision_maker_abci.models import PaperStrategyCall
from packages.valory.skills.market_manager_abci.bets import Bet, QueueStatus
from packages.valory.skills.mech_interact_abci.payment_types import PaymentType
from packages.valory.skills.mech_interact_abci.states.base import (
    MechInteractionResponse,
)

PRICE_TOKEN = "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359"
MECH = "0xmech"
RESULT = '{"p_yes": 0.7, "p_no": 0.3, "confidence": 0.8, "info_utility": 0.5}'
# A marketplace request id; see ``_paper_request_id``.
REQUEST_ID = 0x2FD8AFCA
DELIVERY_RATE = 10_000


def _bet() -> Bet:
    """A real bet, as the market store holds it."""
    return Bet(
        id="m1",
        market="polymarket",
        title="Will it rain?",
        collateralToken="0xtoken",
        creator="0xcreator",
        fee=0,
        openingTimestamp=1,
        outcomeSlotCount=2,
        outcomeTokenAmounts=[10, 20],
        outcomeTokenMarginalPrices=[0.4, 0.6],
        outcomes=["Yes", "No"],
        scaledLiquidityMeasure=5.0,
        slug="will-it-rain",
    )


def _response(**overrides: Any) -> MechInteractionResponse:
    """A mech response carrying a usable forecast."""
    fields: Dict[str, Any] = dict(
        requestId=0,
        requestIds=[REQUEST_ID],
        result=RESULT,
        mech_address=MECH,
        nonce="n",
    )
    fields.update(overrides)
    return MechInteractionResponse(**fields)


def _synced(
    responses: List[MechInteractionResponse],
    payment_type: Optional[str] = PaymentType.TOKEN_USDC.value,
    tool: Any = "prediction-online",
    delivery_rate: int = DELIVERY_RATE,
    legacy_price: Optional[int] = None,
    period: int = 3,
    other_mechs: Sequence[Tuple[str, int]] = (),
) -> MagicMock:
    """Synchronized data for one prediction from a marketplace mech."""
    synced = MagicMock(
        mech_responses=responses,
        is_mech_price_set=legacy_price is not None,
        mech_price=legacy_price or 0,
        period_count=period,
        mechs_info=(
            [
                MagicMock(
                    address=MECH.upper(),
                    payment_type=payment_type,
                    max_delivery_rate=delivery_rate,
                )
            ]
            if payment_type is not None
            else []
        )
        + [
            MagicMock(
                address=address, payment_type=payment_type, max_delivery_rate=rate
            )
            for address, rate in other_mechs
        ],
    )
    if isinstance(tool, Exception):
        type(synced).mech_tool = PropertyMock(side_effect=tool)
    else:
        synced.mech_tool = tool
    return synced


def _act(
    tmp_path: Path,
    synced: MagicMock,
    act: Callable[[BlacklistingBehaviour], Any],
    paper_trading: Any = True,
    strategy_call: Optional[PaperStrategyCall] = None,
    recorded_key: Optional[Tuple[int, str]] = None,
    called_mech: Optional[str] = MECH,
    offchain: bool = False,
) -> Tuple[Any, MagicMock]:
    """Run ``act`` on a paper-mode behaviour holding one prediction.

    :param tmp_path: the store path.
    :param synced: the synchronized data.
    :param act: what to run on the prepared behaviour.
    :param paper_trading: the paper mode flag.
    :param strategy_call: the strategy call held in shared state.
    :param recorded_key: the last prediction key recorded by this run.
    :param called_mech: the mech the request was sent and paid to.
    :param offchain: whether requests go to mechs off-chain.
    :return: what ``act`` returned, and the context.
    """
    behaviour = object.__new__(BlacklistingBehaviour)
    context = MagicMock()
    context.params.paper_trading = paper_trading
    context.params.store_path = tmp_path
    context.params.price_token = PRICE_TOKEN
    context.params.is_running_on_polymarket = True
    context.state.paper_strategy_call = strategy_call
    context.state.last_paper_prediction_key = recorded_key
    context.state.last_called_mech = called_mech
    context.params.use_offchain = offchain
    cls = type(behaviour)
    with (
        patch.object(cls, "context", new_callable=PropertyMock, return_value=context),
        patch.object(
            cls, "synchronized_data", new_callable=PropertyMock, return_value=synced
        ),
        patch.object(
            cls, "synced_timestamp", new_callable=PropertyMock, return_value=99
        ),
        patch.object(cls, "benchmarking_mode", new_callable=PropertyMock),
        patch(
            "packages.valory.skills.decision_maker_abci.behaviours.base.record_event"
        ),
    ):
        behaviour.benchmarking_mode.enabled = False
        return act(behaviour), context


def _skip(tmp_path: Path, synced: MagicMock, **kwargs: Any) -> Tuple[Any, MagicMock]:
    """Report a skipped market, as a no-trade exit does.

    :param tmp_path: the store path.
    :param synced: the synchronized data.
    :param kwargs: the rest of ``_act``'s settings.
    :return: ``None`` and the context.
    """
    return _act(
        tmp_path,
        synced,
        lambda behaviour: behaviour._record_market_skipped(_bet(), SKIP_NO_TRADE),
        **kwargs,
    )


def _predictions(tmp_path: Path) -> List[Dict[str, Any]]:
    """The predictions stored."""
    return json.loads((tmp_path / PAPER_TRADES_FILE).read_text())["predictions"]


def _unpriced_warnings(context: MagicMock, mech: str) -> List[str]:
    """The warnings that a request to ``mech`` was stored with no price."""
    warnings = [call[0][0] for call in context.logger.warning.call_args_list]
    return [w for w in warnings if f"0x{REQUEST_ID:064x}" in w and mech in w]


def test_skip_records_the_prediction_with_its_reason(tmp_path: Path) -> None:
    """A no-trade exit stores the request, market, forecast, strategy call and reason."""
    strategy = PaperStrategyCall(
        3, {"bankroll": 5}, {"bet_amount": 0, "info": ["no edge"]}
    )

    _, context = _skip(tmp_path, _synced([_response()]), strategy_call=strategy)

    (record,) = _predictions(tmp_path)
    assert record["timestamp"] == 99
    assert record["request"] == {
        "id": f"0x{REQUEST_ID:064x}",
        "tool": "prediction-online",
        "price": DELIVERY_RATE,
        "mech_address": MECH,
        "result": RESULT,
        "payment_token": PRICE_TOKEN,
    }
    assert record["market"]["id"] == "m1"
    assert record["market"]["slug"] == "will-it-rain"
    assert record["market"]["queue_status"] == QueueStatus.FRESH.value
    assert record["prediction"] == {
        "p_yes": 0.7,
        "p_no": 0.3,
        "confidence": 0.8,
        "info_utility": 0.5,
    }
    assert record["strategy_input"] == {"bankroll": 5}
    assert record["strategy_output"] == {"bet_amount": 0, "info": ["no edge"]}
    assert (record["trade"], record["reason"], record["resolution"]) == (
        None,
        SKIP_NO_TRADE,
        None,
    )
    assert context.state.paper_strategy_call is None
    assert context.state.last_paper_prediction_key == (3, "m1")


def test_prediction_recorded_by_this_period_is_not_written_again(
    tmp_path: Path,
) -> None:
    """A round re-run after its write leaves one record per prediction."""
    _skip(tmp_path, _synced([_response()]))

    _, context = _skip(tmp_path, _synced([_response()]), recorded_key=(3, "m1"))

    assert len(_predictions(tmp_path)) == 1
    context.logger.warning.assert_called_once()


def test_prediction_of_another_period_on_the_same_market_is_written(
    tmp_path: Path,
) -> None:
    """The guard is per period: the next period's prediction on the market is stored."""
    _skip(tmp_path, _synced([_response()]), recorded_key=(2, "m1"))

    assert len(_predictions(tmp_path)) == 1


def test_strategy_call_of_another_period_is_not_used(tmp_path: Path) -> None:
    """A strategy call left over from an earlier period is not attached."""
    _skip(
        tmp_path,
        _synced([_response()], period=4),
        strategy_call=PaperStrategyCall(3, {"bankroll": 5}, {"bet_amount": 0}),
    )

    (record,) = _predictions(tmp_path)
    assert record["strategy_input"] is None
    assert record["strategy_output"] is None


@pytest.mark.parametrize(
    ("payment_type", "token"),
    [
        (PaymentType.TOKEN_USDC.value, PRICE_TOKEN),
        (PaymentType.TOKEN_OLAS.value, PRICE_TOKEN),
        (PaymentType.NATIVE.value, ZERO_ADDRESS),
        (PaymentType.NATIVE_NVM.value, ZERO_ADDRESS),
        (PaymentType.TOKEN_NVM_USDC.value, PRICE_TOKEN),
        ("0xunknown", None),
        (None, None),
    ],
)
def test_payment_token_follows_the_mech_payment_type(
    tmp_path: Path, payment_type: Optional[str], token: Optional[str]
) -> None:
    """A token payment type names the price token, native the zero address; other or unknown, none."""
    _skip(tmp_path, _synced([_response()], payment_type=payment_type))

    assert _predictions(tmp_path)[0]["request"]["payment_token"] == token


def test_no_mech_response_records_an_empty_request(tmp_path: Path) -> None:
    """Without a mech response the request and forecast are left empty."""
    _skip(tmp_path, _synced([], tool=ValueError("unset")))

    (record,) = _predictions(tmp_path)
    assert record["request"] == {
        "id": None,
        "tool": None,
        "price": None,
        "mech_address": None,
        "result": None,
        "payment_token": None,
    }
    assert record["prediction"] is None


@pytest.mark.parametrize(
    ("response", "synced", "price"),
    [
        (
            {"charged_delivery_rate": 7_000},
            {"delivery_rate": DELIVERY_RATE},
            7_000,
        ),
        ({"charged_delivery_rate": 0}, {"delivery_rate": DELIVERY_RATE}, 0),
        ({}, {"delivery_rate": DELIVERY_RATE}, DELIVERY_RATE),
        ({}, {"delivery_rate": 0, "legacy_price": 5}, 5),
        ({}, {"payment_type": None, "legacy_price": 5}, 5),
        ({}, {"delivery_rate": 0, "legacy_price": 0}, None),
        ({}, {"payment_type": None}, None),
    ],
)
def test_price_is_what_the_request_was_charged(
    tmp_path: Path, response: Dict[str, Any], synced: Dict[str, Any], price: Any
) -> None:
    """The charged rate, else the mech's delivery rate, else a legacy mech's set price."""
    _, context = _skip(tmp_path, _synced([_response(**response)], **synced))

    assert _predictions(tmp_path)[0]["request"]["price"] == price
    assert len(_unpriced_warnings(context, MECH)) == (price is None)


@pytest.mark.parametrize(
    ("called_mech", "price"),
    [(MECH, DELIVERY_RATE), (None, 20_000), ("0xunlisted", 20_000)],
)
def test_price_is_the_paid_mechs_rate_when_another_mech_answers(
    tmp_path: Path, called_mech: Optional[str], price: int
) -> None:
    """A marketplace failover is priced at the mech the Safe paid, else the one that answered."""
    synced = _synced(
        [_response(mech_address="0xother")], other_mechs=[("0xOTHER", 20_000)]
    )

    _skip(tmp_path, synced, called_mech=called_mech)

    assert _predictions(tmp_path)[0]["request"]["price"] == price


def test_checksummed_paid_mech_finds_its_lowercase_entry(tmp_path: Path) -> None:
    """A checksummed paid mech matches its entry listed in lowercase: priced and its token named."""
    synced = _synced(
        [_response(mech_address="0xother")], other_mechs=[("0xpaid", DELIVERY_RATE)]
    )

    _skip(tmp_path, synced, called_mech="0xPAID")

    request = _predictions(tmp_path)[0]["request"]
    assert (request["price"], request["payment_token"]) == (DELIVERY_RATE, PRICE_TOKEN)


def test_unknown_payment_type_is_warned_with_the_mech(tmp_path: Path) -> None:
    """An unknown payment type stores a null token and logs which mech and type caused it."""
    _, context = _skip(tmp_path, _synced([_response()], payment_type="0xunknown"))

    assert _predictions(tmp_path)[0]["request"]["payment_token"] is None
    warnings = " ".join(str(call) for call in context.logger.warning.call_args_list)
    assert "'0xunknown'" in warnings and MECH.upper() in warnings


def test_unpriced_request_warning_names_the_paid_mech(tmp_path: Path) -> None:
    """After a failover the warning names the mech the Safe paid, not the one that answered."""
    _, context = _skip(
        tmp_path,
        _synced([_response(mech_address="0xother")], payment_type=None),
        called_mech="0xpaid",
    )

    assert _predictions(tmp_path)[0]["request"]["price"] is None
    assert len(_unpriced_warnings(context, "0xpaid")) == 1


@pytest.mark.parametrize(("charged", "price"), [(None, None), (0, 0), (4_000, 4_000)])
def test_offchain_price_is_only_what_the_mech_reported(
    tmp_path: Path, charged: Optional[int], price: Optional[int]
) -> None:
    """Off-chain the on-chain delivery rate is not what was charged, so it is never stored."""
    _, context = _skip(
        tmp_path,
        _synced([_response(charged_delivery_rate=charged)]),
        offchain=True,
    )

    assert _predictions(tmp_path)[0]["request"]["price"] == price
    assert len(_unpriced_warnings(context, MECH)) == (price is None)


@pytest.mark.parametrize(
    ("ids", "legacy_id", "expected"),
    [
        ([REQUEST_ID, 9], 0, f"0x{REQUEST_ID:064x}"),
        (["0xabc"], 0, "0xabc"),
        ([], 7, f"0x{7:064x}"),
        ([], 0, None),
    ],
)
def test_request_id_is_the_marketplace_id(
    tmp_path: Path, ids: List[Any], legacy_id: int, expected: Optional[str]
) -> None:
    """The marketplace id in ``requestIds`` is stored, else a legacy ``requestId``; an integer id as 32-byte hex, a string id as given."""
    _skip(tmp_path, _synced([_response(requestIds=ids, requestId=legacy_id)]))

    assert _predictions(tmp_path)[0]["request"]["id"] == expected


@pytest.mark.parametrize(
    "result", [None, "not json", '{"p_yes": 2}', '{"p_yes": 1' + "0" * 400 + "}"]
)
def test_unusable_forecast_is_stored_as_none(
    tmp_path: Path, result: Optional[str]
) -> None:
    """A mech answer that is not a forecast keeps its raw result but no prediction."""
    _skip(tmp_path, _synced([_response(result=result)]))

    (record,) = _predictions(tmp_path)
    assert record["prediction"] is None
    assert record["request"]["result"] == result


@pytest.mark.parametrize("flag", [False, MagicMock()])
def test_skip_with_paper_mode_off_writes_nothing(tmp_path: Path, flag: Any) -> None:
    """Outside paper mode the skip only reaches the feed."""
    _skip(tmp_path, _synced([_response()]), paper_trading=flag)

    assert not (tmp_path / PAPER_TRADES_FILE).exists()


def test_failed_write_is_logged_and_keeps_the_strategy_call(tmp_path: Path) -> None:
    """A record that cannot be written is logged; the strategy call stays for the next write."""
    strategy = PaperStrategyCall(3, {"bankroll": 5}, {"bet_amount": 0})

    _, context = _skip(
        tmp_path / "missing", _synced([_response()]), strategy_call=strategy
    )

    context.logger.error.assert_called_once()
    assert "m1" in context.logger.error.call_args[0][0]
    assert context.state.paper_strategy_call == strategy
    assert context.state.last_paper_prediction_key is None


def test_record_with_a_trade_is_written_once(tmp_path: Path) -> None:
    """The trade sits inside its prediction and the reason is empty."""
    written, _ = _act(
        tmp_path,
        _synced([_response()]),
        lambda behaviour: behaviour._record_paper_prediction(_bet(), paper_trade()),
    )

    assert written is True
    (record,) = _predictions(tmp_path)
    assert (record["trade"], record["reason"]) == (paper_trade(), None)


def test_values_json_cannot_hold_are_stored_as_text() -> None:
    """A strategy argument JSON cannot hold is kept as its text instead of failing the write."""
    assert _json_safe({"amount": Decimal("1.5"), "bet": _bet()})["amount"] == "1.5"

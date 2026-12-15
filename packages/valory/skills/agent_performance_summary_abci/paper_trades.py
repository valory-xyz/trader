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

"""Paper trading: the store of predictions and rankings, and the budget left."""

import json
from logging import Logger
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    Generator,
    List,
    NamedTuple,
    Optional,
    TypedDict,
)

from packages.valory.connections.polymarket_client.request_types import RequestType
from packages.valory.skills.agent_performance_summary_abci.models import (
    is_plain_int,
    write_json_atomically,
)

PAPER_TRADES_FILE = "paper_trades.json"
EMPTY_STORE_TEXT = '{"predictions": [], "rankings": []}'
# A resolved market's final outcome prices: a win, a loss or a 50-50 split.
FINAL_PRICES = (0.0, 0.5, 1.0)

PolymarketSender = Callable[[Dict[str, Any]], Generator[None, None, Any]]


class PaperTrade(TypedDict):
    """The trade a prediction led to, as stored. Amounts are in pUSD base units."""

    token_id: str
    outcome_index: int
    side: str
    size: int
    fee: int
    price: float
    best_ask: Optional[float]


class PaperStore(TypedDict):
    """The paper store: one record per prediction and per ranking request."""

    predictions: List[Dict[str, Any]]
    rankings: List[Dict[str, Any]]


class PaperBudget(NamedTuple):
    """The paper budget as the stored trades leave it, in pUSD base units."""

    left: int
    fee_bound: int


def is_paper_trading(params: Any) -> bool:
    """Return whether paper mode is on; a flag that is not exactly ``True`` reads as off.

    :param params: the skill's params.
    :return: whether orders are recorded to the paper store instead of sent.
    """
    return getattr(params, "paper_trading", False) is True


def _is_number(value: Any) -> bool:
    """Return whether ``value`` is an int or float and not a bool.

    :param value: the value to check.
    :return: whether it is a plain number.
    """
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_amount(value: Any) -> bool:
    """Return whether ``value`` is a non-negative plain int.

    :param value: the value to check.
    :return: whether it can be charged to the budget.
    """
    return is_plain_int(value) and value >= 0


PAPER_TRADE_FIELD_CHECKS: Dict[str, Callable[[Any], bool]] = {
    "token_id": lambda value: isinstance(value, str),
    "outcome_index": is_plain_int,
    "side": lambda value: isinstance(value, str),
    "size": _is_amount,
    "fee": _is_amount,
    "price": lambda value: _is_number(value) and value > 0,
    "best_ask": lambda value: value is None or _is_number(value),
}


def _is_paper_trade(trade: Any) -> bool:
    """Return whether ``trade`` holds every ``PaperTrade`` field with its type.

    :param trade: the candidate trade.
    :return: whether it is a well-typed paper trade.
    """
    return isinstance(trade, dict) and all(
        key in trade and check(trade[key])
        for key, check in PAPER_TRADE_FIELD_CHECKS.items()
    )


def _is_resolution(resolution: Any) -> bool:
    """Return whether ``resolution`` is unset or a resolution the budget can read.

    :param resolution: the candidate resolution.
    :return: whether it is ``None`` or holds final prices and a valid payout.
    """
    if resolution is None:
        return True
    return (
        isinstance(resolution, dict)
        and isinstance(resolution.get("outcome_prices"), list)
        and (resolution.get("payout") is None or _is_amount(resolution["payout"]))
    )


def _is_prediction(record: Any) -> bool:
    """Return whether ``record`` is a prediction the budget and resolutions can read.

    :param record: the candidate record.
    :return: whether its market id, trade and resolution are well typed.
    """
    return (
        isinstance(record, dict)
        and isinstance(record.get("market"), dict)
        and isinstance(record["market"].get("id"), str)
        and "trade" in record
        and (record["trade"] is None or _is_paper_trade(record["trade"]))
        and _is_resolution(record.get("resolution"))
    )


def read_paper_store(store_path: Path) -> PaperStore:
    """Return the paper store; empty when it does not exist yet.

    :param store_path: directory containing the store.
    :return: the store.
    :raises ValueError: if the store is malformed, so it is never overwritten or read as unspent.
    """
    file_path = store_path / PAPER_TRADES_FILE
    try:
        with open(file_path, "r") as f:
            store = json.load(f)
    except FileNotFoundError:
        return PaperStore(predictions=[], rankings=[])
    if (
        not isinstance(store, dict)
        or not isinstance(store.get("predictions"), list)
        or not isinstance(store.get("rankings"), list)
        or not all(map(_is_prediction, store["predictions"]))
    ):
        raise ValueError(f"Paper trades store {file_path} is malformed.")
    return PaperStore(predictions=store["predictions"], rankings=store["rankings"])


def read_paper_trades_text(store_path: Path) -> str:
    """Return the store's content as stored; an empty store when it does not exist yet.

    :param store_path: directory containing the store.
    :return: the store's JSON text.
    """
    try:
        return (store_path / PAPER_TRADES_FILE).read_text()
    except FileNotFoundError:
        return EMPTY_STORE_TEXT


def write_paper_store(store_path: Path, store: PaperStore) -> None:
    """Write the whole store atomically.

    :param store_path: directory containing the store.
    :param store: the store to write.
    """
    write_json_atomically(store_path / PAPER_TRADES_FILE, store)


def record_paper_prediction(store_path: Path, record: Dict[str, Any]) -> None:
    """Append one prediction, with or without a trade, to the store.

    :param store_path: directory containing the store.
    :param record: the prediction record.
    :raises ValueError: if the record is not well typed, so the store stays readable.
    """
    if not _is_prediction(record):
        raise ValueError(f"Not a well-typed paper prediction: {record}")
    store = read_paper_store(store_path)
    store["predictions"].append(record)
    write_paper_store(store_path, store)


def record_paper_ranking(store_path: Path, record: Dict[str, Any]) -> None:
    """Append one ranking request to the store.

    :param store_path: directory containing the store.
    :param record: the ranking record.
    """
    store = read_paper_store(store_path)
    store["rankings"].append(record)
    write_paper_store(store_path, store)


def read_paper_budget(
    store_path: Path, budget: int, reinvest: bool, logger: Logger
) -> Optional[PaperBudget]:
    """Return the budget left and the largest stored fee (no cap on later fees), or ``None``.

    :param store_path: directory containing the store.
    :param budget: the paper budget for the whole trial.
    :param reinvest: whether payouts of resolved trades return to the budget.
    :param logger: where to report an unreadable store.
    :return: the budget left and the fee bound.
    """
    try:
        predictions = read_paper_store(store_path)["predictions"]
    except (OSError, ValueError) as e:
        logger.error(f"Could not read the paper trades store: {e}")
        return None
    trades = [record["trade"] for record in predictions if record["trade"] is not None]
    left = budget - sum(trade["size"] + trade["fee"] for trade in trades)
    if reinvest:
        left += sum(
            record["resolution"].get("payout") or 0
            for record in predictions
            if record.get("resolution") is not None
        )
    logger.info(f"Paper budget left: {left}.")
    return PaperBudget(left, max((trade["fee"] for trade in trades), default=0))


def read_paper_budget_left(
    store_path: Path, budget: int, reinvest: bool, logger: Logger
) -> Optional[int]:
    """Return the paper budget left, or ``None`` when the store cannot be read.

    :param store_path: directory containing the store.
    :param budget: the paper budget for the whole trial.
    :param reinvest: whether payouts of resolved trades return to the budget.
    :param logger: where to report an unreadable store.
    :return: the budget left, in pUSD base units.
    """
    paper_budget = read_paper_budget(store_path, budget, reinvest, logger)
    return None if paper_budget is None else paper_budget.left


def final_outcome_prices(market: Any) -> Optional[List[float]]:
    """Return a Gamma market's final outcome prices, or ``None`` while it is unresolved.

    :param market: the market as Gamma returns it.
    :return: one final price per outcome, each 0, 0.5 or 1.
    """
    if not isinstance(market, dict) or market.get("closed") is not True:
        return None
    try:
        prices = [float(price) for price in json.loads(market["outcomePrices"])]
    except (KeyError, TypeError, ValueError):
        return None
    if not prices or any(price not in FINAL_PRICES for price in prices):
        return None
    return prices


def apply_resolutions(store: PaperStore, final_prices: Dict[str, List[float]]) -> int:
    """Fill in the resolution of every unresolved prediction on a resolved market.

    :param store: the store to update in place.
    :param final_prices: final outcome prices by market id.
    :return: how many predictions were resolved.
    """
    resolved = 0
    for record in store["predictions"]:
        prices = final_prices.get(record["market"]["id"])
        if record.get("resolution") is not None or prices is None:
            continue
        resolution: Dict[str, Any] = {"outcome_prices": prices}
        trade = record["trade"]
        if trade is not None and trade["outcome_index"] < len(prices):
            shares = trade["size"] / trade["price"]
            resolution["payout"] = int(shares * prices[trade["outcome_index"]])
        record["resolution"] = resolution
        resolved += 1
    return resolved


def resolve_paper_predictions(
    store_path: Path, send: PolymarketSender, logger: Logger
) -> Generator[None, None, None]:
    """Fill in the resolutions of stored predictions whose markets have resolved.

    A lookup or a write that fails changes nothing, and the cycle goes on.

    :param store_path: directory containing the store.
    :param send: sends one request to the Polymarket connection and returns its answer.
    :param logger: where to report a failed lookup or write.
    :yield: framework yields around the Gamma requests.
    """
    try:
        store = read_paper_store(store_path)
    except (OSError, ValueError):
        return
    unresolved = {
        record["market"]["id"]: record["market"].get("slug")
        for record in store["predictions"]
        if record.get("resolution") is None
    }
    if not unresolved:
        return
    closed = yield from send(
        {
            "request_type": RequestType.CHECK_CLOSED_MARKETS.value,
            "params": {"market_ids": list(unresolved)},
        }
    )
    if not isinstance(closed, dict) or closed.get("error"):
        logger.warning(f"Paper resolutions: closed-market check failed: {closed}")
        return
    final_prices: Dict[str, List[float]] = {}
    for market_id in closed.get("closed_ids") or []:
        slug = unresolved.get(market_id)
        if not slug:
            continue
        market = yield from send(
            {"request_type": RequestType.FETCH_MARKET.value, "params": {"slug": slug}}
        )
        prices = final_outcome_prices(market)
        if prices is not None:
            final_prices[market_id] = prices
    if not apply_resolutions(store, final_prices):
        return
    try:
        write_paper_store(store_path, store)
    except OSError as e:
        logger.error(f"Paper resolutions: could not write the store: {e}")

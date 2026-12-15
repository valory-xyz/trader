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
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple, TypedDict

from packages.valory.skills.agent_performance_summary_abci.models import (
    is_plain_int,
    write_json_atomically,
)

PAPER_TRADES_FILE = "paper_trades.json"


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


def empty_paper_store() -> PaperStore:
    """Return the store before its first write.

    :return: a store with no predictions and no rankings.
    """
    return PaperStore(predictions=[], rankings=[])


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


def is_paper_reinvesting(params: Any) -> bool:
    """Return whether payouts return to the paper budget; read as ``is_paper_trading`` is.

    :param params: the skill's params.
    :return: whether resolved trades' payouts are added to the budget left.
    """
    return getattr(params, "paper_reinvest", False) is True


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
    :return: whether it is ``None`` or has a list of outcome prices and, if set, a valid payout.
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
        with open(file_path, "r", encoding="utf-8") as f:
            store = json.load(f)
    except FileNotFoundError:
        return empty_paper_store()
    if (
        not isinstance(store, dict)
        or not isinstance(store.get("predictions"), list)
        or not isinstance(store.get("rankings"), list)
        or not all(map(_is_prediction, store["predictions"]))
    ):
        raise ValueError(f"Paper trades store {file_path} is malformed.")
    return PaperStore(predictions=store["predictions"], rankings=store["rankings"])


def read_paper_store_text(store_path: Path) -> str:
    """Return the store's content as stored; an empty store when it does not exist yet.

    :param store_path: directory containing the store.
    :return: the store's JSON text.
    """
    try:
        return (store_path / PAPER_TRADES_FILE).read_text(encoding="utf-8")
    except FileNotFoundError:
        return json.dumps(empty_paper_store())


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


def apply_resolutions(
    store: PaperStore, final_prices: Dict[str, List[float]]
) -> Tuple[int, List[str]]:
    """Fill in the resolution of every unresolved prediction on a resolved market.

    A trade whose outcome has no final price stays unresolved: its payout is unknown.

    :param store: the store to update in place.
    :param final_prices: final outcome prices by market id.
    :return: how many predictions were resolved, and the markets of the trades left unresolved.
    """
    resolved, unpriced = 0, []
    for record in store["predictions"]:
        market_id = record["market"]["id"]
        prices = final_prices.get(market_id)
        if record.get("resolution") is not None or prices is None:
            continue
        resolution: Dict[str, Any] = {"outcome_prices": prices}
        trade = record["trade"]
        if trade is not None:
            if not 0 <= trade["outcome_index"] < len(prices):
                unpriced.append(market_id)
                continue
            shares = trade["size"] / trade["price"]
            resolution["payout"] = int(shares * prices[trade["outcome_index"]])
        record["resolution"] = resolution
        resolved += 1
    return resolved, unpriced

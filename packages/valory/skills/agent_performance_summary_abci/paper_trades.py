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
from typing import Any, Dict, List, NamedTuple, Optional, Tuple, TypedDict

from packages.valory.skills.agent_performance_summary_abci.models import (
    write_json_atomically,
)

PAPER_TRADES_FILE = "paper_trades.json"
# What reading a prediction broken below its top-level fields raises.
MALFORMED_RECORD_ERRORS = (KeyError, TypeError, ValueError, ArithmeticError)


class PaperFill(TypedDict):
    """One order book level a paper trade walked: its price and the shares taken."""

    price: float
    shares: float


class PaperTrade(TypedDict):
    """The trade a prediction led to, as stored: amounts in pUSD base units, ``price`` the average over ``fills``."""

    token_id: str
    outcome_index: int
    side: str
    size: int
    fee: int
    price: float
    best_ask: Optional[float]
    fills: List[PaperFill]


class _PaperResolutionBase(TypedDict):
    """When a prediction was found resolved, and its market's final outcome prices."""

    timestamp: int
    outcome_prices: List[float]


class PaperResolution(_PaperResolutionBase, total=False):
    """A prediction's resolution; ``payout`` is set exactly when it led to a trade."""

    payout: int


class PaperPrediction(TypedDict):
    """One prediction: its trade, or the reason it led to none."""

    timestamp: int
    request: Dict[str, Any]
    market: Dict[str, Any]
    prediction: Optional[Dict[str, float]]
    strategy_input: Optional[Dict[str, Any]]
    strategy_output: Optional[Dict[str, Any]]
    trade: Optional[PaperTrade]
    reason: Optional[str]
    resolution: Optional[PaperResolution]


class PaperRanking(TypedDict):
    """One ranking request: the markets sent and their usable scores."""

    timestamp: int
    request: Dict[str, Any]
    markets: List[str]
    scores: Optional[Dict[str, float]]


class PaperStore(TypedDict):
    """The paper store: one record per prediction and per ranking request."""

    predictions: List[PaperPrediction]
    rankings: List[PaperRanking]


def empty_paper_store() -> PaperStore:
    """Return the store before its first write.

    :return: a store with no predictions and no rankings.
    """
    return PaperStore(predictions=[], rankings=[])


class PaperBudget(NamedTuple):
    """The paper budget as the store leaves it, in pUSD base units."""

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


PREDICTION_FIELD_TYPES: Dict[str, Tuple[type, ...]] = {
    "timestamp": (int,),
    "request": (dict,),
    "market": (dict,),
    "prediction": (dict, type(None)),
    "strategy_input": (dict, type(None)),
    "strategy_output": (dict, type(None)),
    "trade": (dict, type(None)),
    "reason": (str, type(None)),
    "resolution": (dict, type(None)),
}


def _is_prediction(record: Any) -> bool:
    """Return whether ``record`` has every prediction field at its top-level type, and exactly one of a trade or a reason.

    :param record: the candidate record.
    :return: whether it passes the check.
    """
    return (
        isinstance(record, dict)
        and PREDICTION_FIELD_TYPES.keys() <= record.keys()
        and all(
            isinstance(record[key], types)
            for key, types in PREDICTION_FIELD_TYPES.items()
        )
        and (record["trade"] is None) != (record["reason"] is None)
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


def record_paper_prediction(store_path: Path, record: PaperPrediction) -> None:
    """Append one prediction, with or without a trade, to the store.

    :param store_path: directory containing the store.
    :param record: the prediction record.
    """
    store = read_paper_store(store_path)
    store["predictions"].append(record)
    write_paper_store(store_path, store)


def record_paper_ranking(store_path: Path, record: PaperRanking) -> None:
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
    """Return the budget left and the largest fee charged so far, or ``None`` when the store is unreadable.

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
    try:
        left = budget - sum(trade["size"] + trade["fee"] for trade in trades)
        if reinvest:
            resolutions = [record["resolution"] for record in predictions]
            left += sum(
                resolution.get("payout", 0)
                for resolution in resolutions
                if resolution is not None
            )
        fee_bound = max((trade["fee"] for trade in trades), default=0)
    except MALFORMED_RECORD_ERRORS as e:
        logger.error(
            f"Could not read the paper trades store {store_path / PAPER_TRADES_FILE}: {e!r}"
        )
        return None
    logger.info(f"Paper budget left: {left}.")
    return PaperBudget(left, fee_bound)


def apply_resolutions(
    store: PaperStore, final_prices: Dict[str, List[float]], timestamp: int
) -> Tuple[int, List[str]]:
    """Fill in the resolution of every unresolved prediction on a resolved market.

    :param store: the store to update in place.
    :param final_prices: final outcome prices by market id.
    :param timestamp: the synced time of the cycle filling them in.
    :return: how many predictions were resolved, and the markets whose final prices miss a traded outcome.
    """
    resolved, unpriced = 0, []
    for record in store["predictions"]:
        if record.get("resolution") is not None:
            continue
        market_id = record["market"]["id"]
        prices = final_prices.get(market_id)
        if prices is None:
            continue
        resolution = PaperResolution(timestamp=timestamp, outcome_prices=prices)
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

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

"""Paper trading: the store of trades recorded instead of sent, and the budget left."""

from logging import Logger
from pathlib import Path
from typing import Any, Callable, Dict, List, NamedTuple, Optional, TypedDict

from packages.valory.skills.agent_performance_summary_abci.models import (
    is_plain_int,
    read_json_list,
    write_json_atomically,
)

PAPER_TRADES_FILE = "paper_trades.json"


class PaperTrade(TypedDict):
    """One paper trade, as stored. Amounts are in pUSD base units."""

    market_id: str
    condition_id: str
    token_id: str
    outcome_index: int
    side: str
    size: int
    fee: int
    price: float
    best_ask: Optional[float]
    mech_tool: Optional[str]
    p_yes: float
    confidence: float
    timestamp: int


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
    "market_id": lambda value: isinstance(value, str),
    "condition_id": lambda value: isinstance(value, str),
    "token_id": lambda value: isinstance(value, str),
    "outcome_index": is_plain_int,
    "side": lambda value: isinstance(value, str),
    "size": _is_amount,
    "fee": _is_amount,
    "price": _is_number,
    "best_ask": lambda value: value is None or _is_number(value),
    "mech_tool": lambda value: value is None or isinstance(value, str),
    "p_yes": _is_number,
    "confidence": _is_number,
    "timestamp": is_plain_int,
}


def _is_paper_trade(entry: Any) -> bool:
    """Return whether a stored entry holds every ``PaperTrade`` field with its type.

    :param entry: one item of the stored list.
    :return: whether it is a well-typed paper trade.
    """
    return isinstance(entry, dict) and all(
        key in entry and check(entry[key])
        for key, check in PAPER_TRADE_FIELD_CHECKS.items()
    )


def read_paper_trades(store_path: Path) -> List[PaperTrade]:
    """Return the stored paper trades; empty when the store does not exist yet.

    :param store_path: directory containing the store.
    :return: the stored trades.
    :raises ValueError: if the store is malformed, so it is never overwritten or read as unspent.
    """
    file_path = store_path / PAPER_TRADES_FILE
    trades = read_json_list(file_path)
    if not all(map(_is_paper_trade, trades)):
        raise ValueError(f"Paper trades store {file_path} is malformed.")
    return trades


def read_paper_trades_text(store_path: Path) -> str:
    """Return the store's content as stored; ``[]`` when it does not exist yet.

    :param store_path: directory containing the store.
    :return: the store's JSON text.
    """
    try:
        return (store_path / PAPER_TRADES_FILE).read_text()
    except FileNotFoundError:
        return "[]"


def record_paper_trade(store_path: Path, trade: PaperTrade) -> None:
    """Append one paper trade to the store.

    :param store_path: directory containing the store.
    :param trade: the trade to append.
    """
    trades = read_paper_trades(store_path)
    trades.append(trade)
    write_json_atomically(store_path / PAPER_TRADES_FILE, trades)


def paper_budget_left(store_path: Path, budget: int) -> int:
    """Return the paper budget not yet spent on stored trades and their fees.

    :param store_path: directory containing the store.
    :param budget: the paper budget for the whole trial.
    :return: the budget minus every stored trade's size and fee.
    """
    spent = sum(trade["size"] + trade["fee"] for trade in read_paper_trades(store_path))
    return budget - spent


class PaperBudget(NamedTuple):
    """The paper budget as the stored trades leave it, in pUSD base units."""

    left: int
    fee_bound: int


def read_paper_budget(
    store_path: Path, budget: int, logger: Logger
) -> Optional[PaperBudget]:
    """Return the budget left and the largest fee paid, or ``None`` when unreadable.

    No trade pays a larger fee than one already stored, so the largest fee
    bounds the fee of the next smallest trade.

    :param store_path: directory containing the store.
    :param budget: the paper budget for the whole trial.
    :param logger: where to report an unreadable store.
    :return: the budget left and the fee bound.
    """
    try:
        trades = read_paper_trades(store_path)
    except (OSError, ValueError) as e:
        logger.error(f"Could not read the paper trades store: {e}")
        return None
    left = budget - sum(trade["size"] + trade["fee"] for trade in trades)
    logger.info(f"Paper budget left: {left}.")
    return PaperBudget(left, max((trade["fee"] for trade in trades), default=0))


def read_paper_budget_left(
    store_path: Path, budget: int, logger: Logger
) -> Optional[int]:
    """Return the paper budget left, or ``None`` when the store cannot be read.

    :param store_path: directory containing the store.
    :param budget: the paper budget for the whole trial.
    :param logger: where to report an unreadable store.
    :return: the budget left, in pUSD base units.
    """
    paper_budget = read_paper_budget(store_path, budget, logger)
    return None if paper_budget is None else paper_budget.left

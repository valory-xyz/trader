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
from typing import Any, List, Optional, TypedDict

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
    period_count: int


def is_paper_trading(params: Any) -> bool:
    """Return whether paper mode is on; a flag that is not exactly ``True`` reads as off.

    :param params: the skill's params.
    :return: whether orders are recorded to the paper store instead of sent.
    """
    return getattr(params, "paper_trading", False) is True


def _is_paper_trade(entry: Any) -> bool:
    """Return whether a stored entry is a complete paper trade with chargeable amounts.

    :param entry: one item of the stored list.
    :return: whether it holds every field, with non-negative int ``size`` and ``fee``.
    """
    return (
        isinstance(entry, dict)
        and PaperTrade.__annotations__.keys() <= entry.keys()
        and all(is_plain_int(entry[key]) and entry[key] >= 0 for key in ("size", "fee"))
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


def is_paper_trade_recorded(
    store_path: Path, period_count: int, market_id: str, token_id: str
) -> bool:
    """Return whether this period already recorded a trade on this market and outcome.

    :param store_path: directory containing the store.
    :param period_count: the period the placement belongs to.
    :param market_id: the market traded.
    :param token_id: the outcome token traded.
    :return: whether a re-entered placement round would record the trade twice.
    """
    return any(
        (trade["period_count"], trade["market_id"], trade["token_id"])
        == (period_count, market_id, token_id)
        for trade in read_paper_trades(store_path)
    )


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


def read_paper_budget_left(store_path: Path, budget: int, logger: Logger) -> int:
    """Return the paper budget left, or 0 when the store cannot be read.

    :param store_path: directory containing the store.
    :param budget: the paper budget for the whole trial.
    :param logger: where to report an unreadable store.
    :return: the budget left, in pUSD base units.
    """
    try:
        left = paper_budget_left(store_path, budget)
    except (OSError, ValueError) as e:
        logger.error(f"Could not read the paper trades store: {e}. No budget left.")
        return 0
    logger.info(f"Paper budget left: {left}.")
    return left

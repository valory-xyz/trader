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

import json
from pathlib import Path
from typing import Any, List, Optional, TypedDict

from packages.valory.skills.agent_performance_summary_abci.models import (
    is_plain_int,
    write_json_atomically,
)

PAPER_TRADES_FILE = "paper_trades.json"


class PaperTrade(TypedDict):
    """One paper trade, as stored. Amounts are in pUSD base units."""

    market_id: str
    condition_id: Optional[str]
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


def _is_chargeable(entry: Any) -> bool:
    """Return whether a stored entry carries the amounts the budget is charged.

    :param entry: one item of the stored list.
    :return: whether its ``size`` and ``fee`` are non-negative plain ints.
    """
    return isinstance(entry, dict) and all(
        is_plain_int(entry.get(key)) and entry[key] >= 0 for key in ("size", "fee")
    )


def read_paper_trades(store_path: Path) -> List[PaperTrade]:
    """Return the stored paper trades.

    An unusable store raises rather than reading as empty, so that nobody
    overwrites the trades already in it or reads the budget as unspent.

    :param store_path: directory containing the store.
    :return: the stored trades; empty when the store does not exist yet.
    :raises ValueError: if the store is not a JSON list of chargeable trades.
    """
    file_path = store_path / PAPER_TRADES_FILE
    try:
        with open(file_path, "r") as f:
            trades = json.load(f)
    except FileNotFoundError:
        return []
    if not isinstance(trades, list) or not all(map(_is_chargeable, trades)):
        raise ValueError(f"Paper trades store {file_path} is malformed.")
    return trades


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

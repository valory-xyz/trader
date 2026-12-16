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

"""Paper trading: resolve stored predictions from the markets' Gamma state."""

import json
import random
from logging import Logger
from pathlib import Path
from typing import Any, Callable, Dict, Generator, List, Optional

from packages.valory.connections.polymarket_client.request_types import RequestType
from packages.valory.skills.agent_performance_summary_abci.paper_trades import (
    MALFORMED_RECORD_ERRORS,
    PAPER_TRADES_FILE,
    apply_resolutions,
    read_paper_store,
    write_paper_store,
)

# A resolved market's final outcome prices: a win, a loss or a 50-50 split.
FINAL_PRICES = (0.0, 0.5, 1.0)
# Market lookups per pass; the rest wait for later cycles.
MAX_MARKET_LOOKUPS = 5

PolymarketSender = Callable[[Dict[str, Any]], Generator[None, None, Any]]


def final_outcome_prices(market: Dict[str, Any]) -> Optional[List[float]]:
    """Return a Gamma market's final outcome prices, or ``None`` while it is unresolved.

    :param market: the market as Gamma returns it.
    :return: one final price per outcome, each 0, 0.5 or 1, adding up to 1.
    :raises ValueError: if a closed market's ``outcomePrices`` cannot be read.
    """
    if market.get("closed") is not True:
        return None
    raw = market.get("outcomePrices")
    try:
        prices = [float(price) for price in json.loads(raw)]  # type: ignore[arg-type]
    except (TypeError, ValueError) as e:
        raise ValueError(f"unreadable outcomePrices {raw!r}") from e
    if any(price not in FINAL_PRICES for price in prices) or sum(prices) != 1:
        return None
    return prices


def resolve_paper_predictions(
    store_path: Path, send: PolymarketSender, timestamp: int, logger: Logger
) -> Generator[None, None, bool]:
    """Fill in the resolutions of stored predictions whose markets have resolved.

    :param store_path: directory containing the store.
    :param send: sends one request to the Polymarket connection and returns its answer.
    :param timestamp: the synced time of this cycle, stored with each resolution.
    :param logger: where to report a failed lookup or write, or a malformed prediction.
    :return: whether the store could be read.
    :yield: framework yields around the Gamma requests.
    """
    try:
        store = read_paper_store(store_path)
    except (OSError, ValueError):
        return False
    try:
        unresolved = {
            record["market"]["id"]: record["market"].get("slug")
            for record in store["predictions"]
            if record.get("resolution") is None
        }
    except MALFORMED_RECORD_ERRORS as e:
        logger.error(
            f"Paper resolutions: could not read {store_path / PAPER_TRADES_FILE}: {e!r}"
        )
        return False
    if not unresolved:
        return True
    closed = yield from send(
        {
            "request_type": RequestType.CHECK_CLOSED_MARKETS.value,
            "params": {"market_ids": list(unresolved)},
        }
    )
    if not isinstance(closed, dict) or closed.get("error"):
        logger.warning(f"Paper resolutions: closed-market check failed: {closed}")
        return True
    closed_ids = [id_ for id_ in closed.get("closed_ids") or [] if id_ in unresolved]
    # A sample, not the first few: markets closed but not yet final must not starve the rest.
    lookups = random.sample(  # nosec B311 - spreads lookups, not security
        closed_ids, min(len(closed_ids), MAX_MARKET_LOOKUPS)
    )
    final_prices: Dict[str, List[float]] = {}
    for market_id in lookups:
        slug = unresolved[market_id]
        if not slug:
            logger.warning(f"Paper resolutions: market {market_id} has no slug.")
            continue
        market = yield from send(
            {"request_type": RequestType.FETCH_MARKET.value, "params": {"slug": slug}}
        )
        if not isinstance(market, dict) or market.get("error"):
            logger.warning(
                f"Paper resolutions: lookup of market {market_id} ({slug}) failed: {market}"
            )
            continue
        try:
            prices = final_outcome_prices(market)
        except ValueError as e:
            logger.warning(
                f"Paper resolutions: closed market {market_id} ({slug}) has {e}."
            )
            continue
        if prices is None:
            logger.info(
                f"Paper resolutions: closed market {market_id} ({slug}) has no final prices yet."
            )
            continue
        final_prices[market_id] = prices
    try:
        resolved, unpriced = apply_resolutions(store, final_prices, timestamp)
    except MALFORMED_RECORD_ERRORS as e:
        logger.error(
            f"Paper resolutions: could not read {store_path / PAPER_TRADES_FILE}: {e!r}"
        )
        return False
    for market_id in unpriced:
        logger.warning(
            f"Paper resolutions: market {market_id}'s final prices miss the traded outcome."
        )
    if not resolved:
        return True
    try:
        write_paper_store(store_path, store)
    except OSError as e:
        logger.error(f"Paper resolutions: could not write the store: {e}")
    return True

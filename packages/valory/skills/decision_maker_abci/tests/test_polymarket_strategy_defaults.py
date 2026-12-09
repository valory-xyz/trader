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

"""The Polystrat service's default strategy kwargs bound the edge kelly accepts."""

from typing import Any, Dict

import pytest
import yaml

from packages.valory.customs.kelly_criterion.kelly_criterion import run
from packages.valory.skills.decision_maker_abci.tests.service_config import (
    parse_env_dict,
    repo_root,
)


SERVICE_YAML = repo_root() / "packages/valory/services/polymarket_trader/service.yaml"

BEST_ASK_YES = 0.55


def _default_strategies_kwargs() -> Dict[str, Any]:
    """Return the ``STRATEGIES_KWARGS`` default the Polystrat service ships."""
    for document in yaml.safe_load_all(SERVICE_YAML.read_text()):
        if document.get("public_id", "").startswith("valory/trader_abci:"):
            value = document["models"]["params"]["args"]["strategies_kwargs"]
            kwargs = parse_env_dict(value)
            assert kwargs is not None, f"Unparseable strategies_kwargs: {value}"
            return kwargs
    raise AssertionError("No trader_abci override in polymarket_trader/service.yaml")


def _clob_market(p_yes: float) -> Dict[str, Any]:
    """Return a Polymarket market whose YES best ask is ``BEST_ASK_YES``."""
    return {
        "bankroll": 10_000_000,
        "p_yes": p_yes,
        "market_type": "clob",
        "price_yes": BEST_ASK_YES,
        "price_no": 1 - BEST_ASK_YES,
        "token_decimals": 6,  # nosec B105 - USDC decimal places, not a password
        "orderbook_asks_yes": [
            {"price": str(BEST_ASK_YES), "size": "100"},
            {"price": "0.57", "size": "100"},
        ],
        "orderbook_asks_no": [{"price": "0.45", "size": "100"}],
    }


def test_default_edge_band_is_valid() -> None:
    """The default band is [min_edge, 0.15] and not inverted, so kelly can trade."""
    kwargs = _default_strategies_kwargs()
    assert kwargs["min_edge"] <= kwargs["max_edge"] == 0.15


@pytest.mark.parametrize(
    "p_yes, placed",
    [
        (0.69, True),  # edge 0.14 over the best ask
        (0.71, False),  # edge 0.16
        (0.75, False),  # edge 0.20
    ],
)
def test_default_max_edge_caps_clob_buys(p_yes: float, placed: bool) -> None:
    """Under the default kwargs kelly buys a CLOB side only up to an edge of 0.15."""
    kwargs = _default_strategies_kwargs()
    # The bet bounds the decision maker passes alongside the service kwargs.
    bounds = {
        "min_bet": kwargs["absolute_min_bet_size"],
        "max_bet": kwargs["default_max_bet_size"],
    }
    result = run(**{**kwargs, **bounds, **_clob_market(p_yes)})
    assert (result["bet_amount"] > 0) is placed, result

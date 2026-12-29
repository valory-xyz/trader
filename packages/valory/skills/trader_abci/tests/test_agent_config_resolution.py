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

"""Regression tests for the agent-level ``aea-config.yaml`` env-var wiring.

These guard against the class of bug introduced by renaming anonymous
``${type:default}`` placeholders to named ``${NAME:type:default}`` ones.
open-aea only applies the auto-derived component-path env var (e.g.
``SKILL_..._ARGS_URL``) for *anonymous* placeholders; a *named* placeholder
resolves solely against a bare env var of that exact name and otherwise
silently falls back to its default. When the chosen name does not match what
the runtime actually exports, the agent boots with the wrong (typically
Omen/gnosis-flavored or ``0x``) default.

The agent-runner path resolves ``aea-config.yaml`` (not ``service.yaml``), so
these mismatches only surface there. We resolve the real ``aea-config.yaml``
with open-aea's own resolver against a representative per-chain environment
and assert the result is internally consistent for both deployment flavors.
"""

import io
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

import pytest
from aea.helpers.env_vars import (
    ENV_VARIABLE_RE,
    apply_env_variables,
    apply_env_variables_on_agent_config,
)
from aea.helpers.yaml_utils import yaml_load_all

from packages.valory.skills.funds_manager.models import NATIVE_ADDRESSES, Params

# packages/valory/skills/trader_abci/tests/ -> packages/valory/
_VALORY_DIR = Path(__file__).resolve().parents[3]
AEA_CONFIG_PATH = _VALORY_DIR / "agents" / "trader" / "aea-config.yaml"
SERVICES_DIR = _VALORY_DIR / "services"

# Must outlast Pearl's middleware chat deadline, so a slow reply is not a 408.
HTTP_SERVER_TIMEOUT = 65.0

# The path-derived env var the middleware exports for the (anonymous) mechs
# marketplace subgraph url; open-aea derives this name from the config path.
MECHS_SUBGRAPH_PATH_KEY = "SKILL_TRADER_ABCI_MODELS_MECHS_SUBGRAPH_ARGS_URL"
QUERY_DIALECT_PATH_KEY = "SKILL_TRADER_ABCI_MODELS_MECHS_SUBGRAPH_ARGS_QUERY_DIALECT"

POLYGON_SQUID = "https://subgraph.autonolas.tech/squid/marketplace-polygon/graphql"
GNOSIS_SUBGRAPH = "https://api.subgraph.autonolas.tech/api/proxy/marketplace-gnosis"

SAFE = "0x318bF3775A8DE43ac803cfeDE45F62e256e3a7EC"

# A minimal, valid per-chain fund requirement (chain key is added per test).
_FUND_REQUIREMENT = {
    "agent": {
        "0x0000000000000000000000000000000000000000": {
            "topup": 100000000000000000,
            "threshold": 50000000000000000,
        }
    },
    "safe": {
        "0x0000000000000000000000000000000000000000": {
            "topup": 5000000000000000000,
            "threshold": 2500000000000000000,
        }
    },
}


def _resolve(env: Dict[str, str]) -> List[Dict[str, Any]]:
    """Resolve the real aea-config.yaml against ``env`` with open-aea's resolver.

    :param env: the environment variables to apply during resolution.
    :return: the agent config documents with env vars substituted.
    """
    docs = list(yaml_load_all(io.StringIO(AEA_CONFIG_PATH.read_text(encoding="utf-8"))))
    return apply_env_variables_on_agent_config(docs, env)


def _override(docs: List[Dict[str, Any]], component: str) -> Dict[str, Any]:
    """Return the resolved override doc whose public id contains ``component``.

    :param docs: the resolved agent config documents.
    :param component: substring to match against each override's public id.
    :return: the matching resolved override document.
    :raises AssertionError: if no override matches ``component``.
    """
    for doc in docs:
        if component in str(doc.get("public_id", "")):
            return doc
    raise AssertionError(f"override for {component!r} not found in aea-config.yaml")


def _resolve_service(service: str, env: Dict[str, str]) -> List[Dict[str, Any]]:
    """Resolve a service's component overrides against ``env``.

    :param service: the service package name.
    :param env: the environment variables to apply during resolution.
    :return: the service's override documents with env vars substituted.
    """
    path = SERVICES_DIR / service / "service.yaml"
    overrides = list(yaml_load_all(io.StringIO(path.read_text(encoding="utf-8"))))[1:]
    return apply_env_variables(overrides, env)


def _mech_source(docs: List[Dict[str, Any]]) -> Tuple[str, str]:
    """Return the address and query dialect the mech list is read with.

    :param docs: the resolved override documents of a service or the agent.
    :return: the ``mechs_subgraph`` url and query dialect.
    """
    args = _override(docs, "trader_abci")["models"]["mechs_subgraph"]["args"]
    return args["url"], args["query_dialect"]


@pytest.mark.parametrize(
    "chain, rpc_var, rpc_url, marketplace_url, query_dialect",
    [
        (
            "polygon",
            "POLYGON_LEDGER_RPC",
            "https://polygon.example/rpc",
            POLYGON_SQUID,
            "squid",
        ),
        (
            "gnosis",
            "GNOSIS_LEDGER_RPC",
            "https://gnosis.example/rpc",
            GNOSIS_SUBGRAPH,
            "graph",
        ),
    ],
)
def test_agent_config_resolves_consistently_per_chain(
    chain: str, rpc_var: str, rpc_url: str, marketplace_url: str, query_dialect: str
) -> None:
    """The resolved agent config is chain-consistent for both flavors.

    Reproduces the failure modes fixed for the polymarket Safe,
    ``funds_manager.rpc_urls`` and the mechs marketplace subgraph: each must
    resolve to the active chain rather than a stale gnosis/``0x`` default.

    :param chain: the active deployment chain (e.g. ``polygon``/``gnosis``).
    :param rpc_var: the bare env var name carrying that chain's ledger RPC.
    :param rpc_url: the RPC url injected via ``rpc_var`` for the run.
    :param marketplace_url: the chain's marketplace source.
    :param query_dialect: the query syntax that source accepts.
    """
    env = {
        "SAFE_CONTRACT_ADDRESSES": json.dumps({chain: SAFE}),
        rpc_var: rpc_url,
        MECHS_SUBGRAPH_PATH_KEY: marketplace_url,
        QUERY_DIALECT_PATH_KEY: query_dialect,
    }
    docs = _resolve(env)

    # funds_manager: rpc_urls / safe must cover the active chain with real values.
    fm_args = _override(docs, "funds_manager")["models"]["params"]["args"]
    assert fm_args["rpc_urls"].get(chain) == rpc_url
    assert fm_args["safe_contract_addresses"].get(chain) == SAFE

    # The exact invariant that crashed the agent runner: fund_requirements'
    # chains must be a subset of rpc_urls and safe_contract_addresses. Drive
    # the real validation (Params.__init__ -> _validate_chain_keys).
    Params(
        name="params",
        skill_context=mock.MagicMock(skill_id="valory/funds_manager:0.1.0"),
        fund_requirements={chain: _FUND_REQUIREMENT},
        rpc_urls=fm_args["rpc_urls"],
        safe_contract_addresses=fm_args["safe_contract_addresses"],
    )

    # polymarket_client Safe must resolve to the provided address, never "0x".
    pm_safe = _override(docs, "polymarket_client")["config"]["safe_contract_addresses"]
    assert pm_safe.get(chain) == SAFE

    # mechs marketplace subgraph must follow the active chain (anonymous
    # placeholder -> path-key), not the gnosis default baked into the yaml.
    assert _mech_source(docs) == (marketplace_url, query_dialect)


def test_polystrat_mech_list_reads_the_squid() -> None:
    """Polystrat's defaults name the Polygon squid and the syntax it accepts."""
    docs = _resolve_service("polymarket_trader", {})
    assert _mech_source(docs) == (POLYGON_SQUID, "squid")


def test_omenstrat_mech_list_reads_the_gnosis_subgraph() -> None:
    """Omenstrat sets only the address, and takes the agent's ``graph`` default."""
    service = _override(_resolve_service("trader_pearl", {}), "trader_abci")
    args = service["models"]["mechs_subgraph"]["args"]
    assert args["url"] == GNOSIS_SUBGRAPH
    assert "query_dialect" not in args
    assert _mech_source(_resolve({})) == (GNOSIS_SUBGRAPH, "graph")


def test_polystrat_mech_source_overrides() -> None:
    """A deployment can point Polystrat at a Graph source by setting both variables."""
    url = "https://graph.example/marketplace-polygon"
    service_env = {
        "POLYGON_MECH_SUBGRAPH_URL": url,
        "POLYGON_MECH_SUBGRAPH_QUERY_DIALECT": "graph",
    }
    source = _mech_source(_resolve_service("polymarket_trader", service_env))
    assert source == (url, "graph")

    agent_env = {MECHS_SUBGRAPH_PATH_KEY: url, QUERY_DIALECT_PATH_KEY: "graph"}
    assert _mech_source(_resolve(agent_env)) == (url, "graph")


SKILL_YAML_PATH = _VALORY_DIR / "skills" / "trader_abci" / "skill.yaml"

# Only these model args are exempt from open-aea's arg-path truncation.
_EXEMPT_ARGS = frozenset({"setup", "genesis_config"})


def _nested_model_arg_placeholders() -> List[Tuple[str, str]]:
    """Find placeholders nested below ``models.<model>.args.<arg>`` in the agent config.

    :return: ``(dotted path, placeholder)`` for every such leaf across all overrides.
    """
    docs = list(yaml_load_all(io.StringIO(AEA_CONFIG_PATH.read_text(encoding="utf-8"))))
    found: List[Tuple[str, str]] = []

    def walk(node: Any, path: List[str]) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                walk(value, [*path, str(key)])
        elif isinstance(node, list):
            for i, value in enumerate(node):
                walk(value, [*path, str(i)])
        elif isinstance(node, str) and ENV_VARIABLE_RE.match(node):
            # models / <model> / args / <arg> / ...something deeper
            if (
                len(path) > 4
                and path[0] == "models"
                and path[2] == "args"
                and path[3] not in _EXEMPT_ARGS
            ):
                found.append((".".join(path), node))

    for doc in docs:
        walk({"models": doc.get("models", {})}, [])
    return found


def test_no_anonymous_placeholder_nested_under_a_model_arg() -> None:
    """A nested leaf must never use an anonymous ``${type:default}`` placeholder.

    open-aea collapses a dict-valued model arg into one env var whenever any key
    is not a bash identifier, and ``restrict_model_args`` truncates a nested
    leaf's path to that same name. An anonymous leaf falls back to that name and
    resolves to the whole parent dict as a string -- which is how every squid
    query started returning HTTP 400. A named placeholder never consults the
    fallback, and a plain literal is never substituted at all.
    """
    anonymous = [
        (path, placeholder)
        for path, placeholder in _nested_model_arg_placeholders()
        if ENV_VARIABLE_RE.match(placeholder).groups()[1] is None  # type: ignore[union-attr]
    ]
    assert not anonymous, f"anonymous nested placeholders found: {anonymous}"


def test_skill_declares_content_type_as_a_plain_literal() -> None:
    """The skill's own ``Content-Type`` defaults must stay unsubstitutable literals.

    The agent config deliberately does not override ``headers``, so these are the
    values the running agent actually sends.
    """
    docs = list(yaml_load_all(io.StringIO(SKILL_YAML_PATH.read_text(encoding="utf-8"))))
    declared = {
        model: cfg["args"]["headers"].get("Content-Type")
        for model, cfg in docs[0].get("models", {}).items()
        if isinstance(cfg.get("args"), dict) and cfg["args"].get("headers")
    }

    assert declared, "trader_abci declares no Content-Type headers"
    for model, value in declared.items():
        assert value == "application/json", f"{model} -> {value!r}"


def test_agent_config_does_not_override_headers() -> None:
    """No ``headers`` override should reappear in the agent config.

    Re-adding one buys nothing -- it can only restate the skill default -- while
    re-arming the collapsed-env-var trap the tests above guard against.
    """
    docs = list(yaml_load_all(io.StringIO(AEA_CONFIG_PATH.read_text(encoding="utf-8"))))
    overriding = [
        f"{doc.get('public_id')}:{model}"
        for doc in docs
        for model, cfg in doc.get("models", {}).items()
        if isinstance(cfg.get("args"), dict) and "headers" in cfg["args"]
    ]
    assert not overriding, f"headers override reintroduced for: {overriding}"


@pytest.mark.parametrize(
    "component, key, env_var, default",
    [
        (
            "trader_abci",
            "polymarket_exchange_v3_address",
            "POLYMARKET_EXCHANGE_V3",
            "0xe3333700cA9d93003F00f0F71f8515005F6c00Aa",
        ),
        (
            "trader_abci",
            "polymarket_position_manager_address",
            "POLYMARKET_POSITION_MANAGER",
            "0x006F54F7f9A22e0000CC2AB60031000000ae9fEF",
        ),
        (
            "trader_abci",
            "polymarket_router_address",
            "POLYMARKET_ROUTER",
            "0x12121212006e4CD160D18e3f00711DA5c3372600",
        ),
        (
            "polymarket_client",
            "position_manager_address",
            "POLYMARKET_POSITION_MANAGER",
            "0x006F54F7f9A22e0000CC2AB60031000000ae9fEF",
        ),
        (
            "polymarket_client",
            "router_address",
            "POLYMARKET_ROUTER",
            "0x12121212006e4CD160D18e3f00711DA5c3372600",
        ),
    ],
)
def test_v2_address_params_resolve(
    component: str, key: str, env_var: str, default: str
) -> None:
    """Each Protocol V2 address resolves to the documented default or its env var.

    Addresses from https://docs.polymarket.com/resources/contracts.

    :param component: the component whose override holds the address.
    :param key: the address arg name.
    :param env_var: the env var that overrides it.
    :param default: the documented Polygon address.
    """
    override = "0x00000000000000000000000000000000000000A1"
    for env, expected in (({}, default), ({env_var: override}, override)):
        doc = _override(_resolve(env), component)
        args = doc.get("config") or doc["models"]["params"]["args"]
        assert args.get(key) == expected


def test_agent_config_http_server_timeout_default() -> None:
    """The agent-level http_server timeout defaults to HTTP_SERVER_TIMEOUT."""
    assert _override(_resolve({}), "http_server")["config"]["timeout"] == (
        HTTP_SERVER_TIMEOUT
    )


@pytest.mark.parametrize("service", ["trader_pearl", "polymarket_trader"])
def test_service_http_server_timeout(service: str) -> None:
    """Each Pearl service defaults to the chat deadline and keeps its env override.

    :param service: the service package name.
    """
    for env, expected in (
        ({}, HTTP_SERVER_TIMEOUT),
        ({"HTTP_SERVER_TIMEOUT": "90.5"}, 90.5),
    ):
        doc = _override(_resolve_service(service, env), "http_server")
        assert doc["config"]["timeout"] == expected


@pytest.mark.parametrize(
    "env, paper_trading, paper_budget, paper_reinvest",
    [
        ({}, False, 0, False),
        (
            {
                "PAPER_TRADING": "true",
                "PAPER_BUDGET": "5000000",
                "PAPER_REINVEST": "true",
            },
            True,
            5_000_000,
            True,
        ),
        ({"PAPER_TRADING": "true", "PAPER_BUDGET": "5000000"}, True, 5_000_000, False),
        ({"PAPER_REINVEST": "true"}, False, 0, True),
    ],
)
def test_polymarket_paper_settings_resolve(
    env: Dict[str, str], paper_trading: bool, paper_budget: int, paper_reinvest: bool
) -> None:
    """Polystrat reads PAPER_TRADING, PAPER_BUDGET and PAPER_REINVEST from the env, off by default.

    :param env: the environment variables to apply.
    :param paper_trading: the expected flag.
    :param paper_budget: the expected budget.
    :param paper_reinvest: the expected reinvest flag.
    """
    for docs in (_resolve_service("polymarket_trader", env), _resolve(env)):
        args = _override(docs, "trader_abci")["models"]["params"]["args"]
        assert args["paper_trading"] is paper_trading
        assert args["paper_budget"] == paper_budget
        assert args["paper_reinvest"] is paper_reinvest


@pytest.mark.parametrize("service", ["polymarket_trader", "trader_pearl"])
@pytest.mark.parametrize(
    "env, agent_release_version",
    [
        ({}, None),
        ({"AGENT_RELEASE_VERSION": ""}, ""),
        ({"AGENT_RELEASE_VERSION": "v0.43.1"}, "v0.43.1"),
        ({"AGENT_RELEASE_VERSION": "v0.44.0-rc1"}, "v0.44.0-rc1"),
    ],
)
def test_agent_release_version_resolves_from_the_release_env(
    service: str, env: Dict[str, str], agent_release_version: Optional[str]
) -> None:
    """Both services and the agent config read AGENT_RELEASE_VERSION, null by default.

    :param service: the service package name.
    :param env: the environment variables to apply.
    :param agent_release_version: the expected resolved version.
    """
    for docs in (_resolve_service(service, env), _resolve(env)):
        args = _override(docs, "trader_abci")["models"]["params"]["args"]
        assert args["agent_release_version"] == agent_release_version


@pytest.mark.parametrize("skill", ["decision_maker_abci", "trader_abci"])
def test_skill_agent_release_version_default_is_null(skill: str) -> None:
    """A skill loaded without the agent override has no version to send.

    :param skill: the skill package name.
    """
    path = _VALORY_DIR / "skills" / skill / "skill.yaml"
    config, *_ = yaml_load_all(io.StringIO(path.read_text(encoding="utf-8")))
    assert config["models"]["params"]["args"]["agent_release_version"] is None


def _strategies_kwargs(service: str) -> Dict[str, Any]:
    """Return a service's default ``strategies_kwargs``.

    :param service: the service package name.
    :return: the resolved default strategy kwargs.
    """
    args = _override(_resolve_service(service, {}), "trader_abci")["models"]["params"][
        "args"
    ]
    return args["strategies_kwargs"]


@pytest.mark.parametrize("service", ["trader_pearl", "polymarket_trader"])
def test_service_min_oracle_prob_default(service: str) -> None:
    """Each Pearl service rejects a side its own forecast rates below 0.5.

    :param service: the service package name.
    """
    assert _strategies_kwargs(service)["min_oracle_prob"] == 0.5


def test_polymarket_default_edge_band() -> None:
    """The Polystrat default band is [min_edge, 0.20] and not inverted, so kelly trades."""
    kwargs = _strategies_kwargs("polymarket_trader")
    assert kwargs["min_edge"] <= kwargs["max_edge"] == 0.20


BEST_ASK_YES = 0.55


@pytest.mark.parametrize(
    "edge, placed",
    [(0.19, True), (0.21, False), (0.25, False)],
)
def test_polymarket_default_max_edge_caps_clob_buys(edge: float, placed: bool) -> None:
    """Under the Polystrat defaults kelly buys a CLOB side only up to an edge of 0.20.

    :param edge: the forecast's edge over the YES best ask.
    :param placed: whether a bet is expected.
    """
    kwargs = _strategies_kwargs("polymarket_trader")
    market = {
        "bankroll": 10_000_000,
        "p_yes": BEST_ASK_YES + edge,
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
    # Not top-level: the agent imports skill tests on load and has no customs.
    # pylint: disable-next=import-outside-toplevel
    from packages.valory.customs.kelly_criterion.kelly_criterion import run as kelly_run

    # The decision maker always adds min_bet from absolute_min_bet_size.
    result = kelly_run(**kwargs, **market, min_bet=kwargs["absolute_min_bet_size"])
    assert (result["bet_amount"] > 0) is placed, result


@pytest.mark.parametrize(
    "service, chain, expected",
    [
        # Polygon: covers a ~1.06M-gas redeem up to 1,509 gwei.
        ("polymarket_trader", "polygon", 1_600_000_000_000_000_000),
        ("trader_pearl", "gnosis", 10_000_000_000_000_000),
    ],
)
def test_service_agent_balance_threshold_default(
    service: str, chain: str, expected: int
) -> None:
    """Each service's Agent Signer floor stays below its Agent Signer top-up threshold.

    Under the floor no Agent Safe top-up is built and every transaction waits;
    between the floor and the threshold the Agent Safe tops the Agent Signer up.

    :param service: the service package name.
    :param chain: the service's chain key in ``fund_requirements``.
    :param expected: the default floor, in wei.
    """
    docs = _resolve_service(service, {})
    floor = _override(docs, "trader_abci")["models"]["params"]["args"][
        "agent_balance_threshold"
    ]
    fund_requirements = _override(docs, "funds_manager")["models"]["params"]["args"][
        "fund_requirements"
    ]
    assert floor == expected
    assert floor < fund_requirements[chain]["agent"][NATIVE_ADDRESSES[0]]["threshold"]

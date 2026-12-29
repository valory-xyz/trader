#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ------------------------------------------------------------------------------
#
#   Copyright 2025-2026 Valory AG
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

"""Genai connection."""

import contextlib
import dataclasses
import json
import math
import time
import traceback
from datetime import datetime, timedelta, timezone
from enum import Enum
from functools import cached_property
from itertools import product
from typing import (
    Any,
    Callable,
    Dict,
    List,
    NamedTuple,
    Optional,
    Tuple,
    TypedDict,
    cast,
)

import requests
from aea.configurations.base import PublicId
from aea.connections.base import BaseSyncConnection
from aea.mail.base import Envelope
from aea.protocols.base import Address, Message
from aea.protocols.dialogue.base import Dialogue
from eth_abi import decode, encode
from eth_utils import keccak, to_checksum_address
from py_builder_relayer_client.client import RelayClient
from py_builder_relayer_client.models import OperationType, SafeTransaction
from py_clob_client_v2 import BuilderConfig, ClobClient, MarketOrderArgs, OrderType
from py_clob_client_v2.exceptions import PolyApiException
from py_clob_client_v2.order_builder.constants import BUY
from py_clob_client_v2.order_utils.model.order_data_v2 import Side, SignedOrderV2
from py_clob_client_v2.order_utils.model.signature_type_v2 import SignatureTypeV2
from web3 import Web3
from web3.middleware.proof_of_authority import ExtraDataToPOAMiddleware

from packages.valory.connections.polymarket_client.relayer_proxy import (
    DW_FACTORY,
    RelayerProxyClient,
    RelayerProxyError,
    TX_TERMINAL_FAIL,
    TX_TERMINAL_OK,
    is_definite_rejection,
)
from packages.valory.connections.polymarket_client.request_types import (
    CLOB_UNREACHABLE,
    OUTCOME_UNKNOWN,
    RequestType,
)
from packages.valory.protocols.srr.dialogues import SrrDialogue
from packages.valory.protocols.srr.dialogues import SrrDialogues as BaseSrrDialogues
from packages.valory.protocols.srr.message import SrrMessage

PUBLIC_ID = PublicId.from_str("valory/polymarket_client:0.1.0")
DATA_API_BASE_URL = "https://data-api.polymarket.com"
DATA_API_POSITIONS_URL = f"{DATA_API_BASE_URL}/v2/positions"
DATA_API_TRADES_URL = f"{DATA_API_BASE_URL}/v2/trades"
# /v2/tokens: token id -> contract module
DATA_API_TOKENS_URL = f"{DATA_API_BASE_URL}/v2/tokens"
DATA_API_TOKENS_LIMIT = 50
# Protocol V2 position ID layout, from "Decode Polymarket Protocol V2 Position
# IDs" on https://docs.polymarket.com/resources/onchain-position-data:
# [moduleId 8 | baseHash 128 | arity 16 | reserved 64 | resolutionChain 16 |
#  conditionIndex 16 | outcomeIndex 8]. Module IDs: Binary, NegRisk, Combinatorial.
V2_MODULE_IDS = (1, 2, 3)
# The /v2/tokens `module` names of those modules, and of V1 tokens.
V2_MODULES = ("binary", "neg_risk", "combo")
V1_MODULE = "v1_ctf"
# ERC-1155 balanceOfBatch ids per eth_call.
BALANCE_BATCH_LIMIT = 500
DATA_API_PAGE_LIMIT = 100
# A paginated Data API read needing more pages than this is reported as failed.
DATA_API_MAX_PAGES = 200
# Data API v2 rows are snake_case; callers read the v1 camelCase field names.
POSITION_FIELDS_V2_TO_V1 = {
    "proxy_wallet": "proxyWallet",
    "token_id": "asset",  # nosec B105
    "condition_id": "conditionId",
    "current_size": "size",
    "avg_price": "avgPrice",
    "entry_cost_usdc": "initialValue",
    "entry_fees_usdc": "entryFeesUsdc",
    "current_value": "currentValue",
    "current_price": "curPrice",
    "percent_pnl": "percentPnl",
    "realized_pnl": "realizedPnl",
    "percent_realized_pnl": "percentRealizedPnl",
    "redeemable": "redeemable",
    "mergeable": "mergeable",
    "title": "title",
    "slug": "slug",
    "icon": "icon",
    "event_id": "eventId",
    "event_slug": "eventSlug",
    "outcome": "outcome",
    "outcome_index": "outcomeIndex",
    "opposite_outcome": "oppositeOutcome",
    "opposite_token_id": "oppositeAsset",  # nosec B105
    "end_date": "endDate",
    "negative_risk": "negativeRisk",
}
TRADE_FIELDS_V2_TO_V1 = {
    "proxy_wallet": "proxyWallet",
    "side": "side",
    "token_id": "asset",  # nosec B105
    "condition_id": "conditionId",
    "size": "size",
    "price": "price",
    "timestamp": "timestamp",
    "title": "title",
    "slug": "slug",
    "event_slug": "eventSlug",
    "outcome": "outcome",
    "outcome_index": "outcomeIndex",
    "transaction_hash": "transactionHash",
}
# Set on a Protocol V2 positions row: the holder's PositionManager balance.
V2_BALANCE_KEY = "positionManagerBalance"
# Position amounts and an order's ``size_matched`` are fixed-point, like pUSD.
CTF_DECIMAL_FACTOR = 10**6
ROUTER_REDEEM_TYPES = ["bytes31", "uint256", "uint256"]
ROUTER_REDEEM_SELECTOR = keccak(text=f"redeem({','.join(ROUTER_REDEEM_TYPES)})")[:4]


def is_unclaimable_v2(position: Dict[str, Any]) -> bool:
    """Tell whether a positions row is a settled V2 position with nothing to claim.

    :param position: a positions row, keyed by v1 names
    :return: whether the row is redeemable V2 with no value or no balance
    """
    return (
        V2_BALANCE_KEY in position
        and bool(position.get("redeemable"))
        and not (position.get("currentValue") and position[V2_BALANCE_KEY])
    )


def encode_router_redeem(position_id: int, amount: int) -> bytes:
    """Encode the Router claim of a Protocol V2 position.

    The position id is the bytes31 condition id followed by the outcome index byte.

    :param position_id: the V2 position id
    :param amount: the position amount to claim, in base units
    :return: the ``redeem(bytes31,uint256,uint256)`` calldata
    """
    args = [(position_id >> 8).to_bytes(31, "big"), position_id & 0xFF, amount]
    return ROUTER_REDEEM_SELECTOR + encode(ROUTER_REDEEM_TYPES, args)


# Gamma market `version`s the agent can trade: v1 by `clobTokenIds`, v2 by `positionIds`.
SUPPORTED_MARKET_VERSIONS = ("v1", "v2")
# Cached signed-order key: the `MarketOrderArgs` field the order was signed with.
ASSET_FIELD_KEY = "asset_field"
GAMMA_API_BASE_URL = "https://gamma-api.polymarket.com"
RELAYER_URL = "https://relayer-v2.polymarket.com/"
# Default wildcard predict-api proxy that fronts the CLOB v2 DepositWallet
# relayer (the deploy, exec-batch, deployed and transaction calls). Empirically
# verified endpoint; overridable via ``polymarket_relayer_proxy_url``.
DEFAULT_RELAYER_PROXY_URL = "https://mpp.valory.xyz"
# CLOB v2 order-signing scheme: POLY_1271 (smart-contract 1271 signatures)
# with the DepositWallet as funder, replacing the legacy POLY_GNOSIS_SAFE (2).
SIGNATURE_TYPE_POLY_1271 = 3
SIGNATURE_TYPE_POLY_GNOSIS_SAFE = 2
# The requests served by the CLOB client, which is built on first use when the
# CLOB was unreachable at start.
CLOB_REQUEST_TYPES = frozenset(
    {
        RequestType.PLACE_BET,
        RequestType.QUOTE_BUY,
        RequestType.SELL_POSITION,
        RequestType.GET_ORDER,
        RequestType.FETCH_ORDER_BOOK,
    }
)
PARENT_COLLECTION_ID = bytes.fromhex("00" * 32)
ZERO_ADDRESS = "0x" + "0" * 40
CHAIN_ID = 137  # Polygon
MAX_UINT256 = (
    115792089237316195423570985008687907853269984665640564039457584007913129639935
)
# Gamma tags Polymarket puts on markets ending within MARKETS_TIME_WINDOW_DAYS.
# The downstream cross-tag de-duplication keeps a keyword-valid copy first;
# list order picks only between valid copies, or when no copy is valid.
POLYMARKET_CATEGORY_TAGS: List[str] = [
    "politics",
    "weather",
    "finance",
    "business",
    "science",
    "tech",
    "pop-culture",
    "economy",
    "world",
]
MARKETS_LIMIT = 300
EVENTS_LIMIT = 200
MARKETS_TIME_WINDOW_DAYS = 7
# Gamma market ids per closed-market check call.
CLOSED_CHECK_CHUNK_SIZE = 100
API_REQUEST_TIMEOUT = 10
MAX_API_RETRIES = 3
RETRY_DELAY = 1  # base seconds for transient connection errors
RATE_LIMIT_RETRY_DELAY = 10  # base seconds for HTTP 429 (rate-limit) responses
MAX_RATE_LIMIT_SLEEP = 60  # upper bound on a single Retry-After-aware sleep
# Subgraph indexes markets created after this date; exclude older markets
MARKETS_MIN_CREATED_AT = "2025-12-15T19:20:11Z"
# The CLOB refuses a marketable order worth less than this, measured on the
# amount that actually reaches the book — i.e. after the taker-fee reserve has
# been held back. A buy funded with exactly the bet is therefore always short by
# the fee, which is why a bet sized at the $1 floor bounces with
# "invalid amount for a marketable BUY order ($0.98), min size: 1".
MIN_MARKETABLE_USD = 1.0
# Markers of the CLOB's rejection for an order it will not take at this size.
# All must appear, so an unrelated "invalid amount ..." rejection is not also
# treated as terminal.
BELOW_MINIMUM_MARKERS = ("invalid amount", "min size")
# The CLOB's answer to a FOK order it killed because the book could not fill it.
FOK_KILLED_MARKER = "couldn't be fully filled"


class PlaceBetError(TypedDict, total=False):
    """The error response of ``_place_bet``."""

    error: str
    # True only when the error is the order POST's own answer.
    posted: bool
    # Set when posted and neither below minimum nor a definite rejection.
    retryable: bool
    fok_killed: bool
    below_minimum: bool
    # Present only when retryable.
    signed_order_json: str


def _poly_api_error_message(e: PolyApiException, fallback_prefix: str) -> str:
    """The CLOB's own ``error`` text, or a generic message built from the exception.

    :param e: the SDK exception.
    :param fallback_prefix: prefix of the generic message.
    :return: the error message.
    """
    if isinstance(e.error_msg, dict) and e.error_msg.get("error"):
        return str(e.error_msg["error"])
    return f"{fallback_prefix}: {e}"


def _bool_param(value: bool) -> str:
    """Render a boolean query parameter; Data API v2 accepts only ``true``/``false``.

    :param value: the boolean to send
    :return: ``"true"`` or ``"false"``
    """
    return "true" if value else "false"


class SrrDialogues(BaseSrrDialogues):
    """A class to keep track of SRR dialogues."""

    def __init__(self, **kwargs: Any) -> None:
        """
        Initialize dialogues.

        :param kwargs: keyword arguments
        """

        def role_from_first_message(  # pylint: disable=unused-argument
            message: Message, receiver_address: Address
        ) -> Dialogue.Role:
            """Infer the role of the agent from an incoming/outgoing first message

            :param message: an incoming/outgoing first message
            :param receiver_address: the address of the receiving agent
            :return: The role of the agent
            """
            return SrrDialogue.Role.CONNECTION

        BaseSrrDialogues.__init__(
            self,
            self_address=str(kwargs.pop("connection_id")),
            role_from_first_message=role_from_first_message,
            **kwargs,
        )


def _validate_builder_code(code: Optional[str], logger: Any) -> str:
    """Validate the operator-supplied builder_code shape.

    The SDK may silently accept a malformed code and produce orders with
    wrong / zero builder attribution — so a misconfigured operator env
    would route revenue share to the wrong (or no) account. Accept only
    ``0x``-prefixed 64-hex-char bytes32 (leading/trailing whitespace is
    stripped for copy-paste tolerance). Blank out and log a WARNING
    otherwise; an empty/None input is the documented "disabled" case and
    is tolerated silently. An all-zero bytes32 (the connection default) is
    likewise treated as the "disabled" case and returned as ``""`` so the
    empty builder_code warning path is preserved.

    :param code: the raw value from the connection config.
    :param logger: logger to emit the warning through.
    :return: a validated builder_code, or ``""`` if invalid / absent.
    """
    if not code:
        return ""
    code = code.strip()
    if code.startswith("0x") and len(code) == 66:
        try:
            decoded = bytes.fromhex(code[2:])
        except ValueError:
            pass
        else:
            # An all-zero bytes32 is the connection default / "no attribution"
            # sentinel; treat it as the empty/disabled case so the dedicated
            # "builder_code is empty" warning fires instead of a misleading
            # "Using builder_code=0x00000000..." info log.
            if not any(decoded):
                return ""
            return code
    logger.warning(
        f"POLYMARKET_BUILDER_CODE has unexpected shape (len={len(code)}, "
        f"starts_with_0x={code.startswith('0x')}); orders will be "
        "posted without attribution."
    )
    return ""


# A thin book, a market with no fee schedule, or a transient CLOB read. Anything
# outside this set is a bug in the call itself and is logged as one.
EXPECTED_SIZING_ERRORS = (
    PolyApiException,
    requests.exceptions.RequestException,
    ValueError,
    KeyError,
)


class BuySizing(NamedTuple):  # pylint: disable=too-few-public-methods
    """What a market buy would actually put on the book, per the SDK's own sizing.

    A named tuple rather than a dict so a mistyped field is a mypy error at
    review time instead of a ``KeyError`` in a live placement.
    """

    price: float
    fee: float
    spendable: Optional[float]


def _serialize_signed_order_v2(signed: SignedOrderV2) -> Dict[str, Any]:
    """Serialize a v2 signed order to a JSON-safe dict.

    v2 SDK's SignedOrderV2 is a plain dataclass (no `.dict()` method) and
    carries `side` and `signatureType` as IntEnums, which json.dumps refuses.
    We convert enums to their int values here and include the ``clob_version``
    marker so the cache-invalidation check in W5 can distinguish v1 entries.

    :param signed: a v2 signed order from the polymarket SDK
    :return: a JSON-serializable dict representing the order
    """
    data = dataclasses.asdict(signed)
    for key, value in list(data.items()):
        if isinstance(value, Enum):
            data[key] = int(value)
    data["clob_version"] = "v2"
    return data


def _deserialize_signed_order_v2(payload: Dict[str, Any]) -> SignedOrderV2:
    """Rehydrate a v2 signed order from a cached JSON dict.

    The ``clob_version`` marker, if present, is ignored here; cache-invalidation
    logic is expected to reject entries without the v2 marker before calling
    this.

    :param payload: previously-serialized v2 order dict
    :return: a SignedOrderV2 with enum fields rehydrated
    """
    payload = {k: v for k, v in payload.items() if k != "clob_version"}
    payload.pop(ASSET_FIELD_KEY, None)
    if "side" in payload and not isinstance(payload["side"], Side):
        payload["side"] = Side(payload["side"])
    if "signatureType" in payload and not isinstance(
        payload["signatureType"], SignatureTypeV2
    ):
        payload["signatureType"] = SignatureTypeV2(payload["signatureType"])
    return SignedOrderV2(**payload)


class PolymarketClientConnection(BaseSyncConnection):
    """Proxy to the functionality of the Genai library."""

    MAX_WORKER_THREADS = 1

    connection_id = PUBLIC_ID

    def __init__(self, *args: Any, **kwargs: Any) -> None:  # pragma: no cover
        """
        Initialize the connection.

        The configuration must be specified if and only if the following
        parameters are None: connection_id, excluded_protocols or restricted_to_protocols.

        Possible arguments:
        - configuration: the connection configuration.
        - data_dir: directory where to put local files.
        - identity: the identity object held by the agent.
        - crypto_store: the crypto store for encrypted communication.
        - restricted_to_protocols: the set of protocols ids of the only supported protocols for this connection.
        - excluded_protocols: the set of protocols ids that we want to exclude for this connection.

        :param args: arguments passed to component base
        :param kwargs: keyword arguments passed to component base
        """
        super().__init__(*args, **kwargs)
        if not self.configuration.config.get("is_running_on_polymarket", False):
            self.logger.warning(
                "Not running on Polymarket environment. PolymarketClientConnection will not initialize."
            )
            return
        self.connection_private_key = self.crypto_store.private_keys.get("ethereum")

        host = self.configuration.config.get("host")
        chain_id = self.configuration.config.get("chain_id")
        builder_program_enabled = self.configuration.config.get(
            "polymarket_builder_program_enabled", False
        )
        builder_code = _validate_builder_code(
            self.configuration.config.get("builder_code"), self.logger
        )

        self.dialogues = SrrDialogues(connection_id=PUBLIC_ID)

        # Build the v2 BuilderConfig. Only the builder_code field matters for
        # attribution; builder_address is optional. When the builder program is
        # disabled or no code is provided, pass None so the SDK defaults to the
        # zero bytes32 (no attribution).
        self.builder_config: Optional[BuilderConfig] = None
        if builder_program_enabled and builder_code:
            self.logger.info(
                f"Builder program enabled. Using builder_code={builder_code[:10]}..."
            )
            self.builder_config = BuilderConfig(builder_code=builder_code)
        elif builder_program_enabled:
            self.logger.info(
                "Builder program enabled but builder_code is empty; "
                "orders will be posted without attribution."
            )

        # Legacy Safe relayer is retained ONLY for the redemption path, which
        # is still executed by the Safe (the DepositWallet is
        # never involved in redeem).
        self.relayer_client = RelayClient(
            relayer_url=RELAYER_URL,
            chain_id=chain_id,
            private_key=self.connection_private_key,
            builder_config=None,
        )

        # CLOB v2. Trading is funded by a sibling DepositWallet (DW)
        # owned by the agent EOA, provisioned and driven through the wildcard
        # predict-api relayer proxy, and orders are signed with
        # signature_type=3 (POLY_1271) + funder=DW. The DW address is learned
        # at runtime (config pre-seed or proxy /deployed lookup), so the
        # ClobClient is (re)built against it on demand via _ensure_dw_funder.
        self._host = host
        self._chain_id = chain_id
        self.relayer_proxy_url = self.configuration.config.get(
            "polymarket_relayer_proxy_url", DEFAULT_RELAYER_PROXY_URL
        )
        self.relayer_proxy = RelayerProxyClient(
            base_url=self.relayer_proxy_url,
            private_key=self.connection_private_key,
            chain_id=chain_id,
            logger=self.logger,
        )
        # The DepositWallet is provisioned at runtime via the relayer proxy and
        # learned from the deploy receipt / per-request ``funder``,
        # so it starts unknown.
        self.dw_address: Optional[str] = None

        # Bootstrap the CLOB client with the legacy Safe funder so read-only
        # calls (markets, order book, get_order) work before the DW is
        # provisioned. Order placement always calls _ensure_dw_funder first to
        # (re)point the client at the runtime-resolved DepositWallet.
        self.client: Optional[ClobClient] = None
        self._client_funder: Optional[str] = None
        self._ensure_clob_client()

        # Load contract addresses. In v2 the collateral token is pUSD; USDC.e
        # is kept only as a wrap-source. The onramp contract exposes
        # wrap()/unwrap() to convert between the two.
        # Future-proof scaffold: env chain (CLOB_VERSION → service.yaml →
        # aea-config.yaml → here) plumbed so the next CLOB migration only
        # wires new reads. The ``"v2"`` stamps elsewhere (signed-order tag,
        # cache-key prefix, allowances-file stamp) are code-shape tags tied
        # to the SDK / file formats, not runtime-switchable.
        self.clob_version = self.configuration.config.get("clob_version", "v2")
        self.collateral_address = to_checksum_address(
            self.configuration.config.get("collateral_address")
        )
        self.usdc_e_address = to_checksum_address(
            self.configuration.config.get("usdc_e_address")
        )
        self.collateral_onramp_address = to_checksum_address(
            self.configuration.config.get("collateral_onramp_address")
        )
        self.ctf_address = to_checksum_address(
            self.configuration.config.get("ctf_address")
        )
        self.ctf_exchange = to_checksum_address(
            self.configuration.config.get("ctf_exchange")
        )
        self.neg_risk_ctf_exchange = to_checksum_address(
            self.configuration.config.get("neg_risk_ctf_exchange")
        )
        self.neg_risk_adapter = to_checksum_address(
            self.configuration.config.get("neg_risk_adapter")
        )
        self.ctf_collateral_adapter = to_checksum_address(
            self.configuration.config.get("ctf_collateral_adapter_address")
        )
        self.neg_risk_ctf_collateral_adapter = to_checksum_address(
            self.configuration.config.get("neg_risk_ctf_collateral_adapter_address")
        )
        # Protocol V2: the Safe lets the Router operate its PositionManager
        # positions to claim V2 winnings.
        self.position_manager = to_checksum_address(
            self.configuration.config.get("position_manager_address")
        )
        self.router = to_checksum_address(
            self.configuration.config.get("router_address")
        )

        # Initialize Web3 for approval checking
        rpc_url = self.configuration.config.get("polygon_ledger_rpc")
        self.w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 30}))
        self.w3.middleware_onion.inject(ExtraDataToPOAMiddleware, layer=0)

    @property
    def safe_address(self) -> Address:
        """Return the safe address."""
        return self.configuration.config.get("safe_contract_addresses").get("polygon")

    def _build_clob_client(self, funder: str, signature_type: int) -> ClobClient:
        """Build a CLOB client bound to a funder and signing scheme.

        Re-derives the API creds (which are tied to the signer EOA, not the
        funder) so the returned client is immediately usable.

        :param funder: the address that funds matched orders (DW under v2).
        :param signature_type: POLY_1271 (3) for the DW funder, or the legacy
            POLY_GNOSIS_SAFE (2) bootstrap before a DW is provisioned.
        :return: a ready-to-use ClobClient.
        """
        client = ClobClient(
            self._host,
            chain_id=self._chain_id,
            key=self.connection_private_key,
            signature_type=signature_type,
            funder=to_checksum_address(funder),
            builder_config=self.builder_config,
        )
        # create_or_derive_api_key tries to create first and falls back to
        # deriving the existing key. On an already-onboarded wallet the create
        # attempt is rejected by Polymarket with a benign 400 ("Could not create
        # api key") that the SDK itself logs at ERROR before the derive succeeds;
        # the returned credentials are valid either way.
        client.set_api_creds(client.create_or_derive_api_key())
        return client

    def _ensure_clob_client(self) -> Optional[str]:
        """Build the CLOB client if there is none yet.

        :return: why the client could not be built, or None when it is ready.
        """
        if self.client is not None:
            return None
        funder, signature_type = (
            (self.dw_address, SIGNATURE_TYPE_POLY_1271)
            if self.dw_address
            else (self.safe_address, SIGNATURE_TYPE_POLY_GNOSIS_SAFE)
        )
        try:
            self.client = self._build_clob_client(
                funder=funder, signature_type=signature_type
            )
        except Exception as e:  # pylint: disable=broad-except
            error_msg = f"Polymarket CLOB client unavailable: {e}"
            self.logger.warning(error_msg)
            return error_msg
        self._client_funder = funder
        return None

    def _ensure_dw_funder(self, dw_address: Optional[str]) -> Optional[str]:
        """Rebuild the CLOB client to sign POLY_1271 orders funded by the DW.

        No-op when the client already targets ``dw_address``. Called before
        every order placement / sell so the funder matches the just-topped-up
        DepositWallet even if the DW was provisioned after connection start.

        :param dw_address: the DepositWallet address to fund orders from.
        :return: why the client could not be built, or None when it is ready.
        """
        if not dw_address:
            return None
        dw_address = to_checksum_address(dw_address)
        if self._client_funder == dw_address:
            return None
        self.dw_address = dw_address
        self.client = None
        self._client_funder = None
        error_msg = self._ensure_clob_client()
        if error_msg is None:
            self.logger.info(f"CLOB client funder set to DepositWallet {dw_address}")
        return error_msg

    def main(self) -> None:
        """
        Run synchronous code in background.

        SyncConnection `main()` usage:
        The idea of the `main` method in the sync connection
        is to provide for a way to actively generate messages by the connection via the `put_envelope` method.

        A simple example is the generation of a message every second:
        ```
        while self.is_connected:
            envelope = make_envelope_for_current_time()
            self.put_enevelope(envelope)
            time.sleep(1)
        ```
        In this case, the connection will generate a message every second
        regardless of envelopes sent to the connection by the agent.
        For instance, this way one can implement periodically polling some internet resources
        and generate envelopes for the agent if some updates are available.
        Another example is the case where there is some framework that runs blocking
        code and provides a callback on some internal event.
        This blocking code can be executed in the main function and new envelops
        can be created in the event callback.
        """

    def on_send(self, envelope: Envelope) -> None:
        """
        Send an envelope.

        :param envelope: the envelope to send.
        """
        srr_message = cast(SrrMessage, envelope.message)

        dialogue = self.dialogues.update(srr_message)

        if srr_message.performative != SrrMessage.Performative.REQUEST:
            self.logger.error(
                f"Performative `{srr_message.performative.value}` is not supported."
            )
            return

        try:
            decoded_payload = json.loads(srr_message.payload)
        except json.JSONDecodeError as e:
            self.logger.error(f"Failed to decode SRR payload: {e}")
            decoded_payload = {}
            payload = None
            error_message = f"Invalid JSON payload: {e}"
        else:
            payload, error_message = self._route_request(
                payload=decoded_payload,
            )

        response_message = cast(
            SrrMessage,
            dialogue.reply(  # type: ignore
                performative=SrrMessage.Performative.RESPONSE,
                target_message=srr_message,
                payload=json.dumps(payload),
                error=bool(error_message),
            ),
        )

        response_envelope = Envelope(
            to=envelope.sender,
            sender=envelope.to,
            message=response_message,
            context=envelope.context,
        )

        self.put_envelope(response_envelope)

    def on_connect(self) -> None:
        """
        Tear down the connection.

        Connection status set automatically.
        """

    def on_disconnect(self) -> None:
        """
        Tear down the connection.

        Connection status set automatically.
        """

    def _route_request(self, payload: Dict[str, Any]) -> Tuple[Any, str]:
        """Route the request to the appropriate method.

        :param payload: The request payload containing 'request_type' and 'params'
        :return: Tuple of (response_data, error_message)
        """
        request_type_str = payload.get("request_type")

        if not request_type_str:
            error_msg = "Missing 'request_type' in payload."
            self.logger.error(error_msg)
            return None, error_msg

        # Validate request type
        try:
            request_type = RequestType(request_type_str)
        except ValueError:
            valid_types = [rt.value for rt in RequestType]
            error_msg = f"Request type '{request_type_str}' not supported. Valid types: {valid_types}"
            self.logger.error(error_msg)
            return None, error_msg

        # Map request types to handler methods
        request_function_map: Dict[RequestType, Callable] = {
            RequestType.PLACE_BET: self._place_bet,
            RequestType.QUOTE_BUY: self._quote_buy,
            RequestType.FETCH_MARKETS: self._fetch_markets,
            RequestType.FETCH_MARKET: self._fetch_market_by_slug,
            RequestType.GET_POSITIONS: self._get_positions,
            RequestType.FETCH_ALL_POSITIONS: self._fetch_all_positions,
            RequestType.GET_TRADES: self._get_trades,
            RequestType.FETCH_ALL_TRADES: self._fetch_all_trades,
            RequestType.REDEEM_POSITIONS: self._redeem_positions,
            RequestType.SET_APPROVAL: self._set_approval,
            RequestType.CHECK_APPROVAL: self._check_approval,
            RequestType.FETCH_ORDER_BOOK: self._fetch_order_book,
            RequestType.CHECK_CLOSED_MARKETS: self._check_closed_markets,
            RequestType.SELL_POSITION: self._sell_position,
            RequestType.GET_ORDER: self._get_order,
            RequestType.DEPLOY_DW: self._deploy_dw,
            RequestType.EXEC_WALLET_BATCH: self._exec_wallet_batch,
            RequestType.SWEEP_DW: self._sweep_dw,
            RequestType.RELAYER_TX: self._relayer_tx,
        }

        self.logger.info(f"Routing request of type: {request_type.value}")

        if request_type in CLOB_REQUEST_TYPES:
            error_msg = self._ensure_clob_client()
            if error_msg:
                return {"error": error_msg, CLOB_UNREACHABLE: True}, error_msg

        try:
            params = payload.get("params", {})
            response, error_msg = request_function_map[request_type](**params)
            if error_msg:
                error_msg = str(error_msg)
                # Preserve any extra keys the handler set on its response dict
                # (e.g. ``_place_bet`` attaches ``signed_order_json`` so the
                # caller can cache and retry without re-signing).
                if not isinstance(response, dict):
                    response = {"error": error_msg}
                else:
                    response.setdefault("error", error_msg)
                return response, error_msg

            error_msg = ""
            return response, error_msg

        except TypeError as e:
            error_msg = f"Invalid parameters for '{request_type.value}': {str(e)}"
            self.logger.error(error_msg)
            return None, error_msg
        except Exception as e:
            error_msg = f"Error executing '{request_type.value}': {str(e)}"
            self.logger.exception(error_msg)
            return None, error_msg

    def _test_connection(self) -> bool:
        """Test the connection to Polymarket."""
        try:
            ok = self.client.get_ok()
            self.logger.info(f"Polymarket connection test successful: {ok}")
            return True
        except Exception as e:
            self.logger.error(f"Polymarket connection test failed: {e}")
            return False

    def _buy_sizing(
        self, token_id: str, amount: float, balance: Optional[float]
    ) -> Optional[BuySizing]:
        """Measure what a market buy of ``amount`` would actually put on the book.

        Every number comes from the SDK's own sizing rather than a
        reimplementation of the fee formula, so this and the order that follows
        it cannot disagree. The fee is *measured*, not derived: it is whatever
        the SDK declines to spend when the balance is exactly the order amount.

        :param token_id: CTF token id of the outcome to buy.
        :param amount: the nominal pUSD spend.
        :param balance: the funder's live pUSD balance, or ``None`` when it
            could not be read; ``spendable`` is then ``None`` too.
        :return: the sizing, or ``None`` when it could not be measured.
        """
        builder_code = self.builder_config.builder_code if self.builder_config else None
        try:
            price = float(
                self.client.calculate_market_price(token_id, BUY, amount, OrderType.FOK)
            )
            at_full_size = float(
                self.client._adjust_buy_amount_for_balance(  # pylint: disable=protected-access
                    token_id, amount, price, amount, builder_code
                )
            )
            spendable = None
            if balance is not None:
                affordable = float(
                    self.client._adjust_buy_amount_for_balance(  # pylint: disable=protected-access
                        token_id, amount, price, balance, builder_code
                    )
                )
                spendable = min(affordable, amount)
        except EXPECTED_SIZING_ERRORS as e:
            self.logger.warning(
                f"Could not size the buy against the live book ({e}); "
                "leaving the order for the CLOB to validate."
            )
            return None
        except Exception as e:  # noqa: BLE001 - advisory preflight, never fatal
            self.logger.error(
                f"Unexpected {type(e).__name__} while sizing the buy ({e}); "
                "the CLOB-minimum preflight is being skipped, which can let an "
                "under-minimum order through."
            )
            return None
        return BuySizing(price=price, fee=amount - at_full_size, spendable=spendable)

    def _below_minimum_reason(
        self, amount: float, spendable: Optional[float]
    ) -> Optional[str]:
        """Why the CLOB would refuse this buy, naming which fix it needs.

        :param amount: the nominal pUSD spend.
        :param spendable: what would actually reach the book, or ``None`` when
            the funder's balance could not be read.
        :return: the reason, or ``None`` when the order clears the minimum or
            cannot be judged.
        """
        if spendable is None or spendable >= MIN_MARKETABLE_USD:
            return None
        if amount < MIN_MARKETABLE_USD:
            return (
                f"the bet itself (${amount:.4f}) is under the CLOB's "
                f"${MIN_MARKETABLE_USD:.0f} marketable minimum; more pUSD in "
                "the DepositWallet will not help"
            )
        return (
            f"the taker fee leaves only ${spendable:.4f} of this ${amount:.4f} "
            f"buy on the book, under the CLOB's ${MIN_MARKETABLE_USD:.0f} "
            "marketable minimum; the DepositWallet needs the fee on top"
        )

    def _quote_buy(
        self, token_id: str, amount: float, funder: Optional[str] = None
    ) -> Tuple[Any, Any]:
        """Price a buy without placing it, so the caller can fund the fee.

        ``fee_usd`` / ``required_usd`` are measured at full size, so they stand
        whether or not the funder's balance can be read — which is what a caller
        about to *fund* the DW needs. ``spendable_usd`` / ``blocked`` answer
        "could this order go out right now?" and are ``None`` / ``False`` when
        the balance is unreadable.

        :param token_id: CTF token id of the outcome to buy.
        :param amount: the nominal pUSD spend.
        :param funder: DepositWallet address, for the balance read.
        :return: ``(quote, None)``; ``fee_usd`` is ``None`` when unmeasurable.
        """
        error_msg = self._ensure_dw_funder(funder or self.dw_address)
        if error_msg:
            return {"error": error_msg}, error_msg
        balance = self._read_dw_collateral_balance(funder or self.dw_address)
        sizing = self._buy_sizing(token_id, amount, balance)
        quote: Dict[str, Any] = {
            "token_id": token_id,
            "amount_usd": amount,
            "price": None,
            "fee_usd": None,
            "required_usd": None,
            "spendable_usd": None,
            "blocked": False,
            "blocked_reason": None,
        }
        if sizing is None:
            return quote, None
        reason = self._below_minimum_reason(amount, sizing.spendable)
        quote.update(
            price=sizing.price,
            fee_usd=sizing.fee,
            required_usd=amount + sizing.fee,
            spendable_usd=sizing.spendable,
            blocked=reason is not None,
            blocked_reason=reason,
        )
        return quote, None

    def _place_bet(
        self,
        token_id: str,
        amount: float,
        cached_signed_order_json: str = None,
        funder: Optional[str] = None,
        market_version: str = "v1",
    ) -> Tuple[Any, Any]:
        """Place a bet on Polymarket.

        :param token_id: the outcome's CLOB token ID, or a V2 market's position ID.
        :param amount: USDC (pUSD) amount to spend.
        :param cached_signed_order_json: optional cached signed order to retry.
        :param funder: DepositWallet address to fund the order. When
            given, the CLOB client is (re)bound to sign POLY_1271/funder=DW.
        :param market_version: the Gamma ``version`` of the bet's market.
        :return: ``(response_payload, error_or_none)``.
        """
        error_msg = self._ensure_dw_funder(funder or self.dw_address)
        if error_msg:
            return {"error": error_msg}, error_msg
        # SDK guide: https://docs.polymarket.com/migrate/polymarket-v2/sdk-integrations
        asset_field = "position_id" if market_version == "v2" else "token_id"
        signed_order_json = None

        try:
            # Use cached order or create new one. A cached entry is trusted
            # only if it carries the v2 marker added by
            # ``_serialize_signed_order_v2``; v1 entries (missing the marker
            # or with a different shape) are silently dropped and a fresh
            # order is signed.
            signed = None
            if cached_signed_order_json:
                try:
                    signed_dict = json.loads(cached_signed_order_json)
                    if (
                        signed_dict.get("clob_version") == "v2"
                        and "timestamp" in signed_dict
                        and signed_dict.get(ASSET_FIELD_KEY, "token_id") == asset_field
                    ):
                        signed = _deserialize_signed_order_v2(signed_dict)
                        signed_order_json = cached_signed_order_json
                    else:
                        self.logger.warning(
                            "Dropping a cached signed order for another exchange; resigning."
                        )
                except (ValueError, TypeError) as e:
                    self.logger.warning(
                        f"Cached signed order could not be parsed ({e}); resigning."
                    )

            if signed is None:
                measured_balance = self._read_dw_collateral_balance(
                    funder or self.dw_address
                )
                # Falls back to ``amount`` so the fee is still reserved if the
                # balance read is unavailable.
                user_balance = amount if measured_balance is None else measured_balance
                sizing = self._buy_sizing(token_id, amount, measured_balance)
                if sizing is not None:
                    reason = self._below_minimum_reason(amount, sizing.spendable)
                    if reason:
                        block_msg = f"Order below the CLOB minimum: {reason}"
                        self.logger.error(block_msg)
                        return {
                            "error": block_msg,
                            "below_minimum": True,
                        }, block_msg
                mo = MarketOrderArgs(
                    **{asset_field: token_id},
                    amount=amount,
                    side=BUY,
                    order_type=OrderType.FOK,
                    user_usdc_balance=user_balance,
                )
                signed = self.client.create_market_order(mo)
                signed_order_json = json.dumps(
                    {**_serialize_signed_order_v2(signed), ASSET_FIELD_KEY: asset_field}
                )

        except PolyApiException as e:
            error_msg = _poly_api_error_message(e, "Error placing bet")
            self.logger.error(error_msg)
            return {"error": error_msg}, error_msg

        try:
            resp: Dict = self.client.post_order(signed, OrderType.FOK)
        except PolyApiException as e:
            # Every path that sets ``signed`` also sets its serialized form.
            return self._classify_post_error(e, cast(str, signed_order_json))

        if resp:
            resp["signed_order_json"] = signed_order_json
        return resp, None

    def _classify_post_error(
        self, e: PolyApiException, signed_order_json: str
    ) -> Tuple[PlaceBetError, str]:
        """Classify the order POST's error answer for the caller.

        Once the CLOB has acknowledged a signed order, resending it only yields
        "Duplicated", so the signed order is handed back for a resend only when
        the CLOB may not have taken it, or may have matched it behind the error.

        :param e: the SDK exception raised by ``post_order``.
        :param signed_order_json: the serialized signed order that was posted.
        :return: ``(error_response, error_message)``.
        """
        error_msg = _poly_api_error_message(e, "Error placing bet")
        self.logger.error(f"Order POST answered status {e.status_code}: {error_msg}")
        response: PlaceBetError = {"error": error_msg, "posted": True}
        lowered = error_msg.lower()
        # The amount is baked into the signature, so this refusal can only repeat.
        if all(marker in lowered for marker in BELOW_MINIMUM_MARKERS):
            response["below_minimum"] = True
            return response, error_msg
        if FOK_KILLED_MARKER in lowered:
            response["fok_killed"] = True
        if not is_definite_rejection(e.status_code):
            response["retryable"] = True
            response["signed_order_json"] = signed_order_json
        return response, error_msg

    def _sell_position(
        self,
        token_id: str,
        amount: float,
        funder: Optional[str] = None,
    ) -> Tuple[Any, Any]:
        """Submit a market SELL against the CLOB.

        Sign + post a fresh FAK order on every call. The buy-side
        ``signed_order_json`` cache pattern was deliberately NOT replicated
        here: once the CLOB has acknowledged a signed order (whether it
        matched, killed, or rejected it) the orderID is indexed server-side,
        and resubmitting yields ``order ... is invalid. Duplicated.`` On a
        zero-fill kill ("no orders found to match with FAK order") this
        means cache reuse is guaranteed to fail. Re-signing on every retry
        is a single ECDSA op — cheap.

        ``amount`` is **shares** (CTF token units) for SELL, not USDC.

        ``PartialCreateOrderOptions`` is omitted: the SDK auto-resolves
        ``tick_size`` (via ``__resolve_tick_size``) and ``neg_risk`` (via
        ``get_neg_risk``) from the cached market info. This matches the
        buy path.

        Looks up the token's market version on Gamma; skips the sell if it's unknown.

        :param token_id: the outcome's CLOB token ID, or a V2 market's position ID.
        :param amount: shares (CTF token units) to sell, not USDC.
        :param funder: DepositWallet address funding the sell. When
            given, the CLOB client is (re)bound to sign POLY_1271/funder=DW.
        :return: ``(response_payload, error_or_none)``; an error can come
            with a fill, and its payload has ``OUTCOME_UNKNOWN`` set when the order
            may still have sold.
        """
        error_msg = self._ensure_dw_funder(funder or self.dw_address)
        if error_msg:
            return {"error": error_msg}, error_msg
        # Select the order field by the market version Gamma returns, per
        # https://docs.polymarket.com/resources/onchain-position-data
        for version, field in (("v1", "token_id"), ("v2", "position_id")):
            rows, _ = self._request_with_retries(
                f"{GAMMA_API_BASE_URL}/markets",
                params={"clob_token_ids": token_id, "version": version},
                max_retries=1,
            )
            rows = rows if isinstance(rows, list) else []
            if any(isinstance(r, dict) and r.get("version") == version for r in rows):
                asset_field = field
                break
        else:
            error_msg = (
                f"Market version of token {token_id} is unknown (not listed on Gamma, "
                "for example closed, or lookup failed); sell skipped, will be retried"
            )
            self.logger.error(error_msg)
            return {"error": error_msg}, error_msg
        try:
            mo = MarketOrderArgs(
                **{asset_field: token_id},
                amount=amount,
                side=Side.SELL,
                order_type=OrderType.FAK,
            )
            signed = self.client.create_market_order(mo)
        except Exception as e:  # pylint: disable=broad-except  # nothing was posted
            error_msg = (
                _poly_api_error_message(e, "Error selling position")
                if isinstance(e, PolyApiException)
                else f"Error selling position: {e!r}"
            )
            self.logger.exception(f"Sell of {token_id} not sent: {error_msg}")
            return {"error": error_msg}, error_msg
        try:
            resp: Dict = self.client.post_order(signed, OrderType.FAK)

            if not resp or not isinstance(resp, dict):
                error_msg = (
                    "post_order returned no JSON object"
                    if resp
                    else "post_order returned empty response"
                )
                self.logger.error(
                    f"Sell of {token_id}: {error_msg}: {str(resp)[:200]!r}"
                )
                return {"error": error_msg, OUTCOME_UNKNOWN: True}, error_msg

            order_id = resp.get("orderID") or ""
            status = (resp.get("status") or "").lower()

            # Async-match path: the matching engine deferred resolution.
            # Return immediately with the ``delayed`` envelope. The
            # behaviour drives the cooperative get_order poll loop (see
            # ``_poll_order_until_terminal_cooperative`` in the DepositWallet behaviour base)
            # rather than blocking the connection's worker thread on
            # ``time.sleep``. Behaviour-side polling lets other connection
            # consumers continue to be served during the wait.
            if status == "delayed" and order_id:
                return (
                    {
                        "order_id": order_id,
                        "status": "delayed",
                        "filled_shares": 0.0,
                        "filled_usdc": 0.0,
                        "fill_price": 0.0,
                        "raw": resp,
                    },
                    None,
                )

            # Synchronous path (status in {"matched", "live", "unmatched"}).
            # Field mapping is role-based: for a SELL we
            # (the maker) sent ``makerAmount`` shares expecting
            # ``takerAmount`` USDC, so ``makingAmount`` is the shares filled
            # and ``takingAmount`` is the USDC received. (Verified against a
            # live partial fill on Polygon mainnet where ``balance`` =
            # 11596040, ``sum of matched orders`` = 11590000 confirmed that
            # ``makingAmount: 11.59`` was shares.)
            try:
                filled_shares = float(resp.get("makingAmount") or 0.0)
                filled_usdc = float(resp.get("takingAmount") or 0.0)
                if not (math.isfinite(filled_shares) and math.isfinite(filled_usdc)):
                    raise ValueError("non-finite amount")
            except (TypeError, ValueError, OverflowError) as e:
                error_msg = f"unreadable amounts in the sell reply: {e}"
                self.logger.error(f"Sell of {token_id}: {error_msg}: {resp!r}")
                return {
                    "order_id": order_id,
                    "status": status,
                    "error": error_msg,
                    OUTCOME_UNKNOWN: True,
                }, error_msg
            fill_price = filled_usdc / filled_shares if filled_shares > 0 else 0.0
            clob_error = resp.get("errorMsg") or None
            if clob_error:
                self.logger.error(f"Sell of {token_id}: CLOB error: {clob_error}")

            return (
                {
                    "order_id": order_id,
                    "status": status,
                    "filled_shares": filled_shares,
                    "filled_usdc": filled_usdc,
                    "fill_price": fill_price,
                    "raw": resp,
                },
                clob_error,
            )

        except PolyApiException as e:
            error_msg = _poly_api_error_message(e, "Error selling position")
            is_unknown = not is_definite_rejection(e.status_code)
            self.logger.error(
                f"Sell of {token_id} failed (HTTP status: {e.status_code}, "
                f"outcome unknown: {is_unknown}): {error_msg}"
            )
            response: Dict[str, Any] = {"error": error_msg}
            if is_unknown:
                response[OUTCOME_UNKNOWN] = True
            return response, error_msg

    def _get_order(self, order_id: str) -> Tuple[Any, Any]:
        """Look up a single order via ``client.get_order``.

        Thin wrapper used by the behaviour-side cooperative poll loop:
        the behaviour drives backoff/retry/terminal-status decisions, and
        each iteration issues one ``GET_ORDER`` request that lands here.

        :param order_id: CLOB order id to look up.
        :return: ``(order_payload, error_or_none)``. The payload is the
            raw ``client.get_order`` response (may be ``None`` if the data
            API hasn't indexed the order yet). On ``PolyApiException``, or a
            reply that is not a JSON object, the tuple shape mirrors the rest
            of this connection's handlers.
        """
        try:
            order = self.client.get_order(order_id)
            if order and not isinstance(order, dict):
                error_msg = f"get_order of {order_id} returned no JSON object"
                self.logger.error(f"{error_msg}: {str(order)[:200]!r}")
                return {"error": error_msg}, error_msg
            return order, None
        except PolyApiException as e:
            error_msg = _poly_api_error_message(e, f"Error fetching order {order_id}")
            self.logger.error(error_msg)
            return {"error": error_msg}, error_msg

    def _request_with_retries(
        self, url: str, params: Dict = None, max_retries: int = MAX_API_RETRIES
    ) -> Tuple[Any, str]:
        """Make an API request with retry logic.

        :param url: The URL to request
        :param params: Optional query parameters
        :param max_retries: Maximum number of retry attempts
        :return: Tuple of (response_data, error_message)
        """
        last_error = None
        for attempt in range(max_retries):
            try:
                response = requests.get(url, params=params, timeout=API_REQUEST_TIMEOUT)
                response.raise_for_status()
                return response.json(), None
            except (requests.exceptions.RequestException, ValueError) as e:
                last_error = str(e)
                if attempt < max_retries - 1:
                    # 429 retries use a longer base delay so we don't hammer
                    # a rate-limited endpoint at machine speed.
                    is_rate_limited = (
                        isinstance(e, requests.exceptions.HTTPError)
                        and e.response is not None
                        and e.response.status_code == 429
                    )
                    base_delay = (
                        RATE_LIMIT_RETRY_DELAY if is_rate_limited else RETRY_DELAY
                    )
                    delay = base_delay * (2**attempt)  # Exponential backoff
                    if is_rate_limited:
                        # RFC 9110 §10.2.3: honor numeric Retry-After when the
                        # server tells us how long to wait. Cap to keep the
                        # single-threaded connection from stalling indefinitely.
                        header = e.response.headers.get("Retry-After")
                        if header is not None:
                            with contextlib.suppress(ValueError):
                                delay = max(
                                    delay, min(float(header), MAX_RATE_LIMIT_SLEEP)
                                )
                    self.logger.warning(
                        f"API request failed (attempt {attempt + 1}/{max_retries}): {e}. Retrying..."
                    )
                    time.sleep(delay)
                else:
                    self.logger.error(
                        f"API request failed after {max_retries} attempts: {e}"
                    )

        return None, last_error

    def _fetch_markets_by_tag_slug(
        self, tag_slug: str, end_date_min: str, end_date_max: str, version: str = ""
    ) -> Tuple[list, str]:
        """Fetch markets for a tag slug via /events, flattened with per-market tags.

        Hits `/events?tag_slug=X` (paginated), flattens each event's child markets,
        and attaches the event's tag slugs to every market as `_poly_tags` and the
        event id as `_poly_event_id`. The
        events endpoint returns markets with the same field shape as `/markets`
        but additionally carries the tag taxonomy required for filtering.

        :param tag_slug: The tag slug to filter events by
        :param end_date_min: Minimum end date filter
        :param end_date_max: Maximum end date filter
        :param version: Gamma `version` to read; empty reads V1, then V2 unless it fails
        :return: Tuple of (markets_list, error_message)
        """
        after_cursor: Optional[str] = None
        all_markets: list = []
        # One retry per V2 page bounds the time a hung V2 endpoint adds per page.
        tries = 2 if version else MAX_API_RETRIES

        while True:
            params: Dict[str, Any] = {
                "tag_slug": tag_slug,
                "end_date_max": end_date_max,
                "end_date_min": end_date_min,
                "limit": EVENTS_LIMIT,
            }
            if version:
                params["version"] = version
            if after_cursor:
                params["after_cursor"] = after_cursor

            response, error = self._request_with_retries(
                f"{GAMMA_API_BASE_URL}/events/keyset", params=params, max_retries=tries
            )

            if error:
                return None, error

            events_data = response.get("events") or []

            markets_this_page = 0
            for event in events_data:
                tag_slugs = [
                    t.get("slug") for t in (event.get("tags") or []) if t.get("slug")
                ]
                for market in event.get("markets") or []:
                    market["_poly_tags"] = tag_slugs
                    market["_poly_event_id"] = event.get("id")
                    all_markets.append(market)
                    markets_this_page += 1

            self.logger.info(
                f"  Fetched {len(events_data)} events "
                f"→ {markets_this_page} markets (total: {len(all_markets)})"
            )

            after_cursor = response.get("next_cursor")
            if not after_cursor:
                break

        if not version:
            try:
                v2_markets, v2_error = self._fetch_markets_by_tag_slug(
                    tag_slug, end_date_min, end_date_max, "v2"
                )
                if v2_error:
                    self.logger.warning(
                        f"V2 markets for tag {tag_slug} unavailable: {v2_error}"
                    )
                seen = {market.get("id") for market in all_markets}
                all_markets += [m for m in v2_markets or [] if m.get("id") not in seen]
                self.logger.info(
                    f"Merged {sum(m.get('id') not in seen for m in all_markets)} "
                    f"V2 markets for tag {tag_slug}"
                )
            except (AttributeError, TypeError) as e:
                self.logger.warning(f"Skipping V2 markets for tag {tag_slug}: {e}")
        return all_markets, None

    def _filter_markets_by_created_at(self, markets: list) -> list:
        """Filter markets to only include those created after MARKETS_MIN_CREATED_AT.

        Subgraph indexes markets created after this date.

        :param markets: List of market dictionaries
        :return: Filtered list of markets with createdAt > MARKETS_MIN_CREATED_AT
        """
        return [
            m for m in markets if (m.get("createdAt") or "") > MARKETS_MIN_CREATED_AT
        ]

    def _filter_yes_no_markets(self, markets: list) -> list:
        """Filter markets to only include those with Yes/No outcomes.

        :param markets: List of market dictionaries
        :return: Filtered list of markets with Yes/No outcomes
        """
        yes_no_markets = []
        for market in markets:
            outcomes_str = market.get("outcomes")
            if not outcomes_str:
                continue

            try:
                outcomes = json.loads(outcomes_str)
                if isinstance(outcomes, list) and len(outcomes) == 2:
                    outcomes_lower = [str(o).lower() for o in outcomes]
                    if set(outcomes_lower) == {"yes", "no"}:
                        yes_no_markets.append(market)
            except (json.JSONDecodeError, TypeError):
                continue

        return yes_no_markets

    def _filter_tradeable_markets(self, markets: list) -> list:
        """Filter to active markets of a supported version with prices and outcome IDs.

        The /events endpoint can surface nested markets that are yes/no-shaped
        but not yet (or no longer) tradeable — empty outcomePrices or outcome
        IDs (clobTokenIds for v1, positionIds for v2), or active=False. The old
        /markets?tag_id=X endpoint filtered these server-side. This filter
        matches that behaviour client-side.

        :param markets: List of market dictionaries
        :return: active priced v1 markets with clobTokenIds, v2 with Binary positionIds
        """
        tradeable = []
        for market in markets:
            if not market.get("active"):
                continue
            version = market.get("version")
            if version not in SUPPORTED_MARKET_VERSIONS:
                self.logger.debug(
                    f"Dropped market {market.get('id')}: "
                    f"unsupported version {market.get('version')!r}"
                )
                continue
            try:
                outcome_prices = json.loads(market.get("outcomePrices") or "[]")
                token_ids = (
                    market.get("positionIds")
                    if version == "v2"
                    else json.loads(market.get("clobTokenIds") or "[]")
                )
            except (json.JSONDecodeError, TypeError) as e:
                self.logger.debug(
                    f"Dropped market {market.get('id')}: "
                    f"malformed JSON in price/token fields ({e})"
                )
                continue
            if version == "v2" and not (
                isinstance(token_ids, list)
                and all(
                    isinstance(i, str) and i.isascii() and i.isdecimal() and len(i) < 79
                    for i in token_ids
                )
                and all(int(i) >> 248 == V2_MODULE_IDS[0] for i in token_ids)  # Binary
            ):
                self.logger.debug(
                    f"Dropped market {market.get('id')}: "
                    "positionIds missing, malformed or not Binary"
                )
                continue
            if outcome_prices and token_ids:
                tradeable.append(market)
        return tradeable

    def _remove_duplicate_markets(self, markets: list) -> list:
        """Remove duplicate markets based on market ID.

        :param markets: List of market dictionaries
        :return: List of unique markets
        """
        seen_ids = set()
        unique_markets = []

        for market in markets:
            market_id = market.get("id")
            if market_id and market_id not in seen_ids:
                seen_ids.add(market_id)
                unique_markets.append(market)

        return unique_markets

    def _fetch_markets(self) -> Tuple[Any, Any]:
        """Fetch current markets from Polymarket with category-based filtering.

        Fetches events per category from /events?tag_slug=X, flattens to markets
        with per-market _poly_tags attached, and filters for Yes/No outcomes +
        tradeable status. The disabled-tags policy filter runs downstream in
        decision_maker_abci's sampling behaviour so legacy bets get a chance
        to refresh their poly_tags via update_market_info before the filter
        runs. Resolved markets (extreme outcome prices) are blacklisted
        downstream by PolymarketFetchMarketBehaviour._blacklist_expired_bets.

        :return: Tuple of (filtered_markets_dict, error_message)
        """
        try:
            end_date_min = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            end_date_max = (
                datetime.now(timezone.utc) + timedelta(days=MARKETS_TIME_WINDOW_DAYS)
            ).strftime("%Y-%m-%dT%H:%M:%SZ")

            filtered_markets_by_category: Dict[str, list] = {}

            self.logger.info(
                f"Fetching markets for {len(POLYMARKET_CATEGORY_TAGS)} categories"
            )
            self.logger.info(f"Time window: {end_date_min} to {end_date_max}")

            for category in POLYMARKET_CATEGORY_TAGS:
                self.logger.info(f"Processing category: {category}")

                category_markets, error = self._fetch_markets_by_tag_slug(
                    category, end_date_min, end_date_max
                )
                if error:
                    self.logger.error(
                        f"  Error fetching markets for '{category}': {error}"
                    )
                    continue
                if not category_markets:
                    self.logger.warning(
                        f"[POLYSTRAT] empty_tag tag={category} "
                        f"window={end_date_min}/{end_date_max} "
                        f"- Gamma returned no markets for this tag"
                    )

                markets_after_cutoff = self._filter_markets_by_created_at(
                    category_markets
                )
                self.logger.info(
                    f"[POLYSTRAT] filter=createdAt_cutoff category={category} "
                    f"input={len(category_markets)} "
                    f"dropped={len(category_markets) - len(markets_after_cutoff)} "
                    f"kept={len(markets_after_cutoff)} "
                    f"cutoff={MARKETS_MIN_CREATED_AT}"
                )
                yes_no_markets = self._filter_yes_no_markets(markets_after_cutoff)
                self.logger.info(
                    f"[POLYSTRAT] filter=yes_no_outcomes category={category} "
                    f"input={len(markets_after_cutoff)} "
                    f"dropped={len(markets_after_cutoff) - len(yes_no_markets)} "
                    f"kept={len(yes_no_markets)}"
                )

                tradeable_markets = self._filter_tradeable_markets(yes_no_markets)
                self.logger.info(
                    f"[POLYSTRAT] filter=tradeable category={category} "
                    f"input={len(yes_no_markets)} "
                    f"dropped={len(yes_no_markets) - len(tradeable_markets)} "
                    f"kept={len(tradeable_markets)}"
                )
                if yes_no_markets and not tradeable_markets:
                    self.logger.warning(
                        f"Tradeable filter dropped 100% of "
                        f"{len(yes_no_markets)} markets for category "
                        f"'{category}' — possible upstream schema change"
                    )

                filtered_markets_by_category[category] = tradeable_markets
                self.logger.info(
                    f"  Found {len(tradeable_markets)} markets for '{category}'"
                )

            total_markets = sum(
                len(markets) for markets in filtered_markets_by_category.values()
            )
            self.logger.info(
                f"Fetched {total_markets} Yes/No markets across {len(filtered_markets_by_category)} categories"
            )

            return filtered_markets_by_category, None

        except Exception as e:
            error_msg = f"Unexpected error fetching markets: {str(e)}"
            self.logger.exception(error_msg)
            return None, error_msg

    def _check_closed_markets(self, market_ids: List[str]) -> Tuple[Any, Any]:
        """Report which of the given Gamma market ids Gamma lists as closed.

        Gamma lists only open markets unless asked with ``closed=true``.

        :param market_ids: the Gamma market ids to check.
        :return: Tuple of (``closed_ids`` and the ``unchecked_ids`` of calls that
            got no answer, error_message); an error when no call got an answer.
        """
        closed_ids: List[str] = []
        unchecked_ids: List[str] = []
        for start in range(0, len(market_ids), CLOSED_CHECK_CHUNK_SIZE):
            chunk = market_ids[start : start + CLOSED_CHECK_CHUNK_SIZE]
            rows, error = self._request_with_retries(
                f"{GAMMA_API_BASE_URL}/markets",
                params={
                    "id": chunk,
                    "closed": "true",
                    "limit": CLOSED_CHECK_CHUNK_SIZE,
                },
            )
            if error or not isinstance(rows, list):
                unchecked_ids.extend(chunk)
                continue
            asked = set(chunk)
            closed_ids.extend(
                str(row["id"])
                for row in rows
                if isinstance(row, dict)
                and row.get("closed") is True
                and str(row.get("id")) in asked
            )

        if unchecked_ids and len(unchecked_ids) == len(market_ids):
            error_msg = f"Closed check of {len(market_ids)} markets got no answer"
            self.logger.error(error_msg)
            return {"error": error_msg}, error_msg

        self.logger.info(
            f"Closed check: {len(closed_ids)} of {len(market_ids)} markets closed, "
            f"{len(unchecked_ids)} unchecked"
        )
        return {"closed_ids": closed_ids, "unchecked_ids": unchecked_ids}, None

    def _fetch_market_by_slug(self, slug: str) -> Tuple[Any, Any]:
        """Fetch a specific market from Polymarket by slug.

        :param slug: The market slug (e.g., 'cs2-vit-vp-2026-01-14')
        :return: Tuple of (market_data, error_message)
        """
        try:
            url = f"{GAMMA_API_BASE_URL}/markets/slug/{slug}"

            response = requests.get(url, timeout=API_REQUEST_TIMEOUT)
            response.raise_for_status()

            market = response.json()
            self.logger.info(f"Fetched market with slug: {slug}")
            return market, None

        except (requests.exceptions.RequestException, ValueError) as e:
            error_msg = f"Error fetching market by slug '{slug}': {str(e)}"
            self.logger.error(error_msg)
            return None, error_msg
        except Exception as e:
            error_msg = f"Unexpected error fetching market by slug '{slug}': {str(e)}"
            self.logger.exception(error_msg)
            return None, error_msg

    @staticmethod
    def _to_v1_fields(row: Dict[str, Any], field_map: Dict[str, str]) -> Dict[str, Any]:
        """Rename a Data API v2 row to the v1 field names callers read.

        :param row: a snake_case row from a Data API v2 read
        :param field_map: v2 field name to v1 field name
        :return: the row keyed by v1 names; fields with no v1 counterpart are dropped
        """
        return {v1: row[v2] for v2, v1 in field_map.items() if v2 in row}

    def _get_data_api_page(
        self,
        url: str,
        params: Dict[str, Any],
        cursor: Optional[str] = None,
    ) -> Tuple[Optional[List[Dict[str, Any]]], Optional[str], Optional[str]]:
        """Fetch one page of a Data API v2 read.

        :param url: the v2 route to read
        :param params: query parameters shared by every page
        :param cursor: the cursor of the page to read; None reads the first page
        :return: Tuple of (rows, next_cursor, error_message); next_cursor is
            None on the last page
        """
        page_params = dict(params)
        if cursor is not None:
            page_params["cursor"] = cursor
        try:
            response = requests.get(
                url, params=page_params, timeout=API_REQUEST_TIMEOUT
            )
            response.raise_for_status()
            body = response.json()
        except (requests.exceptions.RequestException, ValueError) as e:
            error_msg = f"Error fetching {url}: {str(e)}"
            self.logger.error(error_msg)
            return None, None, error_msg
        except Exception as e:
            error_msg = f"Unexpected error fetching {url}: {str(e)}"
            self.logger.exception(error_msg)
            return None, None, error_msg

        if not isinstance(body, dict):
            error_msg = f"Unexpected response shape from {url}: {str(body)[:200]}"
            self.logger.error(error_msg)
            return None, None, error_msg

        # A documented miss is `data: null` or an empty list, never an error.
        rows = body.get("data")
        rows = [] if rows is None else rows
        pagination = body.get("pagination")
        if (
            not isinstance(pagination, dict)
            or not isinstance(rows, list)
            or not all(isinstance(row, dict) for row in rows)
        ):
            error_msg = f"Unexpected response shape from {url}: {str(body)[:200]}"
            self.logger.error(error_msg)
            return None, None, error_msg
        return rows, pagination.get("next_cursor"), None

    def _get_all_data_api_pages(
        self,
        url: str,
        params: Dict[str, Any],
    ) -> Tuple[Optional[List[Dict[str, Any]]], Optional[str]]:
        """Follow a Data API v2 read across every page.

        A read is returned whole or not at all: a failed page, a repeated
        cursor or more than DATA_API_MAX_PAGES pages yields an error.

        :param url: the v2 route to read
        :param params: query parameters shared by every page
        :return: Tuple of (all_rows, error_message)
        """
        all_rows: List[Dict[str, Any]] = []
        seen_cursors = set()
        cursor: Optional[str] = None
        for _ in range(DATA_API_MAX_PAGES):
            rows, cursor, error = self._get_data_api_page(url, params, cursor)
            if error:
                return None, error
            all_rows.extend(rows or [])
            if not cursor:
                return all_rows, None
            if cursor in seen_cursors:
                error_msg = f"Repeated pagination cursor from {url}"
                self.logger.error(error_msg)
                return None, error_msg
            seen_cursors.add(cursor)

        error_msg = f"Read from {url} exceeded {DATA_API_MAX_PAGES} pages"
        self.logger.error(error_msg)
        return None, error_msg

    def _positions_params(
        self,
        size_threshold: float,
        limit: int,
        sort_by: str,
        sort_direction: str,
        redeemable: Optional[bool],
        address: Optional[str],
    ) -> Dict[str, Any]:
        """Build the Data API v2 query for a positions read.

        Only the redeemable read includes archived markets, so a settled
        position is still redeemed; open reads leave them out, as v1 did,
        since an archived market has no order book to sell into.

        :param size_threshold: minimum position size in tokens
        :param limit: page size
        :param sort_by: field to sort by (e.g., TOKENS)
        :param sort_direction: sort direction (ASC or DESC)
        :param redeemable: True reads settled positions only; otherwise open
            positions, which include settled ones
        :param address: holder address; defaults to the Safe
        :return: the query parameters
        """
        params: Dict[str, Any] = {
            "user": address or self.safe_address,
            "limit": limit,
            "filter_type": "TOKENS",
            "filter_amount": size_threshold,
            "sort_by": sort_by,
            "sort_direction": sort_direction,
        }
        if redeemable:
            params["status"] = "REDEEMABLE"
            params["include_archived"] = "true"
        return params

    @cached_property
    def _token_modules(self) -> Dict[str, str]:
        """Return the cached contract module of each token looked up so far."""
        return {}

    def _read_token_modules(self, token_ids: List[str]) -> None:
        """Look up the module of the tokens not yet known, in batches.

        :param token_ids: the token ids to classify
        """
        unknown = sorted({t for t in token_ids if t not in self._token_modules})
        for start in range(0, len(unknown), DATA_API_TOKENS_LIMIT):
            batch = unknown[start : start + DATA_API_TOKENS_LIMIT]
            try:
                response = requests.get(
                    DATA_API_TOKENS_URL,
                    params={"token_id": ",".join(batch)},
                    timeout=API_REQUEST_TIMEOUT,
                )
                response.raise_for_status()
                for row in response.json()["data"]:
                    if row["module"] in (V1_MODULE, *V2_MODULES):
                        self._token_modules[str(row["token_id"])] = row["module"]
            except (
                requests.exceptions.RequestException,
                ValueError,
                KeyError,
                TypeError,
            ) as e:
                self.logger.error(f"Error fetching {DATA_API_TOKENS_URL}: {str(e)}")
                return

    @staticmethod
    def _could_be_v2(row: Dict[str, Any]) -> bool:
        """Tell whether a row's position ID fits the Protocol V2 layout.

        A V2 position ID's top byte is a V2 module ID and its low byte is the
        outcome index. A row whose outcome index can't be read fits.

        :param row: a positions row from Data API v2
        :return: whether the row could be a V2 position
        """
        try:
            token_id = int(row["token_id"])
        except (KeyError, TypeError, ValueError):
            return False
        if token_id >> 248 not in V2_MODULE_IDS:
            return False
        try:
            return token_id & 0xFF == int(row["outcome_index"])
        except (KeyError, TypeError, ValueError):
            return True

    def _log_rpc_error(self, message: str, e: Exception) -> str:
        """Log an RPC failure without its text, which can contain the RPC's API key.

        :param message: what failed.
        :param e: the exception.
        :return: the message with the exception's type.
        """
        error = f"{message}: {type(e).__name__}"
        status = getattr(getattr(e, "response", None), "status_code", None)
        rpc_response = getattr(e, "rpc_response", None)
        rpc_error = (
            rpc_response.get("error") if isinstance(rpc_response, dict) else None
        )
        code = rpc_error.get("code") if isinstance(rpc_error, dict) else None
        frames = "".join(traceback.format_tb(e.__traceback__))
        self.logger.error(
            f"{error} (HTTP status: {status}, RPC error code: {code})\n{frames}"
        )
        return error

    def _select_positions(
        self,
        rows: List[Dict[str, Any]],
        redeemable: Optional[bool],
        holder: str,
    ) -> Tuple[Optional[List[Dict[str, Any]]], Optional[str]]:
        """Map position rows to v1 names and keep those matching ``redeemable``.

        :param rows: positions rows from Data API v2
        :param redeemable: keep only rows with this redeemable flag; None keeps all
        :param holder: the address holding the positions
        :return: Tuple of (the selected positions keyed by v1 names, error_message)
        """
        selected = [
            row
            for row in rows
            if redeemable is None or bool(row.get("redeemable")) is redeemable
        ]
        selected_ids = [row.get("token_id") for row in selected]
        self._read_token_modules([t for t in selected_ids if isinstance(t, str)])
        positions: List[Dict[str, Any]] = []
        v2: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
        unknown = []
        for row, token_id in zip(selected, selected_ids):
            module = self._token_modules.get(token_id)
            position = self._to_v1_fields(row, POSITION_FIELDS_V2_TO_V1)
            positions.append(position)
            if module == V1_MODULE or (module is None and not self._could_be_v2(row)):
                continue
            if module in V2_MODULES and self._could_be_v2(row):
                v2.append((row, position))
            else:
                unknown.append(token_id)
        if unknown:
            error_msg = f"No matching module in {DATA_API_TOKENS_URL}: {unknown}"
            self.logger.error(error_msg)
            return None, error_msg
        try:
            balances = self._erc1155_balance_of_batch(
                self.position_manager, holder, [int(r["token_id"]) for r, _ in v2]
            )
        except Exception as e:  # pylint: disable=broad-except
            return None, self._log_rpc_error(f"Can't read the balances of {holder}", e)
        for (_, position), balance in zip(v2, balances, strict=True):
            position[V2_BALANCE_KEY] = balance
        return positions, None

    def _held_positions(
        self, positions: List[Dict[str, Any]], holder: str
    ) -> List[Dict[str, Any]]:
        """Return the positions the holder has on-chain, with their on-chain sizes.

        :param positions: the positions keyed by v1 names.
        :param holder: the address to read the balances of.
        :return: the held positions; one without a usable token id is kept as it is.
        """
        balances: Dict[Any, int] = {
            p["asset"]: p[V2_BALANCE_KEY] for p in positions if V2_BALANCE_KEY in p
        }
        v1_ids = [
            p["asset"]
            for p in positions
            if V2_BALANCE_KEY not in p and str(p.get("asset")).isdecimal()
        ]
        v1_balances = self._erc1155_balance_of_batch(
            self.ctf_address, holder, [int(token_id) for token_id in v1_ids]
        )
        balances.update(zip(v1_ids, v1_balances, strict=True))
        held = []
        for position in positions:
            balance = balances.get(position.get("asset"))
            if balance is None:
                held.append(position)
            elif balance:
                held.append({**position, "size": balance / CTF_DECIMAL_FACTOR})
            else:
                self.logger.info(
                    f"Position {position['asset']} is listed but {holder} holds none"
                )
        return held

    def _get_positions(
        self,
        size_threshold: float = 1,
        limit: int = DATA_API_PAGE_LIMIT,
        sort_by: str = "TOKENS",
        sort_direction: str = "DESC",
        redeemable: Optional[bool] = None,
        address: Optional[str] = None,
    ) -> Tuple[Any, Any]:
        """Get the first page of positions from Polymarket for the safe (or a given) address.

        :param size_threshold: Minimum position size threshold
        :param limit: Maximum number of positions to return
        :param sort_by: Field to sort by (e.g., TOKENS)
        :param sort_direction: Sort direction (ASC or DESC)
        :param redeemable: Filter for redeemable positions only. If None, returns all positions.
        :param address: holder address to query; defaults to the Safe. The
            CLOB v2 withdrawal sell-loop passes the DepositWallet here because
            the sellable positions have been moved Safe→DW by the withdrawal top-up.
        :return: Tuple of (positions_data, error_message)
        """
        params = self._positions_params(
            size_threshold, limit, sort_by, sort_direction, redeemable, address
        )
        rows, _next_cursor, error = self._get_data_api_page(
            DATA_API_POSITIONS_URL, params
        )
        if error:
            return None, error

        positions, error = self._select_positions(
            rows or [], redeemable, params["user"]
        )
        if error:
            return None, error
        self.logger.info(f"Fetched {len(positions)} positions for {params['user']}")
        return positions, None

    def _fetch_all_positions(
        self,
        size_threshold: float = 1,
        sort_by: str = "TOKENS",
        sort_direction: str = "DESC",
        redeemable: Optional[bool] = None,
        address: Optional[str] = None,
        onchain: bool = False,
    ) -> Tuple[Any, Any]:
        """Fetch all positions from Polymarket by paginating through all results for an address.

        :param size_threshold: Minimum position size threshold
        :param sort_by: Field to sort by (e.g., TOKENS)
        :param sort_direction: Sort direction (ASC or DESC)
        :param redeemable: Filter for redeemable positions only. If None, returns all positions.
        :param address: holder address to query; defaults to the Safe. The
            CLOB v2 withdrawal sell-loop passes the DepositWallet (the CTF was
            moved Safe→DW by the withdrawal top-up, so the Safe now reads 0).
        :param onchain: take each size from the chain and leave out the positions
            the holder no longer has, which the Data API can still list for a while.
        :return: Tuple of (all_positions_data, error_message)
        """
        params = self._positions_params(
            size_threshold,
            DATA_API_PAGE_LIMIT,
            sort_by,
            sort_direction,
            redeemable,
            address,
        )
        rows, error = self._get_all_data_api_pages(DATA_API_POSITIONS_URL, params)
        if error:
            return None, error

        positions, error = self._select_positions(
            rows or [], redeemable, params["user"]
        )
        if error:
            return None, error
        if onchain:
            try:
                positions = self._held_positions(positions or [], params["user"])
            except Exception as e:  # pylint: disable=broad-except
                return None, self._log_rpc_error(
                    f"Can't read the balances of {params['user']}", e
                )
        self.logger.info(
            f"Fetched total of {len(positions)} positions for {params['user']}"
        )
        return positions, None

    def _trades_params(self, limit: int, taker_only: bool) -> Dict[str, Any]:
        """Build the Data API v2 query for the Safe's trades.

        :param limit: page size
        :param taker_only: only trades where the Safe was taker
        :return: the query parameters
        """
        return {
            "user": self.safe_address,
            "limit": limit,
            "taker_only": _bool_param(taker_only),
        }

    def _get_trades(
        self,
        limit: int = DATA_API_PAGE_LIMIT,
        taker_only: bool = True,
    ) -> Tuple[Any, Any]:
        """Get the first page of trades from Polymarket for the safe address.

        :param limit: Maximum number of trades to return (default: 100)
        :param taker_only: Only show trades where user was taker (default: True)
        :return: Tuple of (trades_data, error_message)
        """
        params = self._trades_params(limit, taker_only)
        rows, _next_cursor, error = self._get_data_api_page(DATA_API_TRADES_URL, params)
        if error:
            return None, error

        trades = [self._to_v1_fields(row, TRADE_FIELDS_V2_TO_V1) for row in rows or []]
        self.logger.info(
            f"Fetched {len(trades)} trades for {self.safe_address} "
            f"(limit={limit}, takerOnly={taker_only})"
        )
        return trades, None

    def _fetch_all_trades(
        self,
        taker_only: bool = True,
    ) -> Tuple[Any, Any]:
        """Fetch all trades from Polymarket by paginating through all results for the safe address.

        :param taker_only: Only show trades where user was taker (default: True)
        :return: Tuple of (all_trades_data, error_message)
        """
        params = self._trades_params(DATA_API_PAGE_LIMIT, taker_only)
        rows, error = self._get_all_data_api_pages(DATA_API_TRADES_URL, params)
        if error:
            return None, error

        all_trades = [
            self._to_v1_fields(row, TRADE_FIELDS_V2_TO_V1) for row in rows or []
        ]
        self.logger.info(
            f"Fetched total of {len(all_trades)} trades for {self.safe_address} "
            f"(takerOnly={taker_only})"
        )
        if all_trades:
            self.logger.debug(
                f"Trades fetched: {[(t.get('conditionId'), t.get('side'), t.get('outcomeIndex')) for t in all_trades[:10]]}"
            )
        return all_trades, None

    def _redeem_positions(
        self,
        condition_id: str,
        index_sets: list[int],
        collateral_token: str,
        is_neg_risk: bool = False,
        position_id: Optional[str] = None,
        amount: Optional[int] = None,
    ) -> Tuple[Any, Any]:
        """Redeem positions on Polymarket.

        :param condition_id: The condition ID (hex string with or without 0x prefix)
        :param index_sets: List of index sets to redeem (uint256[])
        :param collateral_token: The collateral token address
        :param is_neg_risk: Whether this is a negative risk market
        :param position_id: the Protocol V2 position id to claim
        :param amount: the Protocol V2 position amount to claim; None claims V1
        :return: Tuple of (transaction_result, error_message)
        """
        try:
            # Check if relayer client is initialized
            if self.relayer_client is None:
                error_msg = "Relayer client not initialized. Enable polymarket_builder_program_enabled in config."
                self.logger.error(error_msg)
                return None, error_msg

            if amount is not None:
                calldata = encode_router_redeem(int(str(position_id)), amount)
                target_address = self.router
                market_type = "Protocol V2 (via Router)"
                claimed = f"position {position_id}"
            else:
                # Both CtfCollateralAdapter and NegRiskCtfCollateralAdapter expose
                # the same 4-arg redeemPositions(address,bytes32,bytes32,uint256[])
                # signature; only the destination contract differs. Under CLOB v2,
                # neg-risk markets are plain CTF binary conditions and the v1
                # 2-arg overload (0xdbeccb23) reverts with GS013.
                selector = bytes.fromhex("01b7037c")
                encoded_args = encode(
                    ["address", "bytes32", "bytes32", "uint256[]"],
                    [
                        collateral_token,
                        PARENT_COLLECTION_ID,
                        bytes.fromhex(condition_id.removeprefix("0x")),
                        index_sets,
                    ],
                )
                calldata = selector + encoded_args
                if is_neg_risk:
                    target_address = self.neg_risk_ctf_collateral_adapter
                    market_type = "negative risk (via NegRiskCtfCollateralAdapter)"
                else:
                    target_address = self.ctf_collateral_adapter
                    market_type = "standard (via CtfCollateralAdapter)"
                claimed = f"positions for condition {condition_id}"

            # Create SafeTransaction
            tx = SafeTransaction(
                to=target_address,
                operation=OperationType.Call,
                data="0x" + calldata.hex(),
                value="0",
            )

            # Execute transaction
            result = self.relayer_client.execute(
                transactions=[tx], metadata=f"Redeem {market_type} conditional tokens"
            )

            transaction_data = result.get_transaction()
            self.logger.info(f"Redeemed {market_type} {claimed}: {transaction_data}")
            return transaction_data, None

        except Exception as e:
            error_msg = f"Error redeeming positions: {str(e)}"
            self.logger.exception(error_msg)
            return None, error_msg

    def _encode_approve(self, spender: str, amount: int) -> str:
        """Encode ERC20 approve function call.

        :param spender: The address to approve
        :param amount: The amount to approve
        :return: Encoded calldata as hex string
        """
        selector = keccak(text="approve(address,uint256)")[:4]
        encoded_args = encode(["address", "uint256"], [spender, amount])
        return "0x" + (selector + encoded_args).hex()

    def _encode_set_approval_for_all(self, operator: str, approved: bool) -> str:
        """Encode ERC1155 setApprovalForAll function call.

        :param operator: The operator address
        :param approved: Whether to approve or revoke
        :return: Encoded calldata as hex string
        """
        selector = keccak(text="setApprovalForAll(address,bool)")[:4]
        encoded_args = encode(["address", "bool"], [operator, approved])
        return "0x" + (selector + encoded_args).hex()

    def _encode_erc20_transfer(self, to: str, amount: int) -> str:
        """Encode ERC20 transfer(address,uint256) calldata.

        :param to: recipient address.
        :param amount: token amount (base units).
        :return: Encoded calldata as a 0x hex string.
        """
        selector = keccak(text="transfer(address,uint256)")[:4]
        encoded_args = encode(["address", "uint256"], [to_checksum_address(to), amount])
        return "0x" + (selector + encoded_args).hex()

    def _erc1155_balance_of(self, token_address: str, owner: str, token_id: int) -> int:
        """Read an ERC1155 balance for a single token id via eth_call.

        :param token_address: the ERC1155 token (the CTF for V1, PositionManager for V2).
        :param owner: the holder address.
        :param token_id: the position (outcome) token id.
        :return: the balance in base units.
        """
        selector = self.w3.keccak(text="balanceOf(address,uint256)")[:4].hex()
        data = (
            selector
            + encode(
                ["address", "uint256"], [to_checksum_address(owner), int(token_id)]
            ).hex()
        )
        result = self.w3.eth.call(
            {"to": self.w3.to_checksum_address(token_address), "data": data}
        )
        return int.from_bytes(result, byteorder="big")

    def _erc1155_balance_of_batch(
        self, token_address: str, owner: str, token_ids: List[int]
    ) -> List[int]:
        """Read an owner's ERC1155 balances for many token ids via ``balanceOfBatch``.

        :param token_address: the ERC1155 token (PositionManager or the CTF).
        :param owner: the holder address.
        :param token_ids: the position token ids, read in chunks.
        :return: the balances in base units, in ``token_ids`` order.
        """
        selector = self.w3.keccak(text="balanceOfBatch(address[],uint256[])")[:4].hex()
        balances: List[int] = []
        for start in range(0, len(token_ids), BALANCE_BATCH_LIMIT):
            ids = token_ids[start : start + BALANCE_BATCH_LIMIT]
            owners = [to_checksum_address(owner)] * len(ids)
            data = selector + encode(["address[]", "uint256[]"], [owners, ids]).hex()
            result = self.w3.eth.call(
                {"to": self.w3.to_checksum_address(token_address), "data": data}
            )
            balances.extend(decode(["uint256[]"], bytes(result))[0])
        return balances

    def _encode_erc1155_safe_transfer(
        self, from_addr: str, to: str, token_id: int, amount: int
    ) -> str:
        """Encode ERC1155 ``safeTransferFrom(address,address,uint256,uint256,bytes)``.

        The DepositWallet is the token owner and executes the call itself, so
        ``msg.sender == from`` satisfies the CTF or PositionManager transfer
        authorization.

        :param from_addr: the token sender (the DepositWallet).
        :param to: the recipient (the Safe).
        :param token_id: the position (outcome) token id.
        :param amount: the number of position tokens to transfer.
        :return: Encoded calldata as a 0x hex string.
        """
        selector = keccak(
            text="safeTransferFrom(address,address,uint256,uint256,bytes)"
        )[:4]
        encoded_args = encode(
            ["address", "address", "uint256", "uint256", "bytes"],
            [
                to_checksum_address(from_addr),
                to_checksum_address(to),
                int(token_id),
                amount,
                b"",
            ],
        )
        return "0x" + (selector + encoded_args).hex()

    def _read_dw_collateral_balance(self, dw: Optional[str]) -> Optional[float]:
        """Read the DepositWallet's pUSD balance in float USDC.

        Callers must distinguish ``None`` from a real reading: substituting the
        nominal order amount is indistinguishable from "the DW holds exactly the
        bet", the state that makes the SDK shrink the order by the fee.

        :param dw: the DepositWallet address, or ``None``.
        :return: the DW pUSD balance in float USDC, or ``None`` when unreadable.
        """
        if not dw:
            return None
        try:
            return self._erc20_balance_of(self.collateral_address, dw) / 10**6
        except Exception as e:  # noqa: BLE001 - best-effort on-chain read
            self._log_rpc_error("Could not read DepositWallet pUSD balance", e)
            return None

    def _erc20_balance_of(self, token_address: str, owner: str) -> int:
        """Read an ERC20 balance via eth_call.

        :param token_address: the ERC20 token.
        :param owner: the holder address.
        :return: the balance in base units.
        """
        selector = self.w3.keccak(text="balanceOf(address)")[:4].hex()
        data = selector + encode(["address"], [to_checksum_address(owner)]).hex()
        result = self.w3.eth.call(
            {"to": self.w3.to_checksum_address(token_address), "data": data}
        )
        return int.from_bytes(result, byteorder="big")

    def _dw_nonce(self, dw_address: str) -> int:
        """Read the DepositWallet's batch nonce on-chain (replay protection).

        :param dw_address: the DepositWallet to read.
        :return: the current ``nonce()`` value.
        """
        selector = self.w3.keccak(text="nonce()")[:4].hex()
        result = self.w3.eth.call(
            {"to": self.w3.to_checksum_address(dw_address), "data": selector}
        )
        return int.from_bytes(result, byteorder="big")

    def _deploy_dw(self) -> Tuple[Any, Any]:
        """Provision a DepositWallet owned by the agent EOA (idempotent).

        If the DW (the deterministic per-owner wallet) is already registered it
        is returned without a redeploy; otherwise a relayer deploy is submitted
        and its transaction id is returned for the behaviour to poll, which
        reads the resulting DW address from the mined receipt.

        :return: ``({"dw_address", "deployed", "transaction_id", "owner"},
            error_or_none)``.
        """
        try:
            dw = self.dw_address
            if dw and self.relayer_proxy.deployed(dw):
                self._ensure_dw_funder(dw)
                return (
                    {
                        "dw_address": dw,
                        "deployed": True,
                        "transaction_id": None,
                        "owner": self.relayer_proxy.address,
                    },
                    None,
                )
            tx_id = self.relayer_proxy.deploy_dw()
            return (
                {
                    "dw_address": dw,
                    "deployed": False,
                    "transaction_id": tx_id,
                    "owner": self.relayer_proxy.address,
                },
                None,
            )
        except RelayerProxyError as e:
            self.logger.error(str(e))
            return {"error": str(e)}, str(e)

    def _exec_wallet_batch(
        self,
        transactions: list,
        dw_address: Optional[str] = None,
    ) -> Tuple[Any, Any]:
        """Relay a batch of calls from the DepositWallet via the proxy.

        A generic relay: the caller supplies exactly the calls to execute (the
        setup path builds the DW trading approvals behaviour-side). Reads the
        DW's on-chain ``nonce()`` so the proxy client can owner-sign the
        EIP-712 ``Batch``.

        :param transactions: list of ``{"to", "data", "value"}`` calls to relay.
        :param dw_address: the DW to execute from; defaults to the known DW.
        :return: ``({"transaction_id", "dw_address"}, error_or_none)``.
        """
        target_dw = dw_address or self.dw_address
        if not target_dw:
            return {"error": "DepositWallet address not available"}, (
                "DepositWallet address not available"
            )
        try:
            dw = to_checksum_address(target_dw)
            if dw == ZERO_ADDRESS:
                return {"error": "DepositWallet address not available"}, (
                    "DepositWallet address not available"
                )
            calls = [{"target": t["to"], "data": t["data"]} for t in transactions]
            try:
                nonce = self._dw_nonce(dw)
            except Exception as e:  # pylint: disable=broad-except
                error = self._log_rpc_error(f"Can't read the nonce of {dw}", e)
                return {"error": error}, error
            tx_id = self.relayer_proxy.exec_wallet_batch(dw, nonce, calls)
            return {"transaction_id": tx_id, "dw_address": dw}, None
        except (RelayerProxyError, ValueError, TypeError, KeyError) as e:
            self.logger.error(f"exec_wallet_batch failed: {e}")
            return {"error": str(e)}, str(e)

    def _sweep_dw(
        self, dw_address: Optional[str] = None, token_ids: Optional[list] = None
    ) -> Tuple[Any, Any]:
        """Sweep the DepositWallet's pUSD and position shares back to the Safe.

        "Transfer whatever's there": reads the DW's current pUSD balance and the
        CTF and PositionManager balances for each supplied ``token_ids``,
        then relays a single ``execute`` batch moving every non-zero balance
        DW→Safe through the relayer proxy. The Safe is the canonical store of
        persistent assets, so the bought position must not linger in the
        transient DW (otherwise withdrawal/redeem, which act on the Safe, can
        never see it). Nothing to move is a successful no-op so the round can
        converge after a crash/empty DW.

        :param dw_address: the DW to sweep; defaults to the known DW.
        :param token_ids: position (outcome) token ids whose DW balance to sweep.
        :return: ``({"swept", "amount", "transaction_id"}, error_or_none)``; an error
            has ``OUTCOME_UNKNOWN`` set when the relayer may have taken the batch.
        """
        target_dw = dw_address or self.dw_address
        if not target_dw:
            return {"error": "DepositWallet address not available"}, (
                "DepositWallet address not available"
            )
        try:
            dw = to_checksum_address(target_dw)
            if dw == ZERO_ADDRESS:
                return {"error": "DepositWallet address not available"}, (
                    "DepositWallet address not available"
                )
            calls = []
            swept_collateral = self._erc20_balance_of(self.collateral_address, dw)
            if swept_collateral > 0:
                calls.append(
                    {
                        "target": self.collateral_address,
                        "data": self._encode_erc20_transfer(
                            self.safe_address, swept_collateral
                        ),
                    }
                )
            ledgers = (self.ctf_address, self.position_manager)
            for ledger, token_id in product(ledgers, token_ids or []):
                balance = self._erc1155_balance_of(ledger, dw, token_id)
                if balance > 0:
                    calls.append(
                        {
                            "target": ledger,
                            "data": self._encode_erc1155_safe_transfer(
                                dw, self.safe_address, token_id, balance
                            ),
                        }
                    )
            if not calls:
                return {"swept": False, "amount": 0, "transaction_id": None}, None
            nonce = self._dw_nonce(dw)
        except Exception as e:  # pylint: disable=broad-except  # nothing was sent
            error = self._log_rpc_error(
                f"sweep_dw of {target_dw} failed before sending", e
            )
            return {"error": error}, error
        try:
            tx_id = self.relayer_proxy.exec_wallet_batch(dw, nonce, calls)
        except (RelayerProxyError, ValueError, TypeError) as e:
            self.logger.error(f"sweep_dw failed: {e}")
            response: Dict[str, Any] = {"error": str(e)}
            if isinstance(e, RelayerProxyError) and not e.is_rejection:
                response[OUTCOME_UNKNOWN] = True
            return response, str(e)
        # ``swept`` means the relayer accepted the batch; it can still fail on-chain.
        return {
            "swept": True,
            "amount": swept_collateral,
            "transaction_id": tx_id,
        }, None

    def _extract_dw_from_receipt(self, tx_hash: str) -> Optional[str]:
        """Parse a DepositWallet deploy receipt for the newly created DW.

        The factory's deploy event carries the DW address in ``topic1`` (and
        the owner in ``topic3``); the DW is sourced from the matching factory
        log rather than a relayer response field.

        :param tx_hash: the mined deploy transaction hash.
        :return: the checksummed DW address, or ``None`` if not found.
        """
        try:
            receipt = self.w3.eth.get_transaction_receipt(tx_hash)
        except Exception as e:  # pylint: disable=broad-except
            self._log_rpc_error(f"Could not fetch deploy receipt {tx_hash}", e)
            return None
        # The RPC returns ``None`` (not an exception) when the tx is not yet
        # indexed; treat it as "address not available yet", not a crash.
        if receipt is None:
            return None
        for log in receipt["logs"]:
            address = log["address"]
            topics = log["topics"]
            if address.lower() == DW_FACTORY.lower() and len(topics) >= 2:
                topic1 = topics[1]
                topic1_hex = topic1.hex() if hasattr(topic1, "hex") else str(topic1)
                topic1_hex = topic1_hex.removeprefix("0x")
                return to_checksum_address("0x" + topic1_hex[-40:])
        return None

    def _relayer_tx(
        self, transaction_id: str, is_deploy: bool = False
    ) -> Tuple[Any, Any]:
        """Poll a relayer transaction's mining state (one cooperative shot).

        The behaviour drives the retry/backoff loop; each call returns the
        current state. When the polled tx is a mined DW deploy, the discovered
        DW address is returned and bound as the CLOB funder.

        :param transaction_id: the relayer transaction id to poll.
        :param is_deploy: whether this poll tracks a DW deploy. Only then is the
            receipt scanned for the new DW. Deploy AND ``exec_wallet_batch``
            (approval/sweep) txs both submit ``to=DW_FACTORY``, so an
            approval-batch receipt also carries factory logs — scanning it could
            otherwise bind a non-DW address as the CLOB funder.
        :return: ``({"state", "transaction_hash", "terminal", "ok",
            "dw_address"}, error_or_none)``.
        """
        if not transaction_id:
            # Guard a degenerate poll (e.g. a behaviour bug yielding ``""``):
            # skip the pointless proxy round-trip and surface a clear error.
            return {"error": "transaction_id is required"}, "transaction_id is required"
        try:
            state, tx_hash = self.relayer_proxy.transaction(transaction_id)
            terminal = state in TX_TERMINAL_OK or state in TX_TERMINAL_FAIL
            ok = state in TX_TERMINAL_OK
            dw = None
            if is_deploy and ok and tx_hash:
                dw = self._extract_dw_from_receipt(tx_hash)
                if dw:
                    self._ensure_dw_funder(dw)
            return (
                {
                    "state": state,
                    "transaction_hash": tx_hash,
                    "terminal": terminal,
                    "ok": ok,
                    "dw_address": dw,
                },
                None,
            )
        except RelayerProxyError as e:
            self.logger.error(str(e))
            return {"error": str(e)}, str(e)

    def _set_approval(self) -> Tuple[Any, Any]:
        """Set all required approvals for Polymarket trading.

        Sets approvals for:
        - USDC for CTF Exchange
        - CTF for CTF Exchange
        - USDC for Neg Risk CTF Exchange
        - CTF for Neg Risk CTF Exchange
        - USDC for Neg Risk Adapter
        - CTF for Neg Risk Adapter
        - CTF for CtfCollateralAdapter (redeem)
        - CTF for NegRiskCtfCollateralAdapter (redeem)
        - PositionManager for Router (Protocol V2 redeem)

        :return: Tuple of (transaction_result, error_message)
        """
        try:
            # Check if relayer client is initialized
            if self.relayer_client is None:
                error_msg = "Relayer client not initialized. Enable polymarket_builder_program_enabled in config."
                self.logger.error(error_msg)
                return None, error_msg

            self.logger.info(
                "Creating approval transactions for Polymarket contracts..."
            )

            # Create approval transactions for CTF Exchange
            usdc_approve_ctf = SafeTransaction(
                to=self.collateral_address,
                operation=OperationType.Call,
                data=self._encode_approve(self.ctf_exchange, MAX_UINT256),
                value="0",
            )

            ctf_approve_ctf_exchange = SafeTransaction(
                to=self.ctf_address,
                operation=OperationType.Call,
                data=self._encode_set_approval_for_all(self.ctf_exchange, True),
                value="0",
            )

            # Create approval transactions for Neg Risk CTF Exchange
            usdc_approve_neg_risk = SafeTransaction(
                to=self.collateral_address,
                operation=OperationType.Call,
                data=self._encode_approve(self.neg_risk_ctf_exchange, MAX_UINT256),
                value="0",
            )

            ctf_approve_neg_risk = SafeTransaction(
                to=self.ctf_address,
                operation=OperationType.Call,
                data=self._encode_set_approval_for_all(
                    self.neg_risk_ctf_exchange, True
                ),
                value="0",
            )

            # Create approval transactions for Neg Risk Adapter
            usdc_approve_adapter = SafeTransaction(
                to=self.collateral_address,
                operation=OperationType.Call,
                data=self._encode_approve(self.neg_risk_adapter, MAX_UINT256),
                value="0",
            )

            ctf_approve_adapter = SafeTransaction(
                to=self.ctf_address,
                operation=OperationType.Call,
                data=self._encode_set_approval_for_all(self.neg_risk_adapter, True),
                value="0",
            )

            # Approvals for CtfCollateralAdapter / NegRiskCtfCollateralAdapter.
            # These adapters route redemption through the CTF while unwrapping
            # USDC.e → pUSD on the Safe's behalf. The redeem path receives
            # USDC.e from CTF and pushes pUSD to the Safe — it never pulls any
            # ERC20 from the Safe — so only ERC1155 operator rights on CTF
            # positions are needed.
            ctf_approve_collateral_adapter = SafeTransaction(
                to=self.ctf_address,
                operation=OperationType.Call,
                data=self._encode_set_approval_for_all(
                    self.ctf_collateral_adapter, True
                ),
                value="0",
            )

            ctf_approve_neg_risk_collateral_adapter = SafeTransaction(
                to=self.ctf_address,
                operation=OperationType.Call,
                data=self._encode_set_approval_for_all(
                    self.neg_risk_ctf_collateral_adapter, True
                ),
                value="0",
            )

            position_manager_approve_router = SafeTransaction(
                to=self.position_manager,
                operation=OperationType.Call,
                data=self._encode_set_approval_for_all(self.router, True),
                value="0",
            )

            # Execute all approval transactions together
            transactions = [
                usdc_approve_ctf,
                ctf_approve_ctf_exchange,
                usdc_approve_neg_risk,
                ctf_approve_neg_risk,
                usdc_approve_adapter,
                ctf_approve_adapter,
                ctf_approve_collateral_adapter,
                ctf_approve_neg_risk_collateral_adapter,
                position_manager_approve_router,
            ]

            self.logger.info("Executing all approval transactions...")
            result = self.relayer_client.execute(
                transactions=transactions,
                metadata="Set all Polymarket approvals for Safe",
            )

            transaction_data = result.get_transaction()
            self.logger.info(
                f"All approvals set successfully! Transaction: {transaction_data}"
            )
            return transaction_data, None

        except Exception as e:
            error_msg = f"Error setting approvals: {str(e)}"
            self.logger.exception(error_msg)
            return None, error_msg

    def _check_erc20_allowance(
        self, token_address: str, owner: str, spender: str
    ) -> int:
        """Check ERC20 allowance.

        :param token_address: The ERC20 token address
        :param owner: The owner address
        :param spender: The spender address
        :return: The allowance amount
        """
        allowance_sig = self.w3.keccak(text="allowance(address,address)")[:4].hex()
        data = allowance_sig + encode(["address", "address"], [owner, spender]).hex()
        result = self.w3.eth.call(
            {"to": self.w3.to_checksum_address(token_address), "data": data}
        )
        allowance = int.from_bytes(result, byteorder="big")
        return allowance

    def _check_erc1155_approval(
        self, token_address: str, owner: str, operator: str
    ) -> bool:
        """Check ERC1155 approval.

        :param token_address: The ERC1155 token address
        :param owner: The owner address
        :param operator: The operator address
        :return: True if approved, False otherwise
        """
        is_approved_sig = self.w3.keccak(text="isApprovedForAll(address,address)")[
            :4
        ].hex()
        data = is_approved_sig + encode(["address", "address"], [owner, operator]).hex()
        result = self.w3.eth.call(
            {"to": self.w3.to_checksum_address(token_address), "data": data}
        )
        is_approved = int.from_bytes(result, byteorder="big") == 1
        return is_approved

    def _check_approval(self) -> Tuple[Any, Any]:
        """Check all required approvals for Polymarket trading.

        Checks:
        - USDC allowances for CTF Exchange, Neg Risk CTF Exchange, Neg Risk Adapter
        - CTF approvals for CTF Exchange, Neg Risk CTF Exchange, Neg Risk Adapter,
          CtfCollateralAdapter, NegRiskCtfCollateralAdapter
        - PositionManager approval for Router

        :return: Tuple of (approval_status_dict, error_message)
        """
        try:
            self.logger.info(
                f"Checking approvals for Safe: {self.safe_address} on Polygon..."
            )

            # Check USDC allowances
            usdc_ctf_exchange_allowance = self._check_erc20_allowance(
                self.collateral_address, self.safe_address, self.ctf_exchange
            )
            usdc_neg_risk_allowance = self._check_erc20_allowance(
                self.collateral_address, self.safe_address, self.neg_risk_ctf_exchange
            )
            usdc_adapter_allowance = self._check_erc20_allowance(
                self.collateral_address, self.safe_address, self.neg_risk_adapter
            )

            # Check CTF approvals
            ctf_ctf_exchange_approved = self._check_erc1155_approval(
                self.ctf_address, self.safe_address, self.ctf_exchange
            )
            ctf_neg_risk_approved = self._check_erc1155_approval(
                self.ctf_address, self.safe_address, self.neg_risk_ctf_exchange
            )
            ctf_adapter_approved = self._check_erc1155_approval(
                self.ctf_address, self.safe_address, self.neg_risk_adapter
            )
            ctf_collateral_adapter_approved = self._check_erc1155_approval(
                self.ctf_address, self.safe_address, self.ctf_collateral_adapter
            )
            ctf_neg_risk_collateral_adapter_approved = self._check_erc1155_approval(
                self.ctf_address,
                self.safe_address,
                self.neg_risk_ctf_collateral_adapter,
            )
            position_manager_router_approved = self._check_erc1155_approval(
                self.position_manager, self.safe_address, self.router
            )

            # Build response
            approval_status = {
                "safe_address": self.safe_address,
                "usdc_allowances": {
                    "ctf_exchange": usdc_ctf_exchange_allowance,
                    "neg_risk_ctf_exchange": usdc_neg_risk_allowance,
                    "neg_risk_adapter": usdc_adapter_allowance,
                },
                "ctf_approvals": {
                    "ctf_exchange": ctf_ctf_exchange_approved,
                    "neg_risk_ctf_exchange": ctf_neg_risk_approved,
                    "neg_risk_adapter": ctf_adapter_approved,
                    "ctf_collateral_adapter": ctf_collateral_adapter_approved,
                    "neg_risk_ctf_collateral_adapter": (
                        ctf_neg_risk_collateral_adapter_approved
                    ),
                },
                "position_manager_approvals": {
                    "router": position_manager_router_approved,
                },
                "all_approvals_set": all(
                    [
                        usdc_ctf_exchange_allowance > 0,
                        usdc_neg_risk_allowance > 0,
                        usdc_adapter_allowance > 0,
                        ctf_ctf_exchange_approved,
                        ctf_neg_risk_approved,
                        ctf_adapter_approved,
                        ctf_collateral_adapter_approved,
                        ctf_neg_risk_collateral_adapter_approved,
                        position_manager_router_approved,
                    ]
                ),
            }

            self.logger.info(f"Approval check results: {approval_status}")
            return approval_status, None

        except Exception as e:
            return None, self._log_rpc_error("Error checking approvals", e)

    def _fetch_order_book(self, token_id: str) -> Tuple[Any, Any]:
        """Fetch the order book for a given token from the CLOB.

        v2 ``get_order_book`` returns the raw CLOB response as a plain dict
        (v1 wrapped it in an ``OrderBookSummary`` object); each level is a
        ``{"price": "...", "size": "..."}`` dict.

        A 404 means the token has no book (e.g. its market closed), so it is
        answered as an empty book.

        :param token_id: The CLOB token ID for the outcome.
        :return: Tuple of (order_book_dict, error_string).
        """
        try:
            raw = self.client.get_order_book(token_id)
            raw_asks = (raw.get("asks") if isinstance(raw, dict) else raw.asks) or []
            raw_bids = (raw.get("bids") if isinstance(raw, dict) else raw.bids) or []
            min_order_size = (
                raw.get("min_order_size")
                if isinstance(raw, dict)
                else raw.min_order_size
            )

            def _level_to_dict(level: Any) -> Dict[str, str]:
                if isinstance(level, dict):
                    return {
                        "price": str(level.get("price")),
                        "size": str(level.get("size")),
                    }
                return {"price": str(level.price), "size": str(level.size)}

            return {
                "asks": [_level_to_dict(a) for a in raw_asks],
                "bids": [_level_to_dict(b) for b in raw_bids],
                "min_order_size": (
                    str(min_order_size) if min_order_size is not None else None
                ),
            }, None
        except Exception as e:
            if isinstance(e, PolyApiException) and e.status_code == 404:
                self.logger.info(f"No order book for token {token_id}: {e}")
                return {"asks": [], "bids": [], "min_order_size": None}, None
            error_msg = f"Error fetching order book for token {token_id}: {str(e)}"
            self.logger.exception(error_msg)
            # No status means a transport error; a 5xx is an outage and a 403/451 a
            # network that blocks with a response. A 429 proves it reachable.
            unreachable = isinstance(e, PolyApiException) and (
                e.status_code is None
                or e.status_code >= 500
                or e.status_code in (403, 451)
            )
            return {"error": error_msg, CLOB_UNREACHABLE: unreachable}, error_msg

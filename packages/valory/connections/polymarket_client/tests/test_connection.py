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

"""Tests for the polymarket_client connection."""

import dataclasses
import json
from contextlib import contextmanager
from typing import Any, Dict, Generator, Optional, Tuple
from unittest.mock import MagicMock, patch
from urllib.parse import urlsplit

import pytest
import requests
from eth_abi import decode as abi_decode
from eth_abi import encode as abi_encode
from eth_utils import keccak, to_checksum_address
from hexbytes import HexBytes
from py_clob_client_v2 import ClobClient
from py_clob_client_v2.exceptions import PolyApiException
from web3 import Web3
from web3.exceptions import BadResponseFormat, Web3RPCError

from packages.valory.connections.polymarket_client.connection import (
    API_REQUEST_TIMEOUT,
    CLOB_REQUEST_TYPES,
    CTF_DECIMAL_FACTOR,
    DATA_API_BASE_URL,
    DATA_API_POSITIONS_URL,
    DATA_API_TRADES_URL,
    GAMMA_API_BASE_URL,
    MAX_RATE_LIMIT_SLEEP,
    MAX_UINT256,
    PARENT_COLLECTION_ID,
    POLYMARKET_CATEGORY_TAGS,
    POSITION_FIELDS_V2_TO_V1,
    PolymarketClientConnection,
    RATE_LIMIT_RETRY_DELAY,
    RETRY_DELAY,
    SIGNATURE_TYPE_POLY_1271,
    SIGNATURE_TYPE_POLY_GNOSIS_SAFE,
    SrrDialogues,
    V2_BALANCE_KEY,
    _bool_param,
    _validate_builder_code,
)
from packages.valory.connections.polymarket_client.request_types import (
    CLOB_UNREACHABLE,
    RequestType,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

CONNECTION_MODULE = "packages.valory.connections.polymarket_client.connection"
SAFE_ADDRESS = "0x0000000000000000000000000000000000000001"
COLLATERAL_ADDRESS = "0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB"  # pUSD (v2)
USDC_E_ADDRESS = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"  # legacy wrap source
COLLATERAL_ONRAMP_ADDRESS = "0x93070a847efEf7F70739046A929D47a521F5B8ee"
CTF_ADDRESS = "0x4D97DCd97eC945f40cF65F87097ACe5EA0476045"
CTF_EXCHANGE = "0xE111180000d2663C0091e4f400237545B87B996B"  # v2
NEG_RISK_CTF_EXCHANGE = "0xe2222d279d744050d28e00520010520000310F59"  # v2
NEG_RISK_ADAPTER = "0xd91E80cF2E7be2e162c6513ceD06f1dD0dA35296"
CTF_COLLATERAL_ADAPTER = "0xAdA100Db00Ca00073811820692005400218FcE1f"
NEG_RISK_CTF_COLLATERAL_ADAPTER = "0xadA2005600Dec949baf300f4C6120000bDB6eAab"
POSITION_MANAGER = "0x006F54F7f9A22e0000CC2AB60031000000ae9fEF"  # Protocol V2
ROUTER = "0x12121212006e4CD160D18e3f00711DA5c3372600"  # Protocol V2


class _TestableConnection(PolymarketClientConnection):
    """Shadows the read-only AEA configuration property with a plain instance attribute."""

    configuration = None  # type: ignore[assignment]


def _make_connection() -> _TestableConnection:
    """Create a _TestableConnection instance bypassing __init__ (pragma: no cover).

    We bypass __init__ (which is marked pragma: no cover) and directly set instance
    attributes needed for testing. Shadowing the read-only AEA 'configuration'
    property at class level allows direct assignment on the instance.

    :return: a fully-stubbed connection instance ready for unit tests
    """
    conn = object.__new__(_TestableConnection)
    conn.logger = MagicMock()
    conn.client = MagicMock()
    conn.relayer_client = MagicMock()
    conn.relayer_proxy = MagicMock()
    conn.dw_address = None
    conn._client_funder = SAFE_ADDRESS
    conn._host = "https://clob.example"
    conn._chain_id = 137
    conn.builder_config = None
    conn.w3 = MagicMock()
    conn.collateral_address = COLLATERAL_ADDRESS
    conn.usdc_e_address = USDC_E_ADDRESS
    conn.collateral_onramp_address = COLLATERAL_ONRAMP_ADDRESS
    conn.ctf_address = CTF_ADDRESS
    conn.ctf_exchange = CTF_EXCHANGE
    conn.neg_risk_ctf_exchange = NEG_RISK_CTF_EXCHANGE
    conn.neg_risk_adapter = NEG_RISK_ADAPTER
    conn.ctf_collateral_adapter = CTF_COLLATERAL_ADAPTER
    conn.neg_risk_ctf_collateral_adapter = NEG_RISK_CTF_COLLATERAL_ADAPTER
    conn.position_manager = POSITION_MANAGER
    conn.router = ROUTER
    conn.clob_version = "v2"
    conn.dialogues = MagicMock()
    configuration_mock = MagicMock()
    safe_contract_addresses = {"polygon": SAFE_ADDRESS}
    configuration_mock.config.get.side_effect = lambda key, *args, **kwargs: (
        safe_contract_addresses
        if key == "safe_contract_addresses"
        else args[0] if args else None
    )
    conn.configuration = configuration_mock
    return conn


# ---------------------------------------------------------------------------
# SrrDialogues
# ---------------------------------------------------------------------------


class TestSrrDialogues:
    """Tests for SrrDialogues."""

    def test_role_from_first_message(self) -> None:
        """The role is always CONNECTION; verified by invoking the dialogue creation path."""
        from packages.valory.protocols.srr.dialogues import SrrDialogue
        from packages.valory.protocols.srr.message import SrrMessage

        conn_id = "valory/polymarket_client:0.1.0"
        dialogues = SrrDialogues(connection_id=conn_id)

        # Creating a dialogue invokes the inner role_from_first_message callback (line 103)
        # create() returns (message, dialogue)
        msg, dialogue = dialogues.create(
            counterparty="some_skill",
            performative=SrrMessage.Performative.REQUEST,
            payload="{}",
        )
        assert dialogue is not None
        # The connection should be the role
        assert dialogue.role == SrrDialogue.Role.CONNECTION

    def test_connection_id_passed_to_parent(self) -> None:
        """Test that connection_id is consumed and not forwarded as a kwarg."""
        mock_id = MagicMock()
        mock_id.__str__ = lambda s: "valory/polymarket_client:0.1.0"
        dialogues = SrrDialogues(connection_id=mock_id)
        assert dialogues is not None


# ---------------------------------------------------------------------------
# safe_address property
# ---------------------------------------------------------------------------


class TestSafeAddressProperty:
    """Tests for the safe_address property."""

    def test_safe_address_returns_polygon(self) -> None:
        """Test safe_address reads from configuration."""
        conn = _make_connection()
        # The property reads config.get("safe_contract_addresses").get("polygon")
        conn.configuration.config.get.return_value = {"polygon": SAFE_ADDRESS}
        assert conn.safe_address == SAFE_ADDRESS


# ---------------------------------------------------------------------------
# main / on_connect / on_disconnect
# ---------------------------------------------------------------------------


class TestLifecycleMethods:
    """Tests for main, on_connect, on_disconnect."""

    def test_main_does_not_raise(self) -> None:
        """main() is a no-op; verify it returns None without error."""
        conn = _make_connection()
        result = conn.main()
        assert result is None

    def test_on_connect_does_not_raise(self) -> None:
        """on_connect() is a no-op; verify it returns None without error."""
        conn = _make_connection()
        result = conn.on_connect()
        assert result is None

    def test_on_disconnect_does_not_raise(self) -> None:
        """on_disconnect() is a no-op; verify it returns None without error."""
        conn = _make_connection()
        result = conn.on_disconnect()
        assert result is None


# ---------------------------------------------------------------------------
# on_send
# ---------------------------------------------------------------------------


class TestOnSend:
    """Tests for on_send."""

    def _make_envelope(self, payload: dict) -> Any:
        """Create a mock envelope with the given payload."""
        from packages.valory.protocols.srr.message import SrrMessage

        envelope = MagicMock()
        message = MagicMock(spec=SrrMessage)
        message.performative = SrrMessage.Performative.REQUEST
        message.payload = json.dumps(payload)
        envelope.message = message
        return envelope

    def test_on_send_routes_request(self) -> None:
        """on_send calls _route_request and puts a response envelope back.

        Critically, the response envelope must swap to/sender so the reply
        is addressed back to the original caller.
        """
        conn = _make_connection()
        from packages.valory.protocols.srr.message import SrrMessage

        # Set up dialogue mock
        dialogue_mock = MagicMock()
        response_msg = MagicMock(spec=SrrMessage)
        # Envelope consistency checks require message.to == envelope.sender
        response_msg.to = "sender_address"
        response_msg.sender = "receiver_address"
        dialogue_mock.reply.return_value = response_msg
        conn.dialogues.update.return_value = dialogue_mock

        # Mock _route_request
        conn._route_request = MagicMock(return_value=({"result": "ok"}, ""))
        conn.put_envelope = MagicMock()

        envelope = self._make_envelope({"request_type": "fetch_markets", "params": {}})
        # Envelope requires string addresses
        envelope.sender = "sender_address"
        envelope.to = "receiver_address"
        envelope.context = None
        conn.on_send(envelope)

        conn._route_request.assert_called_once()
        conn.put_envelope.assert_called_once()

        # Verify the response envelope addresses are correctly swapped:
        # the reply must go back to the original sender
        sent_envelope = conn.put_envelope.call_args[0][0]
        assert sent_envelope.to == "sender_address"  # reply goes to original sender
        assert sent_envelope.sender == "receiver_address"  # from the connection

    def test_on_send_wrong_performative_logs_error(self) -> None:
        """on_send logs error and returns early when performative is not REQUEST."""
        conn = _make_connection()
        from packages.valory.protocols.srr.message import SrrMessage

        envelope = MagicMock()
        message = MagicMock(spec=SrrMessage)
        message.performative = SrrMessage.Performative.RESPONSE  # wrong performative
        message.payload = json.dumps({})
        envelope.message = message

        conn.dialogues.update.return_value = MagicMock()
        conn.put_envelope = MagicMock()

        conn.on_send(envelope)
        conn.logger.error.assert_called_once()
        conn.put_envelope.assert_not_called()


# ---------------------------------------------------------------------------
# _route_request
# ---------------------------------------------------------------------------


class TestRouteRequest:
    """Tests for _route_request."""

    def test_missing_request_type_returns_error(self) -> None:
        """Missing request_type key returns an error tuple."""
        conn = _make_connection()
        response, error = conn._route_request({})
        assert response is None
        assert "Missing 'request_type'" in error

    def test_invalid_request_type_returns_error(self) -> None:
        """An unrecognised request type returns an error tuple."""
        conn = _make_connection()
        response, error = conn._route_request({"request_type": "nonexistent_type"})
        assert response is None
        assert "not supported" in error

    def test_valid_request_type_is_dispatched(self) -> None:
        """A valid request_type calls the correct handler."""
        conn = _make_connection()
        conn._fetch_markets = MagicMock(return_value=({"cat": []}, None))
        response, error = conn._route_request(
            {"request_type": RequestType.FETCH_MARKETS.value, "params": {}}
        )
        conn._fetch_markets.assert_called_once_with()
        assert error == ""

    def test_handler_error_wrapped_in_dict(self) -> None:
        """When handler returns an error string, the response is wrapped."""
        conn = _make_connection()
        conn._fetch_markets = MagicMock(return_value=(None, "some error from API"))
        response, error = conn._route_request(
            {"request_type": RequestType.FETCH_MARKETS.value, "params": {}}
        )
        assert response == {"error": "some error from API"}
        assert error == "some error from API"

    def test_handler_error_preserves_response_dict_keys(self) -> None:
        """A handler-returned response dict is not clobbered by the error wrap.

        ``_place_bet`` returns ``signed_order_json`` in its error response so the
        caller can cache the signed order and retry without re-signing. The
        router must preserve those extra keys rather than overwriting the dict.
        """
        conn = _make_connection()
        handler_response = {
            "error": "duplicate order",
            "signed_order_json": '{"cached": "order"}',
        }
        conn._place_bet = MagicMock(return_value=(handler_response, "duplicate order"))
        response, error = conn._route_request(
            {
                "request_type": RequestType.PLACE_BET.value,
                "params": {"token_id": "t", "amount": 1.0},  # nosec B105
            }
        )
        assert error == "duplicate order"
        assert response["error"] == "duplicate order"
        assert response["signed_order_json"] == '{"cached": "order"}'

    def test_type_error_in_handler_returns_error(self) -> None:
        """Test that TypeError from handler (bad params) is caught and returned."""
        conn = _make_connection()
        conn._place_bet = MagicMock(side_effect=TypeError("bad args"))
        response, error = conn._route_request(
            {"request_type": RequestType.PLACE_BET.value, "params": {}}
        )
        assert response is None
        assert "Invalid parameters" in error

    def test_generic_exception_in_handler_returns_error(self) -> None:
        """A generic exception from the handler is caught."""
        conn = _make_connection()
        conn._check_approval = MagicMock(side_effect=RuntimeError("oops"))
        response, error = conn._route_request(
            {
                "request_type": RequestType.CHECK_APPROVAL.value,
                "params": {},
            }
        )
        assert response is None
        assert "Error executing" in error

    @pytest.mark.parametrize("request_type", list(RequestType))
    def test_all_request_types_have_handler(self, request_type: RequestType) -> None:
        """Every RequestType member maps to a handler method."""
        conn = _make_connection()
        # Mock every real handler to avoid side-effects
        for method in [
            "_place_bet",
            "_quote_buy",
            "_fetch_markets",
            "_fetch_market_by_slug",
            "_get_positions",
            "_fetch_all_positions",
            "_get_trades",
            "_fetch_all_trades",
            "_redeem_positions",
            "_set_approval",
            "_check_approval",
            "_fetch_order_book",
            "_check_closed_markets",
            "_sell_position",
            "_get_order",
            "_deploy_dw",
            "_exec_wallet_batch",
            "_sweep_dw",
            "_relayer_tx",
        ]:
            setattr(conn, method, MagicMock(return_value=({"ok": True}, None)))

        response, error = conn._route_request(
            {"request_type": request_type.value, "params": {}}
        )
        assert error == ""


# ---------------------------------------------------------------------------
# _test_connection
# ---------------------------------------------------------------------------


class TestTestConnection:
    """Tests for _test_connection."""

    def test_returns_true_on_success(self) -> None:
        """Returns True when client.get_ok() succeeds."""
        conn = _make_connection()
        conn.client.get_ok.return_value = True
        assert conn._test_connection() is True

    def test_returns_false_on_exception(self) -> None:
        """Returns False when client.get_ok() raises."""
        conn = _make_connection()
        conn.client.get_ok.side_effect = Exception("network error")
        assert conn._test_connection() is False


# ---------------------------------------------------------------------------
# _ensure_clob_client
# ---------------------------------------------------------------------------


class TestEnsureClobClient:
    """Tests for building the CLOB client lazily when the CLOB is unreachable."""

    DW = "0x00000000000000000000000000000000000000d1"

    def test_existing_client_is_kept(self) -> None:
        """A built client is not rebuilt."""
        conn = _make_connection()
        before = conn.client
        with patch.object(_TestableConnection, "_build_clob_client") as build:
            assert conn._ensure_clob_client() is None
        build.assert_not_called()
        assert conn.client is before

    def test_builds_with_safe_funder_before_the_dw_is_known(self) -> None:
        """Without a DepositWallet the client is bootstrapped on the Safe."""
        conn = _make_connection()
        conn.client = None
        conn._client_funder = None
        new_client = MagicMock()
        with patch.object(
            _TestableConnection, "_build_clob_client", return_value=new_client
        ) as build:
            assert conn._ensure_clob_client() is None
        build.assert_called_once_with(
            funder=SAFE_ADDRESS, signature_type=SIGNATURE_TYPE_POLY_GNOSIS_SAFE
        )
        assert conn.client is new_client
        assert conn._client_funder == SAFE_ADDRESS

    def test_builds_with_dw_funder_once_the_dw_is_known(self) -> None:
        """A DepositWallet learned while the CLOB was down becomes the funder."""
        conn = _make_connection()
        conn.client = None
        conn._client_funder = None
        conn.dw_address = self.DW
        with patch.object(
            _TestableConnection, "_build_clob_client", return_value=MagicMock()
        ) as build:
            assert conn._ensure_clob_client() is None
        build.assert_called_once_with(
            funder=self.DW, signature_type=SIGNATURE_TYPE_POLY_1271
        )
        assert conn._client_funder == self.DW

    def test_build_failure_leaves_no_client(self) -> None:
        """A failed build is reported, not raised, and leaves no client."""
        conn = _make_connection()
        conn.client = None
        conn._client_funder = None
        with patch.object(
            _TestableConnection,
            "_build_clob_client",
            side_effect=requests.exceptions.ConnectionError("reset by peer"),
        ):
            error = conn._ensure_clob_client()
        assert error is not None
        assert "reset by peer" in error
        assert conn.client is None
        assert conn._client_funder is None

    @pytest.mark.parametrize("request_type", sorted(CLOB_REQUEST_TYPES, key=str))
    def test_clob_request_without_client_returns_error(
        self, request_type: RequestType
    ) -> None:
        """A CLOB request answers with an error when the client cannot be built."""
        conn = _make_connection()
        conn.client = None
        handler = MagicMock(return_value=({"ok": True}, None))
        for method in (
            "_place_bet",
            "_quote_buy",
            "_sell_position",
            "_get_order",
            "_fetch_order_book",
        ):
            setattr(conn, method, handler)
        with patch.object(
            _TestableConnection,
            "_build_clob_client",
            side_effect=requests.exceptions.ConnectionError("reset by peer"),
        ):
            response, error = conn._route_request(
                {"request_type": request_type.value, "params": {}}
            )
        handler.assert_not_called()
        assert response == {"error": error, CLOB_UNREACHABLE: True}
        assert "reset by peer" in error

    def test_clob_request_builds_the_missing_client(self) -> None:
        """The first CLOB request after the CLOB comes back builds the client."""
        conn = _make_connection()
        conn.client = None
        new_client = MagicMock()
        new_client.get_order_book.return_value = {"asks": [], "bids": []}
        with patch.object(
            _TestableConnection, "_build_clob_client", return_value=new_client
        ):
            response, error = conn._route_request(
                {
                    "request_type": RequestType.FETCH_ORDER_BOOK.value,
                    "params": {"token_id": "t"},
                }
            )
        assert error == ""
        assert response["asks"] == []
        new_client.get_order_book.assert_called_once_with("t")

    def test_non_clob_request_does_not_need_the_client(self) -> None:
        """Gamma and data-API requests are served without a CLOB client."""
        conn = _make_connection()
        conn.client = None
        conn._fetch_markets = MagicMock(return_value=({"cat": []}, None))
        with patch.object(_TestableConnection, "_build_clob_client") as build:
            response, error = conn._route_request(
                {"request_type": RequestType.FETCH_MARKETS.value, "params": {}}
            )
        build.assert_not_called()
        assert error == ""

    def test_closed_check_does_not_need_the_client(self) -> None:
        """The closed check reads Gamma only, so it runs while the CLOB is down."""
        conn = _make_connection()
        conn.client = None
        conn._request_with_retries = MagicMock(return_value=([], None))
        with patch.object(_TestableConnection, "_build_clob_client") as build:
            response, error = conn._route_request(
                {
                    "request_type": RequestType.CHECK_CLOSED_MARKETS.value,
                    "params": {"market_ids": ["1"]},
                }
            )
        build.assert_not_called()
        assert error == ""
        assert response == {"closed_ids": [], "unchecked_ids": []}


# ---------------------------------------------------------------------------
# _place_bet
# ---------------------------------------------------------------------------


class TestPlaceBet:
    """Tests for _place_bet."""

    @staticmethod
    def _make_signed_order_v2() -> "object":
        """Build a real SignedOrderV2 instance for serialization round-trips."""
        from py_clob_client_v2.order_utils import Side
        from py_clob_client_v2.order_utils.model.order_data_v2 import SignedOrderV2
        from py_clob_client_v2.order_utils.model.signature_type_v2 import (
            SignatureTypeV2,
        )

        return SignedOrderV2(
            salt="1",
            maker="0x0000000000000000000000000000000000000001",
            signer="0x0000000000000000000000000000000000000002",
            tokenId="tok",
            makerAmount="10",
            takerAmount="5",
            side=Side.BUY,
            signatureType=SignatureTypeV2.POLY_GNOSIS_SAFE,
            timestamp="1700000000000",
            metadata="0x" + "00" * 32,
            builder="0x" + "00" * 32,
            expiration="0",
            signature="0xdeadbeef",
        )

    def test_place_bet_success_no_cache(self) -> None:
        """Places bet from scratch (no cached order) and returns response.

        The response must include 'signed_order_json' with the v2 cache marker
        so the caller can retry with the same order if the submission fails.
        """
        conn = _make_connection()
        _arm_preflight(conn)
        signed = self._make_signed_order_v2()
        conn.client.create_market_order.return_value = signed
        conn.client.post_order.return_value = {"status": "matched"}

        response, error = conn._place_bet(token_id="tok123", amount=10.0)  # nosec B106
        assert error is None
        conn.client.create_market_order.assert_called_once()
        conn.client.post_order.assert_called_once()
        # Signed-order JSON must be embedded and marked as v2 for the
        # cache-invalidation guard in _place_bet.
        assert "signed_order_json" in response
        cached_dict = json.loads(response["signed_order_json"])
        assert cached_dict["clob_version"] == "v2"
        assert cached_dict["timestamp"] == "1700000000000"

    def test_v1_order_unchanged(self) -> None:
        """A V1 market order still names its token id and no V3 position id.

        The SDK signs a token-id order with the CLOB-reported domain version,
        so the connection passes the order args and nothing else.
        """
        conn = _make_connection()
        _arm_preflight(conn)
        conn.client.create_market_order.return_value = self._make_signed_order_v2()
        conn.client.post_order.return_value = {"status": "matched"}

        _, error = conn._place_bet(token_id="tok123", amount=10.0)  # nosec B106
        assert error is None
        (order_args,), kwargs = conn.client.create_market_order.call_args
        assert kwargs == {}
        assert order_args.token_id == "tok123"
        assert getattr(order_args, "position_id", "absent") is None

    def test_place_bet_with_cached_v2_order(self) -> None:
        """Uses cached v2 signed order instead of creating a new one."""
        conn = _make_connection()
        from packages.valory.connections.polymarket_client.connection import (
            _serialize_signed_order_v2,
        )

        cached = _serialize_signed_order_v2(self._make_signed_order_v2())
        cached_json = json.dumps(cached)
        conn.client.post_order.return_value = {"status": "matched"}

        response, error = conn._place_bet(
            token_id="tok123",
            amount=10.0,
            cached_signed_order_json=cached_json,  # nosec B106
        )
        # Must reuse the cached order — no resign.
        conn.client.create_market_order.assert_not_called()
        assert error is None
        assert response is not None
        assert response["signed_order_json"] == cached_json

    def test_place_bet_drops_v1_cache_and_resigns(self) -> None:
        """v1-shaped cache (no ``clob_version`` marker) is dropped; order resigned."""
        conn = _make_connection()
        _arm_preflight(conn)
        v1_cached = {
            "salt": "1",
            "maker": "0x0",
            "tokenId": "tok",
            "makerAmount": "10",
            "takerAmount": "5",
            "side": 0,
            "signatureType": 2,
            "nonce": "0",
            "expiration": "0",
            "taker": "0x0",
            "feeRateBps": "0",
            "signature": "0xdeadbeef",
        }
        conn.client.create_market_order.return_value = self._make_signed_order_v2()
        conn.client.post_order.return_value = {"status": "matched"}

        response, error = conn._place_bet(
            token_id="tok123",
            amount=10.0,
            cached_signed_order_json=json.dumps(v1_cached),  # nosec B106
        )
        # The v1 entry must be discarded and a fresh v2 order signed.
        conn.client.create_market_order.assert_called_once()
        assert error is None
        assert json.loads(response["signed_order_json"])["clob_version"] == "v2"

    def test_place_bet_unparseable_cache_resigns(self) -> None:
        """Garbage cache JSON: warn and fall through to fresh signing."""
        conn = _make_connection()
        _arm_preflight(conn)
        conn.client.create_market_order.return_value = self._make_signed_order_v2()
        conn.client.post_order.return_value = {"status": "matched"}

        response, error = conn._place_bet(
            token_id="tok123",
            amount=10.0,
            cached_signed_order_json="not-json{{",  # nosec B106
        )
        conn.client.create_market_order.assert_called_once()
        assert error is None
        assert json.loads(response["signed_order_json"])["clob_version"] == "v2"

    def test_place_bet_error_before_the_post_is_not_marked_posted(self) -> None:
        """An error raised while signing never reached the CLOB as an order."""
        from py_clob_client_v2.exceptions import PolyApiException

        conn = _make_connection()
        _arm_preflight(conn)
        exc = PolyApiException(error_msg={"error": "tick size lookup failed"})
        exc.status_code = 404
        conn.client.create_market_order.side_effect = exc

        response, error = conn._place_bet(token_id="tok123", amount=5.0)  # nosec B106

        assert error == "tick size lookup failed"
        assert response == {"error": "tick size lookup failed"}
        conn.client.post_order.assert_not_called()

    @staticmethod
    def _post_error(status_code: Any, message: str) -> Any:
        """Build the SDK exception ``post_order`` raises for a CLOB answer."""
        from py_clob_client_v2.exceptions import PolyApiException

        exc = PolyApiException(error_msg={"error": message})
        exc.status_code = status_code
        return exc

    def _post_and_fail(self, exc: Any) -> Tuple[Dict[str, Any], str]:
        """Run ``_place_bet`` with ``post_order`` raising ``exc``."""
        conn = _make_connection()
        _arm_preflight(conn)
        conn.client.create_market_order.return_value = self._make_signed_order_v2()
        conn.client.post_order.side_effect = exc
        return conn._place_bet(token_id="tok123", amount=5.0)  # nosec B106

    def test_place_bet_fok_kill_is_definite_and_not_cached(self) -> None:
        """A killed FOK order is an answer: flag it, and hand back no order to resend."""
        response, error = self._post_and_fail(
            self._post_error(
                400,
                "order couldn't be fully filled. FOK orders are fully filled or killed.",
            )
        )

        assert "couldn't be fully filled" in error
        assert response["posted"] is True
        assert response["fok_killed"] is True
        assert "retryable" not in response
        assert "signed_order_json" not in response

    def test_place_bet_other_4xx_is_definite_and_not_cached(self) -> None:
        """A rejection other than a kill is still a definite answer."""
        response, _ = self._post_and_fail(
            self._post_error(400, "order 0xabc is invalid. Duplicated.")
        )

        assert response["posted"] is True
        assert "fok_killed" not in response
        assert "retryable" not in response
        assert "signed_order_json" not in response

    @pytest.mark.parametrize("status_code", [None, 302, 429, 500, 502, 504])
    def test_place_bet_unanswered_post_keeps_the_order_for_a_resend(
        self, status_code: Any
    ) -> None:
        """No reply, a 5xx, a 429 or an odd status may hide a match or a refusal."""
        response, _ = self._post_and_fail(self._post_error(status_code, "boom"))

        assert response["posted"] is True
        assert response["retryable"] is True
        assert json.loads(response["signed_order_json"])["clob_version"] == "v2"

    @pytest.mark.parametrize("status_code", [401, 403, 451])
    def test_place_bet_other_4xx_statuses_are_definite_rejections(
        self, status_code: int
    ) -> None:
        """Every 4xx other than 429 is a definite answer: not resent (D11)."""
        response, _ = self._post_and_fail(self._post_error(status_code, "Forbidden"))

        assert response["posted"] is True
        assert "retryable" not in response
        assert "clob_unreachable" not in response
        assert "signed_order_json" not in response

    def test_place_bet_no_reply_as_the_sdk_raises_it_is_retryable(self) -> None:
        """The SDK's transport failure carries a plain string and no status code."""
        from py_clob_client_v2.exceptions import PolyApiException

        response, error = self._post_and_fail(
            PolyApiException(error_msg="Request exception!")
        )

        assert error.startswith("Error placing bet:")
        assert "Request exception!" in error
        assert response["posted"] is True
        assert response["retryable"] is True
        assert "signed_order_json" in response

    def test_place_bet_below_minimum_on_a_5xx_is_still_not_retryable(self) -> None:
        """The amount is signed in, so a minimum-size refusal can only repeat."""
        response, _ = self._post_and_fail(
            self._post_error(
                500, "invalid amount for a marketable BUY order, min size: 1"
            )
        )

        assert response["below_minimum"] is True
        assert "retryable" not in response
        assert "signed_order_json" not in response

    def test_place_bet_poly_api_exception_non_dict_error(self) -> None:
        """Check that a PolyApiException with non-dict error_msg falls to the generic branch."""
        from py_clob_client_v2.exceptions import PolyApiException

        conn = _make_connection()
        _arm_preflight(conn)
        exc = PolyApiException(error_msg="plain string error")
        conn.client.create_market_order.side_effect = exc

        response, error = conn._place_bet(token_id="tok123", amount=5.0)  # nosec B106
        assert error is not None
        assert error.startswith("Error placing bet:")
        assert "error" in response

    def test_place_bet_post_order_none_response(self) -> None:
        """When post_order returns None, response is None but no crash."""
        conn = _make_connection()
        _arm_preflight(conn)
        conn.client.create_market_order.return_value = self._make_signed_order_v2()
        conn.client.post_order.return_value = None

        response, error = conn._place_bet(token_id="tok123", amount=5.0)  # nosec B106
        assert error is None
        assert response is None


# ---------------------------------------------------------------------------
# minimum-order-size sizing: _buy_sizing / _below_minimum_reason / _quote_buy
# ---------------------------------------------------------------------------


def _stub_sizing_client(conn: Any, price: float, fee_rate: float) -> None:
    """Make ``conn.client`` size a buy like the SDK does: fee out of the balance.

    Mirrors ``adjust_buy_amount_for_fees``: the fee is charged on
    ``min(amount, balance)`` and subtracted only when the balance cannot cover
    ``amount + fee``. Modelling it any other way would let a test pass on
    arithmetic the real SDK never performs.

    :param conn: the connection whose client to stub.
    :param price: the fill price to report.
    :param fee_rate: the fee as a fraction of the spend.
    """
    conn.client.calculate_market_price.return_value = price

    def adjust(
        _token_id: str,
        amount: float,
        _price: float,
        balance: float,
        _builder_code: Any = None,
    ) -> float:
        fee = min(amount, balance) * fee_rate
        if balance <= amount + fee:
            return max(balance - fee, 0.0)
        return amount

    conn.client._adjust_buy_amount_for_balance.side_effect = adjust


def _arm_preflight(conn: Any) -> None:
    """Give `conn` a funded DW and a real fee model.

    Left unstubbed, the MagicMock client makes every sizing figure 1.0, landing
    the order exactly on ``MIN_MARKETABLE_USD`` and clearing the gate only
    because the comparison is ``>=``.

    :param conn: the connection to stub.
    """
    conn._read_dw_collateral_balance = MagicMock(return_value=100.0)
    _stub_sizing_client(conn, price=0.5, fee_rate=0.02)


class TestBuySizing:
    """Tests for the CLOB minimum-order-size preflight."""

    def test_buy_sizing_measures_fee_and_spendable(self) -> None:
        """The fee is what the SDK will not spend when balance == amount."""
        conn = _make_connection()
        _stub_sizing_client(conn, price=0.5, fee_rate=0.02)

        sizing = conn._buy_sizing("tok", amount=10.0, balance=100.0)

        assert sizing.price == 0.5
        # balance == amount at full size, so the fee is carved out: 10 - 9.8.
        assert sizing.fee == pytest.approx(0.2)
        # Against a fat balance nothing is carved out, so the whole spend lands.
        assert sizing.spendable == pytest.approx(10.0)

    def test_buy_sizing_caps_spendable_at_the_amount(self) -> None:
        """A bet under the minimum is affordable in full and still refused.

        ``affordable`` alone would report the full $0.50 as spendable, so the
        cap at ``amount`` is what makes the too-small bet visible at all.
        """
        conn = _make_connection()
        _stub_sizing_client(conn, price=0.5, fee_rate=0.02)

        sizing = conn._buy_sizing("tok", amount=0.5, balance=100.0)

        assert sizing.spendable == pytest.approx(0.5)

    def test_buy_sizing_returns_none_when_the_book_is_unreadable(self) -> None:
        """An unpriceable market yields None so the caller falls through."""
        conn = _make_connection()
        conn.client.calculate_market_price.side_effect = ValueError("no book")

        assert conn._buy_sizing("tok", amount=10.0, balance=100.0) is None
        conn.logger.warning.assert_called_once()
        conn.logger.error.assert_not_called()

    def test_buy_sizing_logs_an_unexpected_error_loudly(self) -> None:
        """A bug here silently disables the gate, so it must not be a warning.

        An SDK rename would raise AttributeError and degrade to "no preflight",
        reintroducing the fee-shrink this gate exists to catch.
        """
        conn = _make_connection()
        conn.client.calculate_market_price.side_effect = AttributeError("renamed")

        assert conn._buy_sizing("tok", amount=10.0, balance=100.0) is None
        conn.logger.error.assert_called_once()
        conn.logger.warning.assert_not_called()

    def test_buy_sizing_without_a_balance_still_measures_the_fee(self) -> None:
        """An unreadable balance costs the verdict, not the fee.

        The top-up needs the fee to size its reserve; losing it to a transient
        RPC failure would under-fund the DepositWallet and recreate the bug.
        """
        conn = _make_connection()
        _stub_sizing_client(conn, price=0.5, fee_rate=0.02)

        sizing = conn._buy_sizing("tok", amount=10.0, balance=None)

        assert sizing.fee == pytest.approx(0.2)
        assert sizing.spendable is None
        assert conn._below_minimum_reason(10.0, sizing.spendable) is None

    def test_buy_sizing_passes_the_builder_code(self) -> None:
        """The builder taker fee is part of the reserve, so it must be priced."""
        conn = _make_connection()
        conn.builder_config = MagicMock(builder_code="0x" + "11" * 32)
        _stub_sizing_client(conn, price=0.5, fee_rate=0.0)

        conn._buy_sizing("tok", amount=10.0, balance=100.0)

        for call in conn.client._adjust_buy_amount_for_balance.call_args_list:
            assert call.args[4] == "0x" + "11" * 32

    def test_below_minimum_reason_clears_above_the_minimum(self) -> None:
        """No reason is given for an order the venue would accept."""
        conn = _make_connection()
        assert conn._below_minimum_reason(2.0, 1.5) is None

    def test_below_minimum_reason_names_a_too_small_bet(self) -> None:
        """A sub-$1 bet is told to raise itself, not to add funds."""
        conn = _make_connection()
        reason = conn._below_minimum_reason(0.5, 0.5)
        assert "the bet itself" in reason
        assert "will not help" in reason

    def test_below_minimum_reason_names_the_fee_shrink(self) -> None:
        """A bet the fee drags under the floor is told to fund the fee."""
        conn = _make_connection()
        reason = conn._below_minimum_reason(1.0, 0.98)
        assert "taker fee" in reason
        assert "needs the fee on top" in reason

    def test_quote_buy_reports_the_fee_to_reserve(self) -> None:
        """The top-up's quote carries the fee and the funded total."""
        conn = _make_connection()
        conn._read_dw_collateral_balance = MagicMock(return_value=1.0)
        _stub_sizing_client(conn, price=0.98, fee_rate=0.02)

        quote, error = conn._quote_buy(token_id="tok", amount=1.0, funder=SAFE_ADDRESS)

        assert error is None
        assert quote["fee_usd"] == pytest.approx(0.02)
        assert quote["required_usd"] == pytest.approx(1.02)
        # Funded with exactly the bet, the order lands at 0.98 — under the floor.
        assert quote["blocked"] is True
        assert "taker fee" in quote["blocked_reason"]

    def test_quote_buy_without_deposit_wallet(self) -> None:
        """A service with no DepositWallet still gets the price and fee for its size."""
        conn = _make_connection()
        conn.client = None
        conn._client_funder = None
        built = MagicMock()
        conn._read_dw_collateral_balance = MagicMock(
            wraps=conn._read_dw_collateral_balance
        )

        def priced_client(**_: Any) -> Any:
            conn.client = built
            _stub_sizing_client(conn, price=0.42, fee_rate=0.02)
            return built

        conn._build_clob_client = MagicMock(side_effect=priced_client)

        quote, error = conn._route_request(
            {
                "request_type": "quote_buy",
                "params": {"token_id": "tok", "amount": 100.0},
            }
        )

        assert error == ""
        assert quote["price"] == 0.42
        assert quote["fee_usd"] == pytest.approx(2.0)
        assert quote["blocked"] is False
        assert conn.dw_address is None
        conn._read_dw_collateral_balance.assert_called_once_with(None)
        conn.w3.eth.call.assert_not_called()
        built.post_order.assert_not_called()

    def test_quote_buy_degrades_when_unpriceable(self) -> None:
        """An unreadable book yields a fee-less quote, never a block."""
        conn = _make_connection()
        conn._read_dw_collateral_balance = MagicMock(return_value=1.0)
        conn.client.calculate_market_price.side_effect = Exception("no book")

        quote, error = conn._quote_buy(token_id="tok", amount=1.0)

        assert error is None
        assert quote["fee_usd"] is None
        assert quote["blocked"] is False

    def test_place_bet_refuses_an_under_minimum_order(self) -> None:
        """The doomed order is never signed, posted, or handed back for caching.

        Withholding ``signed_order_json`` is the half that breaks the loop: a
        cached rejection is replayed on every pass through the round.
        """
        conn = _make_connection()
        conn._read_dw_collateral_balance = MagicMock(return_value=1.0)
        _stub_sizing_client(conn, price=0.98, fee_rate=0.02)

        response, error = conn._place_bet(token_id="tok", amount=1.0)

        assert response["below_minimum"] is True
        assert "below the CLOB minimum" in error
        assert "signed_order_json" not in response
        conn.client.create_market_order.assert_not_called()
        conn.client.post_order.assert_not_called()

    def test_place_bet_proceeds_when_the_order_clears_the_minimum(self) -> None:
        """A funded bet is signed and posted as before."""
        conn = _make_connection()
        conn._read_dw_collateral_balance = MagicMock(return_value=1.02)
        _stub_sizing_client(conn, price=0.98, fee_rate=0.02)
        conn.client.create_market_order.return_value = (
            TestPlaceBet._make_signed_order_v2()
        )
        conn.client.post_order.return_value = {"status": "matched"}

        response, error = conn._place_bet(token_id="tok", amount=1.0)

        assert error is None
        assert response["status"] == "matched"

    def test_place_bet_falls_through_when_unpriceable(self) -> None:
        """An advisory preflight never blocks a bet on its own failure.

        The gate exists to stop a doomed order, not to stop trading whenever
        the book cannot be read; the CLOB stays the authority on the order.
        """
        conn = _make_connection()
        conn._read_dw_collateral_balance = MagicMock(return_value=1.02)
        conn.client.calculate_market_price.side_effect = Exception("no book")
        conn.client.create_market_order.return_value = (
            TestPlaceBet._make_signed_order_v2()
        )
        conn.client.post_order.return_value = {"status": "matched"}

        response, error = conn._place_bet(token_id="tok", amount=1.0)

        assert error is None
        assert response["status"] == "matched"

    def test_below_minimum_reason_allows_exactly_the_minimum(self) -> None:
        """An order landing on exactly $1.00 clears; the comparison is ``>=``.

        Pinned by name because six unrelated ``_place_bet`` tests used to sit on
        this boundary by accident (``float(MagicMock())`` is 1.0), so flipping
        the comparator failed them with unrelated-looking errors while the real
        off-by-one went unnamed.
        """
        conn = _make_connection()
        assert conn._below_minimum_reason(1.0, 1.0) is None
        # And one base unit under it does not.
        assert conn._below_minimum_reason(1.0, 0.999999) is not None

    def test_place_bet_skips_the_preflight_when_the_balance_is_unreadable(
        self,
    ) -> None:
        """A failed balance read must not be mistaken for an under-funded DW.

        The fallback is numerically identical to "the DW holds exactly the bet",
        which forces the SDK's fee shrink. Judging that as a real under-minimum
        order would cost a correctly funded market its place in the queue on
        every transient RPC blip.
        """
        conn = _make_connection()
        conn._read_dw_collateral_balance = MagicMock(return_value=None)
        _stub_sizing_client(conn, price=0.98, fee_rate=0.02)
        conn.client.create_market_order.return_value = (
            TestPlaceBet._make_signed_order_v2()
        )
        conn.client.post_order.return_value = {"status": "matched"}

        response, error = conn._place_bet(token_id="tok", amount=1.0)

        assert error is None
        assert response["status"] == "matched"
        # The order is still sized against the nominal amount, as before.
        assert (
            conn.client.create_market_order.call_args.args[0].user_usdc_balance == 1.0
        )

    def test_quote_buy_keeps_one_key_set_when_unpriceable(self) -> None:
        """The degraded quote carries every key as an explicit null.

        A shape that varies by branch makes ``blocked: False`` mean either
        "measured and clear" or "never checked", and KeyErrors any consumer that
        reads a sizing field after seeing it.
        """
        conn = _make_connection()
        conn._read_dw_collateral_balance = MagicMock(return_value=1.0)
        conn.client.calculate_market_price.side_effect = Exception("no book")
        degraded, _ = conn._quote_buy(token_id="tok", amount=1.0)

        priced_conn = _make_connection()
        priced_conn._read_dw_collateral_balance = MagicMock(return_value=1.0)
        _stub_sizing_client(priced_conn, price=0.98, fee_rate=0.02)
        measured, _ = priced_conn._quote_buy(token_id="tok", amount=1.0)

        assert set(degraded) == set(measured)
        assert degraded["price"] is None
        assert degraded["required_usd"] is None
        assert degraded["spendable_usd"] is None

    def test_quote_buy_blocked_agrees_with_its_reason(self) -> None:
        """``blocked`` is derived from the reason, so the two cannot disagree."""
        conn = _make_connection()
        conn._read_dw_collateral_balance = MagicMock(return_value=100.0)
        _stub_sizing_client(conn, price=0.5, fee_rate=0.02)

        quote, _ = conn._quote_buy(token_id="tok", amount=10.0)

        assert quote["blocked"] is False
        assert quote["blocked_reason"] is None

    def test_place_bet_refuses_a_bet_under_the_minimum_before_any_fee(self) -> None:
        """The "too small to begin with" branch survives the full call path.

        Only the fee-shrink cause had integration-level coverage; this one is
        the branch that tells the operator more pUSD will not help.
        """
        conn = _make_connection()
        conn._read_dw_collateral_balance = MagicMock(return_value=100.0)
        _stub_sizing_client(conn, price=0.5, fee_rate=0.0)

        response, error = conn._place_bet(token_id="tok", amount=0.5)

        assert response["below_minimum"] is True
        assert "the bet itself" in error
        conn.client.create_market_order.assert_not_called()

    def test_place_bet_does_not_cache_a_venue_minimum_rejection(self) -> None:
        """The venue's own refusal is terminal, not cached and replayed.

        A price move between the preflight and the post can still slip an
        under-minimum order through to the CLOB.
        """
        from py_clob_client_v2.exceptions import PolyApiException

        conn = _make_connection()
        conn._read_dw_collateral_balance = MagicMock(return_value=1.02)
        _stub_sizing_client(conn, price=0.98, fee_rate=0.02)
        conn.client.create_market_order.return_value = (
            TestPlaceBet._make_signed_order_v2()
        )
        conn.client.post_order.side_effect = PolyApiException(
            error_msg={
                "error": "invalid amount for a marketable BUY order ($0.98), "
                "min size: 1"
            }
        )

        response, error = conn._place_bet(token_id="tok", amount=1.0)

        assert response["below_minimum"] is True
        assert "signed_order_json" not in response
        assert "min size: 1" in error


# Real CLOB answers for Gamma market 6261770 (version v2, binary), trimmed to the
# fields the SDK reads: /markets-by-token, /clob-markets and /book.
V2_POSITION_IDS = [
    "673779244106476936176328196335078147708901168426603784117164734511803531264",
    "673779244106476936176328196335078147708901168426603784117164734511803531265",
]
V2_CONDITION_ID = "0x017d58752a1991c27b94033aa3ef4ba81e000000000000000000000000000000"


@pytest.mark.parametrize(
    "listed, fee", [(V2_POSITION_IDS, 0.0014), (V2_POSITION_IDS[1:], 0.0)]
)
def test_market_version_v2_buy_quotes_fee_by_position_id(
    listed: list, fee: float
) -> None:
    """A V2 buy quoted by position ID carries the fee the CLOB lists for that ID; an ID the market does not list would quote no fee."""
    answers = {
        f"/markets-by-token/{V2_POSITION_IDS[0]}": {"condition_id": V2_CONDITION_ID},
        f"/clob-markets/{V2_CONDITION_ID}": {
            "t": [{"t": position_id} for position_id in listed],
            "mts": 0.01,
            "fd": {"r": 0.07, "e": 1},
        },
        "/book": {"asks": [{"price": "0.99", "size": "5"}]},
    }
    conn = _make_connection()
    conn.client = ClobClient(conn._host, chain_id=conn._chain_id)
    conn._read_dw_collateral_balance = MagicMock(return_value=100.0)
    with patch.object(
        conn.client, "_get", side_effect=lambda url, **_: answers[urlsplit(url).path]
    ):
        quote, error = conn._quote_buy(V2_POSITION_IDS[0], 2.0, funder=SAFE_ADDRESS)
    assert error is None
    assert quote["fee_usd"] == pytest.approx(fee, abs=1e-12)  # 2.0 * r * (1 - p)
    assert quote["required_usd"] == 2.0 + quote["fee_usd"]


# ---------------------------------------------------------------------------
# _sell_position
# ---------------------------------------------------------------------------


class TestSellPosition:
    """Tests for _sell_position (phase 2 of withdrawal mode)."""

    @pytest.fixture(autouse=True)
    def _no_v2_market(self) -> Generator[None, None, None]:
        """Answer the sell's Gamma version lookup offline, with a V1 market."""
        with patch("requests.get", **{"return_value.json.return_value": [GAMMA_V1]}):
            yield

    @staticmethod
    def _make_signed_order_v2() -> "object":
        """Build a real SignedOrderV2 with side=SELL for serialization round-trips."""
        from py_clob_client_v2.order_utils import Side
        from py_clob_client_v2.order_utils.model.order_data_v2 import SignedOrderV2
        from py_clob_client_v2.order_utils.model.signature_type_v2 import (
            SignatureTypeV2,
        )

        return SignedOrderV2(
            salt="2",
            maker="0x0000000000000000000000000000000000000001",
            signer="0x0000000000000000000000000000000000000002",
            tokenId="tok",
            makerAmount="100",
            takerAmount="43",
            side=Side.SELL,
            signatureType=SignatureTypeV2.POLY_GNOSIS_SAFE,
            timestamp="1700000000000",
            metadata="0x" + "00" * 32,
            builder="0x" + "00" * 32,
            expiration="0",
            signature="0xdeadbeef",
        )

    def test_dispatches_to_sell_position(self) -> None:
        """RequestType.SELL_POSITION routes to the _sell_position handler."""
        conn = _make_connection()
        conn._sell_position = MagicMock(return_value=({"order_id": "x"}, None))
        response, error = conn._route_request(
            {
                "request_type": RequestType.SELL_POSITION.value,
                "params": {"token_id": "t", "amount": 100.0},  # nosec B105
            }
        )
        conn._sell_position.assert_called_once_with(
            token_id="t", amount=100.0
        )  # nosec B106
        assert error == ""

    def test_creates_sell_fak_order(self) -> None:
        """``MarketOrderArgs`` carries side=SELL, order_type=FAK, amount=shares."""
        from py_clob_client_v2 import OrderType
        from py_clob_client_v2.order_utils import Side

        conn = _make_connection()
        conn.client.create_market_order.return_value = self._make_signed_order_v2()
        conn.client.post_order.return_value = {
            "success": True,
            "status": "matched",
            "orderID": "o-1",
            "takingAmount": "100",
            "makingAmount": "43",
        }

        response, error = conn._sell_position(
            token_id="tok123", amount=100.0
        )  # nosec B106
        assert error is None
        # Inspect the MarketOrderArgs passed to create_market_order.
        args, _ = conn.client.create_market_order.call_args
        mo = args[0]
        assert mo.token_id == "tok123"  # nosec B105
        assert mo.amount == 100.0
        assert mo.side == Side.SELL
        assert mo.order_type == OrderType.FAK

    def test_does_not_pass_options(self) -> None:
        """``create_market_order`` is invoked with no PartialCreateOrderOptions.

        The SDK auto-resolves tick_size and neg_risk via market-info cache
        when options is omitted. Mirrors _place_bet.
        """
        conn = _make_connection()
        conn.client.create_market_order.return_value = self._make_signed_order_v2()
        conn.client.post_order.return_value = {
            "success": True,
            "status": "matched",
            "orderID": "o-2",
            "takingAmount": "10",
            "makingAmount": "5",
        }

        conn._sell_position(token_id="tok123", amount=10.0)  # nosec B106
        args, kwargs = conn.client.create_market_order.call_args
        # Only one positional (the args object) and no second positional or kwarg.
        assert len(args) == 1
        assert "options" not in kwargs

    def test_uses_fak_for_post_order_kwarg(self) -> None:
        """Both args.order_type AND post_order's order-type kwarg are FAK (D16)."""
        from py_clob_client_v2 import OrderType

        conn = _make_connection()
        conn.client.create_market_order.return_value = self._make_signed_order_v2()
        conn.client.post_order.return_value = {
            "success": True,
            "status": "matched",
            "orderID": "o-3",
            "takingAmount": "5",
            "makingAmount": "2",
        }

        conn._sell_position(token_id="tok123", amount=5.0)  # nosec B106
        post_args, _ = conn.client.post_order.call_args
        # post_order(signed, order_type) — second positional must be FAK.
        assert post_args[1] == OrderType.FAK

    def test_resigns_on_every_call(self) -> None:
        """Every ``_sell_position`` call signs a fresh order — no cache.

        The CLOB poisons signed-order ids on the first acknowledgement, so
        retries with the same signed order get rejected as ``Duplicated``.
        See the docstring on ``_sell_position`` for the rationale.
        """
        conn = _make_connection()
        conn.client.create_market_order.return_value = self._make_signed_order_v2()
        conn.client.post_order.return_value = {
            "success": True,
            "status": "matched",
            "orderID": "o-x",
            "makingAmount": "10",
            "takingAmount": "5",
        }

        conn._sell_position(token_id="tok123", amount=10.0)  # nosec B106
        conn._sell_position(token_id="tok123", amount=10.0)  # nosec B106
        # Each call hits the signer; no caching short-circuit.
        assert conn.client.create_market_order.call_count == 2

    def test_translates_polyapi_exception(self) -> None:
        """Catch PolyApiException; return the (error_dict, error_msg) tuple shape."""
        from py_clob_client_v2.exceptions import PolyApiException

        conn = _make_connection()
        exc = PolyApiException(error_msg={"error": "insufficient liquidity"})
        conn.client.create_market_order.side_effect = exc

        response, error = conn._sell_position(
            token_id="tok123", amount=100.0  # nosec B106
        )
        assert error == "insufficient liquidity"
        assert response["error"] == "insufficient liquidity"

    @pytest.mark.parametrize(
        "status,is_unknown", [(400, False), (429, True), (502, True), (None, True)]
    )
    def test_post_error_tells_whether_the_order_may_have_sold(
        self, status: Optional[int], is_unknown: bool
    ) -> None:
        """Only a definite refusal rules out a sale."""
        conn = _make_connection()
        exc = PolyApiException(error_msg="boom")
        exc.status_code = status
        conn.client.post_order.side_effect = exc
        response, error = conn._sell_position(
            token_id="tok123", amount=1.0  # nosec B106
        )
        assert error and response["error"] == error
        assert response.get("outcome_unknown", False) is is_unknown
        logged = conn.logger.error.call_args.args[0]
        assert "tok123" in logged
        assert f"HTTP status: {status}, outcome unknown: {is_unknown}" in logged

    @pytest.mark.parametrize("status", [None, 502])
    def test_api_error_before_sending_cannot_have_sold(
        self, status: Optional[int]
    ) -> None:
        """The CLOB failing to price an order is a definite failure."""
        conn = _make_connection()
        exc = PolyApiException(error_msg="boom")
        exc.status_code = status
        conn.client.create_market_order.side_effect = exc
        response, error = conn._sell_position(
            token_id="tok123", amount=1.0  # nosec B106
        )
        assert response == {"error": error}
        conn.client.post_order.assert_not_called()

    @pytest.mark.parametrize("status", ["MATCHED", "DELAYED"])
    def test_status_is_lower_cased(self, status: str) -> None:
        """The sell step compares it with the lower-case names."""
        conn = _make_connection()
        conn.client.post_order.return_value = {"status": status}
        response, error = conn._sell_position(
            token_id="tok123", amount=1.0  # nosec B106
        )
        assert (response["status"], error) == (status.lower(), None)

    def test_unsent_order_cannot_have_sold(self) -> None:
        """A failure while pricing or signing is a definite one."""
        conn = _make_connection()
        conn.client.create_market_order.side_effect = Exception("no match")
        response, error = conn._sell_position(
            token_id="tok123", amount=1.0  # nosec B106
        )
        assert error == "Error selling position: Exception('no match')"
        assert response == {"error": error}
        conn.client.post_order.assert_not_called()

    def test_normalizes_response_fields(self) -> None:
        """Response normalizes makingAmount→filled_shares, takingAmount→filled_usdc.

        The mapping is role-based: for a SELL we (the maker) provided shares
        and took USDC, so ``makingAmount`` is the share count and
        ``takingAmount`` is the USDC count. Verified against a live partial
        fill on Polygon mainnet.
        """
        conn = _make_connection()
        conn.client.create_market_order.return_value = self._make_signed_order_v2()
        # Partial fill: 60 of 100 shares filled, received 25.8 USDC,
        # implied price = 25.8 / 60 = 0.43.
        conn.client.post_order.return_value = {
            "success": True,
            "errorMsg": "",
            "orderID": "0xabc",
            "transactionsHashes": ["0xtx1"],
            "status": "matched",
            "makingAmount": "60",
            "takingAmount": "25.8",
        }

        response, error = conn._sell_position(
            token_id="tok123", amount=100.0  # nosec B106
        )
        assert error is None
        assert response["order_id"] == "0xabc"
        assert response["status"] == "matched"
        assert response["filled_shares"] == 60.0
        assert response["filled_usdc"] == 25.8
        assert response["fill_price"] == pytest.approx(0.43)
        assert response["raw"]["transactionsHashes"] == ["0xtx1"]
        assert "signed_order_json" not in response

    def test_normalizes_unfilled_live_response(self) -> None:
        """A 'live' response (empty amounts) yields zero fills and no division error."""
        conn = _make_connection()
        conn.client.create_market_order.return_value = self._make_signed_order_v2()
        conn.client.post_order.return_value = {
            "success": True,
            "errorMsg": "",
            "orderID": "0xdef",
            "transactionsHashes": [],
            "status": "live",
            "takingAmount": "",
            "makingAmount": "",
        }

        response, error = conn._sell_position(
            token_id="tok123", amount=100.0  # nosec B106
        )
        assert error is None
        assert response["filled_shares"] == 0.0
        assert response["filled_usdc"] == 0.0
        assert response["fill_price"] == 0.0

    def test_refusal_in_a_normal_reply_is_an_error(self) -> None:
        """The CLOB's own reason is returned and logged."""
        conn = _make_connection()
        conn.client.create_market_order.return_value = self._make_signed_order_v2()
        conn.client.post_order.return_value = {
            "success": False,
            "errorMsg": "market is paused",
            "orderID": "",
            "status": "",
        }

        response, error = conn._sell_position(
            token_id="tok123", amount=100.0  # nosec B106
        )
        assert error == "market is paused"
        assert response["filled_shares"] == 0.0
        assert "outcome_unknown" not in response
        assert "market is paused" in str(conn.logger.error.call_args)

    def test_fill_is_kept_beside_an_error(self) -> None:
        """What was sold is returned even when the reply also has an error."""
        conn = _make_connection()
        conn.client.create_market_order.return_value = self._make_signed_order_v2()
        conn.client.post_order.return_value = {
            "errorMsg": "partly refused",
            "orderID": "0xabc",
            "status": "matched",
            "makingAmount": "60",
            "takingAmount": "25.8",
        }

        response, error = conn._sell_position(
            token_id="tok123", amount=100.0  # nosec B106
        )
        assert error == "partly refused"
        assert (response["filled_shares"], response["filled_usdc"]) == (60.0, 25.8)

    @pytest.mark.parametrize("status", ["matched", "live"])
    @pytest.mark.parametrize(
        "amounts",
        [
            {"makingAmount": "x", "takingAmount": "1"},
            {"makingAmount": "1", "takingAmount": ["1"]},
            {"makingAmount": "NaN", "takingAmount": "1"},
            {"makingAmount": "1", "takingAmount": "inf"},
            {"makingAmount": 10**400, "takingAmount": "1"},
        ],
    )
    def test_unreadable_amounts_keep_the_order_id(
        self, amounts: Dict[str, Any], status: str
    ) -> None:
        """The order may have sold, and its id allows a lookup."""
        conn = _make_connection()
        conn.client.create_market_order.return_value = self._make_signed_order_v2()
        conn.client.post_order.return_value = {
            "orderID": "0xo",
            "status": status,
            **amounts,
        }

        response, error = conn._route_request(
            {
                "request_type": RequestType.SELL_POSITION.value,
                "params": {"token_id": "tok123", "amount": 100.0},  # nosec B105
            }
        )
        assert response == {
            "order_id": "0xo",
            "status": status,
            "error": error,
            "outcome_unknown": True,
        }
        assert "unreadable amounts" in error
        assert repr(amounts["makingAmount"]) in str(conn.logger.error.call_args.args[0])

    # Old test ``test_post_order_none_response`` (which asserted the broken
    # ``return resp, None`` shape on falsy post_order) was replaced by
    # ``test_sell_position_returns_error_on_none_post_order`` further down,
    # which asserts the explicit-error envelope per Issue #3.

    # --- delayed-status returns immediately (polling moved to behaviour) -

    @staticmethod
    def _delayed_post_resp() -> dict:
        """Live post_order response shape when CLOB defers async matching."""
        return {
            "success": True,
            "errorMsg": "",
            "orderID": "0xpending",
            "transactionsHashes": [],
            "status": "delayed",
            "takingAmount": "",
            "makingAmount": "",
        }

    def test_sell_position_returns_error_on_none_post_order(self) -> None:
        """A falsy ``None`` ``post_order`` reply must surface as an SDK error.

        Without this, a protocol-layer regression (SDK contract change,
        HTTP 5xx with empty body) is silently mapped to "no liquidity" via
        the behaviour-side per-position retry exhaustion path. The fix
        makes the connection return an explicit ``{"error": ...}`` envelope
        so the behaviour records ``"sdk error: ..."``, which is
        distinguishable in logs from a genuine empty-bid-book outcome.
        """
        conn = _make_connection()
        conn.client.create_market_order.return_value = self._make_signed_order_v2()
        conn.client.post_order.return_value = None

        response, error = conn._sell_position(
            token_id="tok123", amount=20.4  # nosec B106
        )

        assert error == "post_order returned empty response"
        assert isinstance(response, dict)
        assert response.get("error") == "post_order returned empty response"
        assert response["outcome_unknown"] is True

    def test_sell_position_returns_error_on_empty_dict_post_order(self) -> None:
        """An empty-dict ``post_order`` reply has the same SDK-error treatment."""
        conn = _make_connection()
        conn.client.create_market_order.return_value = self._make_signed_order_v2()
        conn.client.post_order.return_value = {}

        response, error = conn._sell_position(
            token_id="tok123", amount=20.4  # nosec B106
        )

        assert error == "post_order returned empty response"
        assert isinstance(response, dict)
        assert response.get("error") == "post_order returned empty response"
        assert response["outcome_unknown"] is True

    def test_sell_position_logs_a_reply_that_is_not_json(self) -> None:
        """A proxy's HTML page is an unknown outcome, and its text is logged."""
        conn = _make_connection()
        conn.client.post_order.return_value = "<html>502 upstream</html>"

        response, error = conn._sell_position(
            token_id="tok123", amount=20.4  # nosec B106
        )

        assert error == "post_order returned no JSON object"
        assert response == {"error": error, "outcome_unknown": True}
        assert "502 upstream" in conn.logger.error.call_args.args[0]

    def test_sell_position_logs_error_on_falsy_response(self) -> None:
        """The connection must log the empty-response error at error level."""
        conn = _make_connection()
        conn.client.create_market_order.return_value = self._make_signed_order_v2()
        conn.client.post_order.return_value = None

        conn._sell_position(token_id="tok123", amount=20.4)  # nosec B106

        assert any(
            "tok123: post_order returned empty response" in str(call.args[0])
            for call in conn.logger.error.call_args_list
        )

    def test_sell_position_delayed_returns_immediately_no_poll(self) -> None:
        """``status=delayed`` returns immediately; polling lives behaviour-side.

        Polling was migrated out of the connection so the AEA worker thread
        is not blocked on ``time.sleep``. The behaviour drives the
        cooperative poll via ``RequestType.GET_ORDER`` instead.
        """
        conn = _make_connection()
        conn.client.create_market_order.return_value = self._make_signed_order_v2()
        post_resp = self._delayed_post_resp()
        conn.client.post_order.return_value = post_resp

        with patch("time.sleep") as sleep_mock:
            response, error = conn._sell_position(
                token_id="tok123", amount=20.4  # nosec B106
            )

        assert error is None
        assert response["order_id"] == "0xpending"
        assert response["status"] == "delayed"
        assert response["filled_shares"] == 0.0
        assert response["filled_usdc"] == 0.0
        assert response["fill_price"] == 0.0
        assert response["raw"] is post_resp
        # Connection must NOT poll get_order or sleep on this path.
        conn.client.get_order.assert_not_called()
        sleep_mock.assert_not_called()

    def test_matched_response_skips_polling(self) -> None:
        """A synchronous ``matched`` reply uses post_order fields directly.

        ``get_order`` must not be called when there's nothing to resolve.
        """
        conn = _make_connection()
        conn.client.create_market_order.return_value = self._make_signed_order_v2()
        conn.client.post_order.return_value = {
            "success": True,
            "errorMsg": "",
            "orderID": "0xdone",
            "transactionsHashes": ["0xtx1"],
            "status": "matched",
            "makingAmount": "20.4",
            "takingAmount": "0.8772",
        }

        response, error = conn._sell_position(
            token_id="tok123", amount=20.4  # nosec B106
        )

        assert error is None
        assert response["filled_shares"] == pytest.approx(20.4)
        assert response["filled_usdc"] == pytest.approx(0.8772)
        conn.client.get_order.assert_not_called()


# ---------------------------------------------------------------------------
# _get_order
# ---------------------------------------------------------------------------


class TestGetOrder:
    """Tests for the GET_ORDER handler (single-shot order lookup).

    The behaviour drives the polling loop; the connection just dispatches a
    single call to ``client.get_order`` and returns the raw response.
    """

    def test_get_order_returns_raw_response(self) -> None:
        """``_get_order`` returns the raw ``client.get_order`` payload."""
        conn = _make_connection()
        terminal_payload = {
            "id": "0xpending",
            "status": "ORDER_STATUS_MATCHED",
            "size_matched": "20400000",
            "original_size": "20400000",
            "price": "0.043",
        }
        conn.client.get_order.return_value = terminal_payload

        response, error = conn._get_order(order_id="0xpending")  # nosec B106

        assert error is None
        assert response is terminal_payload
        conn.client.get_order.assert_called_once_with("0xpending")

    def test_get_order_passes_through_none(self) -> None:
        """The SDK can return None before indexing; we forward as-is."""
        conn = _make_connection()
        conn.client.get_order.return_value = None

        response, error = conn._get_order(order_id="0xpending")  # nosec B106

        assert error is None
        assert response is None

    def test_get_order_without_a_json_object_is_an_error(self) -> None:
        """The client returns a non-JSON body as text, which has no status to read."""
        conn = _make_connection()
        conn.client.get_order.return_value = "<html>x</html>"

        response, error = conn._get_order(order_id="0xpending")  # nosec B106

        assert error == "get_order of 0xpending returned no JSON object"
        assert response == {"error": error}
        assert "<html>x</html>" in conn.logger.error.call_args.args[0]

    def test_get_order_propagates_poly_api_exception(self) -> None:
        """``PolyApiException`` is mapped to the standard error tuple shape."""
        from py_clob_client_v2.exceptions import PolyApiException

        conn = _make_connection()
        conn.client.get_order.side_effect = PolyApiException(
            error_msg={"error": "Unauthorized"}
        )

        response, error = conn._get_order(order_id="0xpending")  # nosec B106

        assert error is not None
        assert "Unauthorized" in error
        assert isinstance(response, dict) and "error" in response


# ---------------------------------------------------------------------------
# _request_with_retries
# ---------------------------------------------------------------------------


class TestRequestWithRetries:
    """Tests for _request_with_retries."""

    def test_success_on_first_attempt(self) -> None:
        """Returns data on the first successful request."""
        conn = _make_connection()
        mock_response = MagicMock()
        mock_response.json.return_value = {"id": "1"}

        with patch("requests.get", return_value=mock_response) as mock_get:
            result, error = conn._request_with_retries("https://example.com/api")

        assert result == {"id": "1"}
        assert error is None
        assert mock_get.call_count == 1

    def test_retries_on_request_exception_then_succeeds(self) -> None:
        """Retries after RequestException and returns data on success."""
        conn = _make_connection()
        success_response = MagicMock()
        success_response.json.return_value = {"data": "ok"}

        with patch("requests.get") as mock_get, patch("time.sleep"):
            mock_get.side_effect = [
                requests.exceptions.RequestException("timeout"),
                success_response,
            ]
            result, error = conn._request_with_retries(
                "https://example.com/api", max_retries=3
            )

        assert result == {"data": "ok"}
        assert error is None

    def test_exhausts_retries_returns_error(self) -> None:
        """After max_retries all fail, returns None and last error."""
        conn = _make_connection()
        with patch("requests.get") as mock_get, patch("time.sleep"):
            mock_get.side_effect = requests.exceptions.RequestException("fail")
            result, error = conn._request_with_retries(
                "https://example.com/api", max_retries=2
            )

        assert result is None
        assert "fail" in error
        assert mock_get.call_count == 2

    def test_passes_params_to_request(self) -> None:
        """Query params are forwarded to requests.get."""
        conn = _make_connection()
        mock_response = MagicMock()
        mock_response.json.return_value = []

        params = {"tag_id": "42", "limit": 300}
        with patch("requests.get", return_value=mock_response) as mock_get:
            conn._request_with_retries("https://example.com/markets", params=params)

        call_kwargs = mock_get.call_args[1]
        assert call_kwargs["params"] == params

    def test_backoff_is_exponential_not_linear(self) -> None:
        """Sleep durations follow exponential backoff (RETRY_DELAY * 2**attempt).

        The previous implementation used a linear `RETRY_DELAY * (attempt + 1)`
        despite a comment claiming exponential. We probe with max_retries=4 so
        the third sleep distinguishes exponential (4x) from linear (3x).
        """
        conn = _make_connection()
        with (
            patch("requests.get") as mock_get,
            patch(
                "packages.valory.connections.polymarket_client.connection.time.sleep"
            ) as mock_sleep,
        ):
            mock_get.side_effect = requests.exceptions.RequestException("boom")
            conn._request_with_retries("https://example.com/api", max_retries=4)

        # 4 attempts → 3 sleeps (no sleep after the final attempt).
        durations = [call.args[0] for call in mock_sleep.call_args_list]
        assert durations == [
            RETRY_DELAY * 1,
            RETRY_DELAY * 2,
            RETRY_DELAY * 4,
        ]

    def test_backoff_uses_rate_limit_base_on_429(self) -> None:
        """A 429 response triggers a longer base delay to respect rate limits.

        The retry loop catches ``HTTPError`` from ``raise_for_status()`` via
        the broad ``RequestException`` clause, so 429s share the same backoff
        path as transient errors. Without a status-aware base, dropping the
        transient base to 1s would hammer a rate-limited endpoint at
        ~7s cumulative; this asserts the rate-limit case still uses the
        longer ``RATE_LIMIT_RETRY_DELAY`` base.
        """
        conn = _make_connection()
        mock_response = MagicMock()
        mock_response.status_code = 429
        http_error = requests.exceptions.HTTPError("429 Too Many Requests")
        http_error.response = mock_response
        mock_response.raise_for_status.side_effect = http_error

        with (
            patch("requests.get", return_value=mock_response),
            patch(
                "packages.valory.connections.polymarket_client.connection.time.sleep"
            ) as mock_sleep,
        ):
            conn._request_with_retries("https://example.com/api", max_retries=3)

        durations = [call.args[0] for call in mock_sleep.call_args_list]
        assert durations == [
            RATE_LIMIT_RETRY_DELAY * 1,
            RATE_LIMIT_RETRY_DELAY * 2,
        ]

    def test_backoff_uses_transient_base_on_connection_error(self) -> None:
        """Connection-level errors (no HTTP response) use the short base delay.

        Counterpart to the 429 case: a transient ``ConnectionError`` should
        not pay the rate-limit penalty since there is no rate-limited server
        to back off from.
        """
        conn = _make_connection()
        with (
            patch("requests.get") as mock_get,
            patch(
                "packages.valory.connections.polymarket_client.connection.time.sleep"
            ) as mock_sleep,
        ):
            mock_get.side_effect = requests.exceptions.ConnectionError("dns")
            conn._request_with_retries("https://example.com/api", max_retries=3)

        durations = [call.args[0] for call in mock_sleep.call_args_list]
        assert durations == [RETRY_DELAY * 1, RETRY_DELAY * 2]

    def test_backoff_total_budget_is_bounded(self) -> None:
        """Total blocking sleep across all retries must stay under 10 seconds.

        The previous 10s base produced 30s of blocking sleep on a single-thread
        connection pool; the fix reduces RETRY_DELAY so the cumulative budget
        fits well within any realistic round timeout.
        """
        conn = _make_connection()
        with (
            patch("requests.get") as mock_get,
            patch(
                "packages.valory.connections.polymarket_client.connection.time.sleep"
            ) as mock_sleep,
        ):
            mock_get.side_effect = requests.exceptions.RequestException("boom")
            conn._request_with_retries("https://example.com/api", max_retries=3)

        total = sum(call.args[0] for call in mock_sleep.call_args_list)
        assert total < 10

    @staticmethod
    def _make_429_with_header(retry_after: str) -> requests.exceptions.HTTPError:
        """Build a 429 HTTPError whose response carries the given Retry-After value."""
        mock_response = MagicMock()
        mock_response.status_code = 429
        mock_response.headers = {"Retry-After": retry_after}
        http_error = requests.exceptions.HTTPError("429 Too Many Requests")
        http_error.response = mock_response
        mock_response.raise_for_status.side_effect = http_error
        return http_error, mock_response

    def test_retry_after_header_extends_429_backoff(self) -> None:
        """``Retry-After: 30`` lifts both sleeps above the 10s/20s exponential base.

        RFC 9110 §10.2.3 lets a 429 carry ``Retry-After`` to tell the client when
        to retry. Without honoring it, the 30s exponential budget can fire all
        three attempts inside a 60s server cooldown — exactly the failure mode
        the rate-limit-aware backoff was meant to prevent.
        """
        conn = _make_connection()
        _, mock_response = self._make_429_with_header("30")

        with (
            patch("requests.get", return_value=mock_response),
            patch(
                "packages.valory.connections.polymarket_client.connection.time.sleep"
            ) as mock_sleep,
        ):
            conn._request_with_retries("https://example.com/api", max_retries=3)

        durations = [call.args[0] for call in mock_sleep.call_args_list]
        # max(10*1, 30) = 30, max(10*2, 30) = 30
        assert durations == [30.0, 30.0]

    def test_retry_after_header_capped_at_max(self) -> None:
        """A pathological ``Retry-After: 3600`` clamps to ``MAX_RATE_LIMIT_SLEEP``.

        Honoring the server is good; blocking a single-threaded connection for
        an hour is not. The cap bounds the worst-case per-attempt sleep so a
        misconfigured (or malicious) server cannot stall the agent indefinitely.
        """
        conn = _make_connection()
        _, mock_response = self._make_429_with_header("3600")

        with (
            patch("requests.get", return_value=mock_response),
            patch(
                "packages.valory.connections.polymarket_client.connection.time.sleep"
            ) as mock_sleep,
        ):
            conn._request_with_retries("https://example.com/api", max_retries=3)

        durations = [call.args[0] for call in mock_sleep.call_args_list]
        assert durations == [
            float(MAX_RATE_LIMIT_SLEEP),
            float(MAX_RATE_LIMIT_SLEEP),
        ]

    def test_no_retry_after_header_uses_exponential_base(self) -> None:
        """A 429 without a ``Retry-After`` header keeps the plain exponential.

        Most 429 responses don't carry ``Retry-After`` — the absent-header path
        must behave exactly like the pre-Retry-After implementation so this
        change stays additive.
        """
        conn = _make_connection()
        mock_response = MagicMock()
        mock_response.status_code = 429
        mock_response.headers = {}  # explicitly no Retry-After
        http_error = requests.exceptions.HTTPError("429 Too Many Requests")
        http_error.response = mock_response
        mock_response.raise_for_status.side_effect = http_error

        with (
            patch("requests.get", return_value=mock_response),
            patch(
                "packages.valory.connections.polymarket_client.connection.time.sleep"
            ) as mock_sleep,
        ):
            conn._request_with_retries("https://example.com/api", max_retries=3)

        durations = [call.args[0] for call in mock_sleep.call_args_list]
        assert durations == [
            RATE_LIMIT_RETRY_DELAY * 1,
            RATE_LIMIT_RETRY_DELAY * 2,
        ]

    def test_retry_after_header_invalid_falls_back(self) -> None:
        """HTTP-date or garbage ``Retry-After`` falls back to the exponential base.

        ``Retry-After`` permits an HTTP-date form (RFC 9110 §10.2.3); we don't
        parse it. Anything that doesn't ``float()`` cleanly — HTTP-date, garbage,
        empty — must not crash or skew the backoff: the loop should behave as
        if the header were absent.
        """
        conn = _make_connection()
        _, mock_response = self._make_429_with_header("Fri, 31 Dec 1999 23:59:59 GMT")

        with (
            patch("requests.get", return_value=mock_response),
            patch(
                "packages.valory.connections.polymarket_client.connection.time.sleep"
            ) as mock_sleep,
        ):
            conn._request_with_retries("https://example.com/api", max_retries=3)

        durations = [call.args[0] for call in mock_sleep.call_args_list]
        assert durations == [
            RATE_LIMIT_RETRY_DELAY * 1,
            RATE_LIMIT_RETRY_DELAY * 2,
        ]


# ---------------------------------------------------------------------------
# _filter_tradeable_markets
# ---------------------------------------------------------------------------

# Real Gamma rows trimmed to the fields the filter reads: a V1 market whose row
# also carries V2 positionIds, a binary V2 market and a neg-risk V2 market.
# https://gamma-api.polymarket.com/markets/559651
# https://gamma-api.polymarket.com/events/keyset?version=v2 (6015109, 6015111)
GAMMA_V1, GAMMA_V2, GAMMA_V2_NEG_RISK = json.loads(r"""[
{"id": "559651", "active": true, "negRisk": false, "version": "v1", "outcomePrices": "[\"0.0265\", \"0.9735\"]", "clobTokenIds": "[\"32338220190071351435772801779725302244575775216413325951443816017994629993401\", \"25659310674993675562345759665114759892400026242514633218387667107987341231962\"]", "positionIds": ["895257453734540292493143124621755605615887197499956109032745153687078305792", "895257453734540292493143124621755605615887197499956109032745153687078305793"]},
{"id": "6015109", "active": true, "negRisk": false, "version": "v2", "outcomePrices": "[\"0.525\", \"0.475\"]", "clobTokenIds": "[\"712069342982939259021323770019514721134145408933508924027915981665668694016\", \"712069342982939259021323770019514721134145408933508924027915981665668694017\"]", "positionIds": ["712069342982939259021323770019514721134145408933508924027915981665668694016", "712069342982939259021323770019514721134145408933508924027915981665668694017"]},
{"id": "6015111", "active": true, "negRisk": true, "version": "v2", "outcomePrices": "[\"0.5\", \"0.525\"]", "clobTokenIds": "[\"1325353424987440299227997884811379130217952539907057621693281548675181445120\", \"1325353424987440299227997884811379130217952539907057621693281548675181445121\"]", "positionIds": ["1325353424987440299227997884811379130217952539907057621693281548675181445120", "1325353424987440299227997884811379130217952539907057621693281548675181445121"]}
]""")


class TestFilterTradeableMarkets:
    """Tests for _filter_tradeable_markets.

    /events returns some nested markets that are tagged Yes/No but are not
    actually tradeable (missing outcomePrices / clobTokenIds, or active=False).
    The old /markets endpoint filtered these server-side. This filter matches
    that behaviour client-side so the downstream behaviour doesn't warn on them.
    """

    def test_drops_market_missing_outcome_prices(self) -> None:
        """Market with empty outcomePrices is dropped."""
        conn = _make_connection()
        markets = [
            {
                "id": "m1",
                "outcomePrices": "[]",
                "clobTokenIds": '["t1","t2"]',
                "active": True,
                "version": "v1",
            },
            {
                "id": "m2",
                "outcomePrices": '["0.5","0.5"]',
                "clobTokenIds": '["t1","t2"]',
                "active": True,
                "version": "v1",
            },
        ]
        result = conn._filter_tradeable_markets(markets)
        assert [m["id"] for m in result] == ["m2"]

    def test_drops_market_missing_clob_token_ids(self) -> None:
        """Market with empty clobTokenIds is dropped."""
        conn = _make_connection()
        markets = [
            {
                "id": "m1",
                "outcomePrices": '["0.5","0.5"]',
                "clobTokenIds": "[]",
                "active": True,
                "version": "v1",
            },
            {
                "id": "m2",
                "outcomePrices": '["0.5","0.5"]',
                "clobTokenIds": '["t1","t2"]',
                "active": True,
                "version": "v1",
            },
        ]
        result = conn._filter_tradeable_markets(markets)
        assert [m["id"] for m in result] == ["m2"]

    def test_drops_market_with_active_false(self) -> None:
        """Market with active=False is dropped even if other fields are populated."""
        conn = _make_connection()
        markets = [
            {
                "id": "m1",
                "outcomePrices": '["0.5","0.5"]',
                "clobTokenIds": '["t1","t2"]',
                "active": False,
                "version": "v1",
            },
            {
                "id": "m2",
                "outcomePrices": '["0.5","0.5"]',
                "clobTokenIds": '["t1","t2"]',
                "active": True,
                "version": "v1",
            },
        ]
        result = conn._filter_tradeable_markets(markets)
        assert [m["id"] for m in result] == ["m2"]

    def test_drops_market_missing_active_field(self) -> None:
        """Market without an `active` key is treated as not-tradeable and dropped."""
        conn = _make_connection()
        markets = [
            {
                "id": "m1",
                "outcomePrices": '["0.5","0.5"]',
                "clobTokenIds": '["t1","t2"]',
            },
        ]
        result = conn._filter_tradeable_markets(markets)
        assert result == []

    def test_drops_market_with_missing_fields(self) -> None:
        """Market with no outcomePrices / clobTokenIds keys at all is dropped."""
        conn = _make_connection()
        markets = [{"id": "m1", "active": True}]
        result = conn._filter_tradeable_markets(markets)
        assert result == []

    def test_drops_market_with_malformed_json_fields(self) -> None:
        """Market whose outcomePrices / clobTokenIds is not valid JSON is dropped."""
        conn = _make_connection()
        markets = [
            {
                "id": "m1",
                "outcomePrices": "not json",
                "clobTokenIds": '["t1","t2"]',
                "active": True,
                "version": "v1",
            },
        ]
        result = conn._filter_tradeable_markets(markets)
        assert result == []

    def test_keeps_fully_populated_active_market(self) -> None:
        """A market with populated fields and active=True is kept."""
        conn = _make_connection()
        markets = [
            {
                "id": "m1",
                "outcomePrices": '["0.4","0.6"]',
                "clobTokenIds": '["tok1","tok2"]',
                "active": True,
                "version": "v1",
            },
        ]
        result = conn._filter_tradeable_markets(markets)
        assert [m["id"] for m in result] == ["m1"]

    def test_empty_input_returns_empty(self) -> None:
        """No markets → empty list."""
        conn = _make_connection()
        assert conn._filter_tradeable_markets([]) == []

    @pytest.mark.parametrize(
        "version,kept",
        [("v1", True), ("v2", False), ("V1", False), ("", False), (None, False)],
    )
    def test_keeps_only_supported_market_version(
        self, version: Optional[str], kept: bool
    ) -> None:
        """A market with clobTokenIds and no positionIds trades only as v1; other versions drop."""
        conn = _make_connection()
        market = {
            "id": "m1",
            "outcomePrices": '["0.4","0.6"]',
            "clobTokenIds": '["tok1","tok2"]',
            "active": True,
        }
        if version is not None:
            market["version"] = version
        result = conn._filter_tradeable_markets([market])
        assert [m["id"] for m in result] == (["m1"] if kept else [])

    def test_market_version_selects_trading_ids(self) -> None:
        """A v2 market trades by its decimal positionIds and a v1 market by its clobTokenIds; other versions drop."""
        conn = _make_connection()
        t = GAMMA_V2["positionIds"][0]
        markets = [
            GAMMA_V1,  # its positionIds don't make it a v2 market
            {**GAMMA_V2, "clobTokenIds": None},
            {**GAMMA_V1, "id": "v1-no-clob-token-ids", "clobTokenIds": "[]"},
            *({**GAMMA_V2, "version": v} for v in (None, "V2", "v2\n", "v3")),
            *(  # positionIds missing, hex, a number, non-ASCII decimal digits
                {**GAMMA_V2, "positionIds": p}
                for p in (None, [hex(int(t))], [int(t)], [t.replace("7", "\u0667")])
            ),
            {**GAMMA_V2, "positionIds": ["1" * 5000]},  # longer than a uint256
        ]
        result = conn._filter_tradeable_markets(markets)
        assert [m["id"] for m in result] == ["559651", "6015109"]

    def test_market_version_unsupported_never_reaches_order(self) -> None:
        """Only v1 and binary v2 markets leave the connection, so a neg-risk or combinatorial V2 market is never sampled, even without negRisk, by its positionIds' module (positionId >> 248: 1 binary, 2 neg-risk, 3 combinatorial); sampling judges a V1 neg-risk one."""
        ids = GAMMA_V2["positionIds"]
        combo = dict(
            GAMMA_V2, id="3", positionIds=[ids[0], str(int(ids[1]) | 3 << 248)]
        )
        markets = [{**GAMMA_V1, "negRisk": True}, GAMMA_V2_NEG_RISK] + [
            {k: v for k, v in m.items() if k != "negRisk"}  # Gamma usually omits it
            for m in (GAMMA_V2, GAMMA_V2_NEG_RISK, combo)
        ]
        result = _make_connection()._filter_tradeable_markets(markets)
        assert [m["id"] for m in result] == ["559651", "6015109"]


# ---------------------------------------------------------------------------
# _fetch_markets applies tradeable filter
# ---------------------------------------------------------------------------


class TestFetchMarketsAppliesTradeableFilter:
    """Ensure _fetch_markets runs the new tradeable filter alongside the others."""

    def test_fetch_markets_drops_inactive_or_unpriced_markets(self) -> None:
        """Markets that pass yes/no but fail the tradeable filter are excluded."""
        conn = _make_connection()
        # Mix of yes/no markets: one tradeable, one missing prices, one inactive
        markets = [
            {
                "id": "keep",
                "createdAt": "2026-01-01T00:00:00Z",
                "outcomes": '["Yes","No"]',
                "outcomePrices": '["0.4","0.6"]',
                "clobTokenIds": '["tok1","tok2"]',
                "active": True,
                "version": "v1",
                "_poly_tags": ["politics"],
            },
            {
                "id": "drop_prices",
                "createdAt": "2026-01-01T00:00:00Z",
                "outcomes": '["Yes","No"]',
                "outcomePrices": "[]",
                "clobTokenIds": '["tok1","tok2"]',
                "active": True,
                "version": "v1",
                "_poly_tags": ["politics"],
            },
            {
                "id": "drop_inactive",
                "createdAt": "2026-01-01T00:00:00Z",
                "outcomes": '["Yes","No"]',
                "outcomePrices": '["0.4","0.6"]',
                "clobTokenIds": '["tok1","tok2"]',
                "active": False,
                "version": "v1",
                "_poly_tags": ["politics"],
            },
        ]
        conn._fetch_markets_by_tag_slug = MagicMock(return_value=(markets, None))

        result, error = conn._fetch_markets()
        assert error is None
        for cat_markets in result.values():
            ids = [m["id"] for m in cat_markets]
            assert ids == ["keep"]


# ---------------------------------------------------------------------------
# _filter_markets_by_created_at
# ---------------------------------------------------------------------------


class TestFilterMarketsByCreatedAt:
    """Tests for _filter_markets_by_created_at."""

    def test_filters_older_markets(self) -> None:
        """Removes markets created before MARKETS_MIN_CREATED_AT."""
        conn = _make_connection()
        markets = [
            {"id": "old", "createdAt": "2025-12-01T00:00:00Z"},
            {"id": "new", "createdAt": "2026-01-01T00:00:00Z"},
        ]
        result = conn._filter_markets_by_created_at(markets)
        assert len(result) == 1
        assert result[0]["id"] == "new"

    def test_missing_created_at_treated_as_empty_string(self) -> None:
        """Markets without createdAt are filtered out (empty string < MIN)."""
        conn = _make_connection()
        markets = [{"id": "no_date"}]
        result = conn._filter_markets_by_created_at(markets)
        assert result == []

    def test_all_pass(self) -> None:
        """Returns all markets when all are recent."""
        conn = _make_connection()
        markets = [
            {"id": "a", "createdAt": "2026-02-01T00:00:00Z"},
            {"id": "b", "createdAt": "2026-03-01T00:00:00Z"},
        ]
        result = conn._filter_markets_by_created_at(markets)
        assert len(result) == 2


# ---------------------------------------------------------------------------
# _filter_yes_no_markets
# ---------------------------------------------------------------------------


class TestFilterYesNoMarkets:
    """Tests for _filter_yes_no_markets."""

    def test_yes_no_market_passes(self) -> None:
        """Markets with Yes/No outcomes pass the filter."""
        conn = _make_connection()
        markets = [{"id": "yn", "outcomes": '["Yes", "No"]'}]
        result = conn._filter_yes_no_markets(markets)
        assert len(result) == 1

    def test_non_binary_market_filtered(self) -> None:
        """Markets with more than 2 outcomes are filtered out."""
        conn = _make_connection()
        markets = [{"id": "multi", "outcomes": '["A", "B", "C"]'}]
        result = conn._filter_yes_no_markets(markets)
        assert result == []

    def test_different_outcomes_filtered(self) -> None:
        """Markets without Yes/No pair are filtered out."""
        conn = _make_connection()
        markets = [{"id": "other", "outcomes": '["Option A", "Option B"]'}]
        result = conn._filter_yes_no_markets(markets)
        assert result == []

    def test_missing_outcomes_field_filtered(self) -> None:
        """Markets without 'outcomes' key are filtered out."""
        conn = _make_connection()
        markets = [{"id": "nofield"}]
        result = conn._filter_yes_no_markets(markets)
        assert result == []

    def test_invalid_json_in_outcomes_filtered(self) -> None:
        """Markets with invalid JSON in outcomes are filtered out."""
        conn = _make_connection()
        markets = [{"id": "bad", "outcomes": "not json {{"}]
        result = conn._filter_yes_no_markets(markets)
        assert result == []

    def test_case_insensitive_matching(self) -> None:
        """Matching is case-insensitive (yes/YES/Yes all accepted)."""
        conn = _make_connection()
        markets = [{"id": "ci", "outcomes": '["YES", "no"]'}]
        result = conn._filter_yes_no_markets(markets)
        assert len(result) == 1

    def test_empty_list(self) -> None:
        """Returns empty list when input is empty."""
        conn = _make_connection()
        result = conn._filter_yes_no_markets([])
        assert result == []


# ---------------------------------------------------------------------------
# _remove_duplicate_markets
# ---------------------------------------------------------------------------


class TestRemoveDuplicateMarkets:
    """Tests for _remove_duplicate_markets."""

    def test_removes_duplicates(self) -> None:
        """Only the first occurrence of each market ID is kept."""
        conn = _make_connection()
        markets = [
            {"id": "1", "slug": "first"},
            {"id": "2", "slug": "second"},
            {"id": "1", "slug": "duplicate"},
        ]
        result = conn._remove_duplicate_markets(markets)
        assert len(result) == 2
        assert result[0]["slug"] == "first"

    def test_no_id_market_skipped(self) -> None:
        """Markets without 'id' field are silently skipped."""
        conn = _make_connection()
        markets = [{"slug": "no_id"}]
        result = conn._remove_duplicate_markets(markets)
        assert result == []

    def test_empty_list(self) -> None:
        """Returns empty list when input is empty."""
        conn = _make_connection()
        result = conn._remove_duplicate_markets([])
        assert result == []

    def test_all_unique(self) -> None:
        """Returns all markets when there are no duplicates."""
        conn = _make_connection()
        markets = [{"id": "a"}, {"id": "b"}, {"id": "c"}]
        result = conn._remove_duplicate_markets(markets)
        assert len(result) == 3


# ---------------------------------------------------------------------------
# _fetch_markets
# ---------------------------------------------------------------------------


def _gamma_event_market(**overrides: Any) -> dict:
    """Build a tradeable yes/no market as flattened from a Gamma event.

    :param overrides: fields to replace
    :return: the market
    """
    market = {
        "id": "m1",
        "createdAt": "2026-01-01T00:00:00Z",
        "outcomes": '["Yes","No"]',
        "outcomePrices": '["0.5","0.5"]',
        "clobTokenIds": '["t1","t2"]',
        "active": True,
        "version": "v1",
        "_poly_tags": ["tech"],
    }
    market.update(overrides)
    return market


class TestFetchMarkets:
    """Tests for _fetch_markets."""

    def test_successful_fetch_returns_markets_by_category(self) -> None:
        """Returns dict of category->markets with Yes/No + tradeable filtering applied.

        Markets that do NOT have Yes/No outcomes, that are too old, or that
        are untradeable must be excluded even if returned by the API.
        """
        conn = _make_connection()
        # Mix: one valid tradeable market and two that should be filtered out
        markets = [
            # passes all filters
            {
                "id": "m1",
                "createdAt": "2026-01-01T00:00:00Z",
                "outcomes": '["Yes","No"]',
                "outcomePrices": '["0.5","0.5"]',
                "clobTokenIds": '["t1","t2"]',
                "active": True,
                "version": "v1",
                "_poly_tags": ["politics"],
            },
            # fails yes/no filter (multi-outcome)
            {
                "id": "m2",
                "createdAt": "2026-01-01T00:00:00Z",
                "outcomes": '["A","B","C"]',
                "outcomePrices": '["0.3","0.3","0.4"]',
                "clobTokenIds": '["t1","t2","t3"]',
                "active": True,
                "_poly_tags": ["politics"],
            },
            # fails createdAt filter (too old - empty string < MIN_CREATED_AT)
            {
                "id": "m3",
                "createdAt": "",
                "outcomes": '["Yes","No"]',
                "outcomePrices": '["0.5","0.5"]',
                "clobTokenIds": '["t1","t2"]',
                "active": True,
                "_poly_tags": ["politics"],
            },
        ]
        conn._fetch_markets_by_tag_slug = MagicMock(return_value=(markets, None))

        result, error = conn._fetch_markets()
        assert error is None
        assert isinstance(result, dict)
        # All categories attempted
        for cat in POLYMARKET_CATEGORY_TAGS:
            assert cat in result
        # Each category's list must contain only the one valid market
        for cat_markets in result.values():
            assert len(cat_markets) == 1
            assert cat_markets[0]["id"] == "m1"

    def test_markets_fetch_error_continues_other_categories(self) -> None:
        """Continues to next category when market fetch fails for one."""
        conn = _make_connection()
        # First category fails, rest succeed with empty list
        conn._fetch_markets_by_tag_slug = MagicMock(
            side_effect=[(None, "api error")]
            + [([], None)] * (len(POLYMARKET_CATEGORY_TAGS) - 1)
        )

        result, error = conn._fetch_markets()
        assert error is None
        # All categories with successful fetch (empty) should be present
        assert len(result) == len(POLYMARKET_CATEGORY_TAGS) - 1

    def test_unexpected_exception_returns_error(self) -> None:
        """Catches unexpected exceptions and returns error message."""
        conn = _make_connection()
        conn._fetch_markets_by_tag_slug = MagicMock(
            side_effect=RuntimeError("disk full")
        )

        result, error = conn._fetch_markets()
        assert result is None
        assert "Unexpected error" in error

    def test_fetch_markets_warns_on_full_tradeable_drop(self) -> None:
        """WARN when the tradeable filter drops 100% of a non-empty input.

        Guards against silent collapse if Polymarket ever changes how
        outcomePrices / clobTokenIds are encoded, or introduces a new
        lifecycle state that makes `active` falsy for every market.
        """
        conn = _make_connection()
        # Five yes/no markets, all inactive → tradeable filter drops all five.
        markets = [
            {
                "id": f"m{i}",
                "createdAt": "2026-01-01T00:00:00Z",
                "outcomes": '["Yes","No"]',
                "outcomePrices": '["0.5","0.5"]',
                "clobTokenIds": '["t1","t2"]',
                "active": False,
                "_poly_tags": ["politics"],
            }
            for i in range(5)
        ]
        conn._fetch_markets_by_tag_slug = MagicMock(return_value=(markets, None))

        result, error = conn._fetch_markets()
        assert error is None
        # Every category should have logged the 100% drop warning once.
        warning_calls = [
            c for c in conn.logger.warning.call_args_list if "dropped 100%" in str(c)
        ]
        assert len(warning_calls) == len(POLYMARKET_CATEGORY_TAGS)

    @staticmethod
    def _empty_tag_warnings(conn: Any) -> list:
        """Return the empty_tag warning messages the connection logged."""
        return [
            c.args[0]
            for c in conn.logger.warning.call_args_list
            if "[POLYSTRAT] empty_tag" in c.args[0]
        ]

    def test_fetch_markets_warns_once_per_empty_tag(self) -> None:
        """A tag whose fetch succeeds with no markets warns once, naming the tag."""
        conn = _make_connection()
        conn._fetch_markets_by_tag_slug = MagicMock(return_value=([], None))

        result, error = conn._fetch_markets()

        assert error is None
        assert result == {tag: [] for tag in POLYMARKET_CATEGORY_TAGS}
        warnings = self._empty_tag_warnings(conn)
        assert len(warnings) == len(POLYMARKET_CATEGORY_TAGS)
        calls = conn._fetch_markets_by_tag_slug.call_args_list
        for tag, message, call in zip(
            POLYMARKET_CATEGORY_TAGS, warnings, calls, strict=True
        ):
            _, end_date_min, end_date_max = call.args
            assert f"tag={tag} window={end_date_min}/{end_date_max} " in message

    def test_fetch_markets_no_empty_tag_warning_when_markets_returned(self) -> None:
        """A tag that returns markets logs no empty_tag warning."""
        conn = _make_connection()
        conn._fetch_markets_by_tag_slug = MagicMock(
            return_value=([_gamma_event_market()], None)
        )

        conn._fetch_markets()

        assert self._empty_tag_warnings(conn) == []

    def test_fetch_markets_no_empty_tag_warning_when_filters_drop_all(self) -> None:
        """A tag whose markets are all filtered out downstream is not reported empty."""
        conn = _make_connection()
        conn._fetch_markets_by_tag_slug = MagicMock(
            return_value=([_gamma_event_market(active=False)], None)
        )

        result, _ = conn._fetch_markets()

        assert result == {tag: [] for tag in POLYMARKET_CATEGORY_TAGS}
        assert self._empty_tag_warnings(conn) == []

    def test_fetch_markets_no_empty_tag_warning_on_fetch_error(self) -> None:
        """A failed tag fetch keeps the error log and logs no empty_tag warning."""
        conn = _make_connection()
        conn._fetch_markets_by_tag_slug = MagicMock(return_value=(None, "api error"))

        result, error = conn._fetch_markets()

        assert error is None
        assert result == {}
        assert conn.logger.error.call_count == len(POLYMARKET_CATEGORY_TAGS)
        assert self._empty_tag_warnings(conn) == []


# ---------------------------------------------------------------------------
# _fetch_markets_by_tag_slug (new /events-based fetcher)
# ---------------------------------------------------------------------------


class TestFetchMarketsByTagSlug:
    """Tests for _fetch_markets_by_tag_slug (the /events?tag_slug=X fetcher)."""

    def test_flattens_events_and_attaches_poly_tags(self) -> None:
        """Each event's tag slugs are attached to every child market as _poly_tags."""
        conn = _make_connection()
        events = [
            {
                "id": "e1",
                "tags": [{"slug": "politics"}, {"slug": "elections"}],
                "markets": [{"id": "m1"}, {"id": "m2"}],
            },
            {
                "id": "e2",
                "tags": [{"slug": "world"}],
                "markets": [{"id": "m3"}],
            },
        ]
        conn._request_with_retries = MagicMock(return_value=({"events": events}, None))

        result, error = conn._fetch_markets_by_tag_slug(
            "politics", "2025-01-01T00:00:00Z", "2025-01-05T00:00:00Z"
        )

        assert error is None
        assert len(result) == 3
        ids = [m["id"] for m in result]
        assert ids == ["m1", "m2", "m3"]
        assert result[0]["_poly_tags"] == ["politics", "elections"]
        assert result[1]["_poly_tags"] == ["politics", "elections"]
        assert result[2]["_poly_tags"] == ["world"]
        assert [m["_poly_event_id"] for m in result] == ["e1", "e1", "e2"]

    def test_paginates_until_next_cursor_absent(self) -> None:
        """Paginates /events/keyset until a response omits next_cursor."""
        from packages.valory.connections.polymarket_client.connection import (
            EVENTS_LIMIT,
        )

        page1 = [
            {"id": f"e{i}", "tags": [], "markets": [{"id": f"m{i}"}]}
            for i in range(EVENTS_LIMIT)
        ]
        page2 = [
            {"id": f"e{i}x", "tags": [], "markets": [{"id": f"m{i}x"}]}
            for i in range(3)
        ]
        conn = _make_connection()
        conn._request_with_retries = MagicMock(
            side_effect=[
                ({"events": page1, "next_cursor": "cursor-1"}, None),
                ({"events": page2}, None),
                ({"events": []}, None),  # the other market version
            ]
        )

        result, error = conn._fetch_markets_by_tag_slug(
            "politics", "2025-01-01T00:00:00Z", "2025-01-05T00:00:00Z"
        )
        assert error is None
        assert len(result) == EVENTS_LIMIT + 3
        # Second call must forward the cursor from page 1.
        second_call_params = conn._request_with_retries.call_args_list[1][1]["params"]
        assert second_call_params["after_cursor"] == "cursor-1"

    def test_empty_response_stops_pagination(self) -> None:
        """Empty events list stops pagination."""
        conn = _make_connection()
        conn._request_with_retries = MagicMock(return_value=({"events": []}, None))
        result, error = conn._fetch_markets_by_tag_slug(
            "politics", "2025-01-01T00:00:00Z", "2025-01-05T00:00:00Z"
        )
        assert result == []
        assert error is None

    def test_api_error_propagates(self) -> None:
        """Returns (None, error) on API error."""
        conn = _make_connection()
        conn._request_with_retries = MagicMock(return_value=(None, "boom"))
        result, error = conn._fetch_markets_by_tag_slug(
            "politics", "2025-01-01T00:00:00Z", "2025-01-05T00:00:00Z"
        )
        assert result is None
        assert error == "boom"

    def test_sends_correct_params_to_events_endpoint(self) -> None:
        """Hits /events/keyset with tag_slug, date window, limit, and no cursor on first call."""
        from packages.valory.connections.polymarket_client.connection import (
            EVENTS_LIMIT,
        )

        conn = _make_connection()
        conn._request_with_retries = MagicMock(return_value=({"events": []}, None))

        conn._fetch_markets_by_tag_slug(
            "politics", "2025-01-01T00:00:00Z", "2025-01-05T00:00:00Z"
        )

        call_args = conn._request_with_retries.call_args
        actual_url = call_args[0][0]
        actual_params = call_args[1]["params"]

        assert actual_url == f"{GAMMA_API_BASE_URL}/events/keyset"
        assert actual_params["tag_slug"] == "politics"
        assert actual_params["end_date_min"] == "2025-01-01T00:00:00Z"
        assert actual_params["end_date_max"] == "2025-01-05T00:00:00Z"
        assert actual_params["limit"] == EVENTS_LIMIT
        assert "offset" not in actual_params
        assert "after_cursor" not in actual_params

    def test_event_with_no_tags_yields_empty_poly_tags(self) -> None:
        """Markets under an event with no tags get _poly_tags=[] (not missing)."""
        conn = _make_connection()
        events = [{"id": "e1", "markets": [{"id": "m1"}]}]
        conn._request_with_retries = MagicMock(return_value=({"events": events}, None))

        result, error = conn._fetch_markets_by_tag_slug(
            "politics", "2025-01-01T00:00:00Z", "2025-01-05T00:00:00Z"
        )
        assert error is None
        assert result[0]["_poly_tags"] == []

    def test_event_with_no_markets_contributes_nothing(self) -> None:
        """An event without a markets list is skipped."""
        conn = _make_connection()
        events = [
            {"id": "e1", "tags": [{"slug": "x"}]},
            {"id": "e2", "tags": [{"slug": "y"}], "markets": [{"id": "m1"}]},
        ]
        conn._request_with_retries = MagicMock(return_value=({"events": events}, None))

        result, error = conn._fetch_markets_by_tag_slug(
            "politics", "2025-01-01T00:00:00Z", "2025-01-05T00:00:00Z"
        )
        assert error is None
        assert len(result) == 1
        assert result[0]["id"] == "m1"

    @pytest.mark.parametrize(
        "v2_pages",  # (version, cursor) -> V2 page served instead; None fails the read
        [
            pytest.param({}, id="True"),
            pytest.param({("v2", ""): None}, id="False"),
            pytest.param({("v2", ""): []}, id="v2_body_list"),
            pytest.param(
                {("v2", ""): {"events": [{"markets": [{"id": "3"}]}, "e"]}},
                id="v2_event_str",
            ),
            pytest.param(
                {("v2", ""): {"events": [{"markets": [{"id": "3"}, "m"]}]}},
                id="v2_market_str",
            ),
            pytest.param(
                {("v2", ""): {"events": [{"markets": [{"id": ["3"]}]}]}},
                id="v2_id_list",
            ),
            pytest.param({("v2", "c"): []}, id="v2_later_body_list"),
        ],
    )
    def test_market_version_discovery_includes_v2(self, v2_pages: Dict) -> None:
        """V1 events are read and V2 events with version=v2, each paged, and merged once per market; a V2 page gets one retry, and a failed or malformed V2 read can't drop the V1 markets."""
        from packages.valory.connections.polymarket_client.connection import (
            MAX_API_RETRIES,
        )

        tagged = [{"slug": "weather"}]
        pages = {  # (version, cursor) -> page; Gamma serves V1 unless asked for v2
            ("", ""): {
                "events": [{"tags": tagged, "markets": [{"id": "1"}]}],
                "next_cursor": "c",
            },
            ("", "c"): {"events": [{"tags": [], "markets": [{"id": "2"}]}]},
            ("v2", ""): {
                "events": [{"tags": tagged, "markets": [{"id": "1"}, {"id": "3"}]}],
                "next_cursor": "c",
            },
            ("v2", "c"): {"events": [{"tags": tagged, "markets": [{"id": "4"}]}]},
        }
        pages.update(v2_pages)

        def read(url: str, params: Dict, max_retries: int = 0) -> Any:
            page = pages[(params.get("version", ""), params.get("after_cursor", ""))]
            return (None, "Gamma down") if page is None else (page, None)

        conn = _make_connection()
        conn._request_with_retries = MagicMock(side_effect=read)

        result, error = conn._fetch_markets_by_tag_slug("weather", "start", "end")

        assert error is None
        assert sorted((m["id"], m["_poly_tags"]) for m in result) == [
            ("1", ["weather"]),
            ("2", []),
            *([] if v2_pages else [("3", ["weather"]), ("4", ["weather"])]),
        ]
        calls = conn._request_with_retries.call_args_list
        assert {c.args[0] for c in calls} == {f"{GAMMA_API_BASE_URL}/events/keyset"}
        sent = [dict(c.kwargs["params"]) for c in calls]
        tries = [c.kwargs.get("max_retries", MAX_API_RETRIES) for c in calls]
        assert sorted(
            (p.pop("version", ""), p.pop("after_cursor", ""), n)
            for p, n in zip(sent, tries)
        ) == [
            ("", "", MAX_API_RETRIES),
            ("", "c", MAX_API_RETRIES),
            ("v2", "", 2),
            *([] if ("v2", "") in v2_pages else [("v2", "c", 2)]),
        ]
        assert all(p == sent[0] for p in sent)  # same tag, window and limit

    def test_malformed_v1_body_fails_the_fetch(self) -> None:
        """A malformed V1 body still fails the whole fetch; only V2 is tolerated."""
        conn = _make_connection()
        conn._request_with_retries = MagicMock(return_value=([], None))
        markets, error = conn._fetch_markets()
        assert markets is None and "Unexpected error" in error


# ---------------------------------------------------------------------------
# _fetch_market_by_slug
# ---------------------------------------------------------------------------


class TestFetchMarketBySlug:
    """Tests for _fetch_market_by_slug."""

    def test_success(self) -> None:
        """Returns market data on successful request."""
        conn = _make_connection()
        market_data = {"id": "m1", "slug": "test-market"}
        mock_response = MagicMock()
        mock_response.json.return_value = market_data

        with patch("requests.get", return_value=mock_response):
            result, error = conn._fetch_market_by_slug("test-market")

        assert result == market_data
        assert error is None

    def test_request_exception_returns_error(self) -> None:
        """Returns error on RequestException."""
        conn = _make_connection()
        with patch(
            "requests.get",
            side_effect=requests.exceptions.RequestException("timeout"),
        ):
            result, error = conn._fetch_market_by_slug("test-market")

        assert result is None
        assert "Error fetching market by slug" in error

    def test_generic_exception_returns_error(self) -> None:
        """Returns error on unexpected exception."""
        conn = _make_connection()
        with patch("requests.get", side_effect=RuntimeError("oops")):
            result, error = conn._fetch_market_by_slug("test-market")

        assert result is None
        assert "Unexpected error" in error

    def test_url_includes_slug_parameter(self) -> None:
        """_fetch_market_by_slug uses GAMMA_API_BASE_URL/markets/slug/{slug}.

        The slug is part of the URL path, not a query parameter. Placing the slug
        in the wrong location would silently return no results or 404.
        """
        conn = _make_connection()
        slug = "my-test-market"
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"id": "m1"}

        with patch("requests.get", return_value=mock_resp) as mock_get:
            conn._fetch_market_by_slug(slug)

        url_called = mock_get.call_args[0][0]
        assert url_called == f"{GAMMA_API_BASE_URL}/markets/slug/{slug}"


# ---------------------------------------------------------------------------
# Data API v2 reads (positions and trades)
# ---------------------------------------------------------------------------

DW_ADDRESS = "0x5AE1AA40AB7790b7eEE44a780Ef34FF217F8785C"
SAMPLE_CURSOR = "cursor-page-2"
SAMPLE_CONDITION_ID = (
    "0x61c2b9e70f7fdf3441fd1cfa2c8fa93308fefe3f5ecc2db87c393efab3a207a3"
)
SAMPLE_TOKEN_ID = (
    "19481059675849073197346646944327368414853269458422440354312650320744503267393"
)


def _v2_position_row(redeemable: bool = False, **overrides: Any) -> dict:
    """Build a Data API v2 positions row shaped like a live response.

    :param redeemable: the row's redeemable flag
    :param overrides: fields to replace
    :return: the row
    """
    row = {
        "proxy_wallet": SAFE_ADDRESS,
        "token_id": SAMPLE_TOKEN_ID,
        "condition_id": SAMPLE_CONDITION_ID,
        "current_size": 1705.62,
        "avg_price": 0.0193,
        "entry_cost_usdc": 33.0839,
        "total_cost_usdc": 33.5,
        "current_price": 0.0,
        "redeemable": redeemable,
        "status": "REDEEMABLE" if redeemable else "OPEN",
        "archived": False,
        "title": "US x Iran Effective Ceasefire by August 31?",
        "outcome": "No",
        "outcome_index": 1,
        "negative_risk": False,
        "last_event_at": 1786557868,
    }
    row.update(overrides)
    return row


def _v2_trade_row(**overrides: Any) -> dict:
    """Build a Data API v2 trades row shaped like a live response.

    :param overrides: fields to replace
    :return: the row
    """
    row = {
        "proxy_wallet": SAFE_ADDRESS,
        "side": "BUY",
        "token_id": SAMPLE_TOKEN_ID,
        "condition_id": SAMPLE_CONDITION_ID,
        "size": 150.0,
        "price": 0.3,
        "timestamp": 1792418853,
        "outcome": "No",
        "outcome_index": 1,
        "transaction_hash": "0x85eb",
        "pseudonym": "Admirable-Child",
    }
    row.update(overrides)
    return row


def _v2_response(rows: Any, next_cursor: Any = None) -> MagicMock:
    """Build a fake HTTP response carrying one Data API v2 page.

    :param rows: the page's `data` value
    :param next_cursor: the page's `pagination.next_cursor`
    :return: the fake response
    """
    response = MagicMock()
    response.json.return_value = {
        "data": rows,
        "pagination": {
            "limit": 100,
            "has_more": bool(next_cursor),
            "next_cursor": next_cursor,
        },
    }
    return response


def _sent_params(mock_get: MagicMock, call_index: int = 0) -> dict:
    """Return the query parameters of one recorded requests.get call.

    :param mock_get: the patched requests.get
    :param call_index: which call to inspect
    :return: the params sent
    """
    return mock_get.call_args_list[call_index][1]["params"]


# Real Data API /v2/positions rows, trimmed to the fields the code reads: a Safe
# holding both sides of a resolved V2 neg-risk market ("No" won) and its V1 rows.
# https://data-api.polymarket.com/v2/positions?user=0x378a84d576bc58df81a25638b051c729edf7f885&status=REDEEMABLE&include_archived=true&limit=500
V2_WIN, V1_WIN, V1_LOSE, V2_LOSE = json.loads("""[
{"token_id": "1300360066161977289524430685838222987903983325604679475414554323874840838145", "condition_id": "0x02dffa4b8e1f2af8be25e1443a82c69f88000500000000000000000000000000", "outcome_index": 1, "current_size": 1.0526, "current_value": 1.0526, "current_price": 1.0, "redeemable": true, "negative_risk": true, "entry_cost_usdc": 0.9999, "title": "Will Central Park’s maximum temperature be 59°F or below on October 20, 2026?"},
{"token_id": "50122824272784274265949198122337312072892569991370352556120170615749327480792", "condition_id": "0x2e7749c534f9ac6576d6d58c33e0d598fcd8a99b37ae8be4b34e27b83578ebca", "outcome_index": 1, "current_size": 1.0416, "current_value": 1.0416, "current_price": 1.0, "redeemable": true, "negative_risk": false, "entry_cost_usdc": 0.9999, "title": "Bitcoin Up or Down - October 20, 11:45AM-11:50AM ET"},
{"token_id": "12432397535027976576229256511506328206877382331083681904543078188555197478702", "condition_id": "0x2b0aa2725ea5a3c8ca2854aa6341ac0d245c12d7ee82c2eed898891992e40338", "outcome_index": 0, "current_size": 1.1627, "current_value": 0.0, "current_price": 0.0, "redeemable": true, "negative_risk": false, "entry_cost_usdc": 0.9999, "title": "Bitcoin Up or Down - October 20, 11:35AM-11:40AM ET"},
{"token_id": "1300360066161977289524430685838222987903983325604679475414554323874840838144", "condition_id": "0x02dffa4b8e1f2af8be25e1443a82c69f88000500000000000000000000000000", "outcome_index": 0, "current_size": 1.0526, "current_value": 0.0, "current_price": 0.0, "redeemable": true, "negative_risk": true, "entry_cost_usdc": 0.9999, "title": "Will Central Park’s maximum temperature be 59°F or below on October 20, 2026?"}
]""")
# Open V2 binary, V1 (token ID top byte 0x01) and V1 (condition ID ending in a
# zero byte) rows of a wallet, then a winning "Yes" V2 binary row of another.
# https://data-api.polymarket.com/v2/positions?user=0x5bdf08637500cc12de6688c3c908a990d410e240&limit=500
# https://data-api.polymarket.com/v2/positions?user=0x71485bdd23e308b2faab685f122175292fcaeec9&status=REDEEMABLE&include_archived=true&limit=500
V2_OPEN, V1_OPEN, V1_00, V2_WIN0 = json.loads("""[
{"token_id": "686342014231208532311977908354326755387739596605141201213029204596382236673", "condition_id": "0x018474b034e4c7fbeb28c0cf4772ae5d7e000000000000000000000000000000", "outcome_index": 1, "current_size": 10.0, "current_value": 7.05, "current_price": 0.705, "redeemable": false, "negative_risk": false, "entry_cost_usdc": 6.9, "title": "Zcash Up or Down - October 21, 9:30PM-9:45PM ET"},
{"token_id": "533848389579378347435675393657953161373132149476495818044608252655854869002", "condition_id": "0x43c709c75fed36db6c206cadf2c4d95056829095bc357294514bb0de52727ca0", "outcome_index": 0, "current_size": 5.0, "current_value": 0.0625, "current_price": 0.0125, "redeemable": false, "negative_risk": true, "entry_cost_usdc": 0.3571, "title": "Will New Mexico State Aggies Win the 2026 Conference USA Championship?"},
{"token_id": "73854236012894472921118837797709685990766485520105972396162507024624016818352", "condition_id": "0x97e292152cdd414c2dcab4381d7eb2e6c59c98e8f53721df59bf83c8eb7eb700", "outcome_index": 1, "current_size": 5.0, "current_value": 0.0025, "current_price": 0.0005, "redeemable": false, "negative_risk": false, "entry_cost_usdc": 3.25, "title": "Bucks vs. Wizards: O/U 232.5"},
{"token_id": "495099235152725588201991226912420825532590817323357329480139627250245959680", "condition_id": "0x0118375b48443dbc85984171d6cdcf12f3000000000000000000000000000000", "outcome_index": 0, "current_size": 2.0947, "current_value": 2.0947, "current_price": 1.0, "redeemable": true, "negative_risk": false, "entry_cost_usdc": 1.9899, "title": "Will Central Park record at least 0.01 inches of precipitation on October 16, 2026?"}
]""")
V2_SAFE = to_checksum_address("0x378a84d576bc58df81a25638b051c729edf7f885")
# The decision-maker params naming the contracts above.
V2_PARAMS = dict(
    polymarket_collateral_address=COLLATERAL_ADDRESS,
    polymarket_ctf_address=CTF_ADDRESS,
    polymarket_ctf_collateral_adapter_address=CTF_COLLATERAL_ADAPTER,
    polymarket_neg_risk_ctf_collateral_adapter_address=NEG_RISK_CTF_COLLATERAL_ADAPTER,
    polymarket_position_manager_address=POSITION_MANAGER,
    polymarket_router_address=ROUTER,
)
V2_DW = to_checksum_address(DW_ADDRESS)
# Derived from /v2/tokens, as the spec says a positions row carries it: the V2
# "Yes" token of a market carried over from V1, whose rows keep the legacy CTF
# condition ID (https://gamma-api.polymarket.com/markets/559651). No wallet
# holds it: the size is a round test value.
XI = json.loads(
    '{"token_id": "895257453734540292493143124621755605615887197499956109032745153687078305792", "condition_id": "0xa467b14d51f01b957109d9cbb1d6c124fab2a089d52ed8f471d23c2812e743b7", "outcome_index": 0, "current_size": 1.0, "redeemable": false, "negative_risk": false, "title": "Xi Jinping out before 2027?"}'
)
XI_WON = {**XI, "redeemable": True, "current_value": 1.0}  # as if it resolved Yes
# Each fixture token's `module` in /v2/tokens: v1_ctf is V1, binary and neg_risk V2.
# https://data-api.polymarket.com/v2/tokens?token_id=<the fixture token IDs>
TOKEN_MODULES = {
    row["token_id"]: module
    for row, module in zip(
        (V2_WIN, V1_WIN, V1_LOSE, V2_LOSE, V2_OPEN, V1_OPEN, V1_00, V2_WIN0, XI),
        "neg_risk v1_ctf v1_ctf neg_risk binary v1_ctf v1_ctf binary binary".split(),
    )
}
V2_TOKEN_IDS = {token for token, module in TOKEN_MODULES.items() if module != "v1_ctf"}
# The holders' balanceOf on PositionManager (V2) or the CTF (V1) at fetch time;
# the Data API rounds sizes to four decimals.
ONCHAIN_BALANCE = {
    row["token_id"]: balance
    for row, balance in zip(
        (V2_WIN, V2_LOSE, V1_WIN, V1_LOSE, V2_OPEN, V1_OPEN, V1_00, V2_WIN0, XI),
        (1052620, 1052620, 1041650, 1162785, 10000000, 5000000, 5000000, 2094720)
        + (10**6,),
    )
}


def _selector(signature: str) -> bytes:
    """Return the 4-byte selector of a function signature."""
    return keccak(text=signature)[:4]


def _ledger(holder: str, *rows: dict) -> Dict[tuple, int]:
    """Give ``holder`` each row's on-chain balance on the row's ledger."""
    return {
        (
            POSITION_MANAGER if row["token_id"] in V2_TOKEN_IDS else CTF_ADDRESS,
            holder,
            int(row["token_id"]),
        ): ONCHAIN_BALANCE[row["token_id"]]
        for row in rows
    }


def _fake_chain(balances: Dict[tuple, int]) -> MagicMock:
    """Build a w3 stand-in answering balance and nonce reads from ``balances``."""
    w3 = MagicMock(keccak=Web3.keccak, to_checksum_address=to_checksum_address)

    def call(tx: dict, *_: Any) -> bytes:
        data, token = HexBytes(tx["data"]), to_checksum_address(tx["to"])
        if data[:4] == _selector("balanceOfBatch(address[],uint256[])"):
            owners, ids = abi_decode(["address[]", "uint256[]"], data[4:])
            keys = [(token, to_checksum_address(o), i) for o, i in zip(owners, ids)]
            return abi_encode(["uint256[]"], [[balances.get(k, 0) for k in keys]])
        if data[:4] == _selector("balanceOf(address,uint256)"):
            owner, token_id = abi_decode(["address", "uint256"], data[4:])
            key: tuple = (token, to_checksum_address(owner), token_id)
        elif data[:4] == _selector("balanceOf(address)"):
            key = (token, to_checksum_address(abi_decode(["address"], data[4:])[0]))
        else:
            assert data[:4] == _selector("nonce()"), f"unexpected eth_call {tx}"
            key = ()
        return balances.get(key, 0).to_bytes(32, "big")

    w3.eth.call.side_effect = call
    return w3


TRANSFER_ARGS = {  # selector: argument types
    _selector(signature): signature[signature.index("(") + 1 : -1].split(",")
    for signature in (
        "transfer(address,uint256)",
        "safeTransferFrom(address,address,uint256,uint256,bytes)",
        "safeBatchTransferFrom(address,address,uint256[],uint256[],bytes)",
    )
}


def _apply_transfer(
    balances: Dict[tuple, int], sender: str, token: str, data: Any
) -> None:
    """Apply an ERC-20 or ERC-1155 transfer call made by ``sender`` to ``balances``."""
    data, token, sender = (
        HexBytes(data),
        to_checksum_address(token),
        to_checksum_address(sender),
    )
    assert bytes(data[:4]) in TRANSFER_ARGS, f"unexpected call to {token}"
    args = abi_decode(TRANSFER_ARGS[bytes(data[:4])], data[4:])
    if len(args) == 2:  # ERC-20: balances keyed by (token, holder)
        src, to, moves = sender, args[0], [((), args[1])]
    else:  # ERC-1155: balances keyed by (token, holder, id)
        src, to, ids, amounts = args[:4]
        batch = isinstance(ids, tuple)
        moves = [
            ((i,), a) for i, a in (zip(ids, amounts) if batch else [(ids, amounts)])
        ]
    assert to_checksum_address(src) == sender, "moves only the sender's own tokens"
    for token_id, amount in moves:
        src_key = (token, sender, *token_id)
        dst_key = (token, to_checksum_address(to), *token_id)
        assert 0 < amount <= balances.get(src_key, 0), f"{amount} exceeds {src_key}"
        balances[src_key] -= amount
        balances[dst_key] = balances.get(dst_key, 0) + amount


def _held(balances: Dict[tuple, int]) -> Dict[tuple, int]:
    """Drop the empty balances."""
    return {key: value for key, value in balances.items() if value}


def _tokens_response(ids: list, modules: dict, down: Any = False) -> MagicMock:
    """Answer a /v2/tokens read with each known token's module, fail it, or reply with the body ``down`` gives."""
    response = MagicMock()
    if down is True:
        response.raise_for_status.side_effect = requests.exceptions.HTTPError("503")
    rows = [{"token_id": i, "module": modules[i]} for i in ids if i in modules]
    response.json.return_value = {"data": rows} if isinstance(down, bool) else down
    return response


def _positions_get(*pages: MagicMock, down: bool = False) -> Any:
    """Serve positions pages in turn (the last one repeats) and V1 tokens' modules."""
    queue = list(pages)

    def get(url: str, params: Optional[dict] = None, **_: Any) -> MagicMock:
        if url.startswith(f"{DATA_API_BASE_URL}/v2/tokens"):
            ids = params["token_id"].split(",")  # type: ignore[index]
            return _tokens_response(ids, dict.fromkeys(ids, "v1_ctf"), down)
        return queue.pop(0) if len(queue) > 1 else queue[0]

    return get


@contextmanager
def _v2_world(pages: Dict[str, list], balances: Dict[tuple, int]) -> Generator:
    """Yield a ``V2_SAFE`` connection reading ``pages`` from the Data API and ``balances`` from the chain."""
    conn = _make_connection()
    conn.dw_address, conn.w3 = V2_DW, _fake_chain(balances)
    conn.pages, conn.balances = pages, balances
    conn.configuration.config.get.side_effect = lambda key, *_, **__: (
        {"polygon": V2_SAFE} if key == "safe_contract_addresses" else None
    )
    conn.relayer_client.execute.return_value.get_transaction.return_value = {}
    conn.relayer_proxy.exec_wallet_batch.return_value = "0xbatch"

    conn.token_lookups, conn.tokens_down, conn.modules = [], False, TOKEN_MODULES

    def get(url: str, params: dict, **_: Any) -> MagicMock:
        if urlsplit(url).path == "/v2/tokens":
            ids = params["token_id"].split(",")
            conn.token_lookups.append(sorted(ids))
            return _tokens_response(ids, conn.modules, conn.tokens_down)
        assert url == DATA_API_POSITIONS_URL, f"unexpected GET {url}"
        rows = pages.get(to_checksum_address(params["user"]), [])
        redeemable_only = params.get("status") == "REDEEMABLE"
        listed = [
            r
            for r in rows
            if (r["redeemable"] or not redeemable_only)
            and r["current_size"] >= params["filter_amount"]
        ]
        return _v2_response(listed)

    with patch("requests.get", side_effect=get):
        yield conn


def _safe_world(*rows: dict) -> Any:
    """Return a ``_v2_world`` whose Safe holds ``rows``."""
    return _v2_world({V2_SAFE: list(rows)}, _ledger(V2_SAFE, *rows))


def _wire(behaviour: Any, conn: Any) -> None:
    """Answer the behaviour's Polymarket requests with ``conn``."""

    def send(request: dict, none_on_error: bool = False) -> Generator:
        response, error = conn._route_request(json.loads(json.dumps(request)))
        yield
        return None if error and none_on_error else json.loads(json.dumps(response))

    behaviour.send_polymarket_connection_request = send
    behaviour._send_polymarket_request = lambda kind, params: send(
        {"request_type": kind.value, "params": params}, none_on_error=True
    )


def test_v2_position_custody_swept_to_safe() -> None:
    """The DW sweep moves V2 shares through PositionManager, and pUSD and V1 shares."""
    dust = (POSITION_MANAGER, V2_DW, int(V2_WIN["token_id"]))  # one base unit moves too
    pusd = (COLLATERAL_ADDRESS, V2_DW)
    balances = {**_ledger(V2_DW, V2_OPEN, V1_OPEN), dust: 1, pusd: 2500000}
    swept = {(key[0], V2_SAFE, *key[2:]): value for key, value in balances.items()}
    token_ids = [int(row["token_id"]) for row in (V1_OPEN, V2_WIN, V2_OPEN)]
    with _v2_world({}, balances) as conn:
        response, error = conn._sweep_dw(dw_address=V2_DW, token_ids=token_ids)
        dw, _, calls = conn.relayer_proxy.exec_wallet_batch.call_args.args
        pusd_call = conn._encode_erc20_transfer(V2_SAFE, 2500000)
        v1_call = conn._encode_erc1155_safe_transfer(
            V2_DW, V2_SAFE, int(V1_OPEN["token_id"]), 5000000
        )
    assert (error, response["swept"], dw) == (None, True, V2_DW)
    assert {"target": COLLATERAL_ADDRESS, "data": pusd_call} in calls
    assert {"target": CTF_ADDRESS, "data": v1_call} in calls
    for call in calls:
        _apply_transfer(balances, V2_DW, call["target"], call["data"])
    assert _held(balances) == swept


@pytest.mark.parametrize("held", [V2_WIN, XI])
@pytest.mark.parametrize("lookup", ["ok", "down", "unknown", "null", "", "directional"])
def test_v2_position_detected_by_token_module(lookup: str, held: dict) -> None:
    """Rows are classed by their token's /v2/tokens module, looked up once in one batch; an unknown possible-V2 row fails the read and is looked up again."""
    rows = (V2_WIN, V1_WIN, XI)  # XI's row carries its market's legacy condition ID
    with _safe_world(*rows) as conn:
        conn.tokens_down = lookup == "down"
        conn.modules = dict(TOKEN_MODULES)
        if lookup == "unknown":  # /v2/tokens leaves out a token it doesn't know
            del conn.modules[held["token_id"]]
        if lookup not in ("ok", "down", "unknown"):
            # no module, or one with no documented V2 module ID, is as good as missing
            conn.modules[held["token_id"]] = None if lookup == "null" else lookup
        reads = [conn._fetch_all_positions() for _ in range(2)]
    if lookup != "ok":
        assert [positions for positions, _ in reads] == [None, None]
        assert all(held["token_id"] in error for _, error in reads)
        assert held["token_id"] in conn.token_lookups[1]  # unknowns not cached
        return
    v2_balances = [
        ONCHAIN_BALANCE[r["token_id"]] if r is not V1_WIN else None for r in rows
    ]
    assert [[p.get(V2_BALANCE_KEY) for p in ps] for ps, _ in reads] == [v2_balances] * 2
    assert conn.w3.eth.call.call_count == len(reads)  # one balance read per read
    assert conn.token_lookups == [sorted(row["token_id"] for row in rows)]


V1_ROWS = (V1_WIN, V1_LOSE, V1_OPEN, V1_00)  # V1_OPEN's token ID top byte is 0x01


@pytest.mark.parametrize(
    "row,possible_v2",
    [(row, False) for row in V1_ROWS]
    + [(row, True) for row in (V2_WIN, V2_LOSE, V2_OPEN, V2_WIN0, XI)]
    + [({**V2_OPEN, "outcome_index": None}, True)]
    + [({**V2_OPEN, "token_id": None}, False), ({**V2_OPEN, "token_id": "x"}, False)],
)
def test_v2_layout_never_matches_a_v1_token(row: dict, possible_v2: bool) -> None:
    """A row could be V2 when its position ID's top byte is a V2 module and its low byte its outcome index."""
    assert PolymarketClientConnection._could_be_v2(row) is possible_v2


def test_onchain_read_takes_sizes_from_the_chain() -> None:
    """Rows of positions the holder no longer has are left out, on either ledger."""
    no_id = {k: v for k, v in V1_WIN.items() if k != "token_id"}
    rows = (V1_OPEN, V1_00, V2_OPEN, XI, no_id)
    held = {**_ledger(V2_DW, V1_OPEN, V2_OPEN), **_ledger(V2_SAFE, V1_00, XI)}
    held[(CTF_ADDRESS, V2_DW, int(V1_OPEN["token_id"]))] = 1234567
    with _v2_world({V2_DW: list(rows)}, held) as conn:
        positions, error = conn._fetch_all_positions(address=V2_DW, onchain=True)
        listed, _ = conn._fetch_all_positions(address=V2_DW)
    assert error is None
    assert [(p.get("asset"), p["size"]) for p in positions] == [
        (V1_OPEN["token_id"], 1.234567),
        (V2_OPEN["token_id"], 10.0),
        (None, V1_WIN["current_size"]),
    ]
    assert len(listed) == len(rows)
    logged = str(conn.logger.info.call_args_list)
    dropped = [row["token_id"] in logged for row in (V1_00, XI, V1_OPEN)]
    assert dropped == [True, True, False]


def test_ctf_decimal_factor() -> None:
    """Outcome shares have 6 decimals."""
    assert CTF_DECIMAL_FACTOR == 10**6


@pytest.mark.parametrize(
    "failure,logged",
    [
        (
            requests.HTTPError(
                "429 for url: https://rpc/v2/KEY", response=MagicMock(status_code=429)
            ),
            "HTTP status: 429, RPC error code: None",
        ),
        (
            Web3RPCError(
                "KEY", rpc_response={"error": {"code": -32005, "message": "KEY"}}
            ),
            "HTTP status: None, RPC error code: -32005",
        ),
        (
            BadResponseFormat("KEY"),
            "HTTP status: None, RPC error code: None",
        ),
    ],
)
@pytest.mark.parametrize("row", [V1_OPEN, V2_OPEN])
def test_onchain_read_fails_without_the_chain(
    row: Dict[str, Any], failure: Exception, logged: str
) -> None:
    """An RPC failure is an error, not an empty wallet, and never names the RPC."""
    with _safe_world(row) as conn:
        conn.w3.eth.call.side_effect = failure
        positions, error = conn._route_request(
            {"request_type": "fetch_all_positions", "params": {"onchain": True}}
        )
    assert positions == {"error": error}
    assert error == f"Can't read the balances of {V2_SAFE}: {type(failure).__name__}"
    message = conn.logger.error.call_args.args[0]
    assert logged in message and "_erc1155_balance_of_batch" in message
    assert "KEY" not in str(conn.logger.mock_calls)
    conn.logger.exception.assert_not_called()


@pytest.mark.parametrize("module", ["binary", "", "directional"])
def test_v2_module_must_fit_the_position_id(module: str) -> None:
    """A V1-layout row named a V2 module fails the read; with an undocumented module it reads as V1."""
    with _safe_world(V1_WIN, V2_WIN) as conn:
        conn.modules = {**TOKEN_MODULES, V1_WIN["token_id"]: module}
        positions, error = conn._fetch_all_positions()
    if module == "binary":
        assert positions is None and V1_WIN["token_id"] in error
        return
    assert error is None
    assert [V2_BALANCE_KEY in p for p in positions] == [False, True]


def test_v2_rows_without_a_token_id_read_as_v1() -> None:
    """Rows with no token ID skip the module lookup and read as V1, next to a V2 row."""
    no_id = {k: v for k, v in V1_WIN.items() if k != "token_id"}
    rows = [V2_WIN, no_id, {**V1_LOSE, "token_id": None}]
    with _v2_world({V2_SAFE: rows}, _ledger(V2_SAFE, V2_WIN)) as conn:
        positions, error = conn._fetch_all_positions()
    assert error is None and conn.token_lookups == [[V2_WIN["token_id"]]]
    assert [p.get(V2_BALANCE_KEY) for p in positions] == [
        ONCHAIN_BALANCE[V2_WIN["token_id"]],
        None,
        None,
    ]


@pytest.mark.parametrize(
    "tokens_down",
    [True, {"data": None}, [], {"data": ["v1_ctf"]}],
    ids=["down", "null-data", "list-body", "non-dict-row"],
)
def test_v2_token_outage_leaves_v1_rows_as_before(tokens_down: Any) -> None:
    """With /v2/tokens down or malformed, V1-only positions, malformed ones too, are read as V1 rows with no balance read."""
    rows = (
        *V1_ROWS,
        {**V1_WIN, "outcome_index": None},
        {**V1_LOSE, "condition_id": None},
    )
    with _safe_world(*rows) as conn:
        conn.tokens_down = tokens_down
        positions, error = conn._fetch_all_positions()
    assert error is None and conn.w3.eth.call.call_count == 0
    assert positions == [conn._to_v1_fields(r, POSITION_FIELDS_V2_TO_V1) for r in rows]


def test_v2_position_short_balance_answer_fails_read() -> None:
    """A balanceOfBatch answer shorter than its ids fails the read instead of leaving a V2 row on the V1 path."""
    with _safe_world(V2_WIN, V1_WIN, XI) as conn:
        chain = conn.w3.eth.call.side_effect  # the read's only eth_call is the batch
        conn.w3.eth.call.side_effect = lambda tx, *a: abi_encode(
            ["uint256[]"], [abi_decode(["uint256[]"], chain(tx, *a))[0][:-1]]
        )
        response, error = conn._route_request(
            {"request_type": "fetch_all_positions", "params": {}}
        )
    assert response is None and error


def test_v2_position_balances_read_in_chunks() -> None:
    """Balances are read in chunks of BALANCE_BATCH_LIMIT ids, each row keeping its own balance."""
    rows = (V2_WIN, V1_WIN, XI)
    with (
        _safe_world(*rows) as conn,
        patch(f"{CONNECTION_MODULE}.BALANCE_BATCH_LIMIT", 1),
    ):
        positions, error = conn._fetch_all_positions()
    assert error is None and conn.w3.eth.call.call_count == 2
    assert [p.get(V2_BALANCE_KEY) for p in positions] == [
        ONCHAIN_BALANCE[V2_WIN["token_id"]],
        None,
        ONCHAIN_BALANCE[XI["token_id"]],
    ]


@pytest.mark.parametrize(
    "bet,module,gamma,asset",
    [  # a buy's bet, the token's cached module, Gamma's answers to a sell's lookups
        # by version, in order (None: a buy), and the order's field (None: no order)
        ({"market_version": "v1"}, "binary", None, "token_id"),
        ({"market_version": "v2"}, "v1_ctf", None, "position_id"),
        ({}, "binary", None, "token_id"),  # a bet stored without a version
        ({}, "binary", {"v1": [GAMMA_V1]}, "token_id"),
        ({}, "v1_ctf", {"v1": [], "v2": [GAMMA_V2]}, "position_id"),
        ({}, "binary", {"v1": [], "v2": []}, None),
        ({}, "binary", {"v1": requests.RequestException(), "v2": []}, None),
        ({}, "v1_ctf", {"v1": [], "v2": requests.RequestException()}, None),
        ({}, "binary", {v: [dict(GAMMA_V2, version="v3")] for v in ("v1", "v2")}, None),
    ],
)
def test_market_version_v2_order_uses_position_id(
    bet: Dict, module: str, gamma: Optional[Dict], asset: Optional[str]
) -> None:
    """A buy names its token by position ID for a v2 market and by token ID otherwise; a sell asks Gamma for the token's v1 market, then its v2 one, never using its cached /v2/tokens module, and is skipped when neither is found."""
    token = GAMMA_V2["positionIds"][0]

    def get(*_: Any, params: Dict[str, str], **__: Any) -> MagicMock:
        return MagicMock(**{"json.side_effect": [gamma[params["version"]]]})

    conn = _make_connection()
    _arm_preflight(conn)
    conn._token_modules[token] = module
    conn.client.create_market_order.return_value = TestPlaceBet._make_signed_order_v2()
    conn.client.post_order.return_value = {"status": "matched", "orderID": "o-1"}
    place = conn._place_bet if gamma is None else conn._sell_position
    with patch("requests.get", side_effect=get) as gamma_get:
        response, error = place(token, 10.0, **bet)
    assert gamma_get.call_args_list == [  # one try each
        (
            (f"{GAMMA_API_BASE_URL}/markets",),
            {
                "params": {"clob_token_ids": token, "version": version},
                "timeout": API_REQUEST_TIMEOUT,
            },
        )
        for version in gamma or []
    ]
    if asset is None:
        assert error and response["error"] == error
        assert not conn.client.mock_calls  # nothing signed or posted
        return
    assert not error
    (order_args,), _ = conn.client.create_market_order.call_args
    assert getattr(order_args, asset) == token
    assert {order_args.token_id, order_args.position_id} == {token, None}


def test_market_version_signed_order_cache_keyed_by_exchange() -> None:
    """An order cached without a marker replays for a v1 bet but is re-signed by position ID for a v2 bet, whose new order replays on retry and is never replayed for a v1 bet; a v1 bet's new order is marked by token ID and replays."""
    token = V2_OPEN["token_id"]
    order = TestPlaceBet._make_signed_order_v2()  # on "tok", a V1 token
    # This order cached without a marker, and one on the V2 token
    v1_cached = dict(dataclasses.asdict(order), side=0, signatureType=2)
    v1_cached["clob_version"] = "v2"
    stale = json.dumps({**v1_cached, "tokenId": token})
    fresh = dataclasses.replace(order, tokenId=token, salt="2")
    conn = _make_connection()
    _arm_preflight(conn)
    conn.client.create_market_order.return_value = fresh
    conn.client.post_order.return_value = {"status": "matched"}
    with patch("requests.get"):
        conn._place_bet("tok", 10.0, json.dumps(v1_cached))  # a bet with no version
        first, _ = conn._place_bet(token, 10.0, stale, market_version="v2")
        for version in ("v2", "v1"):
            conn._place_bet(
                token, 10.0, first["signed_order_json"], market_version=version
            )
        v1_bet, _ = conn._place_bet("tok", 10.0, market_version="v1")
        v1_json = v1_bet["signed_order_json"]
        conn._place_bet("tok", 10.0, v1_json, market_version="v1")
    assert json.loads(v1_json)["asset_field"] == "token_id"
    args = [c.args[0] for c in conn.client.create_market_order.call_args_list]
    assert [(a.token_id, a.position_id) for a in args] == [
        (None, token),
        (token, None),
        ("tok", None),
    ]
    posted = [c.args[0] for c in conn.client.post_order.call_args_list]
    assert posted == [order, fresh, fresh, fresh, fresh, fresh]


class TestBoolParam:
    """Tests for _bool_param."""

    @pytest.mark.parametrize("value,expected", [(True, "true"), (False, "false")])
    def test_renders_lowercase(self, value: bool, expected: str) -> None:
        """Booleans go out as lowercase strings; v2 rejects Python's `True`."""
        assert _bool_param(value) == expected


class TestGetDataApiPage:
    """Tests for _get_data_api_page."""

    def test_returns_rows_and_next_cursor(self) -> None:
        """A page yields its rows and the cursor of the next page."""
        conn = _make_connection()
        rows = [_v2_trade_row()]
        with patch("requests.get", return_value=_v2_response(rows, SAMPLE_CURSOR)):
            result = conn._get_data_api_page(
                DATA_API_TRADES_URL, {"user": SAFE_ADDRESS}
            )
        assert result == (rows, SAMPLE_CURSOR, None)

    def test_null_data_is_an_empty_page(self) -> None:
        """`data: null` is a documented miss, not an error."""
        conn = _make_connection()
        with patch("requests.get", return_value=_v2_response(None)):
            result = conn._get_data_api_page(DATA_API_TRADES_URL, {})
        assert result == ([], None, None)

    @pytest.mark.parametrize("cursor", [None, SAMPLE_CURSOR])
    def test_sends_cursor_only_when_given(self, cursor: Any) -> None:
        """The cursor is a query parameter only after the first page."""
        conn = _make_connection()
        with patch("requests.get", return_value=_v2_response([])) as mock_get:
            conn._get_data_api_page(DATA_API_TRADES_URL, {"user": SAFE_ADDRESS}, cursor)
        assert _sent_params(mock_get).get("cursor") == cursor

    @pytest.mark.parametrize(
        "body",
        [
            [_v2_trade_row()],
            {"data": [_v2_trade_row()]},
            {"data": "rows", "pagination": {}},
            {"data": ["not-a-row"], "pagination": {}},
            None,
        ],
    )
    def test_unexpected_shape_returns_error(self, body: Any) -> None:
        """A v1-shaped or otherwise malformed body is an error, never rows."""
        conn = _make_connection()
        response = MagicMock()
        response.json.return_value = body
        with patch("requests.get", return_value=response):
            rows, next_cursor, error = conn._get_data_api_page(DATA_API_TRADES_URL, {})
        assert rows is None and next_cursor is None
        assert "Unexpected response shape" in error

    @pytest.mark.parametrize(
        "failure,message",
        [
            (requests.exceptions.HTTPError("400 Bad Request"), "Error fetching"),
            (requests.exceptions.ConnectionError("down"), "Error fetching"),
            (ValueError("Expecting value"), "Error fetching"),
            (RuntimeError("boom"), "Unexpected error fetching"),
        ],
    )
    def test_failed_read_returns_error(self, failure: Exception, message: str) -> None:
        """HTTP errors, non-JSON bodies and anything else come back as an error."""
        conn = _make_connection()
        response = MagicMock()
        response.json.side_effect = failure
        with patch("requests.get", return_value=response):
            rows, next_cursor, error = conn._get_data_api_page(DATA_API_TRADES_URL, {})
        assert rows is None and next_cursor is None
        assert message in error


class TestGetAllDataApiPages:
    """Tests for _get_all_data_api_pages."""

    def test_follows_cursor_until_null(self) -> None:
        """Every page is read, the second with the first page's cursor."""
        conn = _make_connection()
        page1, page2 = [_v2_trade_row(size=1.0)], [_v2_trade_row(size=2.0)]
        responses = [_v2_response(page1, SAMPLE_CURSOR), _v2_response(page2)]
        with patch("requests.get", side_effect=responses) as mock_get:
            rows, error = conn._get_all_data_api_pages(
                DATA_API_TRADES_URL, {"limit": 100}
            )
        assert (rows, error) == (page1 + page2, None)
        assert "cursor" not in _sent_params(mock_get, 0)
        assert _sent_params(mock_get, 1)["cursor"] == SAMPLE_CURSOR

    def test_failed_page_discards_the_partial_read(self) -> None:
        """A failure after the first page returns an error, not page one alone."""
        conn = _make_connection()
        responses = [
            _v2_response([_v2_trade_row()], SAMPLE_CURSOR),
            requests.exceptions.ConnectionError("down"),
        ]
        with patch("requests.get", side_effect=responses):
            rows, error = conn._get_all_data_api_pages(DATA_API_TRADES_URL, {})
        assert rows is None
        assert "Error fetching" in error

    def test_repeated_cursor_returns_error(self) -> None:
        """A cursor seen before stops the read instead of looping forever."""
        conn = _make_connection()
        responses = [_v2_response([], SAMPLE_CURSOR), _v2_response([], SAMPLE_CURSOR)]
        with patch("requests.get", side_effect=responses):
            rows, error = conn._get_all_data_api_pages(DATA_API_TRADES_URL, {})
        assert rows is None
        assert "Repeated pagination cursor" in error

    def test_page_cap_returns_error(self) -> None:
        """A read needing more than the page cap is an error, never truncated."""
        conn = _make_connection()
        responses = [_v2_response([_v2_trade_row()], f"c{i}") for i in range(3)]
        with (
            patch(f"{CONNECTION_MODULE}.DATA_API_MAX_PAGES", 2),
            patch("requests.get", side_effect=responses) as mock_get,
        ):
            rows, error = conn._get_all_data_api_pages(DATA_API_TRADES_URL, {})
        assert rows is None
        assert "exceeded 2 pages" in error
        assert mock_get.call_count == 2


class TestPositionsReads:
    """Tests for _get_positions and _fetch_all_positions."""

    def test_maps_v2_fields_to_the_names_callers_read(self) -> None:
        """Each field a skill reads arrives under its v1 name with its value."""
        conn = _make_connection()
        with patch(
            "requests.get",
            side_effect=_positions_get(_v2_response([_v2_position_row(True)])),
        ):
            positions, error = conn._fetch_all_positions()
        assert error is None
        assert positions == [
            {
                "proxyWallet": SAFE_ADDRESS,
                "asset": SAMPLE_TOKEN_ID,
                "conditionId": SAMPLE_CONDITION_ID,
                "size": 1705.62,
                "avgPrice": 0.0193,
                "initialValue": 33.0839,
                "curPrice": 0.0,
                "redeemable": True,
                "title": "US x Iran Effective Ceasefire by August 31?",
                "outcome": "No",
                "outcomeIndex": 1,
                "negativeRisk": False,
            }
        ]

    def test_query_uses_the_v2_route_and_parameters(self) -> None:
        """Positions read v2 with its filter, sort and archive parameters."""
        conn = _make_connection()
        with patch("requests.get", return_value=_v2_response([])) as mock_get:
            conn._fetch_all_positions(size_threshold=5)
        assert mock_get.call_args_list[0][0][0] == DATA_API_POSITIONS_URL
        assert _sent_params(mock_get) == {
            "user": SAFE_ADDRESS,
            "limit": 100,
            "filter_type": "TOKENS",
            "filter_amount": 5,
            "sort_by": "TOKENS",
            "sort_direction": "DESC",
        }

    @pytest.mark.parametrize(
        "redeemable,expected_status,expected_archived,expected_redeemable_flags",
        [
            (True, "REDEEMABLE", "true", [True]),
            (False, None, None, [False]),
            (None, None, None, [True, False]),
        ],
    )
    def test_redeemable_selects_rows(
        self,
        redeemable: Optional[bool],
        expected_status: Optional[str],
        expected_archived: Optional[str],
        expected_redeemable_flags: list,
    ) -> None:
        """`redeemable` picks the status, archive scope and rows returned.

        v2 ignores a `redeemable` parameter, and its open status also returns
        settled rows, so the filter must hold whatever the server sends. Only
        the redeemable read reaches into archived markets.

        :param redeemable: the filter asked for
        :param expected_status: the v2 status sent, if any
        :param expected_archived: the include_archived value sent, if any
        :param expected_redeemable_flags: redeemable flags of the rows returned
        """
        conn = _make_connection()
        rows = [_v2_position_row(True), _v2_position_row(False)]
        with patch(
            "requests.get", side_effect=_positions_get(_v2_response(rows))
        ) as mock_get:
            positions, _ = conn._fetch_all_positions(redeemable=redeemable)
        assert _sent_params(mock_get).get("status") == expected_status
        assert _sent_params(mock_get).get("include_archived") == expected_archived
        assert "redeemable" not in _sent_params(mock_get)
        assert [p["redeemable"] for p in positions] == expected_redeemable_flags

    @pytest.mark.parametrize(
        "address,expected_user", [(None, SAFE_ADDRESS), (DW_ADDRESS, DW_ADDRESS)]
    )
    def test_holder_defaults_to_the_safe(
        self, address: Any, expected_user: str
    ) -> None:
        """The holder is the Safe unless an address is given (the DW sell-loop)."""
        conn = _make_connection()
        with patch("requests.get", return_value=_v2_response([])) as mock_get:
            conn._fetch_all_positions(address=address)
        assert _sent_params(mock_get)["user"] == expected_user

    @pytest.mark.parametrize("first_page,batches", [(1, [2]), (51, [2, 50])])
    def test_fetch_all_reads_every_page(self, first_page: int, batches: list) -> None:
        """Positions on later pages are not dropped; tokens are looked up 50 at a time."""
        conn = _make_connection()
        ids = [str(i) for i in range(first_page + 1)]  # synthetic V1 token ids
        rows = [_v2_position_row(token_id=i) for i in ids]
        responses = [_v2_response(rows[:-1], SAMPLE_CURSOR), _v2_response(rows[-1:])]
        with patch("requests.get", side_effect=_positions_get(*responses)) as get:
            positions, error = conn._fetch_all_positions()
        assert error is None
        assert [p["asset"] for p in positions] == ids
        calls = [c for c in get.call_args_list if c[0][0] != DATA_API_POSITIONS_URL]
        lookups = [c[1]["params"]["token_id"].split(",") for c in calls]
        assert sorted(map(len, lookups)) == batches
        assert sorted(sum(lookups, [])) == sorted(ids)

    @pytest.mark.parametrize("lookup", ["up", "down", "v2_down"])
    def test_get_positions_reads_only_the_first_page(self, lookup: str) -> None:
        """A single-page read sends no cursor, stops there and selects rows the same way; an unknown possible-V2 row fails it."""
        conn = _make_connection()
        v2_id = V2_OPEN["token_id"]
        open_row = _v2_position_row(False)
        if lookup == "v2_down":
            open_row = _v2_position_row(False, token_id=v2_id, outcome_index=1)
        page = _v2_response([_v2_position_row(True), open_row], "next")
        with patch(
            "requests.get", side_effect=_positions_get(page, down=lookup != "up")
        ) as mock_get:
            positions, error = conn._get_positions(redeemable=False)
        if lookup == "v2_down":  # fails the read, without a success log
            assert positions is None and v2_id in error
            assert "Fetched" not in str(conn.logger.info.call_args_list)
            return
        assert error is None  # a failed token lookup leaves V1 rows readable
        assert [c.args[0] for c in mock_get.call_args_list].count(
            DATA_API_POSITIONS_URL
        ) == 1
        assert "cursor" not in _sent_params(mock_get)
        assert [p["redeemable"] for p in positions] == [False]

    @pytest.mark.parametrize("read", ["_get_positions", "_fetch_all_positions"])
    def test_failed_read_returns_error(self, read: str) -> None:
        """A failed read returns an error result rather than raising."""
        conn = _make_connection()
        with patch(
            "requests.get", side_effect=requests.exceptions.ConnectionError("x")
        ):
            positions, error = getattr(conn, read)()
        assert positions is None
        assert "Error fetching" in error


class TestTradesReads:
    """Tests for _get_trades and _fetch_all_trades."""

    def test_maps_v2_fields_to_the_names_callers_read(self) -> None:
        """Each field the bet-investment rebuild reads arrives under its v1 name."""
        conn = _make_connection()
        with patch("requests.get", return_value=_v2_response([_v2_trade_row()])):
            trades, error = conn._fetch_all_trades()
        assert error is None
        assert trades == [
            {
                "proxyWallet": SAFE_ADDRESS,
                "side": "BUY",
                "asset": SAMPLE_TOKEN_ID,
                "conditionId": SAMPLE_CONDITION_ID,
                "size": 150.0,
                "price": 0.3,
                "timestamp": 1792418853,
                "outcome": "No",
                "outcomeIndex": 1,
                "transactionHash": "0x85eb",
            }
        ]

    @pytest.mark.parametrize("taker_only,expected", [(True, "true"), (False, "false")])
    def test_query_uses_the_v2_route_and_parameters(
        self, taker_only: bool, expected: str
    ) -> None:
        """Trades read v2 with lowercase `taker_only` and no `offset`."""
        conn = _make_connection()
        with patch("requests.get", return_value=_v2_response([])) as mock_get:
            conn._fetch_all_trades(taker_only=taker_only)
        assert mock_get.call_args[0][0] == DATA_API_TRADES_URL
        assert _sent_params(mock_get) == {
            "user": SAFE_ADDRESS,
            "limit": 100,
            "taker_only": expected,
        }

    def test_fetch_all_reads_every_page(self) -> None:
        """Trades on later pages are not dropped."""
        conn = _make_connection()
        responses = [
            _v2_response([_v2_trade_row(size=1.0)], SAMPLE_CURSOR),
            _v2_response([_v2_trade_row(size=2.0)]),
        ]
        with patch("requests.get", side_effect=responses):
            trades, error = conn._fetch_all_trades()
        assert error is None
        assert [t["size"] for t in trades] == [1.0, 2.0]

    def test_get_trades_reads_only_the_first_page(self) -> None:
        """A single-page read sends no cursor, stops there and maps the rows."""
        conn = _make_connection()
        with patch(
            "requests.get", return_value=_v2_response([_v2_trade_row()], "next")
        ) as mock_get:
            trades, error = conn._get_trades()
        assert error is None
        assert mock_get.call_count == 1
        assert "cursor" not in _sent_params(mock_get)
        assert trades[0]["conditionId"] == SAMPLE_CONDITION_ID

    @pytest.mark.parametrize("read", ["_get_trades", "_fetch_all_trades"])
    def test_failed_read_returns_error(self, read: str) -> None:
        """A failed read returns an error result rather than raising."""
        conn = _make_connection()
        with patch(
            "requests.get", side_effect=requests.exceptions.ConnectionError("x")
        ):
            trades, error = getattr(conn, read)()
        assert trades is None
        assert "Error fetching" in error


# ---------------------------------------------------------------------------
# _redeem_positions
# ---------------------------------------------------------------------------


class TestRedeemPositions:
    """Tests for _redeem_positions."""

    def test_standard_market_success(self) -> None:
        """Redeems standard market positions successfully."""
        conn = _make_connection()
        tx_data = {"hash": "0xabc"}
        result_mock = MagicMock()
        result_mock.get_transaction.return_value = tx_data
        conn.relayer_client.execute.return_value = result_mock

        result, error = conn._redeem_positions(
            condition_id="0x" + "ab" * 32,
            index_sets=[1, 2],
            collateral_token=COLLATERAL_ADDRESS,
            is_neg_risk=False,
        )
        assert result == tx_data
        assert error is None
        conn.relayer_client.execute.assert_called_once()

    def test_neg_risk_market_success(self) -> None:
        """Redeems negative risk market positions successfully."""
        conn = _make_connection()
        tx_data = {"hash": "0xdef"}
        result_mock = MagicMock()
        result_mock.get_transaction.return_value = tx_data
        conn.relayer_client.execute.return_value = result_mock

        result, error = conn._redeem_positions(
            condition_id="ab" * 32,
            index_sets=[2],
            collateral_token=COLLATERAL_ADDRESS,
            is_neg_risk=True,
        )
        assert result == tx_data
        assert error is None

    def test_neg_risk_single_held_index_set(self) -> None:
        """A single held bitmask in index_sets is encoded straight through."""
        conn = _make_connection()
        result_mock = MagicMock()
        result_mock.get_transaction.return_value = {}
        conn.relayer_client.execute.return_value = result_mock

        result, error = conn._redeem_positions(
            condition_id="ab" * 32,
            index_sets=[1],
            collateral_token=COLLATERAL_ADDRESS,
            is_neg_risk=True,
        )
        assert error is None

    def test_neg_risk_empty_index_sets(self) -> None:
        """Empty index_sets handled gracefully for neg risk."""
        conn = _make_connection()
        result_mock = MagicMock()
        result_mock.get_transaction.return_value = {}
        conn.relayer_client.execute.return_value = result_mock

        result, error = conn._redeem_positions(
            condition_id="ab" * 32,
            index_sets=[],
            collateral_token=COLLATERAL_ADDRESS,
            is_neg_risk=True,
        )
        assert error is None

    def test_no_relayer_client_returns_error(self) -> None:
        """Returns error when relayer_client is None."""
        conn = _make_connection()
        conn.relayer_client = None

        result, error = conn._redeem_positions(
            condition_id="ab" * 32,
            index_sets=[1],
            collateral_token=COLLATERAL_ADDRESS,
        )
        assert result is None
        assert "not initialized" in error

    def test_exception_returns_error(self) -> None:
        """Returns (None, error) on generic exception."""
        conn = _make_connection()
        conn.relayer_client.execute.side_effect = RuntimeError("relay error")

        result, error = conn._redeem_positions(
            condition_id="ab" * 32,
            index_sets=[1],
            collateral_token=COLLATERAL_ADDRESS,
        )
        assert result is None
        assert "Error redeeming positions" in error

    def test_standard_market_calldata_uses_ctf_selector(self) -> None:
        """Standard market uses 4-byte selector 01b7037c (redeemPositions(address,bytes32,bytes32,uint256[])).

        An incorrect selector would silently submit a no-op or wrong function call on-chain.
        The expected selector is independently computed from the ABI signature.
        """
        from eth_hash.auto import keccak

        conn = _make_connection()
        result_mock = MagicMock()
        result_mock.get_transaction.return_value = {}
        conn.relayer_client.execute.return_value = result_mock

        conn._redeem_positions(
            condition_id="ab" * 32,
            index_sets=[1],
            collateral_token=COLLATERAL_ADDRESS,
            is_neg_risk=False,
        )

        expected = keccak(b"redeemPositions(address,bytes32,bytes32,uint256[])")[
            :4
        ].hex()
        assert expected == "01b7037c"
        tx = conn.relayer_client.execute.call_args[1]["transactions"][0]
        assert tx.data[2:10] == expected
        # Defensive: the v1 2-arg selector must never appear anywhere in the
        # encoded calldata. Catches a regression that re-introduces the
        # broken overload alongside the v2 one.
        assert "dbeccb23" not in tx.data

    def test_neg_risk_calldata_uses_4arg_selector(self) -> None:
        """Neg-risk market uses the same 4-arg selector 01b7037c as standard markets.

        Why: under CLOB v2, NegRiskCtfCollateralAdapter accepts the standard
        redeemPositions(address,bytes32,bytes32,uint256[]) overload. The v1
        2-arg overload (0xdbeccb23) reverts with GS013 for v2-resolved markets
        flagged negativeRisk because they're plain CTF binary conditions, not
        registered with the NegRiskAdapter.
        """
        from eth_hash.auto import keccak

        conn = _make_connection()
        result_mock = MagicMock()
        result_mock.get_transaction.return_value = {}
        conn.relayer_client.execute.return_value = result_mock

        conn._redeem_positions(
            condition_id="ab" * 32,
            index_sets=[1],
            collateral_token=COLLATERAL_ADDRESS,
            is_neg_risk=True,
        )

        expected = keccak(b"redeemPositions(address,bytes32,bytes32,uint256[])")[
            :4
        ].hex()
        assert expected == "01b7037c"
        tx = conn.relayer_client.execute.call_args[1]["transactions"][0]
        assert tx.data[2:10] == expected
        # Defensive: the v1 2-arg selector must never appear anywhere in the
        # encoded calldata. Catches a regression that re-introduces the
        # broken overload alongside the v2 one.
        assert "dbeccb23" not in tx.data

    def test_condition_id_0x_prefix_stripped(self) -> None:
        """A 0x-prefixed and non-prefixed condition_id produce identical calldata.

        The code calls removeprefix('0x') so both forms are normalised before
        encoding. This prevents silent calldata corruption when the caller uses
        0x-prefixed hex strings.
        """
        conn = _make_connection()
        result_mock = MagicMock()
        result_mock.get_transaction.return_value = {}
        conn.relayer_client.execute.return_value = result_mock

        conn._redeem_positions(
            condition_id="0x" + "ab" * 32,
            index_sets=[1],
            collateral_token=COLLATERAL_ADDRESS,
            is_neg_risk=False,
        )
        tx_with_prefix = conn.relayer_client.execute.call_args[1]["transactions"][0]

        conn.relayer_client.reset_mock()
        conn._redeem_positions(
            condition_id="ab" * 32,
            index_sets=[1],
            collateral_token=COLLATERAL_ADDRESS,
            is_neg_risk=False,
        )
        tx_without_prefix = conn.relayer_client.execute.call_args[1]["transactions"][0]

        assert tx_with_prefix.data == tx_without_prefix.data

    def test_standard_market_targets_ctf_collateral_adapter(self) -> None:
        """Standard market redeem must target CtfCollateralAdapter, not raw CTF.

        Routing through the adapter unwraps USDC.e to pUSD inside the same
        transaction, so the Safe receives pUSD directly.
        """
        conn = _make_connection()
        result_mock = MagicMock()
        result_mock.get_transaction.return_value = {}
        conn.relayer_client.execute.return_value = result_mock

        conn._redeem_positions(
            condition_id="ab" * 32,
            index_sets=[1],
            collateral_token=COLLATERAL_ADDRESS,
            is_neg_risk=False,
        )

        tx = conn.relayer_client.execute.call_args[1]["transactions"][0]
        assert tx.to == CTF_COLLATERAL_ADAPTER

    def test_neg_risk_targets_neg_risk_ctf_collateral_adapter(self) -> None:
        """Neg-risk redeem must target NegRiskCtfCollateralAdapter, not raw NegRiskAdapter."""
        conn = _make_connection()
        result_mock = MagicMock()
        result_mock.get_transaction.return_value = {}
        conn.relayer_client.execute.return_value = result_mock

        conn._redeem_positions(
            condition_id="ab" * 32,
            index_sets=[1],
            collateral_token=COLLATERAL_ADDRESS,
            is_neg_risk=True,
        )

        tx = conn.relayer_client.execute.call_args[1]["transactions"][0]
        assert tx.to == NEG_RISK_CTF_COLLATERAL_ADAPTER

    def test_neg_risk_calldata_encodes_4arg_payload_correctly(self) -> None:
        """Neg-risk redeem encodes (collateral, parentCollectionId, conditionId, indexSets).

        Why: a regression to the old 2-arg shape would shift the offsets and
        submit malformed calldata. The adapter itself ignores the indexSets
        argument and reads both balances on-chain, but pinning the encoded
        shape catches a wire-format regression.
        """
        from eth_abi import decode as abi_decode

        conn = _make_connection()
        result_mock = MagicMock()
        result_mock.get_transaction.return_value = {}
        conn.relayer_client.execute.return_value = result_mock

        conn._redeem_positions(
            condition_id="ab" * 32,
            index_sets=[2],  # held outcome = 1 -> bitmask 1<<1
            collateral_token=COLLATERAL_ADDRESS,
            is_neg_risk=True,
        )

        tx = conn.relayer_client.execute.call_args[1]["transactions"][0]
        calldata_bytes = bytes.fromhex(tx.data[2:])
        args_bytes = calldata_bytes[4:]  # skip 4-byte selector
        collateral, _parent, condition_id, index_sets = abi_decode(
            ["address", "bytes32", "bytes32", "uint256[]"], args_bytes
        )
        assert collateral.lower() == COLLATERAL_ADDRESS.lower()
        assert condition_id.hex() == "ab" * 32
        assert list(index_sets) == [2]

    def test_neg_risk_and_standard_produce_identical_calldata(self) -> None:
        """Both branches submit byte-identical calldata; only tx.to differs.

        Why: after the CLOB v2 fix, neg-risk and standard redeems share the
        same 4-arg redeemPositions overload. A divergence would mean one
        branch regressed to a different selector or argument layout.
        """
        conn = _make_connection()
        result_mock = MagicMock()
        result_mock.get_transaction.return_value = {}
        conn.relayer_client.execute.return_value = result_mock

        conn._redeem_positions(
            condition_id="ab" * 32,
            index_sets=[1],
            collateral_token=COLLATERAL_ADDRESS,
            is_neg_risk=False,
        )
        standard_tx = conn.relayer_client.execute.call_args[1]["transactions"][0]

        conn.relayer_client.reset_mock()
        conn._redeem_positions(
            condition_id="ab" * 32,
            index_sets=[1],
            collateral_token=COLLATERAL_ADDRESS,
            is_neg_risk=True,
        )
        neg_risk_tx = conn.relayer_client.execute.call_args[1]["transactions"][0]

        assert standard_tx.data == neg_risk_tx.data
        assert standard_tx.to != neg_risk_tx.to
        assert standard_tx.to == CTF_COLLATERAL_ADAPTER
        assert neg_risk_tx.to == NEG_RISK_CTF_COLLATERAL_ADAPTER

    def test_v2_claim_goes_to_router_by_position_id(self) -> None:
        """A V2 claim calls the Router's redeem(bytes31,uint256,uint256)."""
        from eth_hash.auto import keccak

        conn = _make_connection()
        condition, outcome, amount = b"\xab" * 31, 0x1F, 2500000
        position_id = int.from_bytes(condition + bytes([outcome]), "big")

        conn._redeem_positions(
            condition_id="ab" * 32,
            index_sets=[],
            collateral_token=COLLATERAL_ADDRESS,
            is_neg_risk=False,
            position_id=str(position_id),
            amount=amount,
        )

        tx = conn.relayer_client.execute.call_args[1]["transactions"][0]
        types = ["bytes31", "uint256", "uint256"]
        selector = keccak(f"redeem({','.join(types)})".encode())[:4]
        assert tx.to == ROUTER
        assert (
            tx.data
            == "0x" + (selector + abi_encode(types, [condition, outcome, amount])).hex()
        )


# ---------------------------------------------------------------------------
# _encode_approve / _encode_set_approval_for_all
# ---------------------------------------------------------------------------


class TestEncodingMethods:
    """Tests for _encode_approve and _encode_set_approval_for_all."""

    def test_encode_approve_returns_correct_selector(self) -> None:
        """_encode_approve uses the ERC-20 approve(address,uint256) 4-byte selector.

        The selector is the first 4 bytes of keccak256('approve(address,uint256)').
        Encoding the wrong function signature would silently submit a no-op on-chain.
        """
        from eth_hash.auto import keccak

        conn = _make_connection()
        result = conn._encode_approve(CTF_EXCHANGE, MAX_UINT256)
        assert isinstance(result, str)
        assert result.startswith("0x")
        # Independently compute the expected 4-byte selector
        expected_selector = keccak(b"approve(address,uint256)")[:4].hex()
        # The selector must appear immediately after "0x"
        assert result[2:10] == expected_selector

    def test_encode_approve_deterministic(self) -> None:
        """Same inputs produce same encoding."""
        conn = _make_connection()
        r1 = conn._encode_approve(CTF_EXCHANGE, 1000)
        r2 = conn._encode_approve(CTF_EXCHANGE, 1000)
        assert r1 == r2

    def test_encode_approve_different_amounts_differ(self) -> None:
        """Different amounts produce different encodings."""
        conn = _make_connection()
        r1 = conn._encode_approve(CTF_EXCHANGE, 1000)
        r2 = conn._encode_approve(CTF_EXCHANGE, 2000)
        assert r1 != r2

    def test_encode_set_approval_for_all_returns_correct_selector(self) -> None:
        """_encode_set_approval_for_all uses the ERC-1155 setApprovalForAll(address,bool) selector.

        Wrong selector would silently submit a no-op transaction on-chain.
        """
        from eth_hash.auto import keccak

        conn = _make_connection()
        result = conn._encode_set_approval_for_all(CTF_EXCHANGE, True)
        assert isinstance(result, str)
        assert result.startswith("0x")
        # Independently compute the expected 4-byte selector
        expected_selector = keccak(b"setApprovalForAll(address,bool)")[:4].hex()
        assert result[2:10] == expected_selector

    def test_encode_set_approval_for_all_approved_vs_revoked(self) -> None:
        """True and False produce different encodings."""
        conn = _make_connection()
        r_approved = conn._encode_set_approval_for_all(CTF_EXCHANGE, True)
        r_revoked = conn._encode_set_approval_for_all(CTF_EXCHANGE, False)
        assert r_approved != r_revoked


# ---------------------------------------------------------------------------
# _set_approval
# ---------------------------------------------------------------------------


class TestSetApproval:
    """Tests for _set_approval."""

    def test_success(self) -> None:
        """Executes 9 approval transactions and returns transaction data."""
        conn = _make_connection()
        tx_data = {"hash": "0xabc"}
        result_mock = MagicMock()
        result_mock.get_transaction.return_value = tx_data
        conn.relayer_client.execute.return_value = result_mock

        result, error = conn._set_approval()
        assert result == tx_data
        assert error is None

        # 9 transactions: the original 6 (collateral×3 + CTF×3 for v2 Exchange,
        # NegRisk Exchange, NegRiskAdapter), 2 ERC-1155 setApprovalForAll
        # for the CtfCollateralAdapter / NegRiskCtfCollateralAdapter pair, and
        # the PositionManager setApprovalForAll for the Router (V2 claims).
        # No pUSD allowances are granted to the collateral adapters: their
        # redeem path doesn't pull ERC-20 from the Safe.
        call_kwargs = conn.relayer_client.execute.call_args[1]
        assert len(call_kwargs["transactions"]) == 9

    def test_safe_approves_router_for_v2_positions(self) -> None:
        """The Safe lets the Router operate its PositionManager positions.

        The relayer batch ends with PositionManager ``setApprovalForAll(Router,
        true)``, and ``_check_approval`` reads that approval and reports
        ``all_approvals_set: false`` until it is on chain.
        """
        conn = _make_connection()
        conn._set_approval()
        last = conn.relayer_client.execute.call_args[1]["transactions"][-1]
        assert (last.to, last.data, last.value) == (
            POSITION_MANAGER,
            "0xa22cb465" + "0" * 24 + ROUTER[2:].lower() + "0" * 63 + "1",
            "0",
        )

        conn._check_erc20_allowance = MagicMock(return_value=MAX_UINT256)
        conn._check_erc1155_approval = MagicMock(
            side_effect=lambda token, owner, operator: operator != ROUTER
        )
        result, _ = conn._check_approval()
        assert result["all_approvals_set"] is False
        assert result["position_manager_approvals"] == {"router": False}
        conn._check_erc1155_approval.assert_any_call(
            POSITION_MANAGER, SAFE_ADDRESS, ROUTER
        )

    def test_no_relayer_client_returns_error(self) -> None:
        """Returns error when relayer_client is None."""
        conn = _make_connection()
        conn.relayer_client = None

        result, error = conn._set_approval()
        assert result is None
        assert "not initialized" in error

    def test_exception_returns_error(self) -> None:
        """Returns (None, error) on generic exception."""
        conn = _make_connection()
        conn.relayer_client.execute.side_effect = RuntimeError("relay error")

        result, error = conn._set_approval()
        assert result is None
        assert "Error setting approvals" in error

    def test_usdc_approve_transactions_target_usdc_contract(self) -> None:
        """ERC-20 approve transactions all target the collateral contract.

        These are the `approve(spender, MAX_UINT256)` calls — 3 in total, one
        per spender (CTF Exchange, NegRisk Exchange, NegRiskAdapter).
        Targeting the wrong contract would grant allowances to the wrong
        token address. The collateral adapters intentionally receive no
        ERC-20 allowance — only ERC-1155 operator rights.
        """
        conn = _make_connection()
        result_mock = MagicMock()
        result_mock.get_transaction.return_value = {}
        conn.relayer_client.execute.return_value = result_mock

        conn._set_approval()

        txns = conn.relayer_client.execute.call_args[1]["transactions"]
        for idx in [0, 2, 4]:
            assert txns[idx].to == COLLATERAL_ADDRESS, f"txns[{idx}].to should be pUSD"

    def test_ctf_approval_transactions_target_ctf_contract(self) -> None:
        """ERC-1155 setApprovalForAll transactions all target the CTF contract.

        Five `setApprovalForAll(operator, True)` calls — one per operator
        (CTF Exchange, NegRisk Exchange, NegRiskAdapter, CtfCollateralAdapter,
        NegRiskCtfCollateralAdapter). Targeting the wrong contract would grant
        operator access on the wrong token.
        """
        conn = _make_connection()
        result_mock = MagicMock()
        result_mock.get_transaction.return_value = {}
        conn.relayer_client.execute.return_value = result_mock

        conn._set_approval()

        txns = conn.relayer_client.execute.call_args[1]["transactions"]
        for idx in [1, 3, 5, 6, 7]:
            assert txns[idx].to == CTF_ADDRESS, f"txns[{idx}].to should be CTF"

    def test_includes_collateral_adapter_setapprovalforall(self) -> None:
        """The redeem-critical CTF.setApprovalForAll(adapter, true) is included for both adapters.

        Without ERC-1155 operator rights for the collateral adapters on the
        CTF, the adapters can't burn the Safe's position tokens during redeem
        and the call silently emits PayoutRedemption with payout=0.
        """
        conn = _make_connection()
        result_mock = MagicMock()
        result_mock.get_transaction.return_value = {}
        conn.relayer_client.execute.return_value = result_mock

        conn._set_approval()

        txns = conn.relayer_client.execute.call_args[1]["transactions"]
        ctf_setApprovalForAll_selector = "0xa22cb465"
        ctf_op_targets = {
            t.data
            for t in txns
            if t.to == CTF_ADDRESS and t.data.startswith(ctf_setApprovalForAll_selector)
        }
        # Each setApprovalForAll(operator, true) calldata embeds the operator
        # address in the second 32-byte arg; check both adapters appear.
        assert any(
            CTF_COLLATERAL_ADAPTER[2:].lower() in d.lower() for d in ctf_op_targets
        ), "CtfCollateralAdapter setApprovalForAll missing"
        assert any(
            NEG_RISK_CTF_COLLATERAL_ADAPTER[2:].lower() in d.lower()
            for d in ctf_op_targets
        ), "NegRiskCtfCollateralAdapter setApprovalForAll missing"


# ---------------------------------------------------------------------------
# _check_erc20_allowance / _check_erc1155_approval
# ---------------------------------------------------------------------------


class TestOnChainChecks:
    """Tests for _check_erc20_allowance and _check_erc1155_approval."""

    def test_check_erc20_allowance(self) -> None:
        """Returns allowance as integer from eth_call."""
        conn = _make_connection()
        # Return 32 bytes representing uint256 = 1000
        allowance_bytes = (1000).to_bytes(32, byteorder="big")
        conn.w3.keccak.return_value = b"\x12\x34\x56\x78" + b"\x00" * 28
        conn.w3.to_checksum_address.return_value = COLLATERAL_ADDRESS
        conn.w3.eth.call.return_value = allowance_bytes

        result = conn._check_erc20_allowance(
            COLLATERAL_ADDRESS, SAFE_ADDRESS, CTF_EXCHANGE
        )
        assert result == 1000

    def test_check_erc1155_approval_true(self) -> None:
        """Returns True when eth_call returns 1."""
        conn = _make_connection()
        approved_bytes = (1).to_bytes(32, byteorder="big")
        conn.w3.keccak.return_value = b"\x12\x34\x56\x78" + b"\x00" * 28
        conn.w3.to_checksum_address.return_value = CTF_ADDRESS
        conn.w3.eth.call.return_value = approved_bytes

        result = conn._check_erc1155_approval(CTF_ADDRESS, SAFE_ADDRESS, CTF_EXCHANGE)
        assert result is True

    def test_check_erc1155_approval_false(self) -> None:
        """Returns False when eth_call returns 0."""
        conn = _make_connection()
        not_approved_bytes = (0).to_bytes(32, byteorder="big")
        conn.w3.keccak.return_value = b"\x12\x34\x56\x78" + b"\x00" * 28
        conn.w3.to_checksum_address.return_value = CTF_ADDRESS
        conn.w3.eth.call.return_value = not_approved_bytes

        result = conn._check_erc1155_approval(CTF_ADDRESS, SAFE_ADDRESS, CTF_EXCHANGE)
        assert result is False

    def test_check_erc20_allowance_calls_keccak_with_correct_signature(self) -> None:
        """_check_erc20_allowance calls w3.keccak with the exact ERC-20 allowance signature.

        Using the wrong ABI signature would produce an incorrect function selector,
        silently reading data from the wrong on-chain storage slot.
        """
        conn = _make_connection()
        conn.w3.keccak.return_value = b"\x12\x34\x56\x78" + b"\x00" * 28
        conn.w3.to_checksum_address.return_value = COLLATERAL_ADDRESS
        conn.w3.eth.call.return_value = (1000).to_bytes(32, byteorder="big")

        conn._check_erc20_allowance(COLLATERAL_ADDRESS, SAFE_ADDRESS, CTF_EXCHANGE)

        conn.w3.keccak.assert_called_once_with(text="allowance(address,address)")

    def test_check_erc1155_approval_calls_keccak_with_correct_signature(self) -> None:
        """_check_erc1155_approval calls w3.keccak with the exact ERC-1155 signature.

        Using the wrong ABI signature would produce an incorrect selector and
        silently return stale or zero data instead of the real approval state.
        """
        conn = _make_connection()
        conn.w3.keccak.return_value = b"\x12\x34\x56\x78" + b"\x00" * 28
        conn.w3.to_checksum_address.return_value = CTF_ADDRESS
        conn.w3.eth.call.return_value = (1).to_bytes(32, byteorder="big")

        conn._check_erc1155_approval(CTF_ADDRESS, SAFE_ADDRESS, CTF_EXCHANGE)

        conn.w3.keccak.assert_called_once_with(text="isApprovedForAll(address,address)")

    def test_check_erc1155_non_one_value_returns_false(self) -> None:
        """Any return value other than exactly 1 is treated as not approved.

        The ERC-1155 spec returns 1 for approved; the check is `== 1`. A value
        like 2 must not be treated as approved.
        """
        conn = _make_connection()
        conn.w3.keccak.return_value = b"\x12\x34\x56\x78" + b"\x00" * 28
        conn.w3.to_checksum_address.return_value = CTF_ADDRESS
        conn.w3.eth.call.return_value = (2).to_bytes(32, byteorder="big")

        result = conn._check_erc1155_approval(CTF_ADDRESS, SAFE_ADDRESS, CTF_EXCHANGE)
        assert result is False


# ---------------------------------------------------------------------------
# _check_approval
# ---------------------------------------------------------------------------


class TestCheckApproval:
    """Tests for _check_approval."""

    def test_all_approvals_set(self) -> None:
        """Returns approval_status dict with all_approvals_set=True."""
        conn = _make_connection()
        conn.configuration.config.get.return_value = {"polygon": SAFE_ADDRESS}
        conn._check_erc20_allowance = MagicMock(return_value=MAX_UINT256)
        conn._check_erc1155_approval = MagicMock(return_value=True)

        result, error = conn._check_approval()
        assert error is None
        assert result["all_approvals_set"] is True
        assert result["safe_address"] == SAFE_ADDRESS

    def test_some_approvals_missing(self) -> None:
        """Returns all_approvals_set=False when some approvals are missing."""
        conn = _make_connection()
        conn.configuration.config.get.return_value = {"polygon": SAFE_ADDRESS}
        conn._check_erc20_allowance = MagicMock(return_value=0)  # no allowance
        conn._check_erc1155_approval = MagicMock(return_value=False)

        result, error = conn._check_approval()
        assert error is None
        assert result["all_approvals_set"] is False

    def test_partial_approvals(self) -> None:
        """Returns partial approval status correctly."""
        conn = _make_connection()
        conn.configuration.config.get.return_value = {"polygon": SAFE_ADDRESS}
        # 3 USDC allowance checks: CTF Exchange, NegRisk Exchange, NegRiskAdapter.
        conn._check_erc20_allowance = MagicMock(
            side_effect=[MAX_UINT256, 0, MAX_UINT256]
        )
        # ERC-1155 approval checks: CTF Exchange, NegRisk Exchange,
        # NegRiskAdapter, CtfCollateralAdapter, NegRiskCtfCollateralAdapter,
        # then the PositionManager operator check for the Router.
        conn._check_erc1155_approval = MagicMock(
            side_effect=[True, False, True, True, True, True]
        )

        result, error = conn._check_approval()
        assert error is None
        assert result["all_approvals_set"] is False
        assert result["usdc_allowances"]["ctf_exchange"] == MAX_UINT256
        assert result["usdc_allowances"]["neg_risk_ctf_exchange"] == 0
        assert result["ctf_approvals"]["ctf_collateral_adapter"] is True
        assert result["ctf_approvals"]["neg_risk_ctf_collateral_adapter"] is True

    def test_exception_returns_error(self) -> None:
        """Returns (None, error) on generic exception."""
        conn = _make_connection()
        conn.configuration.config.get.return_value = {"polygon": SAFE_ADDRESS}
        conn._check_erc20_allowance = MagicMock(side_effect=RuntimeError("/v2/KEY"))

        result, error = conn._check_approval()
        assert result is None
        assert error == "Error checking approvals: RuntimeError"
        assert "KEY" not in str(conn.logger.mock_calls)

    def test_usdc_allowances_and_ctf_approvals_structure(self) -> None:
        """Response dict contains expected keys."""
        conn = _make_connection()
        conn.configuration.config.get.return_value = {"polygon": SAFE_ADDRESS}
        conn._check_erc20_allowance = MagicMock(return_value=100)
        conn._check_erc1155_approval = MagicMock(return_value=True)

        result, _ = conn._check_approval()
        assert "usdc_allowances" in result
        assert "ctf_approvals" in result
        assert "ctf_exchange" in result["usdc_allowances"]
        assert "neg_risk_ctf_exchange" in result["usdc_allowances"]
        assert "neg_risk_adapter" in result["usdc_allowances"]
        # Collateral adapters intentionally absent from usdc_allowances —
        # they receive only ERC-1155 operator rights.
        assert "ctf_collateral_adapter" not in result["usdc_allowances"]
        assert "neg_risk_ctf_collateral_adapter" not in result["usdc_allowances"]
        assert "ctf_exchange" in result["ctf_approvals"]
        assert "neg_risk_ctf_exchange" in result["ctf_approvals"]
        assert "neg_risk_adapter" in result["ctf_approvals"]
        assert "ctf_collateral_adapter" in result["ctf_approvals"]
        assert "neg_risk_ctf_collateral_adapter" in result["ctf_approvals"]

    def test_allowance_of_1_passes_approval_check(self) -> None:
        """An allowance of exactly 1 satisfies the > 0 threshold for all_approvals_set.

        The threshold is `> 0`, NOT `== MAX_UINT256`. A non-maximum but positive
        allowance must not be treated as unapproved.
        """
        conn = _make_connection()
        conn.configuration.config.get.return_value = {"polygon": SAFE_ADDRESS}
        conn._check_erc20_allowance = MagicMock(
            return_value=1
        )  # minimal positive allowance
        conn._check_erc1155_approval = MagicMock(return_value=True)

        result, error = conn._check_approval()
        assert error is None
        assert result["all_approvals_set"] is True


# ---------------------------------------------------------------------------
# Module-level constants
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Resilience audit: BUG 5 -- JSONDecodeError bypasses retry logic
# ---------------------------------------------------------------------------


class TestRequestWithRetriesJsonDecodeError:
    """BUG 5: _request_with_retries catches RequestException but not JSONDecodeError.

    When Gamma API returns HTTP 200 with non-JSON body (e.g. HTML from CDN),
    response.json() raises json.JSONDecodeError (a ValueError subclass).
    This escapes the except clause and bypasses all retries.
    """

    def test_json_decode_error_caught_and_retried(self) -> None:
        """Verify JSONDecodeError from response.json() is caught alongside RequestException.

        A 200 response with non-JSON body (e.g. HTML from CDN) triggers retries
        and returns (None, error_msg) after exhausting attempts.
        """
        conn = _make_connection()
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.raise_for_status.return_value = None
        mock_response.json.side_effect = json.JSONDecodeError("msg", "doc", 0)

        with (
            patch(
                "packages.valory.connections.polymarket_client.connection.requests.get",
                return_value=mock_response,
            ),
            patch(
                "packages.valory.connections.polymarket_client.connection.time.sleep",
            ),
        ):
            result, error = conn._request_with_retries("https://example.com/api")

        assert result is None
        assert error is not None


class TestFetchMarketBySlugJsonDecodeError:
    """BUG 5b: _fetch_market_by_slug has same JSONDecodeError gap.

    Unlike _request_with_retries, this method has a broad ``except Exception``
    fallback, so it won't crash -- but it still doesn't retry.
    """

    def test_json_decode_error_caught_by_broad_except(self) -> None:
        """Verify JSONDecodeError is caught by the broad except, returns (None, error_msg)."""
        conn = _make_connection()
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.raise_for_status.return_value = None
        mock_response.json.side_effect = json.JSONDecodeError("msg", "doc", 0)

        with patch(
            "packages.valory.connections.polymarket_client.connection.requests.get",
            return_value=mock_response,
        ):
            result, error = conn._fetch_market_by_slug("some-slug")

        assert result is None
        assert error is not None


# ---------------------------------------------------------------------------
# Resilience audit: BUG 22 -- json.loads outside try-except in on_send
# ---------------------------------------------------------------------------


class TestOnSendMalformedPayload:
    """BUG 22: json.loads(srr_message.payload) at line 253 is outside try-except.

    A malformed SRR payload raises JSONDecodeError in on_send(). No error
    response is sent. The agent behaviour waits forever for a response.
    """

    def test_malformed_payload_sends_error_response(self) -> None:
        """Malformed SRR payload is caught and an error response is sent."""
        from packages.valory.protocols.srr.message import SrrMessage

        conn = _make_connection()
        envelope = MagicMock()
        envelope.sender = "sender_address"
        envelope.to = "receiver_address"
        message = MagicMock(spec=SrrMessage)
        message.performative = SrrMessage.Performative.REQUEST
        message.payload = "not valid json{{"
        envelope.message = message

        dialogue_mock = MagicMock()
        response_msg = MagicMock(spec=SrrMessage)
        response_msg.to = "sender_address"
        response_msg.sender = "receiver_address"
        dialogue_mock.reply.return_value = response_msg
        conn.dialogues.update.return_value = dialogue_mock
        conn.put_envelope = MagicMock()

        # No exception -- error is handled gracefully
        conn.on_send(envelope)

        conn.logger.error.assert_called_once()
        conn.put_envelope.assert_called_once()
        # Verify error flag is set in the response
        reply_kwargs = dialogue_mock.reply.call_args
        assert reply_kwargs[1]["error"] is True


# ---------------------------------------------------------------------------
# Fetch Order Book
# ---------------------------------------------------------------------------


class TestFetchOrderBook:
    """Tests for _fetch_order_book handler."""

    def test_success(self) -> None:
        """Mock client returns order book with asks and bids."""
        conn = _make_connection()
        ask = MagicMock()
        ask.price = "0.55"
        ask.size = "100"
        bid = MagicMock()
        bid.price = "0.45"
        bid.size = "50"
        order_book = MagicMock()
        order_book.asks = [ask]
        order_book.bids = [bid]
        order_book.min_order_size = "5"
        conn.client.get_order_book.return_value = order_book

        result, error = conn._fetch_order_book("token_123")

        conn.client.get_order_book.assert_called_once_with("token_123")
        assert error is None
        assert result == {
            "asks": [{"price": "0.55", "size": "100"}],
            "bids": [{"price": "0.45", "size": "50"}],
            "min_order_size": "5",
        }

    def test_empty_book(self) -> None:
        """Empty asks and bids return empty lists."""
        conn = _make_connection()
        order_book = MagicMock()
        order_book.asks = []
        order_book.bids = []
        order_book.min_order_size = "5"
        conn.client.get_order_book.return_value = order_book

        result, error = conn._fetch_order_book("token_123")

        assert error is None
        assert result == {"asks": [], "bids": [], "min_order_size": "5"}

    def test_none_min_order_size(self) -> None:
        """None min_order_size returns None."""
        conn = _make_connection()
        order_book = MagicMock()
        order_book.asks = []
        order_book.bids = []
        order_book.min_order_size = None
        conn.client.get_order_book.return_value = order_book

        result, error = conn._fetch_order_book("token_123")

        assert error is None
        assert result["min_order_size"] is None

    def test_none_asks_bids(self) -> None:
        """None asks/bids are treated as empty lists."""
        conn = _make_connection()
        order_book = MagicMock()
        order_book.asks = None
        order_book.bids = None
        order_book.min_order_size = None
        conn.client.get_order_book.return_value = order_book

        result, error = conn._fetch_order_book("token_123")

        assert error is None
        assert result == {"asks": [], "bids": [], "min_order_size": None}

    @pytest.mark.parametrize(
        "exception, unreachable",
        [
            (PolyApiException(error_msg="Request exception!"), True),
            (PolyApiException(MagicMock(status_code=429)), False),
            (PolyApiException(MagicMock(status_code=400)), False),
            (PolyApiException(MagicMock(status_code=403)), True),
            (PolyApiException(MagicMock(status_code=451)), True),
            (PolyApiException(MagicMock(status_code=500)), True),
            (PolyApiException(MagicMock(status_code=502)), True),
            (PolyApiException(MagicMock(status_code=503)), True),
            (Exception("unparseable"), False),
        ],
    )
    def test_client_exception(self, exception: Exception, unreachable: bool) -> None:
        """A missing answer, a 5xx or a 403/451 marks the CLOB unreachable."""
        conn = _make_connection()
        conn.client.get_order_book.side_effect = exception

        result, error = conn._fetch_order_book("token_123")

        assert result == {"error": error, CLOB_UNREACHABLE: unreachable}
        assert "token_123" in error

    def test_no_book_is_an_empty_book(self) -> None:
        """A 404 is a token with no book: an empty book, with no error and no flag."""
        conn = _make_connection()
        conn.client.get_order_book.side_effect = PolyApiException(
            MagicMock(status_code=404)
        )

        result, error = conn._fetch_order_book("token_123")

        assert error is None
        assert result == {"asks": [], "bids": [], "min_order_size": None}
        conn.logger.exception.assert_not_called()

    def test_v2_dict_response(self) -> None:
        """v2 ``get_order_book`` returns a plain dict with dict levels.

        Post-cutover this is the live path; the v1-attribute branch exists
        only for compatibility. Both the outer-dict branch and the nested
        ``_level_to_dict`` dict branch must handle it.
        """
        conn = _make_connection()
        conn.client.get_order_book.return_value = {
            "asks": [{"price": "0.55", "size": "100"}],
            "bids": [{"price": "0.45", "size": "50"}],
            "min_order_size": "5",
        }

        result, error = conn._fetch_order_book("token_123")

        assert error is None
        assert result == {
            "asks": [{"price": "0.55", "size": "100"}],
            "bids": [{"price": "0.45", "size": "50"}],
            "min_order_size": "5",
        }

    def test_v2_dict_response_missing_keys(self) -> None:
        """v2 dict response with absent keys falls back to empty/None."""
        conn = _make_connection()
        conn.client.get_order_book.return_value = {}

        result, error = conn._fetch_order_book("token_123")

        assert error is None
        assert result == {"asks": [], "bids": [], "min_order_size": None}


def _gamma_rows(*ids: str, closed: bool = True) -> list:
    """Return Gamma /markets rows for the given ids."""
    return [{"id": market_id, "closed": closed} for market_id in ids]


class TestCheckClosedMarkets:
    """Tests for _check_closed_markets."""

    def test_reports_the_closed_ids(self) -> None:
        """Ids Gamma lists as closed are reported; the others are left out."""
        conn = _make_connection()
        conn._request_with_retries = MagicMock(return_value=(_gamma_rows("2"), None))

        result, error = conn._check_closed_markets(["1", "2", "3"])

        assert error is None
        assert result == {"closed_ids": ["2"], "unchecked_ids": []}
        conn._request_with_retries.assert_called_once_with(
            f"{GAMMA_API_BASE_URL}/markets",
            params={"id": ["1", "2", "3"], "closed": "true", "limit": 100},
        )

    def test_numeric_ids_are_reported_as_strings(self) -> None:
        """Gamma ids are compared and reported as the strings the store keys by."""
        conn = _make_connection()
        conn._request_with_retries = MagicMock(
            return_value=([{"id": 2262651, "closed": True}], None)
        )

        result, _ = conn._check_closed_markets(["2262651"])

        assert result["closed_ids"] == ["2262651"]

    @pytest.mark.parametrize(
        "rows",
        [
            # Gamma ignoring the closed filter must not drop open markets
            _gamma_rows("1", closed=False),
            [{"id": "1"}],
            # nor may an id that was not asked for
            _gamma_rows("9"),
            [{"closed": True}],
            ["1"],
        ],
    )
    def test_ignores_rows_that_are_not_a_closed_asked_market(self, rows: list) -> None:
        """Only a row for an asked id that Gamma marks closed counts."""
        conn = _make_connection()
        conn._request_with_retries = MagicMock(return_value=(rows, None))

        result, error = conn._check_closed_markets(["1"])

        assert error is None
        assert result == {"closed_ids": [], "unchecked_ids": []}

    def test_asks_100_ids_per_call(self) -> None:
        """The ids are sent in chunks of up to 100."""
        conn = _make_connection()
        ids = [str(i) for i in range(250)]
        conn._request_with_retries = MagicMock(
            side_effect=lambda url, params: (_gamma_rows(params["id"][0]), None)
        )

        result, error = conn._check_closed_markets(ids)

        assert error is None
        sent = [c.kwargs["params"]["id"] for c in conn._request_with_retries.mock_calls]
        assert sent == [ids[:100], ids[100:200], ids[200:]]
        assert result == {"closed_ids": ["0", "100", "200"], "unchecked_ids": []}

    @pytest.mark.parametrize("failure", [(None, "HTTP 500"), ({"error": "x"}, None)])
    def test_unanswered_chunk_is_unchecked(self, failure: tuple) -> None:
        """A chunk with no usable answer is reported unchecked; the others still count."""
        conn = _make_connection()
        ids = [str(i) for i in range(150)]
        conn._request_with_retries = MagicMock(
            side_effect=[failure, (_gamma_rows("120"), None)]
        )

        result, error = conn._check_closed_markets(ids)

        assert error is None
        assert result == {"closed_ids": ["120"], "unchecked_ids": ids[:100]}

    def test_no_answer_at_all_is_an_error(self) -> None:
        """When no chunk is answered the check fails as a whole."""
        conn = _make_connection()
        conn._request_with_retries = MagicMock(return_value=(None, "timeout"))

        result, error = conn._check_closed_markets([str(i) for i in range(150)])

        assert conn._request_with_retries.call_count == 2
        assert result == {"error": error}
        assert "150" in error

    def test_no_ids_makes_no_call(self) -> None:
        """An empty list is answered without calling Gamma."""
        conn = _make_connection()
        conn._request_with_retries = MagicMock()

        result, error = conn._check_closed_markets([])

        conn._request_with_retries.assert_not_called()
        assert error is None
        assert result == {"closed_ids": [], "unchecked_ids": []}

    def test_ids_are_sent_as_repeated_query_params(self) -> None:
        """Each id is its own ``id=`` query param, as Gamma reads them."""
        conn = _make_connection()
        response = MagicMock()
        response.json.return_value = []
        with patch("requests.get", return_value=response) as mock_get:
            conn._check_closed_markets(["1", "2"])
        prepared = requests.Request(
            "GET",
            mock_get.call_args.args[0],
            params=mock_get.call_args.kwargs["params"],
        ).prepare()
        assert urlsplit(prepared.url).query == "id=1&id=2&closed=true&limit=100"


# ---------------------------------------------------------------------------
# _validate_builder_code
# ---------------------------------------------------------------------------


class TestValidateBuilderCode:
    """Shape-check for the operator-supplied builder_code.

    A silently-accepted malformed builder_code misattributes every order's
    revenue share, so the shape check must reject anything that isn't a
    ``0x``-prefixed 66-char bytes32 and blank it out with a WARNING.
    """

    def test_empty_string_returns_empty_no_warning(self) -> None:
        """Empty input is the 'disabled' case — no validation, no warning."""
        logger = MagicMock()
        assert _validate_builder_code("", logger) == ""
        logger.warning.assert_not_called()

    def test_none_returns_empty_no_warning(self) -> None:
        """None is also the 'disabled' case — tolerated silently."""
        logger = MagicMock()
        assert _validate_builder_code(None, logger) == ""
        logger.warning.assert_not_called()

    def test_well_formed_bytes32_passes(self) -> None:
        """0x-prefixed 66-char input is returned unchanged with no warning."""
        logger = MagicMock()
        code = "0x" + "a" * 64
        assert _validate_builder_code(code, logger) == code
        logger.warning.assert_not_called()

    def test_missing_0x_prefix_blanks_and_warns(self) -> None:
        """A 66-char string without the 0x prefix must be rejected."""
        logger = MagicMock()
        code = "a" * 66
        assert _validate_builder_code(code, logger) == ""
        logger.warning.assert_called_once()

    def test_truncated_bytes32_blanks_and_warns(self) -> None:
        """A 0x-prefixed but short (<66 chars) string must be rejected."""
        logger = MagicMock()
        code = "0x" + "a" * 32
        assert _validate_builder_code(code, logger) == ""
        logger.warning.assert_called_once()

    def test_too_long_bytes32_blanks_and_warns(self) -> None:
        """A 0x-prefixed but over-length (>66 chars) string must be rejected."""
        logger = MagicMock()
        code = "0x" + "a" * 80
        assert _validate_builder_code(code, logger) == ""
        logger.warning.assert_called_once()

    def test_non_hex_chars_after_0x_blanks_and_warns(self) -> None:
        """0x-prefixed, right length, but non-hex body must be rejected.

        Without a hex-content check, a misconfigured env var like
        ``0xZZ…`` (or an accidental substitution) would pass the shape
        gate and silently produce orders with bad attribution.
        """
        logger = MagicMock()
        code = "0x" + "Z" * 64
        assert _validate_builder_code(code, logger) == ""
        logger.warning.assert_called_once()

    def test_whitespace_stripped_before_validation(self) -> None:
        """Leading/trailing whitespace is tolerated (paste-from-UI case)."""
        logger = MagicMock()
        inner = "0x" + "ab" * 32
        assert _validate_builder_code(f"  {inner}\n", logger) == inner
        logger.warning.assert_not_called()

    def test_mixed_case_hex_passes(self) -> None:
        """Mixed-case hex (e.g. checksummed) passes without forcing lowercase."""
        logger = MagicMock()
        code = "0x" + "AbCd" * 16
        assert _validate_builder_code(code, logger) == code
        logger.warning.assert_not_called()

    def test_all_zero_bytes32_returns_empty_no_warning(self) -> None:
        """The all-zero bytes32 default is the 'disabled' case, not attribution.

        It is the connection-config default, so blanking it (rather than
        warning) keeps the dedicated 'builder_code is empty' info path intact
        and avoids a misleading 'Using builder_code=0x00000000...' log.
        """
        logger = MagicMock()
        code = "0x" + "00" * 32
        assert _validate_builder_code(code, logger) == ""
        logger.warning.assert_not_called()


# ---------------------------------------------------------------------------
# SignedOrderV2 serialize / deserialize
# ---------------------------------------------------------------------------


class TestSignedOrderV2RoundTrip:
    """Round-trip serialize/deserialize must preserve IntEnum field types."""

    @staticmethod
    def _fresh_signed_order() -> Any:
        from py_clob_client_v2.order_utils import Side
        from py_clob_client_v2.order_utils.model.order_data_v2 import SignedOrderV2
        from py_clob_client_v2.order_utils.model.signature_type_v2 import (
            SignatureTypeV2,
        )

        return SignedOrderV2(
            salt="1",
            maker="0x0000000000000000000000000000000000000001",
            signer="0x0000000000000000000000000000000000000002",
            tokenId="tok",
            makerAmount="10",
            takerAmount="5",
            side=Side.BUY,
            signatureType=SignatureTypeV2.POLY_GNOSIS_SAFE,
            timestamp="1700000000000",
            metadata="0x" + "00" * 32,
            builder="0x" + "00" * 32,
            expiration="0",
            signature="0xdeadbeef",
        )

    def test_deserialize_restores_side_enum(self) -> None:
        """Side field must be a Side instance after round-trip, not a raw int."""
        from py_clob_client_v2.order_utils import Side

        from packages.valory.connections.polymarket_client.connection import (
            _deserialize_signed_order_v2,
            _serialize_signed_order_v2,
        )

        fresh = self._fresh_signed_order()
        rehydrated = _deserialize_signed_order_v2(_serialize_signed_order_v2(fresh))
        assert isinstance(rehydrated.side, Side)
        assert rehydrated.side is Side.BUY

    def test_deserialize_restores_signature_type_enum(self) -> None:
        """The signatureType field must be a SignatureTypeV2 instance after round-trip."""
        from py_clob_client_v2.order_utils.model.signature_type_v2 import (
            SignatureTypeV2,
        )

        from packages.valory.connections.polymarket_client.connection import (
            _deserialize_signed_order_v2,
            _serialize_signed_order_v2,
        )

        fresh = self._fresh_signed_order()
        rehydrated = _deserialize_signed_order_v2(_serialize_signed_order_v2(fresh))
        assert isinstance(rehydrated.signatureType, SignatureTypeV2)
        assert rehydrated.signatureType is SignatureTypeV2.POLY_GNOSIS_SAFE

    def test_deserialize_preserves_non_enum_fields(self) -> None:
        """Non-enum fields must survive the round-trip unchanged."""
        from packages.valory.connections.polymarket_client.connection import (
            _deserialize_signed_order_v2,
            _serialize_signed_order_v2,
        )

        fresh = self._fresh_signed_order()
        rehydrated = _deserialize_signed_order_v2(_serialize_signed_order_v2(fresh))
        assert rehydrated.salt == fresh.salt
        assert rehydrated.tokenId == fresh.tokenId
        assert rehydrated.makerAmount == fresh.makerAmount
        assert rehydrated.takerAmount == fresh.takerAmount
        assert rehydrated.signature == fresh.signature

    def test_deserialize_skips_already_typed_enums(self) -> None:
        """Idempotent on already-typed enums — no double conversion."""
        import dataclasses

        from py_clob_client_v2.order_utils import Side
        from py_clob_client_v2.order_utils.model.signature_type_v2 import (
            SignatureTypeV2,
        )

        from packages.valory.connections.polymarket_client.connection import (
            _deserialize_signed_order_v2,
        )

        payload = dataclasses.asdict(self._fresh_signed_order())
        payload["side"] = Side.BUY
        payload["signatureType"] = SignatureTypeV2.POLY_GNOSIS_SAFE
        rehydrated = _deserialize_signed_order_v2(payload)
        assert rehydrated.side is Side.BUY
        assert rehydrated.signatureType is SignatureTypeV2.POLY_GNOSIS_SAFE


# ---------------------------------------------------------------------------
# Module-level constants
# ---------------------------------------------------------------------------


class TestModuleConstants:
    """Tests for module-level constants."""

    def test_max_uint256_value(self) -> None:
        """MAX_UINT256 is 2^256 - 1."""
        assert MAX_UINT256 == 2**256 - 1

    def test_parent_collection_id_is_32_zero_bytes(self) -> None:
        """PARENT_COLLECTION_ID is 32 zero bytes."""
        assert PARENT_COLLECTION_ID == b"\x00" * 32
        assert len(PARENT_COLLECTION_ID) == 32

    def test_polymarket_category_tags_are_the_short_dated_tags(self) -> None:
        """Pins the tag set and its order."""
        assert POLYMARKET_CATEGORY_TAGS == [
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

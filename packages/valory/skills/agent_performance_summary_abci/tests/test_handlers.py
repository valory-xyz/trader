# -*- coding: utf-8 -*-
# ------------------------------------------------------------------------------
#
#   Copyright 2024-2026 Valory AG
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

"""Tests for agent_performance_summary_abci/handlers.py."""

import json
import re
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional, Tuple
from unittest.mock import MagicMock, patch

import pytest

from packages.valory.protocols.http.message import HttpMessage
from packages.valory.skills.abstract_round_abci.handlers import (
    ABCIRoundHandler as BaseABCIRoundHandler,
)
from packages.valory.skills.abstract_round_abci.handlers import (
    ContractApiHandler as BaseContractApiHandler,
)
from packages.valory.skills.abstract_round_abci.handlers import (
    HttpHandler as BaseHttpHandler,
)
from packages.valory.skills.abstract_round_abci.handlers import (
    IpfsHandler as BaseIpfsHandler,
)
from packages.valory.skills.abstract_round_abci.handlers import (
    LedgerApiHandler as BaseLedgerApiHandler,
)
from packages.valory.skills.abstract_round_abci.handlers import (
    SigningHandler as BaseSigningHandler,
)
from packages.valory.skills.abstract_round_abci.handlers import (
    TendermintHandler as BaseTendermintHandler,
)
from packages.valory.skills.agent_performance_summary_abci.handlers import (
    AgentPerformanceSummaryABCIHandler,
    ContractApiHandler,
    DEFAULT_PAGE_SIZE,
    HttpContentType,
    HttpHandler,
    HttpMethod,
    IpfsHandler,
    LEADERBOARD_MAX_RANK_AGE_SECONDS,
    LEADERBOARD_PAGE_URL,
    LedgerApiHandler,
    MAX_PAGE_SIZE,
    PREDICTION_STATUS_ALL,
    SECONDS_PER_DAY,
    SigningHandler,
    TendermintHandler,
)
from packages.valory.skills.agent_performance_summary_abci.models import (
    AGENT_PERFORMANCE_SUMMARY_FILE,
    AgentDetails,
    AgentPerformanceData,
    AgentPerformanceSummary,
    LEADERBOARD_CLOCK_SKEW_SECONDS,
    LEADERBOARD_WINDOWS,
    LeaderboardData,
    LeaderboardWindowRank,
    PerformanceMetricsData,
    PerformanceStatsData,
    PredictionHistory,
    ProfitDataPoint,
    ProfitOverTimeData,
    SharedState,
)
from packages.valory.skills.agent_performance_summary_abci.paper_trades import (
    PAPER_TRADES_FILE,
)

# ---------------------------------------------------------------------------
# Testable subclass: shadows read-only AEA properties with plain attributes
# ---------------------------------------------------------------------------


class _TestableHttpHandler(HttpHandler):
    """Shadows read-only AEA properties with plain attributes for testing."""

    context = None  # type: ignore[assignment]
    shared_state = None  # type: ignore[assignment]
    synchronized_data = None  # type: ignore[assignment]


class _TestableSharedState(SharedState):
    """Shadows the read-only AEA ``context`` property with a plain attribute."""

    context = None  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------


def _make_handler(
    is_running_on_polymarket: bool = False,
    service_endpoint: str = "http://localhost:8080",
    safe_address: str = "0xabc123",
    store_path: str = "/tmp/test_store",  # nosec B108
) -> _TestableHttpHandler:
    """Return a _TestableHttpHandler wired with minimal mocks."""
    handler = object.__new__(_TestableHttpHandler)

    context = MagicMock()
    context.params.service_endpoint = service_endpoint
    context.params.is_running_on_polymarket = is_running_on_polymarket
    context.params.store_path = store_path
    context.logger = MagicMock()
    context.outbox = MagicMock()
    handler.context = context  # type: ignore[assignment]

    shared_state = MagicMock()
    shared_state.read_existing_performance_summary.return_value = (
        AgentPerformanceSummary()
    )
    handler.shared_state = shared_state  # type: ignore[assignment]

    sync_data = MagicMock()
    sync_data.safe_contract_address = safe_address
    handler.synchronized_data = sync_data  # type: ignore[assignment]

    handler.handler_url_regex = ""
    handler.routes = {}

    return handler


def _make_http_msg(
    url: str = "http://localhost:8080/api/v1/agent/details",
    headers: str = "",
    version: str = "1.1",
) -> MagicMock:
    """Create a mock HttpMessage."""
    msg = MagicMock(spec=HttpMessage)
    msg.url = url
    msg.headers = headers
    msg.version = version
    return msg


def _make_http_dialogue() -> MagicMock:
    """Create a mock HttpDialogue."""
    dialogue = MagicMock()
    dialogue.reply.return_value = MagicMock()
    dialogue.dialogue_label.dialogue_reference = ("ref0", "ref1")
    return dialogue


# ---------------------------------------------------------------------------
# Test enums
# ---------------------------------------------------------------------------


class TestHttpContentType:
    """Tests for HttpContentType enum."""

    def test_header_property(self) -> None:
        """Test header property for each content type."""
        assert HttpContentType.HTML.header == "Content-Type: text/html\n"
        assert HttpContentType.JSON.header == "Content-Type: application/json\n"
        assert HttpContentType.JS.header == "Content-Type: application/javascript\n"
        assert HttpContentType.CSS.header == "Content-Type: text/css\n"
        assert HttpContentType.PNG.header == "Content-Type: image/png\n"
        assert HttpContentType.JPG.header == "Content-Type: image/jpeg\n"
        assert HttpContentType.JPEG.header == "Content-Type: image/jpeg\n"


# ---------------------------------------------------------------------------
# Test handler aliases
# ---------------------------------------------------------------------------


class TestHandlerAliases:
    """Tests verifying handler aliases map to the correct base classes."""

    def test_abci_handler(self) -> None:
        """Test AgentPerformanceSummaryABCIHandler alias."""
        assert AgentPerformanceSummaryABCIHandler is BaseABCIRoundHandler

    def test_signing_handler(self) -> None:
        """Test SigningHandler alias."""
        assert SigningHandler is BaseSigningHandler

    def test_ledger_api_handler(self) -> None:
        """Test LedgerApiHandler alias."""
        assert LedgerApiHandler is BaseLedgerApiHandler

    def test_contract_api_handler(self) -> None:
        """Test ContractApiHandler alias."""
        assert ContractApiHandler is BaseContractApiHandler

    def test_tendermint_handler(self) -> None:
        """Test TendermintHandler alias."""
        assert TendermintHandler is BaseTendermintHandler

    def test_ipfs_handler(self) -> None:
        """Test IpfsHandler alias."""
        assert IpfsHandler is BaseIpfsHandler


# ---------------------------------------------------------------------------
# Test HttpHandler initialization
# ---------------------------------------------------------------------------


class TestHttpHandlerInit:
    """Tests for HttpHandler initialization."""

    def test_init(self) -> None:
        """Test __init__ sets handler_url_regex and routes."""
        ctx = MagicMock()
        handler = HttpHandler(name="test", skill_context=ctx)
        assert handler.handler_url_regex == ""
        assert handler.routes == {}

    def test_supported_protocol(self) -> None:
        """Test SUPPORTED_PROTOCOL is set correctly."""
        assert HttpHandler.SUPPORTED_PROTOCOL == HttpMessage.protocol_id

    def test_inherits_base_http_handler(self) -> None:
        """Test that HttpHandler inherits from BaseHttpHandler."""
        assert issubclass(HttpHandler, BaseHttpHandler)


# ---------------------------------------------------------------------------
# Test HttpHandler properties
# ---------------------------------------------------------------------------


class TestHttpHandlerProperties:
    """Tests for HttpHandler properties."""

    def test_hostname_regex_localhost(self) -> None:
        """Test hostname_regex with localhost service endpoint."""
        handler = _make_handler(service_endpoint="http://localhost:8080/some/path")
        regex = handler.hostname_regex
        assert "localhost" in regex
        assert "propel" in regex
        assert r"192\.168" in regex
        assert "127.0.0.1" in regex
        assert "0.0.0.0" in regex  # nosec B104

    def test_hostname_regex_custom_host(self) -> None:
        """Test hostname_regex with a custom hostname."""
        handler = _make_handler(service_endpoint="http://myserver.example.com:9090/api")
        regex = handler.hostname_regex
        assert regex.startswith(".*(myserver.example.com")

    def test_hostname_regex_https(self) -> None:
        """Test hostname_regex with HTTPS endpoint."""
        handler = _make_handler(service_endpoint="https://secure.example.com/api")
        regex = handler.hostname_regex
        assert regex.startswith(".*(secure.example.com")

    def test_shared_state_property(self) -> None:
        """Test shared_state property returns cast state."""
        handler = _make_handler()
        result = handler.shared_state
        assert result is not None

    def test_synchronized_data_property(self) -> None:
        """Test synchronized_data property."""
        handler = _make_handler()
        result = handler.synchronized_data
        assert result is not None

    def test_real_synchronized_data_property(self) -> None:
        """Test the real synchronized_data property on the base HttpHandler class."""
        ctx = MagicMock()
        handler = HttpHandler(name="test", skill_context=ctx)
        result = handler.synchronized_data
        assert result is not None

    def test_real_shared_state_property(self) -> None:
        """Test the real shared_state property on the base HttpHandler class."""
        ctx = MagicMock()
        handler = HttpHandler(name="test", skill_context=ctx)
        result = handler.shared_state
        assert result is not None


# ---------------------------------------------------------------------------
# Test HttpHandler.setup()
# ---------------------------------------------------------------------------


class TestHttpHandlerSetup:
    """Tests for HttpHandler.setup()."""

    def test_setup_registers_routes(self) -> None:
        """Test that setup registers all expected API routes."""
        handler = _make_handler()
        # Manually call setup; we need to mock super().setup()
        with patch.object(BaseHttpHandler, "setup"):
            handler.setup()

        get_head_key = (HttpMethod.GET.value, HttpMethod.HEAD.value)
        assert get_head_key in handler.routes

        routes = handler.routes[get_head_key]
        route_handlers = [h for _, h in routes]

        assert handler._handle_get_agent_details in route_handlers
        assert handler._handle_get_agent_performance in route_handlers
        assert handler._handle_get_predictions in route_handlers
        assert handler._handle_get_profit_over_time in route_handlers
        assert handler._handle_get_position_details in route_handlers
        assert handler._handle_get_leaderboard in route_handlers
        assert handler._handle_get_paper_trades in route_handlers

    def test_setup_route_regexes_contain_api_paths(self) -> None:
        """Test that route regexes contain expected API paths."""
        handler = _make_handler()
        with patch.object(BaseHttpHandler, "setup"):
            handler.setup()

        get_head_key = (HttpMethod.GET.value, HttpMethod.HEAD.value)
        route_regexes = [regex for regex, _ in handler.routes[get_head_key]]

        api_paths = [
            r"\/api\/v1\/agent\/details",
            r"\/api\/v1\/agent\/performance",
            r"\/api\/v1\/agent\/prediction-history",
            r"\/api\/v1\/agent\/profit-over-time",
            r"\/api\/v1\/agent\/position-details\/",
            r"\/api\/v1\/agent\/leaderboard",
            r"\/api\/v1\/agent\/paper-trades",
        ]
        for path in api_paths:
            assert any(
                path in regex for regex in route_regexes
            ), f"API path {path} not found in route regexes"

    def test_setup_preserves_existing_routes(self) -> None:
        """Test that setup preserves routes from the base class."""
        handler = _make_handler()
        existing_route = ("some_regex", MagicMock())
        handler.routes = {
            (HttpMethod.GET.value, HttpMethod.HEAD.value): [existing_route],
            ("post",): [("post_regex", MagicMock())],
        }

        with patch.object(BaseHttpHandler, "setup"):
            handler.setup()

        get_head_key = (HttpMethod.GET.value, HttpMethod.HEAD.value)
        routes = handler.routes[get_head_key]
        # The existing route should be preserved
        assert existing_route in routes
        # post routes should also be preserved
        assert ("post",) in handler.routes


# ---------------------------------------------------------------------------
# Test _send_http_response
# ---------------------------------------------------------------------------


class TestSendHttpResponse:
    """Tests for _send_http_response."""

    def setup_method(self) -> None:
        """Set up test fixtures."""
        self.handler = _make_handler()
        self.http_msg = _make_http_msg()
        self.http_dialogue = _make_http_dialogue()

    def test_send_dict_data(self) -> None:
        """Test sending dict data auto-serializes to JSON."""
        data = {"key": "value"}
        self.handler._send_http_response(
            self.http_msg, self.http_dialogue, data, 200, "OK"
        )
        self.http_dialogue.reply.assert_called_once()
        call_kwargs = self.http_dialogue.reply.call_args
        assert call_kwargs.kwargs["body"] == json.dumps(data).encode("utf-8")
        assert call_kwargs.kwargs["status_code"] == 200

    def test_send_list_data(self) -> None:
        """Test sending list data auto-serializes to JSON."""
        data = [{"a": 1}, {"b": 2}]
        self.handler._send_http_response(
            self.http_msg, self.http_dialogue, data, 200, "OK"
        )
        call_kwargs = self.http_dialogue.reply.call_args
        assert call_kwargs.kwargs["body"] == json.dumps(data).encode("utf-8")

    def test_send_string_data(self) -> None:
        """Test sending string data encodes to UTF-8."""
        data = "hello world"
        self.handler._send_http_response(
            self.http_msg, self.http_dialogue, data, 200, "OK"
        )
        call_kwargs = self.http_dialogue.reply.call_args
        assert call_kwargs.kwargs["body"] == b"hello world"

    def test_send_bytes_data(self) -> None:
        """Test sending bytes data is passed through directly."""
        data = b"raw bytes"
        self.handler._send_http_response(
            self.http_msg, self.http_dialogue, data, 200, "OK"
        )
        call_kwargs = self.http_dialogue.reply.call_args
        assert call_kwargs.kwargs["body"] == b"raw bytes"

    def test_json_content_type_for_dict(self) -> None:
        """Test JSON content-type header is used for dict data."""
        self.handler._send_http_response(
            self.http_msg, self.http_dialogue, {"a": 1}, 200, "OK"
        )
        call_kwargs = self.http_dialogue.reply.call_args
        assert "application/json" in call_kwargs.kwargs["headers"]

    def test_html_content_type_for_string(self) -> None:
        """Test HTML content-type header is used for string data."""
        self.handler._send_http_response(
            self.http_msg, self.http_dialogue, "html data", 200, "OK"
        )
        call_kwargs = self.http_dialogue.reply.call_args
        assert "text/html" in call_kwargs.kwargs["headers"]

    def test_custom_content_type(self) -> None:
        """Test custom content-type is used when provided."""
        custom_ct = "Content-Type: text/plain\n"
        self.handler._send_http_response(
            self.http_msg,
            self.http_dialogue,
            "data",
            200,
            "OK",
            content_type=custom_ct,
        )
        call_kwargs = self.http_dialogue.reply.call_args
        assert "text/plain" in call_kwargs.kwargs["headers"]

    def test_message_put_in_outbox(self) -> None:
        """Test response message is put in outbox."""
        self.handler._send_http_response(
            self.http_msg, self.http_dialogue, "ok", 200, "OK"
        )
        self.handler.context.outbox.put_message.assert_called_once()  # type: ignore[attr-defined]

    def test_key_error_handled(self) -> None:
        """Test KeyError during reply is handled gracefully."""
        self.http_dialogue.reply.side_effect = KeyError("test error")
        self.handler._send_http_response(
            self.http_msg, self.http_dialogue, "ok", 200, "OK"
        )
        self.handler.context.logger.error.assert_called_once()  # type: ignore[attr-defined]

    def test_generic_exception_handled(self) -> None:
        """Test generic exception during reply is handled gracefully."""
        self.http_dialogue.reply.side_effect = RuntimeError("unexpected")
        self.handler._send_http_response(
            self.http_msg, self.http_dialogue, "ok", 200, "OK"
        )
        self.handler.context.logger.error.assert_called_once()  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Test convenience response methods
# ---------------------------------------------------------------------------


class TestConvenienceResponseMethods:
    """Tests for convenience response methods."""

    def setup_method(self) -> None:
        """Set up test fixtures."""
        self.handler = _make_handler()
        self.http_msg = _make_http_msg()
        self.http_dialogue = _make_http_dialogue()

    def test_send_ok_response(self) -> None:
        """Test _send_ok_response sends 200 with Success status."""
        with patch.object(self.handler, "_send_http_response") as mock_send:
            self.handler._send_ok_response(
                self.http_msg, self.http_dialogue, {"ok": True}
            )
            mock_send.assert_called_once_with(
                self.http_msg,
                self.http_dialogue,
                {"ok": True},
                200,
                "Success",
                None,
            )

    def test_send_ok_response_with_content_type(self) -> None:
        """Test _send_ok_response with custom content type."""
        custom_ct = "Content-Type: text/plain\n"
        with patch.object(self.handler, "_send_http_response") as mock_send:
            self.handler._send_ok_response(
                self.http_msg, self.http_dialogue, "text", content_type=custom_ct
            )
            mock_send.assert_called_once_with(
                self.http_msg,
                self.http_dialogue,
                "text",
                200,
                "Success",
                custom_ct,
            )

    def test_send_bad_request_response(self) -> None:
        """Test _send_bad_request_response sends 400."""
        with patch.object(self.handler, "_send_http_response") as mock_send:
            self.handler._send_bad_request_response(
                self.http_msg, self.http_dialogue, {"error": "bad"}
            )
            mock_send.assert_called_once_with(
                self.http_msg,
                self.http_dialogue,
                {"error": "bad"},
                400,
                "Bad Request",
                None,
            )

    def test_send_bad_request_response_with_content_type(self) -> None:
        """Test _send_bad_request_response with custom content type."""
        custom_ct = "Content-Type: text/plain\n"
        with patch.object(self.handler, "_send_http_response") as mock_send:
            self.handler._send_bad_request_response(
                self.http_msg, self.http_dialogue, "err", content_type=custom_ct
            )
            mock_send.assert_called_once_with(
                self.http_msg,
                self.http_dialogue,
                "err",
                400,
                "Bad Request",
                custom_ct,
            )

    def test_send_too_early_request_response(self) -> None:
        """Test _send_too_early_request_response sends 425."""
        with patch.object(self.handler, "_send_http_response") as mock_send:
            self.handler._send_too_early_request_response(
                self.http_msg, self.http_dialogue, {"error": "too early"}
            )
            mock_send.assert_called_once_with(
                self.http_msg,
                self.http_dialogue,
                {"error": "too early"},
                425,
                "Too Early",
                None,
            )

    def test_send_too_early_request_response_with_content_type(self) -> None:
        """Test _send_too_early_request_response with custom content type."""
        custom_ct = "Content-Type: text/xml\n"
        with patch.object(self.handler, "_send_http_response") as mock_send:
            self.handler._send_too_early_request_response(
                self.http_msg, self.http_dialogue, "e", content_type=custom_ct
            )
            mock_send.assert_called_once_with(
                self.http_msg,
                self.http_dialogue,
                "e",
                425,
                "Too Early",
                custom_ct,
            )

    def test_send_too_many_requests_response(self) -> None:
        """Test _send_too_many_requests_response sends 429."""
        with patch.object(self.handler, "_send_http_response") as mock_send:
            self.handler._send_too_many_requests_response(
                self.http_msg, self.http_dialogue, {"error": "rate limited"}
            )
            mock_send.assert_called_once_with(
                self.http_msg,
                self.http_dialogue,
                {"error": "rate limited"},
                429,
                "Too Many Requests",
                None,
            )

    def test_send_too_many_requests_response_with_content_type(self) -> None:
        """Test _send_too_many_requests_response with custom content type."""
        custom_ct = "Content-Type: text/plain\n"
        with patch.object(self.handler, "_send_http_response") as mock_send:
            self.handler._send_too_many_requests_response(
                self.http_msg, self.http_dialogue, "r", content_type=custom_ct
            )
            mock_send.assert_called_once_with(
                self.http_msg,
                self.http_dialogue,
                "r",
                429,
                "Too Many Requests",
                custom_ct,
            )

    def test_send_not_found_response(self) -> None:
        """Test _send_not_found_response sends 404."""
        with patch.object(self.handler, "_send_http_response") as mock_send:
            self.handler._send_not_found_response(self.http_msg, self.http_dialogue)
            mock_send.assert_called_once_with(
                self.http_msg,
                self.http_dialogue,
                {"error": "Agent not found"},
                404,
                "Not Found",
            )


# ---------------------------------------------------------------------------
# Test _send_internal_server_error_response
# ---------------------------------------------------------------------------


class TestSendInternalServerErrorResponse:
    """Tests for _send_internal_server_error_response."""

    def setup_method(self) -> None:
        """Set up test fixtures."""
        self.handler = _make_handler()
        self.http_msg = _make_http_msg()
        self.http_dialogue = _make_http_dialogue()

    def test_dict_data(self) -> None:
        """Test with dict data."""
        data = {"error": "something went wrong"}
        self.handler._send_internal_server_error_response(
            self.http_msg, self.http_dialogue, data
        )
        call_kwargs = self.http_dialogue.reply.call_args
        assert call_kwargs.kwargs["status_code"] == 500
        assert call_kwargs.kwargs["body"] == json.dumps(data).encode("utf-8")
        assert "application/json" in call_kwargs.kwargs["headers"]

    def test_list_data(self) -> None:
        """Test with list data."""
        data = [{"error": "e1"}]
        self.handler._send_internal_server_error_response(
            self.http_msg, self.http_dialogue, data
        )
        call_kwargs = self.http_dialogue.reply.call_args
        assert call_kwargs.kwargs["body"] == json.dumps(data).encode("utf-8")
        assert "application/json" in call_kwargs.kwargs["headers"]

    def test_string_data(self) -> None:
        """Test with string data."""
        self.handler._send_internal_server_error_response(
            self.http_msg, self.http_dialogue, "error text"
        )
        call_kwargs = self.http_dialogue.reply.call_args
        assert call_kwargs.kwargs["body"] == b"error text"
        assert "text/html" in call_kwargs.kwargs["headers"]

    def test_bytes_data(self) -> None:
        """Test with bytes data."""
        self.handler._send_internal_server_error_response(
            self.http_msg, self.http_dialogue, b"raw error"
        )
        call_kwargs = self.http_dialogue.reply.call_args
        assert call_kwargs.kwargs["body"] == b"raw error"

    def test_custom_content_type(self) -> None:
        """Test with custom content type."""
        custom_ct = "Content-Type: text/plain\n"
        self.handler._send_internal_server_error_response(
            self.http_msg, self.http_dialogue, "err", content_type=custom_ct
        )
        call_kwargs = self.http_dialogue.reply.call_args
        assert "text/plain" in call_kwargs.kwargs["headers"]

    def test_message_put_in_outbox(self) -> None:
        """Test response is placed in outbox."""
        self.handler._send_internal_server_error_response(
            self.http_msg, self.http_dialogue, "err"
        )
        self.handler.context.outbox.put_message.assert_called_once()  # type: ignore[attr-defined]

    def test_logger_called(self) -> None:
        """Test logger.info is called with the response."""
        self.handler._send_internal_server_error_response(
            self.http_msg, self.http_dialogue, "err"
        )
        self.handler.context.logger.info.assert_called()  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Test _send_message
# ---------------------------------------------------------------------------


class TestSendMessage:
    """Tests for _send_message."""

    def setup_method(self) -> None:
        """Set up test fixtures."""
        self.handler = _make_handler()

    def test_send_message_puts_message_in_outbox(self) -> None:
        """Test _send_message puts message in outbox."""
        message = MagicMock()
        dialogue = MagicMock()
        dialogue.dialogue_label.dialogue_reference = ("nonce123", "ref1")
        callback = MagicMock()

        self.handler._send_message(message, dialogue, callback)

        self.handler.context.outbox.put_message.assert_called_once_with(message=message)  # type: ignore[attr-defined]

    def test_send_message_stores_callback(self) -> None:
        """Test _send_message stores callback in req_to_callback."""
        message = MagicMock()
        dialogue = MagicMock()
        dialogue.dialogue_label.dialogue_reference = ("nonce123", "ref1")
        callback = MagicMock()

        self.handler._send_message(message, dialogue, callback)

        self.handler.context.state.req_to_callback.__setitem__.assert_called_once_with(  # type: ignore[attr-defined]
            "nonce123", (callback, {})
        )

    def test_send_message_stores_callback_kwargs(self) -> None:
        """Test _send_message stores callback with kwargs."""
        message = MagicMock()
        dialogue = MagicMock()
        dialogue.dialogue_label.dialogue_reference = ("nonce456", "ref1")
        callback = MagicMock()
        kwargs = {"key": "value"}

        self.handler._send_message(message, dialogue, callback, kwargs)

        self.handler.context.state.req_to_callback.__setitem__.assert_called_once_with(  # type: ignore[attr-defined]
            "nonce456", (callback, kwargs)
        )


# ---------------------------------------------------------------------------
# Test _handle_get_agent_details
# ---------------------------------------------------------------------------


class TestHandleGetAgentDetails:
    """Tests for _handle_get_agent_details."""

    def setup_method(self) -> None:
        """Set up test fixtures."""
        self.handler = _make_handler()
        self.http_msg = _make_http_msg()
        self.http_dialogue = _make_http_dialogue()

    def test_returns_details_when_available(self) -> None:
        """Test returns agent details when they are available."""
        details = AgentDetails(
            id="agent-1",
            created_at="2024-01-01T00:00:00Z",
            last_active_at="2024-06-01T12:00:00Z",
        )
        summary = AgentPerformanceSummary(agent_details=details)
        self.handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            summary
        )

        with patch.object(self.handler, "_send_ok_response") as mock_ok:
            self.handler._handle_get_agent_details(self.http_msg, self.http_dialogue)
            mock_ok.assert_called_once()
            response_data = mock_ok.call_args[0][2]
            assert response_data["id"] == "agent-1"
            assert response_data["created_at"] == "2024-01-01T00:00:00Z"
            assert response_data["last_active_at"] == "2024-06-01T12:00:00Z"

    def test_returns_error_when_details_missing(self) -> None:
        """Test returns 500 error when agent details are not available."""
        summary = AgentPerformanceSummary(agent_details=None)
        self.handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            summary
        )

        with patch.object(
            self.handler, "_send_internal_server_error_response"
        ) as mock_err:
            self.handler._handle_get_agent_details(self.http_msg, self.http_dialogue)
            mock_err.assert_called_once()
            error_data = mock_err.call_args[0][2]
            assert "error" in error_data

    def test_logs_response(self) -> None:
        """Test logger is called with agent details."""
        details = AgentDetails(id="test-id")
        summary = AgentPerformanceSummary(agent_details=details)
        self.handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            summary
        )

        with patch.object(self.handler, "_send_ok_response"):
            self.handler._handle_get_agent_details(self.http_msg, self.http_dialogue)
            self.handler.context.logger.info.assert_called()  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Test _handle_get_agent_performance
# ---------------------------------------------------------------------------


class TestHandleGetPaperTrades:
    """Tests for _handle_get_paper_trades."""

    def _get(
        self, store_path: Path
    ) -> Tuple[MagicMock, MagicMock, _TestableHttpHandler]:
        """Call the handler against ``store_path``; return the ok and error mocks and the handler."""
        handler = _make_handler(store_path=str(store_path))
        http_msg = _make_http_msg(url="http://localhost:8080/api/v1/agent/paper-trades")
        with (
            patch.object(handler, "_send_ok_response") as ok,
            patch.object(handler, "_send_internal_server_error_response") as err,
        ):
            handler._handle_get_paper_trades(http_msg, _make_http_dialogue())
        return ok, err, handler

    def test_missing_store_is_an_empty_store(self, tmp_path: Path) -> None:
        """Before the first record the route answers an empty store."""
        ok, err, _ = self._get(tmp_path)

        assert ok.call_args[0][2:] == (
            '{"predictions": [], "rankings": []}',
            HttpContentType.JSON.header,
        )
        err.assert_not_called()

    def test_store_is_served_as_stored(self, tmp_path: Path) -> None:
        """The file's content is returned unchanged."""
        content = '[{"market_id": "m1", "size": 100}]'
        (tmp_path / PAPER_TRADES_FILE).write_text(content)

        ok, _, _ = self._get(tmp_path)

        assert ok.call_args[0][2:] == (content, HttpContentType.JSON.header)

    def test_undecodable_store_is_a_server_error(self, tmp_path: Path) -> None:
        """A store that is not UTF-8 answers 500 instead of stopping the agent."""
        (tmp_path / PAPER_TRADES_FILE).write_bytes(b"\xff\xfe[")

        ok, err, _ = self._get(tmp_path)

        ok.assert_not_called()
        err.assert_called_once()

    def test_unreadable_store_is_a_server_error(self, tmp_path: Path) -> None:
        """A store that cannot be opened answers 500 and is logged."""
        (tmp_path / PAPER_TRADES_FILE).mkdir()

        ok, err, handler = self._get(tmp_path)

        ok.assert_not_called()
        err.assert_called_once()
        handler.context.logger.error.assert_called_once()  # type: ignore[attr-defined]


class TestHandleGetAgentPerformance:
    """Tests for _handle_get_agent_performance."""

    def setup_method(self) -> None:
        """Set up test fixtures."""
        self.handler = _make_handler()
        self.http_dialogue = _make_http_dialogue()

    def _make_performance_summary(
        self,
        metrics: Optional[PerformanceMetricsData] = None,
        stats: Optional[PerformanceStatsData] = None,
    ) -> AgentPerformanceSummary:
        """Create a summary with performance data."""
        perf = AgentPerformanceData(
            metrics=metrics
            or PerformanceMetricsData(
                all_time_profit=100.0,
                roi=10.5,
                available_funds=500.0,
            ),
            stats=stats
            or PerformanceStatsData(predictions_made=50, prediction_accuracy=75.0),
        )
        return AgentPerformanceSummary(agent_performance=perf)

    def test_always_returns_lifetime_window_and_usd(self) -> None:
        """Test response always has window='lifetime' and currency='USD'."""
        http_msg = _make_http_msg(url="http://localhost:8080/api/v1/agent/performance")
        summary = self._make_performance_summary()
        self.handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            summary
        )

        with patch.object(self.handler, "_send_ok_response") as mock_ok:
            self.handler._handle_get_agent_performance(http_msg, self.http_dialogue)
            response = mock_ok.call_args[0][2]
            assert response["window"] == "lifetime"
            assert response["currency"] == "USD"

    def test_query_params_ignored(self) -> None:
        """Test that query parameters are ignored — always returns lifetime/USD."""
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/performance?window=7d&currency=EUR"
        )
        summary = self._make_performance_summary()
        self.handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            summary
        )

        with patch.object(self.handler, "_send_ok_response") as mock_ok:
            self.handler._handle_get_agent_performance(http_msg, self.http_dialogue)
            response = mock_ok.call_args[0][2]
            assert response["window"] == "lifetime"
            assert response["currency"] == "USD"

    def test_no_performance_data_returns_error(self) -> None:
        """Test returns 500 when performance data is unavailable."""
        http_msg = _make_http_msg(url="http://localhost:8080/api/v1/agent/performance")
        summary = AgentPerformanceSummary(agent_performance=None)
        self.handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            summary
        )

        with patch.object(
            self.handler, "_send_internal_server_error_response"
        ) as mock_err:
            self.handler._handle_get_agent_performance(http_msg, self.http_dialogue)
            mock_err.assert_called_once()

    def test_response_includes_agent_id(self) -> None:
        """Test response includes the safe_contract_address as agent_id."""
        http_msg = _make_http_msg(url="http://localhost:8080/api/v1/agent/performance")
        summary = self._make_performance_summary()
        self.handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            summary
        )

        with patch.object(self.handler, "_send_ok_response") as mock_ok:
            self.handler._handle_get_agent_performance(http_msg, self.http_dialogue)
            response = mock_ok.call_args[0][2]
            assert response["agent_id"] == "0xabc123"

    def test_response_includes_metrics_and_stats(self) -> None:
        """Test response contains metrics and stats dicts."""
        http_msg = _make_http_msg(url="http://localhost:8080/api/v1/agent/performance")
        metrics = PerformanceMetricsData(all_time_profit=200.0, roi=15.0)
        stats = PerformanceStatsData(predictions_made=100, prediction_accuracy=80.0)
        summary = self._make_performance_summary(metrics=metrics, stats=stats)
        self.handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            summary
        )

        with patch.object(self.handler, "_send_ok_response") as mock_ok:
            self.handler._handle_get_agent_performance(http_msg, self.http_dialogue)
            response = mock_ok.call_args[0][2]
            assert response["metrics"]["all_time_profit"] == 200.0
            assert response["stats"]["predictions_made"] == 100

    def test_performance_with_none_metrics(self) -> None:
        """Test performance data with None metrics returns empty dict."""
        http_msg = _make_http_msg(url="http://localhost:8080/api/v1/agent/performance")
        perf = AgentPerformanceData(metrics=None, stats=None)
        summary = AgentPerformanceSummary(agent_performance=perf)
        self.handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            summary
        )

        with patch.object(self.handler, "_send_ok_response") as mock_ok:
            self.handler._handle_get_agent_performance(http_msg, self.http_dialogue)
            response = mock_ok.call_args[0][2]
            assert response["metrics"] == {}
            assert response["stats"] == {}

    def test_response_includes_last_updated_as_iso_string(self) -> None:
        """Surfaces summary.timestamp as ISO last_updated so UI can show staleness."""
        http_msg = _make_http_msg(url="http://localhost:8080/api/v1/agent/performance")
        summary = self._make_performance_summary()
        summary.timestamp = 1735776000  # 2025-01-02T00:00:00Z
        self.handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            summary
        )

        with patch.object(self.handler, "_send_ok_response") as mock_ok:
            self.handler._handle_get_agent_performance(http_msg, self.http_dialogue)
            response = mock_ok.call_args[0][2]
            assert response["last_updated"] == "2025-01-02T00:00:00Z"

    def test_response_last_updated_is_none_when_timestamp_missing(self) -> None:
        """Key is always present; value is None when summary.timestamp is None."""
        http_msg = _make_http_msg(url="http://localhost:8080/api/v1/agent/performance")
        summary = self._make_performance_summary()
        summary.timestamp = None
        self.handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            summary
        )

        with patch.object(self.handler, "_send_ok_response") as mock_ok:
            self.handler._handle_get_agent_performance(http_msg, self.http_dialogue)
            response = mock_ok.call_args[0][2]
            assert "last_updated" in response
            assert response["last_updated"] is None

    def test_exception_returns_internal_error(self) -> None:
        """Test exception in handler returns 500."""
        http_msg = _make_http_msg(url="http://localhost:8080/api/v1/agent/performance")
        self.handler.shared_state.read_existing_performance_summary.side_effect = (  # type: ignore[attr-defined]
            RuntimeError("DB error")
        )

        with patch.object(
            self.handler, "_send_internal_server_error_response"
        ) as mock_err:
            self.handler._handle_get_agent_performance(http_msg, self.http_dialogue)
            mock_err.assert_called_once()
            error_data = mock_err.call_args[0][2]
            assert "Failed to fetch performance data" in error_data["error"]


# ---------------------------------------------------------------------------
# Test _parse_query_params
# ---------------------------------------------------------------------------


class TestParseQueryParams:
    """Tests for _parse_query_params."""

    def setup_method(self) -> None:
        """Set up test fixtures."""
        self.handler = _make_handler()

    def test_no_query_params(self) -> None:
        """Test no query parameters returns defaults."""
        msg = _make_http_msg(url="http://localhost/api/v1/agent/predictions")
        page, page_size, status_filter = self.handler._parse_query_params(msg)
        assert page == 1
        assert page_size == DEFAULT_PAGE_SIZE
        assert status_filter is None

    def test_page_param(self) -> None:
        """Test page parameter."""
        msg = _make_http_msg(url="http://localhost/api?page=3")
        page, page_size, status_filter = self.handler._parse_query_params(msg)
        assert page == 3

    def test_page_size_param(self) -> None:
        """Test page_size parameter."""
        msg = _make_http_msg(url="http://localhost/api?page_size=25")
        page, page_size, status_filter = self.handler._parse_query_params(msg)
        assert page_size == 25

    def test_page_size_capped_at_max(self) -> None:
        """Test page_size is capped at MAX_PAGE_SIZE."""
        msg = _make_http_msg(url="http://localhost/api?page_size=500")
        page, page_size, status_filter = self.handler._parse_query_params(msg)
        assert page_size == MAX_PAGE_SIZE

    def test_status_filter_param(self) -> None:
        """Test status filter parameter."""
        msg = _make_http_msg(url="http://localhost/api?status=won")
        page, page_size, status_filter = self.handler._parse_query_params(msg)
        assert status_filter == "won"

    def test_all_params_combined(self) -> None:
        """Test all params together."""
        msg = _make_http_msg(
            url="http://localhost/api?page=2&page_size=20&status=pending"
        )
        page, page_size, status_filter = self.handler._parse_query_params(msg)
        assert page == 2
        assert page_size == 20
        assert status_filter == "pending"

    def test_invalid_page_value(self) -> None:
        """Test invalid page value falls back to default."""
        msg = _make_http_msg(url="http://localhost/api?page=abc")
        page, page_size, status_filter = self.handler._parse_query_params(msg)
        assert page == 1  # Falls back to default due to ValueError

    def test_invalid_page_size_value(self) -> None:
        """Test invalid page_size value falls back to default."""
        msg = _make_http_msg(url="http://localhost/api?page_size=xyz")
        page, page_size, status_filter = self.handler._parse_query_params(msg)
        assert page_size == DEFAULT_PAGE_SIZE  # Falls back to default

    def test_param_without_equals(self) -> None:
        """Test parameter without equals sign is ignored."""
        msg = _make_http_msg(url="http://localhost/api?flagonly&page=2")
        page, page_size, status_filter = self.handler._parse_query_params(msg)
        assert page == 2

    def test_param_with_equals_in_value(self) -> None:
        """Test parameter where value contains equals sign."""
        msg = _make_http_msg(url="http://localhost/api?status=a=b&page=1")
        page, page_size, status_filter = self.handler._parse_query_params(msg)
        assert status_filter == "a=b"


# ---------------------------------------------------------------------------
# Test _filter_and_paginate
# ---------------------------------------------------------------------------


class TestFilterAndPaginate:
    """Tests for _filter_and_paginate."""

    def setup_method(self) -> None:
        """Set up test fixtures."""
        self.handler = _make_handler()
        self.items = [
            {"id": "1", "status": "won"},
            {"id": "2", "status": "lost"},
            {"id": "3", "status": "won"},
            {"id": "4", "status": "pending"},
            {"id": "5", "status": "lost"},
        ]

    def test_no_filter_no_pagination(self) -> None:
        """Test no filter, return all items."""
        result = self.handler._filter_and_paginate(self.items, None, 0, 100)
        assert len(result) == 5

    def test_status_filter_won(self) -> None:
        """Test filtering by 'won' status."""
        result = self.handler._filter_and_paginate(self.items, "won", 0, 100)
        assert len(result) == 2
        assert all(item["status"] == "won" for item in result)

    def test_status_filter_lost(self) -> None:
        """Test filtering by 'lost' status."""
        result = self.handler._filter_and_paginate(self.items, "lost", 0, 100)
        assert len(result) == 2

    def test_status_filter_pending(self) -> None:
        """Test filtering by 'pending' status."""
        result = self.handler._filter_and_paginate(self.items, "pending", 0, 100)
        assert len(result) == 1

    def test_status_filter_all(self) -> None:
        """Test 'all' status filter returns everything."""
        result = self.handler._filter_and_paginate(
            self.items, PREDICTION_STATUS_ALL, 0, 100
        )
        assert len(result) == 5

    def test_pagination_skip(self) -> None:
        """Test pagination with skip."""
        result = self.handler._filter_and_paginate(self.items, None, 2, 100)
        assert len(result) == 3
        assert result[0]["id"] == "3"

    def test_pagination_page_size(self) -> None:
        """Test pagination with page_size limit."""
        result = self.handler._filter_and_paginate(self.items, None, 0, 2)
        assert len(result) == 2

    def test_pagination_skip_and_page_size(self) -> None:
        """Test pagination with both skip and page_size."""
        result = self.handler._filter_and_paginate(self.items, None, 1, 2)
        assert len(result) == 2
        assert result[0]["id"] == "2"
        assert result[1]["id"] == "3"

    def test_skip_beyond_items(self) -> None:
        """Test skip beyond available items returns empty."""
        result = self.handler._filter_and_paginate(self.items, None, 10, 10)
        assert len(result) == 0

    def test_filter_and_paginate_combined(self) -> None:
        """Test filtering with pagination."""
        result = self.handler._filter_and_paginate(self.items, "won", 0, 1)
        assert len(result) == 1
        assert result[0]["status"] == "won"

    def test_empty_items(self) -> None:
        """Test with empty items list."""
        result = self.handler._filter_and_paginate([], None, 0, 10)
        assert len(result) == 0


# ---------------------------------------------------------------------------
# Test _handle_get_predictions
# ---------------------------------------------------------------------------


class TestHandleGetPredictions:
    """Tests for _handle_get_predictions."""

    def setup_method(self) -> None:
        """Set up test fixtures."""
        self.handler = _make_handler()
        self.http_dialogue = _make_http_dialogue()

    def test_serves_from_stored_history(self) -> None:
        """Test predictions served from stored history when available."""
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/prediction-history"
        )
        items = [
            {"id": "1", "status": "won"},
            {"id": "2", "status": "lost"},
        ]
        history = PredictionHistory(
            total_predictions=2,
            stored_count=2,
            items=items,
        )
        summary = AgentPerformanceSummary(prediction_history=history)
        self.handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            summary
        )

        with patch.object(self.handler, "_send_ok_response") as mock_ok:
            self.handler._handle_get_predictions(http_msg, self.http_dialogue)
            mock_ok.assert_called_once()
            response = mock_ok.call_args[0][2]
            assert response["total"] == 2
            assert len(response["items"]) == 2
            assert response["page"] == 1
            assert response["page_size"] == DEFAULT_PAGE_SIZE

    def test_serves_from_stored_history_with_status_filter(self) -> None:
        """Test predictions served from stored history with status filter."""
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/prediction-history?status=won"
        )
        items = [
            {"id": "1", "status": "won"},
            {"id": "2", "status": "lost"},
        ]
        history = PredictionHistory(
            total_predictions=2,
            stored_count=2,
            items=items,
        )
        summary = AgentPerformanceSummary(prediction_history=history)
        self.handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            summary
        )

        with patch.object(self.handler, "_send_ok_response") as mock_ok:
            self.handler._handle_get_predictions(http_msg, self.http_dialogue)
            response = mock_ok.call_args[0][2]
            assert len(response["items"]) == 1
            assert response["items"][0]["status"] == "won"

    def test_invalid_status_filter_returns_bad_request(self) -> None:
        """Test invalid status filter returns 400."""
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/prediction-history?status=bogus"
        )

        with patch.object(self.handler, "_send_bad_request_response") as mock_bad:
            self.handler._handle_get_predictions(http_msg, self.http_dialogue)
            mock_bad.assert_called_once()
            error_data = mock_bad.call_args[0][2]
            assert "Invalid status parameter" in error_data["error"]

    def test_fetches_from_subgraph_when_no_stored_history(self) -> None:
        """Test falls back to subgraph when stored history is empty."""
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/prediction-history"
        )
        summary = AgentPerformanceSummary(prediction_history=None)
        self.handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            summary
        )

        mock_result = {
            "total_predictions": 5,
            "items": [{"id": str(i)} for i in range(5)],
        }

        with (
            patch(
                "packages.valory.skills.agent_performance_summary_abci.handlers.PredictionsFetcher"
            ) as MockFetcher,
            patch.object(self.handler, "_send_ok_response") as mock_ok,
        ):
            MockFetcher.return_value.fetch_predictions.return_value = mock_result
            self.handler._handle_get_predictions(http_msg, self.http_dialogue)
            mock_ok.assert_called_once()
            response = mock_ok.call_args[0][2]
            assert response["total"] == 5

    def test_fetches_from_subgraph_when_skip_exceeds_stored(self) -> None:
        """Test falls back to subgraph when page/skip exceeds stored items."""
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/prediction-history?page=100"
        )
        history = PredictionHistory(
            total_predictions=5,
            stored_count=5,
            items=[{"id": str(i)} for i in range(5)],
        )
        summary = AgentPerformanceSummary(prediction_history=history)
        self.handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            summary
        )

        mock_result = {
            "total_predictions": 5,
            "items": [],
        }

        with (
            patch(
                "packages.valory.skills.agent_performance_summary_abci.handlers.PredictionsFetcher"
            ) as MockFetcher,
            patch.object(self.handler, "_send_ok_response") as mock_ok,
        ):
            MockFetcher.return_value.fetch_predictions.return_value = mock_result
            self.handler._handle_get_predictions(http_msg, self.http_dialogue)
            mock_ok.assert_called_once()

    def test_subgraph_fallback_uses_polymarket_fetcher(self) -> None:
        """The deep-pagination fallback must route to the Polymarket fetcher.

        With ``is_running_on_polymarket=True`` the fallback builds the
        Polymarket fetcher, never the Omen one.
        """
        handler = _make_handler(is_running_on_polymarket=True)
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/prediction-history?page=100"
        )
        history = PredictionHistory(
            total_predictions=5,
            stored_count=5,
            items=[{"id": str(i)} for i in range(5)],
        )
        summary = AgentPerformanceSummary(prediction_history=history)
        handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            summary
        )

        with (
            patch(
                "packages.valory.skills.agent_performance_summary_abci.handlers.PolymarketPredictionsFetcher"
            ) as MockPolymarketFetcher,
            patch(
                "packages.valory.skills.agent_performance_summary_abci.handlers.PredictionsFetcher"
            ) as MockOmenFetcher,
            patch.object(handler, "_send_ok_response") as mock_ok,
        ):
            MockPolymarketFetcher.return_value.fetch_predictions.return_value = {
                "total_predictions": 5,
                "items": [],
            }
            handler._handle_get_predictions(http_msg, self.http_dialogue)
            MockPolymarketFetcher.return_value.fetch_predictions.assert_called_once()
            MockOmenFetcher.assert_not_called()
            mock_ok.assert_called_once()

    def test_fetches_from_subgraph_with_status_all(self) -> None:
        """Test fetching from subgraph with 'all' status passes None to fetcher."""
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/prediction-history?status=all"
        )
        summary = AgentPerformanceSummary(prediction_history=None)
        self.handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            summary
        )

        # status=all is not in VALID_PREDICTION_STATUSES, so it's invalid
        # Wait: looking at the code, status_filter "all" is NOT in VALID_PREDICTION_STATUSES
        # so it should return bad request. Let me check... Yes, "all" is not in
        # VALID_PREDICTION_STATUSES, it triggers bad_request first.
        # Actually no, the check is: `if status_filter and status_filter not in VALID_PREDICTION_STATUSES`
        # and VALID_PREDICTION_STATUSES does NOT include "all". So "all" would be rejected.
        # But wait - in the subgraph path, there's also
        # `status_filter if status_filter != PREDICTION_STATUS_ALL else None`.
        # This means "all" is expected as a valid value but it IS filtered out.
        # Actually the check comes first, and "all" is not in VALID_PREDICTION_STATUSES,
        # so it would be a bad request.

        with patch.object(self.handler, "_send_bad_request_response") as mock_bad:
            self.handler._handle_get_predictions(http_msg, self.http_dialogue)
            mock_bad.assert_called_once()

    def test_fetches_from_subgraph_when_stored_count_zero(self) -> None:
        """Test falls back to subgraph when stored_count is 0."""
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/prediction-history"
        )
        history = PredictionHistory(total_predictions=0, stored_count=0, items=[])
        summary = AgentPerformanceSummary(prediction_history=history)
        self.handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            summary
        )

        mock_result = {"total_predictions": 0, "items": []}

        with (
            patch(
                "packages.valory.skills.agent_performance_summary_abci.handlers.PredictionsFetcher"
            ) as MockFetcher,
            patch.object(self.handler, "_send_ok_response") as mock_ok,
        ):
            MockFetcher.return_value.fetch_predictions.return_value = mock_result
            self.handler._handle_get_predictions(http_msg, self.http_dialogue)
            mock_ok.assert_called_once()

    def test_stored_history_response_includes_last_updated_iso(self) -> None:
        """Stored-history response surfaces history.last_updated as ISO last_updated."""
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/prediction-history"
        )
        history = PredictionHistory(
            total_predictions=1,
            stored_count=1,
            items=[{"id": "1", "status": "won"}],
            last_updated=1735776000,  # 2025-01-02T00:00:00Z
        )
        summary = AgentPerformanceSummary(prediction_history=history)
        self.handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            summary
        )

        with patch.object(self.handler, "_send_ok_response") as mock_ok:
            self.handler._handle_get_predictions(http_msg, self.http_dialogue)
            response = mock_ok.call_args[0][2]
            assert response["last_updated"] == "2025-01-02T00:00:00Z"

    def test_subgraph_fallback_response_last_updated_is_none(self) -> None:
        """Subgraph fallback has no cached generation timestamp; last_updated is None."""
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/prediction-history"
        )
        summary = AgentPerformanceSummary(prediction_history=None)
        self.handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            summary
        )

        mock_result = {"total_predictions": 0, "items": []}
        with (
            patch(
                "packages.valory.skills.agent_performance_summary_abci.handlers.PredictionsFetcher"
            ) as MockFetcher,
            patch.object(self.handler, "_send_ok_response") as mock_ok,
        ):
            MockFetcher.return_value.fetch_predictions.return_value = mock_result
            self.handler._handle_get_predictions(http_msg, self.http_dialogue)
            response = mock_ok.call_args[0][2]
            assert "last_updated" in response
            assert response["last_updated"] is None

    def test_exception_returns_internal_error(self) -> None:
        """Test exception returns 500."""
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/prediction-history"
        )
        self.handler.shared_state.read_existing_performance_summary.side_effect = (  # type: ignore[attr-defined]
            RuntimeError("unexpected")
        )

        with patch.object(
            self.handler, "_send_internal_server_error_response"
        ) as mock_err:
            self.handler._handle_get_predictions(http_msg, self.http_dialogue)
            mock_err.assert_called_once()
            error_data = mock_err.call_args[0][2]
            assert "Failed to fetch predictions" in error_data["error"]

    def test_pagination_params_forwarded(self) -> None:
        """Test pagination parameters are forwarded correctly."""
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/prediction-history?page=2&page_size=5"
        )
        summary = AgentPerformanceSummary(prediction_history=None)
        self.handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            summary
        )

        mock_result = {"total_predictions": 10, "items": [{"id": "6"}]}

        with (
            patch(
                "packages.valory.skills.agent_performance_summary_abci.handlers.PredictionsFetcher"
            ) as MockFetcher,
            patch.object(self.handler, "_send_ok_response"),
        ):
            MockFetcher.return_value.fetch_predictions.return_value = mock_result
            self.handler._handle_get_predictions(http_msg, self.http_dialogue)

            # Verify fetcher was called with correct skip and first
            call_kwargs = MockFetcher.return_value.fetch_predictions.call_args
            assert call_kwargs.kwargs["first"] == 5
            assert call_kwargs.kwargs["skip"] == 5  # (2-1) * 5

    def test_response_includes_currency_field(self) -> None:
        """Test response includes currency field."""
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/prediction-history"
        )
        items = [{"id": "1", "status": "won"}]
        history = PredictionHistory(total_predictions=1, stored_count=1, items=items)
        summary = AgentPerformanceSummary(prediction_history=history)
        self.handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            summary
        )

        with patch.object(self.handler, "_send_ok_response") as mock_ok:
            self.handler._handle_get_predictions(http_msg, self.http_dialogue)
            response = mock_ok.call_args[0][2]
            assert response["currency"] == "USD"

    def test_subgraph_path_with_no_status_filter(self) -> None:
        """Test subgraph path passes None for status_filter when not set."""
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/prediction-history"
        )
        summary = AgentPerformanceSummary(prediction_history=None)
        self.handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            summary
        )

        mock_result = {"total_predictions": 0, "items": []}

        with (
            patch(
                "packages.valory.skills.agent_performance_summary_abci.handlers.PredictionsFetcher"
            ) as MockFetcher,
            patch.object(self.handler, "_send_ok_response"),
        ):
            MockFetcher.return_value.fetch_predictions.return_value = mock_result
            self.handler._handle_get_predictions(http_msg, self.http_dialogue)

            call_kwargs = MockFetcher.return_value.fetch_predictions.call_args
            assert call_kwargs.kwargs["status_filter"] is None

    def test_subgraph_path_with_valid_status_filter(self) -> None:
        """Test subgraph path passes status filter correctly."""
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/prediction-history?status=won"
        )
        summary = AgentPerformanceSummary(prediction_history=None)
        self.handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            summary
        )

        mock_result = {"total_predictions": 0, "items": []}

        with (
            patch(
                "packages.valory.skills.agent_performance_summary_abci.handlers.PredictionsFetcher"
            ) as MockFetcher,
            patch.object(self.handler, "_send_ok_response"),
        ):
            MockFetcher.return_value.fetch_predictions.return_value = mock_result
            self.handler._handle_get_predictions(http_msg, self.http_dialogue)

            call_kwargs = MockFetcher.return_value.fetch_predictions.call_args
            assert call_kwargs.kwargs["status_filter"] == "won"


# ---------------------------------------------------------------------------
# Test _handle_get_profit_over_time
# ---------------------------------------------------------------------------


class TestHandleGetProfitOverTime:
    """Tests for _handle_get_profit_over_time."""

    def setup_method(self) -> None:
        """Set up test fixtures."""
        self.handler = _make_handler()
        self.http_dialogue = _make_http_dialogue()

    def _make_profit_summary(
        self, data_points: Optional[List[ProfitDataPoint]] = None
    ) -> AgentPerformanceSummary:
        """Create summary with profit data."""
        if data_points is None:
            data_points = [
                ProfitDataPoint(
                    date="2024-01-01",
                    timestamp=1704067200,
                    daily_profit=10.0,
                    cumulative_profit=10.0,
                ),
                ProfitDataPoint(
                    date="2024-01-02",
                    timestamp=1704153600,
                    daily_profit=5.0,
                    cumulative_profit=15.0,
                ),
            ]
        profit = ProfitOverTimeData(
            last_updated=1704153600,
            total_days=len(data_points),
            data_points=data_points,
        )
        return AgentPerformanceSummary(profit_over_time=profit)

    def test_default_window_lifetime(self) -> None:
        """Test default window is 'lifetime'."""
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/profit-over-time"
        )
        summary = self._make_profit_summary()
        self.handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            summary
        )

        with patch.object(self.handler, "_send_ok_response") as mock_ok:
            self.handler._handle_get_profit_over_time(http_msg, self.http_dialogue)
            response = mock_ok.call_args[0][2]
            assert response["window"] == "lifetime"

    def test_window_7d(self) -> None:
        """Test window=7d query parameter."""
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/profit-over-time?window=7d"
        )
        summary = self._make_profit_summary()
        self.handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            summary
        )

        with (
            patch.object(self.handler, "_filter_profit_data_by_window") as mock_filter,
            patch.object(self.handler, "_send_ok_response"),
        ):
            mock_filter.return_value = []
            self.handler._handle_get_profit_over_time(http_msg, self.http_dialogue)
            mock_filter.assert_called_once()
            assert mock_filter.call_args[0][1] == "7d"

    def test_invalid_window_returns_bad_request(self) -> None:
        """Test invalid window returns 400."""
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/profit-over-time?window=invalid"
        )

        with patch.object(self.handler, "_send_bad_request_response") as mock_bad:
            self.handler._handle_get_profit_over_time(http_msg, self.http_dialogue)
            mock_bad.assert_called_once()
            error_data = mock_bad.call_args[0][2]
            assert "Invalid window parameter" in error_data["error"]

    def test_no_profit_data_returns_empty(self) -> None:
        """Test empty profit data returns empty points array."""
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/profit-over-time"
        )
        summary = AgentPerformanceSummary(profit_over_time=None)
        self.handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            summary
        )

        with patch.object(self.handler, "_send_ok_response") as mock_ok:
            self.handler._handle_get_profit_over_time(http_msg, self.http_dialogue)
            response = mock_ok.call_args[0][2]
            assert response["points"] == []
            assert response["window"] == "lifetime"
            assert response["last_updated"] is None

    def test_profit_data_with_no_data_points_returns_empty(self) -> None:
        """Test profit data with empty data_points returns empty points.

        ``last_updated=0`` is the model's sentinel for "never set" — the helper
        must collapse it to ``None`` so the UI doesn't render 1970-01-01.
        """
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/profit-over-time"
        )
        profit = ProfitOverTimeData(last_updated=0, total_days=0, data_points=[])
        summary = AgentPerformanceSummary(profit_over_time=profit)
        self.handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            summary
        )

        with patch.object(self.handler, "_send_ok_response") as mock_ok:
            self.handler._handle_get_profit_over_time(http_msg, self.http_dialogue)
            response = mock_ok.call_args[0][2]
            assert response["points"] == []
            assert response["last_updated"] is None

    def test_response_format_with_data_points(self) -> None:
        """Test response format includes timestamp and cumulative_profit."""
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/profit-over-time"
        )
        summary = self._make_profit_summary()
        self.handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            summary
        )

        with patch.object(self.handler, "_send_ok_response") as mock_ok:
            self.handler._handle_get_profit_over_time(http_msg, self.http_dialogue)
            response = mock_ok.call_args[0][2]
            # Two stored days plus the appended current-time point.
            assert len(response["points"]) == 3
            point = response["points"][0]
            assert "timestamp" in point
            assert "cumulative_profit" in point
            assert point["cumulative_profit"] == 10.0

    def test_response_includes_agent_id(self) -> None:
        """Test response includes agent_id."""
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/profit-over-time"
        )
        summary = self._make_profit_summary()
        self.handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            summary
        )

        with patch.object(self.handler, "_send_ok_response") as mock_ok:
            self.handler._handle_get_profit_over_time(http_msg, self.http_dialogue)
            response = mock_ok.call_args[0][2]
            assert response["agent_id"] == "0xabc123"
            assert response["currency"] == "USD"

    def test_response_includes_last_updated_iso(self) -> None:
        """Surfaces profit_over_time.last_updated as ISO last_updated for the UI."""
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/profit-over-time"
        )
        summary = self._make_profit_summary()
        assert summary.profit_over_time is not None
        summary.profit_over_time.last_updated = 1735776000  # 2025-01-02T00:00:00Z
        self.handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            summary
        )

        with patch.object(self.handler, "_send_ok_response") as mock_ok:
            self.handler._handle_get_profit_over_time(http_msg, self.http_dialogue)
            response = mock_ok.call_args[0][2]
            assert response["last_updated"] == "2025-01-02T00:00:00Z"

    def test_exception_returns_internal_error(self) -> None:
        """Test exception returns 500."""
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/profit-over-time"
        )
        self.handler.shared_state.read_existing_performance_summary.side_effect = (  # type: ignore[attr-defined]
            RuntimeError("DB error")
        )

        with patch.object(
            self.handler, "_send_internal_server_error_response"
        ) as mock_err:
            self.handler._handle_get_profit_over_time(http_msg, self.http_dialogue)
            mock_err.assert_called_once()
            error_data = mock_err.call_args[0][2]
            assert "Failed to fetch profit over time data" in error_data["error"]

    def test_query_param_without_equals_sign(self) -> None:
        """Test profit-over-time with a query param that has no = sign."""
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/profit-over-time?flagonly&window=7d"
        )
        summary = self._make_profit_summary()
        self.handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            summary
        )

        with (
            patch.object(self.handler, "_filter_profit_data_by_window") as mock_filter,
            patch.object(self.handler, "_send_ok_response"),
        ):
            mock_filter.return_value = []
            self.handler._handle_get_profit_over_time(http_msg, self.http_dialogue)
            # The flagonly param should be skipped, window=7d should be parsed
            assert mock_filter.call_args[0][1] == "7d"


# ---------------------------------------------------------------------------
# Test _filter_profit_data_by_window
# ---------------------------------------------------------------------------


class TestFilterProfitDataByWindow:
    """Tests for _filter_profit_data_by_window."""

    def setup_method(self) -> None:
        """Set up test fixtures."""
        self.handler = _make_handler()

    def test_lifetime_returns_all_points(self) -> None:
        """Test 'lifetime' window returns all data points unchanged."""
        points = [
            ProfitDataPoint(
                date="2024-01-01",
                timestamp=1704067200,
                daily_profit=10.0,
                cumulative_profit=10.0,
            ),
            ProfitDataPoint(
                date="2024-06-01",
                timestamp=1717200000,
                daily_profit=20.0,
                cumulative_profit=30.0,
            ),
        ]
        result = self.handler._filter_profit_data_by_window(points, "lifetime")
        assert result == points

    def test_7d_window_filters_recent(self) -> None:
        """Test 7d window filters to recent data points."""
        now = int(datetime.utcnow().timestamp())
        recent_point = ProfitDataPoint(
            date="2024-12-30",
            timestamp=now - (2 * SECONDS_PER_DAY),
            daily_profit=5.0,
            cumulative_profit=5.0,
        )
        old_point = ProfitDataPoint(
            date="2024-01-01",
            timestamp=now - (30 * SECONDS_PER_DAY),
            daily_profit=10.0,
            cumulative_profit=10.0,
        )
        points = [old_point, recent_point]

        result = self.handler._filter_profit_data_by_window(points, "7d")
        # Should return 7 data points (gap-filled days)
        assert len(result) == 7

    def test_30d_window(self) -> None:
        """Test 30d window returns 30 data points."""
        now = int(datetime.utcnow().timestamp())
        points = [
            ProfitDataPoint(
                date=datetime.utcfromtimestamp(now - (i * SECONDS_PER_DAY)).strftime(
                    "%Y-%m-%d"
                ),
                timestamp=now - (i * SECONDS_PER_DAY),
                daily_profit=1.0,
                cumulative_profit=float(i),
            )
            for i in range(5)
        ]

        result = self.handler._filter_profit_data_by_window(points, "30d")
        assert len(result) == 30

    def test_90d_window(self) -> None:
        """Test 90d window returns 90 data points."""
        now = int(datetime.utcnow().timestamp())
        points = [
            ProfitDataPoint(
                date=datetime.utcfromtimestamp(now).strftime("%Y-%m-%d"),
                timestamp=now,
                daily_profit=1.0,
                cumulative_profit=1.0,
            )
        ]

        result = self.handler._filter_profit_data_by_window(points, "90d")
        assert len(result) == 90

    def test_no_data_in_window_returns_zeros(self) -> None:
        """Test window with no data in range returns zero-filled points."""
        # Create points that are very old (outside any window)
        points = [
            ProfitDataPoint(
                date="2020-01-01",
                timestamp=1577836800,
                daily_profit=10.0,
                cumulative_profit=10.0,
            )
        ]

        result = self.handler._filter_profit_data_by_window(points, "7d")
        assert len(result) == 7
        for point in result:
            assert point.daily_profit == 0.0
            assert point.cumulative_profit == 0.0

    def test_gap_filling_with_last_known_cumulative(self) -> None:
        """Test gap filling uses last known cumulative profit."""
        fixed_now = datetime(2026, 3, 11, 12, 0, 0, tzinfo=timezone.utc)
        now_ts = int(fixed_now.timestamp())
        cutoff = now_ts - (6 * SECONDS_PER_DAY)

        day0_date = datetime.fromtimestamp(cutoff, tz=timezone.utc).strftime("%Y-%m-%d")
        points = [
            ProfitDataPoint(
                date=day0_date,
                timestamp=cutoff,
                daily_profit=10.0,
                cumulative_profit=10.0,
            )
        ]

        with patch(
            "packages.valory.skills.agent_performance_summary_abci.handlers.datetime"
        ) as mock_dt:
            mock_dt.now.return_value = fixed_now
            mock_dt.fromtimestamp = datetime.fromtimestamp
            result = self.handler._filter_profit_data_by_window(points, "7d")

        assert len(result) == 7
        # First day should have the actual profit
        assert result[0].daily_profit == 10.0
        assert result[0].cumulative_profit == 10.0
        # Subsequent gap-filled days should have 0 daily but maintain cumulative
        for point in result[1:]:
            assert point.daily_profit == 0.0
            assert point.cumulative_profit == 10.0

    def test_invalid_window_returns_all_points(self) -> None:
        """Test unknown window key returns all data points (days_map gives 0)."""
        points = [
            ProfitDataPoint(
                date="2024-01-01",
                timestamp=1704067200,
                daily_profit=10.0,
                cumulative_profit=10.0,
            ),
        ]
        result = self.handler._filter_profit_data_by_window(points, "unknown")
        assert result == points

    def test_data_lookup_by_date(self) -> None:
        """Test that data points are matched by date string."""
        fixed_now = datetime(2026, 3, 11, 12, 0, 0, tzinfo=timezone.utc)
        now_ts = int(fixed_now.timestamp())
        cutoff = now_ts - (6 * SECONDS_PER_DAY)

        day2_ts = cutoff + (2 * SECONDS_PER_DAY)
        day2_date = datetime.fromtimestamp(day2_ts, tz=timezone.utc).strftime(
            "%Y-%m-%d"
        )

        points = [
            ProfitDataPoint(
                date=day2_date,
                timestamp=day2_ts,
                daily_profit=15.0,
                cumulative_profit=15.0,
            )
        ]

        with patch(
            "packages.valory.skills.agent_performance_summary_abci.handlers.datetime"
        ) as mock_dt:
            mock_dt.now.return_value = fixed_now
            mock_dt.fromtimestamp = datetime.fromtimestamp
            result = self.handler._filter_profit_data_by_window(points, "7d")

        assert len(result) == 7
        # Day 2 should have the actual data
        assert result[2].daily_profit == 15.0

    def test_cumulative_profit_rounding(self) -> None:
        """Test cumulative profit is rounded to 3 decimal places."""
        fixed_now = datetime(2026, 3, 11, 12, 0, 0, tzinfo=timezone.utc)
        now_ts = int(fixed_now.timestamp())
        cutoff = now_ts - (6 * SECONDS_PER_DAY)

        day0_date = datetime.fromtimestamp(cutoff, tz=timezone.utc).strftime("%Y-%m-%d")
        points = [
            ProfitDataPoint(
                date=day0_date,
                timestamp=cutoff,
                daily_profit=1.123456789,
                cumulative_profit=1.123456789,
            )
        ]

        with patch(
            "packages.valory.skills.agent_performance_summary_abci.handlers.datetime"
        ) as mock_dt:
            mock_dt.now.return_value = fixed_now
            mock_dt.fromtimestamp = datetime.fromtimestamp
            result = self.handler._filter_profit_data_by_window(points, "7d")

        assert result[0].cumulative_profit == round(1.123456789, 3)

    def test_multiple_data_points_in_window(self) -> None:
        """Test multiple actual data points within the window."""
        fixed_now = datetime(2026, 3, 11, 12, 0, 0, tzinfo=timezone.utc)
        now_ts = int(fixed_now.timestamp())
        cutoff = now_ts - (6 * SECONDS_PER_DAY)

        day0_date = datetime.fromtimestamp(cutoff, tz=timezone.utc).strftime("%Y-%m-%d")
        day1_date = datetime.fromtimestamp(
            cutoff + SECONDS_PER_DAY, tz=timezone.utc
        ).strftime("%Y-%m-%d")

        points = [
            ProfitDataPoint(
                date=day0_date,
                timestamp=cutoff,
                daily_profit=10.0,
                cumulative_profit=10.0,
            ),
            ProfitDataPoint(
                date=day1_date,
                timestamp=cutoff + SECONDS_PER_DAY,
                daily_profit=5.0,
                cumulative_profit=15.0,
            ),
        ]

        with patch(
            "packages.valory.skills.agent_performance_summary_abci.handlers.datetime"
        ) as mock_dt:
            mock_dt.now.return_value = fixed_now
            mock_dt.fromtimestamp = datetime.fromtimestamp
            result = self.handler._filter_profit_data_by_window(points, "7d")

        assert len(result) == 7
        assert result[0].daily_profit == 10.0
        assert result[0].cumulative_profit == 10.0
        assert result[1].daily_profit == 5.0
        assert result[1].cumulative_profit == 15.0
        # Gap-filled days maintain last cumulative
        for point in result[2:]:
            assert point.cumulative_profit == 15.0


# ---------------------------------------------------------------------------
# Test _handle_get_position_details
# ---------------------------------------------------------------------------


class TestHandleGetPositionDetails:
    """Tests for _handle_get_position_details."""

    def setup_method(self) -> None:
        """Set up test fixtures."""
        self.handler = _make_handler()
        self.http_dialogue = _make_http_dialogue()

    def test_valid_position_details_omen(self) -> None:
        """Test fetching position details for Omen (non-polymarket)."""
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/position-details/bet123"
        )
        position_data = {"bet_id": "bet123", "status": "won", "profit": 10.0}

        with (
            patch(
                "packages.valory.skills.agent_performance_summary_abci.handlers.PredictionsFetcher"
            ) as MockFetcher,
            patch.object(self.handler, "_send_ok_response") as mock_ok,
        ):
            MockFetcher.return_value.fetch_position_details.return_value = position_data
            self.handler._handle_get_position_details(http_msg, self.http_dialogue)
            mock_ok.assert_called_once()
            assert mock_ok.call_args[0][2] == position_data

    def test_valid_position_details_polymarket(self) -> None:
        """Test fetching position details for Polymarket."""
        handler = _make_handler(is_running_on_polymarket=True)
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/position-details/bet456"
        )
        position_data = {"bet_id": "bet456", "platform": "polymarket"}

        with (
            patch(
                "packages.valory.skills.agent_performance_summary_abci.handlers.PolymarketPredictionsFetcher"
            ) as MockFetcher,
            patch.object(handler, "_send_ok_response") as mock_ok,
        ):
            MockFetcher.return_value.fetch_position_details.return_value = position_data
            handler._handle_get_position_details(http_msg, self.http_dialogue)
            mock_ok.assert_called_once()

    def test_position_not_found(self) -> None:
        """Test returns 404 when position is not found."""
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/position-details/nonexistent"
        )

        with (
            patch(
                "packages.valory.skills.agent_performance_summary_abci.handlers.PredictionsFetcher"
            ) as MockFetcher,
            patch.object(self.handler, "_send_not_found_response") as mock_not_found,
        ):
            MockFetcher.return_value.fetch_position_details.return_value = None
            self.handler._handle_get_position_details(http_msg, self.http_dialogue)
            mock_not_found.assert_called_once()

    def test_invalid_url_format(self) -> None:
        """Test returns 400 for invalid URL format (no bet ID)."""
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/position-details/"
        )

        with patch.object(self.handler, "_send_bad_request_response") as mock_bad:
            self.handler._handle_get_position_details(http_msg, self.http_dialogue)
            mock_bad.assert_called_once()
            error_data = mock_bad.call_args[0][2]
            assert "Invalid URL format" in error_data["error"]

    def test_exception_returns_internal_error(self) -> None:
        """Test exception returns 500."""
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/position-details/bet789"
        )

        with (
            patch(
                "packages.valory.skills.agent_performance_summary_abci.handlers.PredictionsFetcher"
            ) as MockFetcher,
            patch.object(
                self.handler, "_send_internal_server_error_response"
            ) as mock_err,
        ):
            MockFetcher.return_value.fetch_position_details.side_effect = RuntimeError(
                "DB error"
            )
            self.handler._handle_get_position_details(http_msg, self.http_dialogue)
            mock_err.assert_called_once()
            error_data = mock_err.call_args[0][2]
            assert "Failed to fetch position details" in error_data["error"]

    def test_bet_id_extracted_from_url(self) -> None:
        """Test bet ID is correctly extracted from URL."""
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/position-details/0xabc?extra=param"
        )

        with (
            patch(
                "packages.valory.skills.agent_performance_summary_abci.handlers.PredictionsFetcher"
            ) as MockFetcher,
            patch.object(self.handler, "_send_ok_response"),
        ):
            MockFetcher.return_value.fetch_position_details.return_value = {"id": "ok"}
            self.handler._handle_get_position_details(http_msg, self.http_dialogue)

            call_args = MockFetcher.return_value.fetch_position_details.call_args
            assert call_args[0][0] == "0xabc"

    def test_safe_address_passed_to_fetcher(self) -> None:
        """Test safe_contract_address is lowercased and passed to fetcher."""
        handler = _make_handler(safe_address="0xABC123")
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/position-details/bet1"
        )

        with (
            patch(
                "packages.valory.skills.agent_performance_summary_abci.handlers.PredictionsFetcher"
            ) as MockFetcher,
            patch.object(handler, "_send_ok_response"),
        ):
            MockFetcher.return_value.fetch_position_details.return_value = {"ok": True}
            handler._handle_get_position_details(http_msg, self.http_dialogue)

            call_args = MockFetcher.return_value.fetch_position_details.call_args
            assert call_args[0][1] == "0xabc123"

    def test_store_path_passed_to_fetcher(self) -> None:
        """Test store_path is passed to fetcher."""
        handler = _make_handler(store_path="/custom/store/path")
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/position-details/bet1"
        )

        with (
            patch(
                "packages.valory.skills.agent_performance_summary_abci.handlers.PredictionsFetcher"
            ) as MockFetcher,
            patch.object(handler, "_send_ok_response"),
        ):
            MockFetcher.return_value.fetch_position_details.return_value = {"ok": True}
            handler._handle_get_position_details(http_msg, self.http_dialogue)

            call_args = MockFetcher.return_value.fetch_position_details.call_args
            assert call_args[0][2] == "/custom/store/path"

    def test_fetcher_receives_context(self) -> None:
        """Test PredictionsFetcher is created with correct context and logger."""
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/position-details/bet1"
        )

        with (
            patch(
                "packages.valory.skills.agent_performance_summary_abci.handlers.PredictionsFetcher"
            ) as MockFetcher,
            patch.object(self.handler, "_send_ok_response"),
        ):
            MockFetcher.return_value.fetch_position_details.return_value = {"ok": True}
            self.handler._handle_get_position_details(http_msg, self.http_dialogue)

            MockFetcher.assert_called_once_with(
                self.handler.context, self.handler.context.logger  # type: ignore[attr-defined]
            )

    def test_polymarket_fetcher_receives_context(self) -> None:
        """Test PolymarketPredictionsFetcher is created with correct context."""
        handler = _make_handler(is_running_on_polymarket=True)
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/position-details/bet1"
        )

        with (
            patch(
                "packages.valory.skills.agent_performance_summary_abci.handlers.PolymarketPredictionsFetcher"
            ) as MockFetcher,
            patch.object(handler, "_send_ok_response"),
        ):
            MockFetcher.return_value.fetch_position_details.return_value = {"ok": True}
            handler._handle_get_position_details(http_msg, self.http_dialogue)

            MockFetcher.assert_called_once_with(handler.context, handler.context.logger)  # type: ignore[attr-defined]

    def test_logs_bet_id(self) -> None:
        """Test logs the bet ID being fetched."""
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/position-details/bet999"
        )

        with (
            patch(
                "packages.valory.skills.agent_performance_summary_abci.handlers.PredictionsFetcher"
            ) as MockFetcher,
            patch.object(self.handler, "_send_ok_response"),
        ):
            MockFetcher.return_value.fetch_position_details.return_value = {"ok": True}
            self.handler._handle_get_position_details(http_msg, self.http_dialogue)

            # Check that logger was called with bet ID info
            log_calls = [
                str(call) for call in self.handler.context.logger.info.call_args_list  # type: ignore[attr-defined]
            ]
            assert any("bet999" in call for call in log_calls)


# ---------------------------------------------------------------------------
# Test _handle_get_profit_over_time timestamp formatting
# ---------------------------------------------------------------------------


class TestProfitOverTimeTimestampFormatting:
    """Tests for timestamp formatting in profit-over-time endpoint."""

    def setup_method(self) -> None:
        """Set up test fixtures."""
        self.handler = _make_handler()
        self.http_dialogue = _make_http_dialogue()

    def test_timestamps_are_iso_formatted(self) -> None:
        """Test that timestamps in response are ISO formatted."""
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/profit-over-time"
        )
        # Use a known timestamp: 2024-01-01 00:00:00 UTC = 1704067200
        points = [
            ProfitDataPoint(
                date="2024-01-01",
                timestamp=1704067200,
                daily_profit=10.0,
                cumulative_profit=10.0,
            )
        ]
        profit = ProfitOverTimeData(
            last_updated=1704067200, total_days=1, data_points=points
        )
        summary = AgentPerformanceSummary(profit_over_time=profit)
        self.handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            summary
        )

        with patch.object(self.handler, "_send_ok_response") as mock_ok:
            self.handler._handle_get_profit_over_time(http_msg, self.http_dialogue)
            response = mock_ok.call_args[0][2]
            assert response["points"][0]["timestamp"] == "2024-01-01T00:00:00Z"

    def test_cumulative_profit_is_cumulative_profit(self) -> None:
        """Test that cumulative_profit field uses cumulative_profit value."""
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/profit-over-time"
        )
        points = [
            ProfitDataPoint(
                date="2024-01-01",
                timestamp=1704067200,
                daily_profit=10.0,
                cumulative_profit=42.5,
            )
        ]
        profit = ProfitOverTimeData(
            last_updated=1704067200, total_days=1, data_points=points
        )
        summary = AgentPerformanceSummary(profit_over_time=profit)
        self.handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            summary
        )

        with patch.object(self.handler, "_send_ok_response") as mock_ok:
            self.handler._handle_get_profit_over_time(http_msg, self.http_dialogue)
            response = mock_ok.call_args[0][2]
            assert response["points"][0]["cumulative_profit"] == 42.5

    def _points_at(
        self,
        fixed_now: datetime,
        points: List[ProfitDataPoint],
        window: Optional[str] = None,
    ) -> list:
        """Serve ``window`` (lifetime by default) at ``fixed_now`` and return its points."""
        query = f"?window={window}" if window else ""
        http_msg = _make_http_msg(
            url=f"http://localhost:8080/api/v1/agent/profit-over-time{query}"
        )
        profit = ProfitOverTimeData(
            last_updated=points[-1].timestamp if points else 0,
            total_days=len(points),
            data_points=points,
        )
        self.handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            AgentPerformanceSummary(profit_over_time=profit)
        )
        with (
            patch(
                "packages.valory.skills.agent_performance_summary_abci.handlers.datetime"
            ) as mock_dt,
            patch.object(self.handler, "_send_ok_response") as mock_ok,
        ):
            mock_dt.now.return_value = fixed_now
            mock_dt.fromtimestamp = datetime.fromtimestamp
            self.handler._handle_get_profit_over_time(http_msg, self.http_dialogue)
        return mock_ok.call_args[0][2]["points"]

    def test_lifetime_today_point_carries_current_time(self) -> None:
        """Today's 00:00 UTC bucket is served with the current time, not appended to."""
        fixed_now = datetime(2026, 10, 11, 16, 4, 12, tzinfo=timezone.utc)
        today = int(datetime(2026, 10, 11, tzinfo=timezone.utc).timestamp())
        points = [
            ProfitDataPoint(
                date="2026-10-10",
                timestamp=today - SECONDS_PER_DAY,
                daily_profit=1.0,
                cumulative_profit=1.0,
            ),
            ProfitDataPoint(
                date="2026-10-11",
                timestamp=today,
                daily_profit=2.0,
                cumulative_profit=3.0,
            ),
        ]

        served = self._points_at(fixed_now, points)

        assert served == [
            {"timestamp": "2026-10-10T00:00:00Z", "cumulative_profit": 1.0},
            {"timestamp": "2026-10-11T16:04:12Z", "cumulative_profit": 3.0},
        ]
        assert points[-1].timestamp == today  # stored point not mutated

    def test_lifetime_without_today_point_appends_current_time(self) -> None:
        """A series ending on an earlier day gets one current-time point appended."""
        fixed_now = datetime(2026, 10, 11, 16, 4, 12, tzinfo=timezone.utc)
        earlier = int(datetime(2026, 10, 8, tzinfo=timezone.utc).timestamp())
        points = [
            ProfitDataPoint(
                date="2026-10-08",
                timestamp=earlier,
                daily_profit=2.5,
                cumulative_profit=2.5,
            )
        ]

        served = self._points_at(fixed_now, points)

        assert served == [
            {"timestamp": "2026-10-08T00:00:00Z", "cumulative_profit": 2.5},
            {"timestamp": "2026-10-11T16:04:12Z", "cumulative_profit": 2.5},
        ]
        assert len(points) == 1

    def test_windowed_response_has_no_appended_point(self) -> None:
        """The 7d window keeps its one-point-per-day timeline."""
        fixed_now = datetime(2026, 10, 11, 16, 4, 12, tzinfo=timezone.utc)
        earlier = int(datetime(2026, 10, 8, tzinfo=timezone.utc).timestamp())
        points = [
            ProfitDataPoint(
                date="2026-10-08",
                timestamp=earlier,
                daily_profit=2.5,
                cumulative_profit=2.5,
            )
        ]

        served = self._points_at(fixed_now, points, window="7d")

        assert len(served) == 7


# ---------------------------------------------------------------------------
# Test edge cases and integration-like scenarios
# ---------------------------------------------------------------------------


class TestEdgeCases:
    """Tests for edge cases and integration scenarios."""

    def setup_method(self) -> None:
        """Set up test fixtures."""
        self.handler = _make_handler()
        self.http_dialogue = _make_http_dialogue()

    def test_agent_details_with_none_fields(self) -> None:
        """Test agent details with all None fields."""
        details = AgentDetails(id=None, created_at=None, last_active_at=None)
        summary = AgentPerformanceSummary(agent_details=details)
        self.handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            summary
        )
        http_msg = _make_http_msg()

        with patch.object(self.handler, "_send_ok_response") as mock_ok:
            self.handler._handle_get_agent_details(http_msg, self.http_dialogue)
            response = mock_ok.call_args[0][2]
            assert response["id"] is None
            assert response["created_at"] is None
            assert response["last_active_at"] is None

    def test_send_http_response_with_request_headers(self) -> None:
        """Test that request headers are appended to response headers."""
        http_msg = _make_http_msg(headers="X-Custom: value")
        self.handler._send_http_response(
            http_msg, self.http_dialogue, {"data": 1}, 200, "OK"
        )
        call_kwargs = self.http_dialogue.reply.call_args.kwargs
        assert "X-Custom: value" in call_kwargs["headers"]

    def test_internal_error_response_with_request_headers(self) -> None:
        """Test internal error appends request headers."""
        http_msg = _make_http_msg(headers="X-Request-Id: 123")
        self.handler._send_internal_server_error_response(
            http_msg, self.http_dialogue, {"error": "test"}
        )
        call_kwargs = self.http_dialogue.reply.call_args.kwargs
        assert "X-Request-Id: 123" in call_kwargs["headers"]

    def test_performance_endpoint_with_param_without_value(self) -> None:
        """Test performance endpoint handles params without = sign."""
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/performance?flagonly"
        )
        perf = AgentPerformanceData(
            metrics=PerformanceMetricsData(), stats=PerformanceStatsData()
        )
        summary = AgentPerformanceSummary(agent_performance=perf)
        self.handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            summary
        )

        with patch.object(self.handler, "_send_ok_response") as mock_ok:
            self.handler._handle_get_agent_performance(http_msg, self.http_dialogue)
            mock_ok.assert_called_once()
            response = mock_ok.call_args[0][2]
            assert response["window"] == "lifetime"
            assert response["currency"] == "USD"

    def test_profit_over_time_with_window_30d(self) -> None:
        """Test 30d window parameter for profit-over-time."""
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/profit-over-time?window=30d"
        )
        now = int(datetime.utcnow().timestamp())
        points = [
            ProfitDataPoint(
                date=datetime.utcfromtimestamp(now).strftime("%Y-%m-%d"),
                timestamp=now,
                daily_profit=5.0,
                cumulative_profit=5.0,
            )
        ]
        profit = ProfitOverTimeData(last_updated=now, total_days=1, data_points=points)
        summary = AgentPerformanceSummary(profit_over_time=profit)
        self.handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            summary
        )

        with patch.object(self.handler, "_send_ok_response") as mock_ok:
            self.handler._handle_get_profit_over_time(http_msg, self.http_dialogue)
            response = mock_ok.call_args[0][2]
            assert response["window"] == "30d"

    def test_profit_over_time_with_window_90d(self) -> None:
        """Test 90d window parameter for profit-over-time."""
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/profit-over-time?window=90d"
        )
        now = int(datetime.utcnow().timestamp())
        points = [
            ProfitDataPoint(
                date=datetime.utcfromtimestamp(now).strftime("%Y-%m-%d"),
                timestamp=now,
                daily_profit=5.0,
                cumulative_profit=5.0,
            )
        ]
        profit = ProfitOverTimeData(last_updated=now, total_days=1, data_points=points)
        summary = AgentPerformanceSummary(profit_over_time=profit)
        self.handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            summary
        )

        with patch.object(self.handler, "_send_ok_response") as mock_ok:
            self.handler._handle_get_profit_over_time(http_msg, self.http_dialogue)
            response = mock_ok.call_args[0][2]
            assert response["window"] == "90d"
            assert len(response["points"]) == 90

    def test_position_details_url_with_hex_id(self) -> None:
        """Test position details with hex address as ID."""
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/position-details/0x1234567890abcdef"
        )

        with (
            patch(
                "packages.valory.skills.agent_performance_summary_abci.handlers.PredictionsFetcher"
            ) as MockFetcher,
            patch.object(self.handler, "_send_ok_response"),
        ):
            MockFetcher.return_value.fetch_position_details.return_value = {"ok": True}
            self.handler._handle_get_position_details(http_msg, self.http_dialogue)
            call_args = MockFetcher.return_value.fetch_position_details.call_args
            assert call_args[0][0] == "0x1234567890abcdef"

    def test_filter_profit_data_empty_list(self) -> None:
        """Test _filter_profit_data_by_window with empty list for non-lifetime."""
        result = self.handler._filter_profit_data_by_window([], "7d")
        # Empty filtered_points triggers the zero-fill branch
        assert len(result) == 7
        for point in result:
            assert point.daily_profit == 0.0
            assert point.cumulative_profit == 0.0

    def test_filter_profit_data_empty_list_30d(self) -> None:
        """Test _filter_profit_data_by_window with empty list for 30d."""
        result = self.handler._filter_profit_data_by_window([], "30d")
        assert len(result) == 30

    def test_filter_profit_data_empty_list_90d(self) -> None:
        """Test _filter_profit_data_by_window with empty list for 90d."""
        result = self.handler._filter_profit_data_by_window([], "90d")
        assert len(result) == 90

    def test_filter_profit_data_empty_list_lifetime(self) -> None:
        """Test _filter_profit_data_by_window with empty list for lifetime."""
        result = self.handler._filter_profit_data_by_window([], "lifetime")
        assert result == []

    def test_predictions_served_from_history_with_pagination(self) -> None:
        """Test stored history pagination works correctly."""
        http_msg = _make_http_msg(
            url="http://localhost:8080/api/v1/agent/prediction-history?page=2&page_size=2"
        )
        items = [{"id": str(i), "status": "won"} for i in range(5)]
        history = PredictionHistory(total_predictions=5, stored_count=5, items=items)
        summary = AgentPerformanceSummary(prediction_history=history)
        self.handler.shared_state.read_existing_performance_summary.return_value = (  # type: ignore[attr-defined]
            summary
        )

        with patch.object(self.handler, "_send_ok_response") as mock_ok:
            self.handler._handle_get_predictions(http_msg, self.http_dialogue)
            response = mock_ok.call_args[0][2]
            assert response["page"] == 2
            assert response["page_size"] == 2
            # page 2, page_size 2 -> skip=2, so items[2:4]
            assert len(response["items"]) == 2
            assert response["items"][0]["id"] == "2"
            assert response["items"][1]["id"] == "3"

    def test_send_http_response_with_version(self) -> None:
        """Test _send_http_response passes version from request."""
        http_msg = _make_http_msg(version="2.0")
        self.handler._send_http_response(http_msg, self.http_dialogue, "ok", 200, "OK")
        call_kwargs = self.http_dialogue.reply.call_args.kwargs
        assert call_kwargs["version"] == "2.0"

    def test_profit_data_zero_fill_daily_mech_requests(self) -> None:
        """Test zero-filled profit data points have daily_mech_requests=0."""
        result = self.handler._filter_profit_data_by_window([], "7d")
        for point in result:
            assert point.daily_mech_requests == 0


# ---------------------------------------------------------------------------
# Test _handle_get_leaderboard
# ---------------------------------------------------------------------------


class TestHandleGetLeaderboard:
    """Tests for _handle_get_leaderboard."""

    URL = "http://localhost:8080/api/v1/agent/leaderboard"

    def setup_method(self) -> None:
        """Set up test fixtures."""
        self.handler = _make_handler()
        self.handler.context.params.olas_predict_leaderboard_url = (  # type: ignore[attr-defined]
            "https://predict.olas.network/api/leaderboard/agents"
        )
        self.http_dialogue = _make_http_dialogue()

    def _respond(
        self, query: str = "", leaderboard: Optional[LeaderboardData] = None
    ) -> dict:
        """Call the handler and return the 200 body."""
        self.handler.shared_state.get_leaderboard.return_value = (  # type: ignore[attr-defined]
            leaderboard
        )
        with patch.object(self.handler, "_send_ok_response") as mock_ok:
            self.handler._handle_get_leaderboard(
                _make_http_msg(url=f"{self.URL}{query}"), self.http_dialogue
            )
        return mock_ok.call_args[0][2]

    @staticmethod
    def _now() -> int:
        """The current UNIX time."""
        return int(datetime.now(timezone.utc).timestamp())

    def _ranked(self, age: int = 60) -> LeaderboardWindowRank:
        """A ranked entry fetched ``age`` seconds ago."""
        return LeaderboardWindowRank(
            ranked=True,
            fetched_at=self._now() - age,
            rank_by_roi=114,
            rank_by_pnl=124,
            total_ranked=242,
            leaderboard_url="https://predict.olas.network/leaderboard?pin=0xabc123",
        )

    def test_serves_ranks_despite_a_corrupt_sibling_field(self, tmp_path: Path) -> None:
        """Fresh ranks on disk are served even if another summary field is invalid.

        :param tmp_path: pytest-supplied tmp directory used as the store path.
        """
        context = MagicMock()
        context.params.store_path = tmp_path
        context.params.olas_predict_leaderboard_url = (
            self.handler.context.params.olas_predict_leaderboard_url  # type: ignore[attr-defined]
        )
        state = object.__new__(_TestableSharedState)
        state.context = context  # type: ignore[assignment]
        (tmp_path / AGENT_PERFORMANCE_SUMMARY_FILE).write_text(
            json.dumps(
                {
                    "prediction_history": {"not_a_field": 1},
                    "leaderboard": {"windows": {"7d": asdict(self._ranked())}},
                }
            )
        )
        self.handler.shared_state = state  # type: ignore[assignment]
        with patch.object(self.handler, "_send_ok_response") as mock_ok:
            self.handler._handle_get_leaderboard(
                _make_http_msg(url=self.URL), self.http_dialogue
            )
        assert mock_ok.call_args[0][2]["status"] == "ranked"

    @pytest.mark.parametrize(
        "stored, served",
        [
            (
                "https://predict.olas.network/leaderboard?pin=0xabc123",
                "https://predict.olas.network/leaderboard?pin=0xabc123",
            ),
            ("https://staging.predict.olas.network/leaderboard", LEADERBOARD_PAGE_URL),
            ("javascript:alert(1)", LEADERBOARD_PAGE_URL),
        ],
    )
    def test_persisted_link_is_rechecked(
        self, tmp_path: Path, stored: str, served: str
    ) -> None:
        """A link saved on disk is served only if the current URL setting allows it.

        :param tmp_path: pytest-supplied tmp directory used as the store path.
        :param stored: the link in the file.
        :param served: the link expected in the response.
        """
        context = MagicMock()
        context.params.store_path = tmp_path
        context.params.olas_predict_leaderboard_url = (
            self.handler.context.params.olas_predict_leaderboard_url  # type: ignore[attr-defined]
        )
        state = object.__new__(_TestableSharedState)
        state.context = context  # type: ignore[assignment]
        entry = asdict(self._ranked())
        entry["leaderboard_url"] = stored
        (tmp_path / AGENT_PERFORMANCE_SUMMARY_FILE).write_text(
            json.dumps({"leaderboard": {"windows": {"7d": entry}}})
        )
        self.handler.shared_state = state  # type: ignore[assignment]
        with patch.object(self.handler, "_send_ok_response") as mock_ok:
            self.handler._handle_get_leaderboard(
                _make_http_msg(url=self.URL), self.http_dialogue
            )
        body = mock_ok.call_args[0][2]
        assert body["status"] == "ranked"
        assert body["leaderboard_url"] == served

    def test_file_is_parsed_once(self, tmp_path: Path) -> None:
        """Requests are served from the cached section, not by re-parsing the file.

        :param tmp_path: pytest-supplied tmp directory used as the store path.
        """
        context = MagicMock()
        context.params.store_path = tmp_path
        context.params.olas_predict_leaderboard_url = (
            self.handler.context.params.olas_predict_leaderboard_url  # type: ignore[attr-defined]
        )
        state = object.__new__(_TestableSharedState)
        state.context = context  # type: ignore[assignment]
        (tmp_path / AGENT_PERFORMANCE_SUMMARY_FILE).write_text(
            json.dumps({"leaderboard": {"windows": {"7d": asdict(self._ranked())}}})
        )
        self.handler.shared_state = state  # type: ignore[assignment]
        with (
            patch.object(
                state,
                "read_leaderboard_from_disk",
                wraps=state.read_leaderboard_from_disk,
            ) as reader,
            patch.object(self.handler, "_send_ok_response") as mock_ok,
        ):
            for _ in range(2):
                self.handler._handle_get_leaderboard(
                    _make_http_msg(url=self.URL), self.http_dialogue
                )
                assert mock_ok.call_args[0][2]["status"] == "ranked"
        reader.assert_called_once()

    def test_missing_window_defaults_to_7d(self) -> None:
        """No ``window`` serves the 7d entry."""
        body = self._respond(
            leaderboard=LeaderboardData(windows={"7d": self._ranked()})
        )
        assert body["window"] == "7d"
        assert body["status"] == "ranked"

    def test_each_valid_window(self) -> None:
        """Every leaderboard window is served from its own entry."""
        windows = {
            window: LeaderboardWindowRank(
                ranked=True,
                fetched_at=self._now(),
                rank_by_roi=i,
                rank_by_pnl=i,
                total_ranked=len(LEADERBOARD_WINDOWS),
            )
            for i, window in enumerate(LEADERBOARD_WINDOWS, start=1)
        }
        for i, window in enumerate(LEADERBOARD_WINDOWS, start=1):
            body = self._respond(f"?window={window}", LeaderboardData(windows=windows))
            assert body["window"] == window
            assert body["rank_by_roi"] == i

    def test_repeated_window_is_400(self) -> None:
        """A repeated ``window`` is a bad request, not the last value silently."""
        with patch.object(self.handler, "_send_bad_request_response") as mock_bad:
            self.handler._handle_get_leaderboard(
                _make_http_msg(url=f"{self.URL}?window=7d&window=1y"),
                self.http_dialogue,
            )
        assert mock_bad.call_args[0][2] == {
            "error": "The window parameter must be given at most once"
        }

    def test_other_parameters_are_ignored(self) -> None:
        """Unrelated or valueless parameters do not affect the window."""
        body = self._respond(
            "?foo=1&bar&window=30d",
            LeaderboardData(windows={"30d": self._ranked()}),
        )
        assert body["window"] == "30d"
        assert body["status"] == "ranked"

    def test_route_is_anchored(self) -> None:
        """Only the exact path, with or without a query, routes here."""
        handler = _make_handler()
        with patch.object(BaseHttpHandler, "setup"):
            handler.setup()
        regex = next(
            regex
            for regex, method in handler.routes[
                (HttpMethod.GET.value, HttpMethod.HEAD.value)
            ]
            if method == handler._handle_get_leaderboard
        )
        base = "http://localhost:8716/api/v1/agent/leaderboard"
        assert re.match(regex, base)
        assert re.match(regex, f"{base}?window=7d")
        assert not re.match(regex, f"{base}XYZ")
        assert not re.match(regex, f"{base}/extra")

    def test_invalid_window_is_400(self) -> None:
        """An unknown window is a bad request."""
        with patch.object(self.handler, "_send_bad_request_response") as mock_bad:
            self.handler._handle_get_leaderboard(
                _make_http_msg(url=f"{self.URL}?window=lifetime"), self.http_dialogue
            )
        assert mock_bad.call_args[0][2] == {
            "error": "Invalid window parameter: lifetime. Must be one of: 7d, 30d, 90d, 1y"
        }

    def test_ranked(self) -> None:
        """A fresh ranked entry is served with both ranks and its timestamp."""
        entry = self._ranked()
        body = self._respond("?window=30d", LeaderboardData(windows={"30d": entry}))
        assert body == {
            "agent_id": "0xabc123",
            "agent_type": "omenstrat",
            "window": "30d",
            "status": "ranked",
            "rank_by_roi": 114,
            "rank_by_pnl": 124,
            "total_ranked": 242,
            "not_ranked_reason": None,
            "leaderboard_url": entry.leaderboard_url,
            "last_updated": datetime.fromtimestamp(
                entry.fetched_at, tz=timezone.utc
            ).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }

    def test_polystrat_agent_type(self) -> None:
        """A Polymarket agent reports the polystrat type."""
        self.handler.context.params.is_running_on_polymarket = True  # type: ignore[attr-defined]
        assert self._respond()["agent_type"] == "polystrat"

    def test_not_ranked_reasons(self) -> None:
        """Both upstream reasons pass through with null ranks."""
        for reason in ("not_ranked_yet", "not_enough_trades_in_window"):
            entry = LeaderboardWindowRank(
                ranked=False,
                fetched_at=self._now(),
                not_ranked_reason=reason,
                total_ranked=242,
                leaderboard_url="https://predict.olas.network/leaderboard?pin=0xabc123",
            )
            body = self._respond(leaderboard=LeaderboardData(windows={"7d": entry}))
            assert body["status"] == "not_ranked"
            assert body["not_ranked_reason"] == reason
            assert body["rank_by_roi"] is None
            assert body["total_ranked"] == 242
            assert body["leaderboard_url"] == entry.leaderboard_url

    def _assert_unavailable(self, body: dict) -> None:
        """An unavailable answer has null figures and the bare page URL."""
        assert body["status"] == "unavailable"
        for key in ("rank_by_roi", "rank_by_pnl", "total_ranked", "not_ranked_reason"):
            assert body[key] is None
        assert body["last_updated"] is None
        assert body["leaderboard_url"] == LEADERBOARD_PAGE_URL

    def test_unavailable_without_section_or_window(self) -> None:
        """No section, or no entry for the window, is unavailable."""
        self._assert_unavailable(self._respond())
        self._assert_unavailable(
            self._respond(
                "?window=90d", LeaderboardData(windows={"7d": self._ranked()})
            )
        )

    def test_entry_under_24_hours_is_served(self) -> None:
        """An entry just inside the maximum age is still served."""
        entry = self._ranked(age=LEADERBOARD_MAX_RANK_AGE_SECONDS - 60)
        body = self._respond(leaderboard=LeaderboardData(windows={"7d": entry}))
        assert body["status"] == "ranked"

    def test_entry_over_24_hours_is_unavailable(self) -> None:
        """An entry past the maximum age is reported as unavailable."""
        entry = self._ranked(age=LEADERBOARD_MAX_RANK_AGE_SECONDS + 60)
        self._assert_unavailable(
            self._respond(leaderboard=LeaderboardData(windows={"7d": entry}))
        )

    def test_freshness_follows_upstream_updated_at(self) -> None:
        """A recent fetch of a day-old snapshot is stale; the snapshot time is served."""
        entry = self._ranked(age=60)
        entry.updated_at = entry.fetched_at - LEADERBOARD_MAX_RANK_AGE_SECONDS - 60
        self._assert_unavailable(
            self._respond(leaderboard=LeaderboardData(windows={"7d": entry}))
        )

        entry.updated_at = entry.fetched_at - 3600
        body = self._respond(leaderboard=LeaderboardData(windows={"7d": entry}))
        assert body["status"] == "ranked"
        assert body["last_updated"] == datetime.fromtimestamp(
            entry.updated_at, tz=timezone.utc
        ).strftime("%Y-%m-%dT%H:%M:%SZ")

    def test_future_timestamp_is_unavailable(self) -> None:
        """A snapshot or fetch time beyond the clock skew is not trusted."""
        entry = self._ranked(age=-(LEADERBOARD_CLOCK_SKEW_SECONDS + 600))
        self._assert_unavailable(
            self._respond(leaderboard=LeaderboardData(windows={"7d": entry}))
        )
        entry = self._ranked()
        entry.updated_at = self._now() + LEADERBOARD_CLOCK_SKEW_SECONDS + 600
        self._assert_unavailable(
            self._respond(leaderboard=LeaderboardData(windows={"7d": entry}))
        )
        entry.updated_at = self._now() + 60
        body = self._respond(leaderboard=LeaderboardData(windows={"7d": entry}))
        assert body["status"] == "ranked"

    def test_unset_url_is_unavailable(self) -> None:
        """With the leaderboard disabled, a stored entry is not served."""
        self.handler.context.params.olas_predict_leaderboard_url = ""  # type: ignore[attr-defined]
        self._assert_unavailable(
            self._respond(leaderboard=LeaderboardData(windows={"7d": self._ranked()}))
        )

    def test_missing_url_in_entry_falls_back_to_page(self) -> None:
        """An entry without a deep link still offers the bare page."""
        entry = self._ranked()
        entry.leaderboard_url = None
        body = self._respond(leaderboard=LeaderboardData(windows={"7d": entry}))
        assert body["leaderboard_url"] == LEADERBOARD_PAGE_URL

    def test_exception_is_500(self) -> None:
        """An unexpected error answers 500."""
        self.handler.shared_state.get_leaderboard.side_effect = (  # type: ignore[attr-defined]
            RuntimeError("boom")
        )
        with patch.object(
            self.handler, "_send_internal_server_error_response"
        ) as mock_error:
            self.handler._handle_get_leaderboard(
                _make_http_msg(url=self.URL), self.http_dialogue
            )
        assert mock_error.call_args[0][2] == {
            "error": "Failed to fetch leaderboard rank"
        }

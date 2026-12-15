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


"""This module contains the handlers for the 'agent_performance_summary' skill."""

import json
import re
from dataclasses import asdict
from datetime import datetime, timezone
from enum import Enum
from http import HTTPStatus
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Union, cast
from urllib.parse import parse_qs, urlparse

from aea.protocols.base import Message
from aea.protocols.dialogue.base import Dialogue

from packages.valory.protocols.http.message import HttpMessage
from packages.valory.skills.abstract_round_abci.base import BaseSynchronizedData
from packages.valory.skills.abstract_round_abci.handlers import (
    ABCIRoundHandler,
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
from packages.valory.skills.agent_performance_summary_abci.dialogues import HttpDialogue
from packages.valory.skills.agent_performance_summary_abci.graph_tooling.base_predictions_helper import (
    PredictionsFetcher as BasePredictionsFetcher,
)
from packages.valory.skills.agent_performance_summary_abci.graph_tooling.polymarket_predictions_helper import (
    PolymarketPredictionsFetcher,
)
from packages.valory.skills.agent_performance_summary_abci.graph_tooling.predictions_helper import (
    PredictionsFetcher,
)
from packages.valory.skills.agent_performance_summary_abci.models import (
    LEADERBOARD_CLOCK_SKEW_SECONDS,
    LEADERBOARD_WINDOWS,
    LeaderboardWindow,
    ProfitDataPoint,
    SharedState,
    get_leaderboard_agent_type,
)
from packages.valory.skills.agent_performance_summary_abci.paper_trades import (
    PAPER_TRADES_FILE,
)

# Constants
WEI_TO_NATIVE = 10**18
WXDAI_ADDRESS = "0xe91D153E0b41518A2Ce8Dd3D7944Fa863463a97d"
GRAPHQL_BATCH_SIZE = 1000  # Max items per GraphQL query
INVALID_ANSWER_HEX = (
    "0xffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"
)
PREDICT_BASE_URL = "https://predict.olas.network/questions"
DEFAULT_PAGE_SIZE = 10
MAX_PAGE_SIZE = 100
ISO_TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
PREDICTION_STATUS_PENDING = "pending"
PREDICTION_STATUS_WON = "won"
PREDICTION_STATUS_LOST = "lost"
PREDICTION_STATUS_INVALID = "invalid"
PREDICTION_STATUS_ALL = "all"
VALID_PREDICTION_STATUSES = [
    PREDICTION_STATUS_PENDING,
    PREDICTION_STATUS_WON,
    PREDICTION_STATUS_LOST,
    PREDICTION_STATUS_INVALID,
]
SECONDS_PER_DAY = 86400
DEFAULT_LEADERBOARD_WINDOW: LeaderboardWindow = "7d"
LEADERBOARD_MAX_RANK_AGE_SECONDS = 24 * 3600
# Bare page for "See full leaderboard" when no ready-made deep link is held
LEADERBOARD_PAGE_URL = "https://predict.olas.network/leaderboard"


class LeaderboardStatus(Enum):
    """Status of the agent's rank in a leaderboard window."""

    RANKED = "ranked"
    NOT_RANKED = "not_ranked"
    UNAVAILABLE = "unavailable"


class HttpMethod(Enum):
    """Http methods"""

    GET = "get"
    HEAD = "head"
    POST = "post"


class HttpContentType(Enum):
    """Enum for HTTP content types."""

    HTML = "text/html"
    JS = "application/javascript"
    JSON = "application/json"
    CSS = "text/css"
    PNG = "image/png"
    JPG = "image/jpeg"
    JPEG = "image/jpeg"

    @property
    def header(self) -> str:
        """Return the HTTP header for the content type."""
        return f"Content-Type: {self.value}\n"


DEFAULT_HEADER = HttpContentType.HTML.header


AgentPerformanceSummaryABCIHandler = ABCIRoundHandler
SigningHandler = BaseSigningHandler
LedgerApiHandler = BaseLedgerApiHandler
ContractApiHandler = BaseContractApiHandler
TendermintHandler = BaseTendermintHandler
IpfsHandler = BaseIpfsHandler


class HttpHandler(BaseHttpHandler):
    """HTTP handler for agent performance summary endpoints."""

    SUPPORTED_PROTOCOL = HttpMessage.protocol_id

    def __init__(self, **kwargs: Any) -> None:
        """Initialize the handler."""
        super().__init__(**kwargs)
        self.handler_url_regex: str = ""
        self.routes: Dict[tuple, list] = {}

    @property
    def synchronized_data(self) -> BaseSynchronizedData:
        """Return the synchronized data."""
        return BaseSynchronizedData(
            db=self.context.state.round_sequence.latest_synchronized_data.db
        )

    @property
    def shared_state(self) -> SharedState:
        """Get the shared state."""
        return cast(SharedState, self.context.state)

    @property
    def hostname_regex(self) -> str:
        """Build and return hostname regex pattern."""
        config_uri_base_hostname = urlparse(
            self.context.params.service_endpoint
        ).hostname

        propel_uri_base_hostname = (
            r"https?:\/\/[a-zA-Z0-9]{16}.agent\.propel\.(staging\.)?autonolas\.tech"
        )

        local_ip_regex = r"192\.168(\.\d{1,3}){2}"

        # Route regexes
        hostname_regex = rf".*({config_uri_base_hostname}|{propel_uri_base_hostname}|{local_ip_regex}|localhost|127.0.0.1|0.0.0.0)(:\d+)?"
        return hostname_regex

    def setup(self) -> None:
        """Setup the handler."""
        super().setup()

        agent_details_url_regex = rf"{self.hostname_regex}\/api\/v1\/agent\/details"
        agent_performance_url_regex = (
            rf"{self.hostname_regex}\/api\/v1\/agent\/performance"
        )
        agent_predictions_url_regex = (
            rf"{self.hostname_regex}\/api\/v1\/agent\/prediction-history"
        )
        agent_profit_over_time_url_regex = (
            rf"{self.hostname_regex}\/api\/v1\/agent\/profit-over-time"
        )
        position_details_url_regex = (
            rf"{self.hostname_regex}\/api\/v1\/agent\/position-details\/([^\/]+)"
        )
        agent_leaderboard_url_regex = (
            rf"{self.hostname_regex}\/api\/v1\/agent\/leaderboard(?:\?.*)?$"
        )
        paper_trades_url_regex = rf"{self.hostname_regex}\/api\/v1\/agent\/paper-trades"

        self.routes = {
            **self.routes,  # persisting routes from base class
            (HttpMethod.GET.value, HttpMethod.HEAD.value): [
                *(
                    self.routes.get((HttpMethod.GET.value, HttpMethod.HEAD.value), [])
                    or []
                ),
                (
                    agent_details_url_regex,
                    self._handle_get_agent_details,
                ),
                (
                    agent_performance_url_regex,
                    self._handle_get_agent_performance,
                ),
                (
                    agent_predictions_url_regex,
                    self._handle_get_predictions,
                ),
                (
                    agent_profit_over_time_url_regex,
                    self._handle_get_profit_over_time,
                ),
                (
                    position_details_url_regex,
                    self._handle_get_position_details,
                ),
                (
                    agent_leaderboard_url_regex,
                    self._handle_get_leaderboard,
                ),
                (
                    paper_trades_url_regex,
                    self._handle_get_paper_trades,
                ),
            ],
        }

    def _handle_get_agent_details(
        self, http_msg: HttpMessage, http_dialogue: HttpDialogue
    ) -> None:
        """Handle GET /api/v1/agent/details request."""
        summary = self.shared_state.read_existing_performance_summary()
        details = summary.agent_details

        if not details:
            self._send_internal_server_error_response(
                http_msg,
                http_dialogue,
                {
                    "error": "Agent details not available. Data may not have been fetched yet or there was an error retrieving it."
                },
            )
            return

        formatted_response = {
            "id": details.id,
            "created_at": details.created_at,
            "last_active_at": details.last_active_at,
        }

        self.context.logger.info(f"Responding with agent details: {formatted_response}")
        self._send_ok_response(http_msg, http_dialogue, formatted_response)

    def _send_http_response(
        self,
        http_msg: HttpMessage,
        http_dialogue: HttpDialogue,
        data: Union[str, Dict, List, bytes],
        status_code: int,
        status_text: str,
        content_type: Optional[str] = None,
    ) -> None:
        """Generic method to send HTTP responses."""
        headers = content_type or (
            HttpContentType.JSON.header
            if isinstance(data, (dict, list))
            else DEFAULT_HEADER
        )
        headers += http_msg.headers

        # Convert dictionary or list to JSON string
        if isinstance(data, (dict, list)):
            data = json.dumps(data)

        try:
            http_response = http_dialogue.reply(
                performative=HttpMessage.Performative.RESPONSE,
                target_message=http_msg,
                version=http_msg.version,
                status_code=status_code,
                status_text=status_text,
                headers=headers,
                body=data.encode("utf-8") if isinstance(data, str) else data,
            )

            self.context.logger.info("Responding with: {}".format(http_response))
            self.context.outbox.put_message(message=http_response)
        except KeyError as e:
            self.context.logger.error(f"KeyError: {e}")
        except Exception as e:
            self.context.logger.error(f"Error: {e}")

    def _send_too_early_request_response(
        self,
        http_msg: HttpMessage,
        http_dialogue: HttpDialogue,
        data: Union[str, Dict, List, bytes],
        content_type: Optional[str] = None,
    ) -> None:
        """Handle a HTTP too early request response."""
        self._send_http_response(
            http_msg,
            http_dialogue,
            data,
            HTTPStatus.TOO_EARLY.value,
            HTTPStatus.TOO_EARLY.phrase,
            content_type,
        )

    def _send_too_many_requests_response(
        self,
        http_msg: HttpMessage,
        http_dialogue: HttpDialogue,
        data: Union[str, Dict, List, bytes],
        content_type: Optional[str] = None,
    ) -> None:
        """Handle a HTTP too many requests response."""
        self._send_http_response(
            http_msg,
            http_dialogue,
            data,
            HTTPStatus.TOO_MANY_REQUESTS.value,
            HTTPStatus.TOO_MANY_REQUESTS.phrase,
            content_type,
        )

    def _send_internal_server_error_response(
        self,
        http_msg: HttpMessage,
        http_dialogue: HttpDialogue,
        data: Union[str, Dict, List, bytes],
        content_type: Optional[str] = None,
    ) -> None:
        """Handle a Http internal server error response."""
        headers = content_type or (
            HttpContentType.JSON.header
            if isinstance(data, (dict, list))
            else DEFAULT_HEADER
        )
        headers += http_msg.headers

        # Convert dictionary or list to JSON string
        if isinstance(data, (dict, list)):
            data = json.dumps(data)

        http_response = http_dialogue.reply(
            performative=HttpMessage.Performative.RESPONSE,
            target_message=http_msg,
            version=http_msg.version,
            status_code=HTTPStatus.INTERNAL_SERVER_ERROR.value,
            status_text=HTTPStatus.INTERNAL_SERVER_ERROR.phrase,
            headers=headers,
            body=data.encode("utf-8") if isinstance(data, str) else data,
        )

        # Send response
        self.context.logger.info("Responding with: {}".format(http_response))
        self.context.outbox.put_message(message=http_response)

    def _send_bad_request_response(
        self,
        http_msg: HttpMessage,
        http_dialogue: HttpDialogue,
        data: Union[str, Dict, List, bytes],
        content_type: Optional[str] = None,
    ) -> None:
        """Handle a HTTP bad request."""
        self._send_http_response(
            http_msg,
            http_dialogue,
            data,
            HTTPStatus.BAD_REQUEST.value,
            HTTPStatus.BAD_REQUEST.phrase,
            content_type,
        )

    def _send_ok_response(
        self,
        http_msg: HttpMessage,
        http_dialogue: HttpDialogue,
        data: Union[str, Dict, List, bytes],
        content_type: Optional[str] = None,
    ) -> None:
        """Send an OK response with the provided data."""
        self._send_http_response(
            http_msg,
            http_dialogue,
            data,
            HTTPStatus.OK.value,
            "Success",
            content_type,
        )

    def _send_message(
        self,
        message: Message,
        dialogue: Dialogue,
        callback: Callable,
        callback_kwargs: Optional[Dict] = None,
    ) -> None:
        """
        Send a message and set up a callback for the response.

        :param message: the Message to send
        :param dialogue: the Dialogue context
        :param callback: the callback function upon response
        :param callback_kwargs: optional kwargs for the callback
        """
        self.context.outbox.put_message(message=message)
        nonce = dialogue.dialogue_label.dialogue_reference[0]
        self.context.state.req_to_callback[nonce] = (callback, callback_kwargs or {})

    def _send_not_found_response(
        self,
        http_msg: HttpMessage,
        http_dialogue: HttpDialogue,
    ) -> None:
        """Send a NOT FOUND response."""
        self._send_http_response(
            http_msg,
            http_dialogue,
            {"error": "Agent not found"},
            HTTPStatus.NOT_FOUND.value,
            "Not Found",
        )

    @staticmethod
    def _format_last_updated(timestamp: Optional[int]) -> Optional[str]:
        """Format a UTC epoch timestamp as ISO 8601, or pass through None.

        Treats ``<= 0`` as a "never set" sentinel — ``ProfitOverTimeData.last_updated``
        is a non-Optional ``int`` with no default, so callers commonly initialize
        it to ``0``. Rendering that as ``1970-01-01T00:00:00Z`` would mislead the
        UI's staleness indicator.

        :param timestamp: UTC epoch seconds, or ``None``/``<= 0`` for "no data".
        :return: ISO 8601 string with trailing ``Z``, or ``None``.
        """
        if timestamp is None or timestamp <= 0:
            return None
        return datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime(
            ISO_TIMESTAMP_FORMAT
        )

    def _handle_get_agent_performance(
        self, http_msg: HttpMessage, http_dialogue: HttpDialogue
    ) -> None:
        """Handle GET /api/v1/agent/performance request.

        Returns lifetime aggregate metrics. Query parameters are not supported;
        the response always reflects the full trading history.

        :param http_msg: the incoming HTTP message
        :param http_dialogue: the HTTP dialogue
        """
        try:
            safe_address = self.synchronized_data.safe_contract_address.lower()
            summary = self.shared_state.read_existing_performance_summary()
            performance = summary.agent_performance

            if not performance:
                self._send_internal_server_error_response(
                    http_msg,
                    http_dialogue,
                    {
                        "error": "Performance data not available. Data may not have been fetched yet or there was an error retrieving it."
                    },
                )
                return

            formatted_response = {
                "agent_id": safe_address,
                "window": "lifetime",
                "currency": "USD",
                "metrics": asdict(performance.metrics) if performance.metrics else {},
                "stats": asdict(performance.stats) if performance.stats else {},
                "last_updated": self._format_last_updated(summary.timestamp),
            }

            self.context.logger.info(
                f"Sending performance data for agent: {safe_address}"
            )
            self._send_ok_response(http_msg, http_dialogue, formatted_response)

        except Exception as e:
            self.context.logger.error(f"Error in performance endpoint: {str(e)}")
            self._send_internal_server_error_response(
                http_msg, http_dialogue, {"error": "Failed to fetch performance data"}
            )

    def _handle_get_paper_trades(
        self, http_msg: HttpMessage, http_dialogue: HttpDialogue
    ) -> None:
        """Handle GET /api/v1/agent/paper-trades: the paper trades store, as stored.

        :param http_msg: the incoming HTTP message
        :param http_dialogue: the HTTP dialogue
        """
        file_path = Path(self.context.params.store_path) / PAPER_TRADES_FILE
        try:
            content = file_path.read_text()
        except FileNotFoundError:
            content = "[]"
        except OSError as e:
            self.context.logger.error(f"Could not read {file_path}: {e}")
            self._send_internal_server_error_response(
                http_msg, http_dialogue, {"error": "Failed to read the paper trades"}
            )
            return
        self._send_ok_response(
            http_msg, http_dialogue, content, HttpContentType.JSON.header
        )

    def _handle_get_predictions(
        self, http_msg: HttpMessage, http_dialogue: HttpDialogue
    ) -> None:
        """Handle GET /api/v1/agent/predictions request."""
        try:
            # Parse query parameters
            page, page_size, status_filter = self._parse_query_params(http_msg)

            # Validate status filter
            if status_filter and status_filter not in VALID_PREDICTION_STATUSES:
                self._send_bad_request_response(
                    http_msg,
                    http_dialogue,
                    {
                        "error": f"Invalid status parameter. Must be one of: {', '.join(VALID_PREDICTION_STATUSES)}"
                    },
                )
                return

            safe_address = self.synchronized_data.safe_contract_address.lower()
            skip = (page - 1) * page_size

            # Check stored history first
            summary = self.shared_state.read_existing_performance_summary()
            history = summary.prediction_history

            if history and history.stored_count > 0 and skip < history.stored_count:
                # Serve from stored history
                self.context.logger.info(
                    f"Serving predictions from stored history (page {page})"
                )
                items = self._filter_and_paginate(
                    history.items, status_filter, skip, page_size
                )

                response = {
                    "agent_id": safe_address,
                    "currency": "USD",
                    "page": page,
                    "page_size": page_size,
                    "total": history.total_predictions,
                    "items": items,
                    "last_updated": self._format_last_updated(history.last_updated),
                }
                self._send_ok_response(http_msg, http_dialogue, response)
                return

            # Fetch from subgraph
            self.context.logger.info(f"Querying subgraph (page {page})")
            fetcher: BasePredictionsFetcher
            if self.context.params.is_running_on_polymarket:
                fetcher = PolymarketPredictionsFetcher(
                    self.context, self.context.logger
                )
            else:
                fetcher = PredictionsFetcher(self.context, self.context.logger)
            result = fetcher.fetch_predictions(
                safe_address=safe_address,
                first=page_size,
                skip=skip,
                status_filter=(
                    status_filter if status_filter != PREDICTION_STATUS_ALL else None
                ),
            )

            response = {
                "agent_id": safe_address,
                "currency": "USD",
                "page": page,
                "page_size": page_size,
                "total": result["total_predictions"],
                "items": result["items"],
                "last_updated": None,
            }

            self.context.logger.info(f"Sending {len(result['items'])} predictions")
            self._send_ok_response(http_msg, http_dialogue, response)

        except Exception as e:
            self.context.logger.error(f"Error in predictions endpoint: {e}")
            self._send_internal_server_error_response(
                http_msg, http_dialogue, {"error": "Failed to fetch predictions"}
            )

    def _parse_query_params(self, http_msg: HttpMessage) -> tuple:
        """Parse page, page_size, and status_filter from query string."""
        page = 1
        page_size = DEFAULT_PAGE_SIZE
        status_filter = None

        url_parts = http_msg.url.split("?")
        if len(url_parts) > 1:
            params = {}
            for param in url_parts[1].split("&"):
                if "=" in param:
                    key, value = param.split("=", 1)
                    params[key] = value

            try:
                page = int(params.get("page", 1))
                page_size = min(
                    int(params.get("page_size", DEFAULT_PAGE_SIZE)), MAX_PAGE_SIZE
                )
            except ValueError:
                pass

            status_filter = params.get("status")

        return page, page_size, status_filter

    def _filter_and_paginate(
        self, items: list, status_filter: Optional[str], skip: int, page_size: int
    ) -> list:
        """Filter items by status and paginate."""
        if status_filter and status_filter != PREDICTION_STATUS_ALL:
            items = [item for item in items if item.get("status") == status_filter]

        return items[skip : skip + page_size]

    def _handle_get_profit_over_time(
        self, http_msg: HttpMessage, http_dialogue: HttpDialogue
    ) -> None:
        """Handle GET /api/v1/agent/profit-over-time request."""
        try:
            # Parse query parameters
            url_parts = http_msg.url.split("?")
            window = "lifetime"  # Default

            if len(url_parts) > 1:
                params = {}
                for param in url_parts[1].split("&"):
                    if "=" in param:
                        key, value = param.split("=", 1)
                        params[key] = value
                window = params.get("window", "lifetime")

            # Validate window parameter
            valid_windows = ["7d", "30d", "90d", "lifetime"]
            if window not in valid_windows:
                self._send_bad_request_response(
                    http_msg,
                    http_dialogue,
                    {
                        "error": f"Invalid window parameter: {window}. Must be one of: {', '.join(valid_windows)}"
                    },
                )
                return

            safe_address = self.synchronized_data.safe_contract_address.lower()
            summary = self.shared_state.read_existing_performance_summary()
            profit_data = summary.profit_over_time

            if not profit_data or not profit_data.data_points:
                # Return empty response if no data
                empty_response: Dict[str, Any] = {
                    "agent_id": safe_address,
                    "currency": "USD",
                    "window": window,
                    "points": [],
                    "last_updated": self._format_last_updated(
                        profit_data.last_updated if profit_data else None
                    ),
                }
                self._send_ok_response(http_msg, http_dialogue, empty_response)
                return

            # Filter data points based on window
            filtered_points = self._filter_profit_data_by_window(
                profit_data.data_points, window
            )

            # Convert to API format
            api_points = []
            for point in filtered_points:
                api_points.append(
                    {
                        "timestamp": datetime.fromtimestamp(
                            point.timestamp, tz=timezone.utc
                        ).strftime(ISO_TIMESTAMP_FORMAT),
                        "cumulative_profit": point.cumulative_profit,
                    }
                )

            if window == "lifetime":
                # Lifetime points are stamped at 00:00 UTC; end the series at
                # the current time, as the windowed timelines already do.
                now = datetime.now(timezone.utc)
                now_point = {
                    "timestamp": now.strftime(ISO_TIMESTAMP_FORMAT),
                    "cumulative_profit": filtered_points[-1].cumulative_profit,
                }
                last_day = filtered_points[-1].timestamp // SECONDS_PER_DAY
                if last_day == int(now.timestamp()) // SECONDS_PER_DAY:
                    api_points[-1] = now_point
                else:
                    api_points.append(now_point)

            response: Dict[str, Any] = {
                "agent_id": safe_address,
                "currency": "USD",
                "window": window,
                "points": api_points,
                "last_updated": self._format_last_updated(profit_data.last_updated),
            }

            self.context.logger.info(
                f"Sending profit over time data for window: {window}, points: {len(api_points)}"
            )
            self._send_ok_response(http_msg, http_dialogue, response)

        except Exception as e:
            self.context.logger.error(f"Error in profit over time endpoint: {str(e)}")
            self._send_internal_server_error_response(
                http_msg,
                http_dialogue,
                {"error": "Failed to fetch profit over time data"},
            )

    def _handle_get_leaderboard(
        self, http_msg: HttpMessage, http_dialogue: HttpDialogue
    ) -> None:
        """Handle GET /api/v1/agent/leaderboard request.

        :param http_msg: the incoming HTTP message
        :param http_dialogue: the HTTP dialogue
        """
        try:
            query = urlparse(http_msg.url).query
            windows = parse_qs(query, keep_blank_values=True).get("window", [])
            if len(windows) > 1:
                self._send_bad_request_response(
                    http_msg,
                    http_dialogue,
                    {"error": "The window parameter must be given at most once"},
                )
                return
            window = windows[0] if windows else DEFAULT_LEADERBOARD_WINDOW

            if window not in LEADERBOARD_WINDOWS:
                self._send_bad_request_response(
                    http_msg,
                    http_dialogue,
                    {
                        "error": f"Invalid window parameter: {window}. Must be one of: {', '.join(LEADERBOARD_WINDOWS)}"
                    },
                )
                return

            safe_address = self.synchronized_data.safe_contract_address.lower()
            agent_type = get_leaderboard_agent_type(
                self.context.params.is_running_on_polymarket
            )
            leaderboard = self.shared_state.get_leaderboard()
            entry = (
                leaderboard.windows.get(cast(LeaderboardWindow, window))
                if leaderboard
                else None
            )
            now = int(datetime.now(timezone.utc).timestamp())
            # By snapshot time, so a re-fetched stale snapshot is not fresh
            is_fresh = (
                entry is not None
                and entry.as_of <= now + LEADERBOARD_CLOCK_SKEW_SECONDS
                and now - entry.as_of <= LEADERBOARD_MAX_RANK_AGE_SECONDS
            )

            response: Dict[str, Any] = {
                "agent_id": safe_address,
                "agent_type": agent_type,
                "window": window,
                "status": LeaderboardStatus.UNAVAILABLE.value,
                "rank_by_roi": None,
                "rank_by_pnl": None,
                "total_ranked": None,
                "not_ranked_reason": None,
                "leaderboard_url": LEADERBOARD_PAGE_URL,
                "last_updated": None,
            }
            api_url = self.context.params.olas_predict_leaderboard_url
            if entry is not None and is_fresh and api_url:
                response.update(
                    {
                        "status": (
                            LeaderboardStatus.RANKED
                            if entry.ranked
                            else LeaderboardStatus.NOT_RANKED
                        ).value,
                        "rank_by_roi": entry.rank_by_roi,
                        "rank_by_pnl": entry.rank_by_pnl,
                        "total_ranked": entry.total_ranked,
                        "not_ranked_reason": entry.not_ranked_reason,
                        # Checked against the allow-list when fetched and when loaded
                        "leaderboard_url": entry.leaderboard_url
                        or LEADERBOARD_PAGE_URL,
                        "last_updated": self._format_last_updated(entry.as_of),
                    }
                )

            self.context.logger.info(
                f"Sending leaderboard rank for window {window}: {response['status']}"
            )
            self._send_ok_response(http_msg, http_dialogue, response)

        except Exception as e:
            self.context.logger.error(f"Error in leaderboard endpoint: {str(e)}")
            self._send_internal_server_error_response(
                http_msg, http_dialogue, {"error": "Failed to fetch leaderboard rank"}
            )

    def _filter_profit_data_by_window(self, data_points: list, window: str) -> list:
        """Filter profit data points by time window and fill gaps with last known cumulative."""
        if window == "lifetime":
            return data_points

        # Calculate cutoff timestamp
        current_timestamp = int(datetime.now(timezone.utc).timestamp())
        days_map = {"7d": 7, "30d": 30, "90d": 90}
        days = days_map.get(window, 0)

        if days == 0:
            return data_points

        cutoff_timestamp = current_timestamp - ((days - 1) * SECONDS_PER_DAY)

        # Filter points within the window
        filtered_points = [
            point for point in data_points if point.timestamp >= cutoff_timestamp
        ]

        if not filtered_points:
            # No data in window - return zeros for each day
            points = []
            for i in range(days):
                day_timestamp = cutoff_timestamp + (i * SECONDS_PER_DAY)
                day_date = datetime.fromtimestamp(
                    day_timestamp, tz=timezone.utc
                ).strftime("%Y-%m-%d")

                zero_point = ProfitDataPoint(
                    date=day_date,
                    timestamp=day_timestamp,
                    daily_profit=0.0,
                    cumulative_profit=0.0,
                    daily_mech_requests=0,
                )
                points.append(zero_point)

            return points

        # Create a complete daily timeline for the window with gap filling
        result_points = []
        cumulative_profit = 0.0
        last_known_cumulative = 0.0
        # Create a lookup for existing data points by timestamp
        data_lookup: Dict[str, ProfitDataPoint] = {
            point.date: point for point in filtered_points
        }
        for i in range(days):
            day_timestamp = cutoff_timestamp + (i * SECONDS_PER_DAY)
            day_date = datetime.fromtimestamp(day_timestamp, tz=timezone.utc).strftime(
                "%Y-%m-%d"
            )

            if day_date in data_lookup:
                # Use actual data for this day
                actual_point = data_lookup[day_date]
                daily_profit = actual_point.daily_profit
                cumulative_profit += daily_profit
                last_known_cumulative = cumulative_profit  # Update last known
            else:
                # No data for this day - 0 daily profit, use last known cumulative
                daily_profit = 0.0
                cumulative_profit = last_known_cumulative  # Maintain last known value

            result_points.append(
                ProfitDataPoint(
                    date=day_date,
                    timestamp=day_timestamp,
                    daily_profit=daily_profit,
                    cumulative_profit=round(cumulative_profit, 3),
                )
            )

        return result_points

    def _handle_get_position_details(
        self, http_msg: HttpMessage, http_dialogue: HttpDialogue
    ) -> None:
        """Handle GET /api/v1/agent/position-details/{id} request."""
        try:
            # Extract market ID from URL
            url_pattern = r"\/api\/v1\/agent\/position-details\/([^\/\?]+)"
            match = re.search(url_pattern, http_msg.url)

            if not match:
                self._send_bad_request_response(
                    http_msg,
                    http_dialogue,
                    {
                        "error": "Invalid URL format. Expected /api/v1/agent/position-details/{id}"
                    },
                )
                return

            bet_id = match.group(1)
            self.context.logger.info(f"Fetching position details for bet ID: {bet_id}")

            # Use platform-specific fetcher
            fetcher: BasePredictionsFetcher
            if self.context.params.is_running_on_polymarket:
                fetcher = PolymarketPredictionsFetcher(
                    self.context, self.context.logger
                )
            else:
                fetcher = PredictionsFetcher(self.context, self.context.logger)

            safe_address = self.synchronized_data.safe_contract_address.lower()

            store_path = str(self.context.params.store_path)

            response = fetcher.fetch_position_details(bet_id, safe_address, store_path)

            if not response:
                self._send_not_found_response(http_msg, http_dialogue)
                return

            self.context.logger.info(f"Sending position details for market: {bet_id}")
            self._send_ok_response(http_msg, http_dialogue, response)

        except Exception as e:
            self.context.logger.error(f"Error in position details endpoint: {str(e)}")
            self._send_internal_server_error_response(
                http_msg, http_dialogue, {"error": "Failed to fetch position details"}
            )

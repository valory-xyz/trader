#!/usr/bin/env python3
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

"""Request types for Polymarket connection."""

from enum import Enum


class RequestType(Enum):
    """Enum for supported Polymarket request types."""

    PLACE_BET = "place_bet"
    # Prices a buy without placing it, so the top-up can fund the taker fee on
    # top of the bet instead of letting the SDK carve it out of the bet.
    QUOTE_BUY = "quote_buy"
    FETCH_MARKETS = "fetch_markets"
    FETCH_MARKET = "fetch_market"
    GET_POSITIONS = "get_positions"
    FETCH_ALL_POSITIONS = "fetch_all_positions"
    GET_TRADES = "get_trades"
    FETCH_ALL_TRADES = "fetch_all_trades"
    REDEEM_POSITIONS = "redeem_positions"
    SET_APPROVAL = "set_approval"
    CHECK_APPROVAL = "check_approval"
    FETCH_ORDER_BOOK = "fetch_order_book"
    # Which of the given Gamma market ids Gamma lists as closed.
    CHECK_CLOSED_MARKETS = "check_closed_markets"
    SELL_POSITION = "sell_position"
    GET_ORDER = "get_order"
    # CLOB v2 DepositWallet operations. These route through the
    # wildcard predict-api relayer proxy rather than the legacy Safe relayer.
    DEPLOY_DW = "deploy_dw"
    EXEC_WALLET_BATCH = "exec_wallet_batch"
    SWEEP_DW = "sweep_dw"
    # Cooperative poll of a relayer transaction's mining state (one shot per
    # request; the behaviour drives the retry/backoff loop). When the polled
    # tx is a DW deploy, the response also carries the discovered DW address.
    RELAYER_TX = "relayer_tx"


# Marks an error response for which the CLOB was down, blocked or not reached.
CLOB_UNREACHABLE = "clob_unreachable"
# Set by SELL_POSITION and SWEEP_DW on an error after which they may have taken effect.
OUTCOME_UNKNOWN = "outcome_unknown"

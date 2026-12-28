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

"""Tests for the DepositWallet funder/sweep additions in PolymarketWithdrawBehaviour."""

import json
from pathlib import Path
from typing import Optional
from unittest.mock import MagicMock, PropertyMock, patch

import pytest

from packages.valory.skills.decision_maker_abci.behaviours.polymarket_withdraw import (
    PolymarketWithdrawBehaviour,
)

DW = "0xAbCdEf0123456789AbCdEf0123456789AbCdEf01"


def _make_behaviour():  # type: ignore[no-untyped-def]
    """Return a PolymarketWithdrawBehaviour with mocked context."""
    behaviour = object.__new__(PolymarketWithdrawBehaviour)
    context = MagicMock()
    context.agent_address = "agent"
    context.state.position_move_submitted = False
    context.state.withdrawal_unsaved_records = {}
    context.state.polymarket_unanswered_sells = {}
    behaviour.__dict__["_context"] = context
    return behaviour


def _run(gen):  # type: ignore[no-untyped-def]
    """Drive a generator to completion, returning its value."""
    try:
        while True:
            next(gen)
    except StopIteration as e:
        return e.value


def _synced(dw):  # type: ignore[no-untyped-def]
    m = MagicMock()
    m.deposit_wallet_address = dw
    return m


class TestRequestSellFunder:
    """The sell request carries the DW funder."""

    def test_funder_added_when_dw_known(self) -> None:
        """When a DW is known, the sell params include funder=DW."""
        b = _make_behaviour()
        captured = {}

        def _send(payload):  # type: ignore[no-untyped-def]
            captured["payload"] = payload
            yield
            return {"order_id": "o", "status": "matched"}

        b.send_polymarket_connection_request = _send  # type: ignore[method-assign]
        b._extract_response_or_error = lambda r: (r, None)  # type: ignore[method-assign]
        b._resolve_deposit_wallet = lambda: DW  # type: ignore[method-assign]
        _run(b._request_sell("123", 2.0))
        assert captured["payload"]["params"]["funder"] == DW

    def test_no_funder_when_dw_absent(self) -> None:
        """When no DW is known, funder is omitted."""
        b = _make_behaviour()
        captured = {}

        def _send(payload):  # type: ignore[no-untyped-def]
            captured["payload"] = payload
            yield
            return {"order_id": "o", "status": "matched"}

        b.send_polymarket_connection_request = _send  # type: ignore[method-assign]
        b._extract_response_or_error = lambda r: (r, None)  # type: ignore[method-assign]
        with patch.object(
            PolymarketWithdrawBehaviour,
            "synchronized_data",
            new_callable=PropertyMock,
            return_value=_synced(None),
        ):
            _run(b._request_sell("123", 2.0))
        assert "funder" not in captured["payload"]["params"]


class TestRequestFetchPositionsAddress:
    """The withdrawal position fetch targets the DepositWallet."""

    def test_address_added_when_dw_known(self) -> None:
        """When a DW is known, the fetch params query the DW address."""
        b = _make_behaviour()
        captured = {}

        def _send(payload):  # type: ignore[no-untyped-def]
            captured["payload"] = payload
            yield
            return []

        b.send_polymarket_connection_request = _send  # type: ignore[method-assign]
        b._resolve_deposit_wallet = lambda: DW  # type: ignore[method-assign]
        _run(b._request_fetch_positions())
        assert captured["payload"]["params"]["address"] == DW

    def test_no_address_when_dw_absent(self) -> None:
        """When no DW is known, the fetch omits the address override."""
        b = _make_behaviour()
        captured = {}

        def _send(payload):  # type: ignore[no-untyped-def]
            captured["payload"] = payload
            yield
            return []

        b.send_polymarket_connection_request = _send  # type: ignore[method-assign]
        with patch.object(
            PolymarketWithdrawBehaviour,
            "synchronized_data",
            new_callable=PropertyMock,
            return_value=_synced(None),
        ):
            _run(b._request_fetch_positions())
        assert "address" not in captured["payload"]["params"]


class TestSweepDwToSafe:
    """The post-loop sweep back to the Safe."""

    def test_success_logs_info(self) -> None:
        """A successful sweep logs the result, forwards the token ids and counts as a move."""
        b = _make_behaviour()
        captured: dict = {}

        def _send(payload):  # type: ignore[no-untyped-def]
            captured.update(payload["params"])
            yield
            return {"swept": True, "amount": 5}

        b.send_polymarket_connection_request = _send  # type: ignore[method-assign]
        b._resolve_deposit_wallet = lambda: DW  # type: ignore[method-assign]
        _run(b._sweep_dw_to_safe([42, 43]))
        b.context.logger.info.assert_called()
        assert captured["token_ids"] == [42, 43]
        assert b.context.state.position_move_submitted is True

    def test_default_token_ids_empty(self) -> None:
        """No token ids forwards an empty list; a sweep of nothing is not a move."""
        b = _make_behaviour()
        captured: dict = {}

        def _send(payload):  # type: ignore[no-untyped-def]
            captured.update(payload["params"])
            yield
            return {"swept": False}

        b.send_polymarket_connection_request = _send  # type: ignore[method-assign]
        b._resolve_deposit_wallet = lambda: DW  # type: ignore[method-assign]
        _run(b._sweep_dw_to_safe())
        assert captured["token_ids"] == []
        assert b.context.state.position_move_submitted is False

    @pytest.mark.parametrize(
        "reply,is_move",
        [
            (None, True),
            ({"error": "timed out", "outcome_unknown": True}, True),
            ({"error": "400: bad nonce"}, False),
        ],
    )
    def test_failed_sweep_counts_as_a_move_unless_refused(
        self, reply: Optional[dict], is_move: bool
    ) -> None:
        """The relayer may have accepted a sweep whose reply was lost."""
        b = _make_behaviour()

        def _send(*_request):  # type: ignore[no-untyped-def]
            yield
            return reply

        b.send_polymarket_connection_request = _send  # type: ignore[method-assign]
        b._resolve_deposit_wallet = lambda: DW  # type: ignore[method-assign]
        _run(b._sweep_dw_to_safe([42]))
        assert b.context.state.position_move_submitted is is_move

    def test_unknown_dw_skips_dispatch(self) -> None:
        """An unknown DW address warns and skips the dispatch entirely."""
        b = _make_behaviour()
        called = []

        def _send(payload):  # type: ignore[no-untyped-def]
            called.append(payload)
            yield
            return None

        b.send_polymarket_connection_request = _send  # type: ignore[method-assign]
        with patch.object(
            PolymarketWithdrawBehaviour,
            "synchronized_data",
            new_callable=PropertyMock,
            return_value=_synced(None),
        ):
            _run(b._sweep_dw_to_safe([42]))
        assert called == []
        b.context.logger.warning.assert_called()

    def test_asset_token_ids_parses_and_skips(self) -> None:
        """Parseable asset ids are kept as ints; unparseable ones are skipped."""
        b = _make_behaviour()
        sellable = [
            {"asset": "42"},
            {"asset": None},
            {"asset": "notanint"},
            {},
            {"asset": "43"},
        ]
        assert b._asset_token_ids(sellable) == [42, 43]
        assert b.context.logger.warning.call_count == 3

    def test_none_response_warns(self) -> None:
        """A missing sweep response logs a warning (non-fatal)."""
        b = _make_behaviour()
        b.send_polymarket_connection_request = lambda *_: ((yield) or None)  # type: ignore[method-assign]
        b._resolve_deposit_wallet = lambda: DW  # type: ignore[method-assign]
        _run(b._sweep_dw_to_safe())
        b.context.logger.warning.assert_called()

    def test_error_response_warns(self) -> None:
        """An error sweep response logs a warning (non-fatal)."""
        b = _make_behaviour()
        b.send_polymarket_connection_request = lambda *_: (  # type: ignore[method-assign]
            (yield) or {"error": "boom"}
        )
        b._resolve_deposit_wallet = lambda: DW  # type: ignore[method-assign]
        _run(b._sweep_dw_to_safe())
        b.context.logger.warning.assert_called()


class TestPositionsSoldOnFinish:
    """``_finish_withdrawal`` reports the sell-off once the sweep ends."""

    def test_terminal_state_reports_the_sweep(self, tmp_path: Path) -> None:
        """Complete or errored hands the sweep's fills and errors to the feed writer."""
        behaviour = _make_behaviour()
        behaviour.context.params.store_path = tmp_path
        behaviour._record_positions_sold = MagicMock()  # type: ignore[method-assign]
        fills = [{"token_id": "1", "shares_sold": 4, "fill_price": 0.5}]
        errors = [{"token_id": "", "reason": "fetch failed"}]
        (tmp_path / "chatui_param_store.json").write_text(
            json.dumps({"withdrawal_fills": fills, "withdrawal_errors": errors})
        )

        behaviour._finish_withdrawal(complete=True)
        behaviour._record_positions_sold.assert_called_once_with(fills, errors, True)  # type: ignore[attr-defined]

    def test_nothing_sold_leaves_the_card_to_a_real_sale(self, tmp_path: Path) -> None:
        """A sell-off that ends without fills does not use up the feed's one card."""
        behaviour = _make_behaviour()
        behaviour.context.params.store_path = tmp_path
        behaviour._record_positions_sold = MagicMock()  # type: ignore[method-assign]

        behaviour._finish_withdrawal(complete=True)
        behaviour._record_positions_sold.assert_not_called()  # type: ignore[attr-defined]

    def test_unsaved_result_is_not_reported(self, tmp_path: Path) -> None:
        """The one feed card is not spent on a result that was not saved."""
        behaviour = _make_behaviour()
        behaviour.context.params.store_path = tmp_path
        behaviour._record_positions_sold = MagicMock()  # type: ignore[method-assign]
        (tmp_path / "chatui_param_store.json").write_text(
            json.dumps({"withdrawal_fills": [{"token_id": "1"}]})
        )
        with patch.object(behaviour._store, "_write", return_value=False):
            behaviour._finish_withdrawal(complete=True)
        behaviour._record_positions_sold.assert_not_called()  # type: ignore[attr-defined]

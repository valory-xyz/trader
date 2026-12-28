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

"""Tests for PolymarketWithdrawTopUpBehaviour."""

import json
import time
from unittest.mock import MagicMock, PropertyMock, patch

import pytest
from eth_abi import encode as abi_encode
from eth_utils import to_checksum_address  # type: ignore[import-not-found]
from hexbytes import HexBytes

from packages.valory.connections.polymarket_client.request_types import RequestType
from packages.valory.connections.polymarket_client.tests import test_connection as pm
from packages.valory.skills.chatui_abci.models import CHATUI_PARAM_STORE
from packages.valory.skills.decision_maker_abci.behaviours.polymarket_deposit_wallet import (
    DEPOSIT_WALLET_STORE,
)
from packages.valory.skills.decision_maker_abci.behaviours.polymarket_withdraw import (
    PolymarketWithdrawBehaviour,
)
from packages.valory.skills.decision_maker_abci.behaviours.polymarket_withdraw_top_up import (
    PolymarketWithdrawTopUpBehaviour,
)
from packages.valory.skills.decision_maker_abci.behaviours.withdrawal_store import (
    WithdrawalStore,
)
from packages.valory.skills.decision_maker_abci.models import UnresolvedOrder
from packages.valory.skills.decision_maker_abci.states.base import Event

CTF = "0x4D97DCd97eC945f40cF65F87097ACe5EA0476045"
DW = "0xAbCdEf0123456789AbCdEf0123456789AbCdEf01"
SAFE = "0x1111111111111111111111111111111111111111"


def _make_behaviour(tmp_path, with_dw=True):  # type: ignore[no-untyped-def]
    """Return a PolymarketWithdrawTopUpBehaviour with mocked context.

    When ``with_dw`` is set, a persisted ``deposit_wallet.json`` (owner-matched)
    is written so ``_resolve_deposit_wallet`` resolves the DW from the store.

    :param tmp_path: the temporary store directory.
    :param with_dw: whether to persist a ``deposit_wallet.json`` in the store.
    :return: the constructed behaviour.
    """
    behaviour = object.__new__(PolymarketWithdrawTopUpBehaviour)
    behaviour.multisend_batches = []
    context = MagicMock()
    context.agent_address = "agent"
    context.params.store_path = tmp_path
    context.params.polymarket_ctf_address = CTF
    context.state.position_move_submitted = False
    context.state.withdrawal_unsold_positions = frozenset()
    context.state.withdrawal_has_unreadable_position = False
    context.state.withdrawal_unsaved_records = {}
    context.state.polymarket_unresolved_orders = []
    behaviour.__dict__["_context"] = context
    if with_dw:
        (tmp_path / DEPOSIT_WALLET_STORE).write_text(
            json.dumps({"dw_address": DW, "dw_owner": "agent", "approvals_done": True})
        )
    return behaviour


def _ok():  # type: ignore[no-untyped-def]
    yield
    return True


def _fail():  # type: ignore[no-untyped-def]
    yield
    return False


def _drive(behaviour):  # type: ignore[no-untyped-def]
    """Drive async_act to completion and return the emitted payload."""
    captured = {}

    def capture_finish(payload):  # type: ignore[no-untyped-def]
        captured["payload"] = payload
        yield

    behaviour.finish_behaviour = capture_finish  # type: ignore[method-assign]
    gen = behaviour.async_act()
    try:
        while True:
            next(gen)
    except StopIteration:
        pass
    return captured["payload"]


def _synced(dw):  # type: ignore[no-untyped-def]
    m = MagicMock()
    m.deposit_wallet_address = dw
    m.safe_contract_address = SAFE
    return m


def _install_send(behaviour, *, deploy_dw, positions):  # type: ignore[no-untyped-def]
    """Install a _send_polymarket_request stub keyed on request type."""

    def _send(request_type, params):  # type: ignore[no-untyped-def]
        yield
        if request_type == RequestType.FETCH_ALL_POSITIONS:
            return positions
        return deploy_dw

    behaviour._send_polymarket_request = _send  # type: ignore[method-assign]


class TestPolymarketWithdrawTopUpBehaviour:
    """Tests for PolymarketWithdrawTopUpBehaviour."""

    def test_prepare_tx_with_sellable(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """Sellable positions build a CTF batch-transfer → PREPARE_TX."""
        behaviour = _make_behaviour(tmp_path)
        _install_send(
            behaviour,
            deploy_dw={"dw_address": DW},
            positions=[{"asset": "123", "size": 2.0}],
        )
        behaviour._build_multisend_data = lambda: _ok()  # type: ignore[method-assign]
        behaviour._build_multisend_safe_tx_hash = lambda: _ok()  # type: ignore[method-assign]
        with (
            patch.object(
                PolymarketWithdrawTopUpBehaviour,
                "synchronized_data",
                new_callable=PropertyMock,
                return_value=_synced(DW),
            ),
            patch.object(
                PolymarketWithdrawTopUpBehaviour,
                "tx_hex",
                new_callable=PropertyMock,
                return_value="0xsafehash",
            ),
        ):
            payload = _drive(behaviour)
        assert payload.event == Event.PREPARE_TX.value
        assert payload.tx_hash == "0xsafehash"

    def test_no_sellable_emits_withdrawal_done(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """No sellable positions → WITHDRAWAL_DONE (skip straight to idle)."""
        behaviour = _make_behaviour(tmp_path)
        _install_send(behaviour, deploy_dw={"dw_address": DW}, positions=[])
        with patch.object(
            PolymarketWithdrawTopUpBehaviour,
            "synchronized_data",
            new_callable=PropertyMock,
            return_value=_synced(DW),
        ):
            payload = _drive(behaviour)
        assert payload.event == Event.WITHDRAWAL_DONE.value

    def test_fetch_error_emits_none(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """A positions fetch error (dict response) → NONE."""
        behaviour = _make_behaviour(tmp_path)
        _install_send(
            behaviour, deploy_dw={"dw_address": DW}, positions={"error": "boom"}
        )
        with patch.object(
            PolymarketWithdrawTopUpBehaviour,
            "synchronized_data",
            new_callable=PropertyMock,
            return_value=_synced(DW),
        ):
            payload = _drive(behaviour)
        assert payload.event == Event.NONE.value

    def test_multisend_failure_emits_none(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """A multisend build failure → NONE."""
        behaviour = _make_behaviour(tmp_path)
        _install_send(
            behaviour,
            deploy_dw={"dw_address": DW},
            positions=[{"asset": "123", "size": 2.0}],
        )
        behaviour._build_multisend_data = lambda: _fail()  # type: ignore[method-assign]
        with patch.object(
            PolymarketWithdrawTopUpBehaviour,
            "synchronized_data",
            new_callable=PropertyMock,
            return_value=_synced(DW),
        ):
            payload = _drive(behaviour)
        assert payload.event == Event.NONE.value


def _make_sell_step(tmp_path, conn, sell):  # type: ignore[no-untyped-def]
    """Return a sell step with one attempt per position, whose orders ``sell`` answers."""
    withdraw = object.__new__(PolymarketWithdrawBehaviour)
    withdraw.__dict__["_context"] = MagicMock(agent_address="agent")
    withdraw.context.params.store_path = tmp_path
    withdraw.context.params.withdrawal_max_fak_attempts = 1
    shared = withdraw.context.state
    shared.withdrawal_unsold_positions = frozenset()
    shared.withdrawal_has_unreadable_position = False
    shared.polymarket_unresolved_orders = []
    shared.withdrawal_unsaved_records = {}
    shared.positions_sold_recorded = False
    withdraw._record_feed_event = MagicMock()  # type: ignore[method-assign]
    withdraw.finish_behaviour = lambda payload: _ok()  # type: ignore[method-assign]
    conn._sell_position = sell
    pm._wire(withdraw, conn)
    return withdraw


def _top_up(tmp_path, conn):  # type: ignore[no-untyped-def]
    """Run the withdrawal top-up of the Safe against ``conn`` and apply its batches."""
    behaviour = _make_behaviour(tmp_path)
    behaviour.context.params.configure_mock(**pm.V2_PARAMS)
    behaviour._build_multisend_data = lambda: _ok()  # type: ignore[method-assign]
    behaviour._build_multisend_safe_tx_hash = lambda: _ok()  # type: ignore[method-assign]
    pm._wire(behaviour, conn)
    with patch.multiple(
        PolymarketWithdrawTopUpBehaviour,
        synchronized_data=PropertyMock(return_value=_synced(DW)),
        tx_hex=PropertyMock(return_value="0xsafehash"),
    ):
        behaviour.synchronized_data.safe_contract_address = pm.V2_SAFE
        assert _drive(behaviour).event == Event.PREPARE_TX.value
    for batch in behaviour.multisend_batches:
        assert batch.value == 0
        pm._apply_transfer(conn.balances, pm.V2_SAFE, batch.to, batch.data)
    return behaviour.multisend_batches


# drift: base units by which V2_OPEN's on-chain balance differs from its size (test values)
@pytest.mark.parametrize(
    "v1_rows,drift", [((pm.V1_OPEN, pm.V1_00), 0), ((), 49), ((), -49)]
)
def test_v2_position_detected_from_row(tmp_path, v1_rows, drift) -> None:  # type: ignore[no-untyped-def]
    """Each Safe row moves on its token module's ledger, whatever its condition ID, with no bet record; V2 moves its exact balance."""
    rows, dw = (pm.V2_OPEN, pm.XI, *v1_rows), to_checksum_address(DW)
    v1_ids = [int(row["token_id"]) for row in v1_rows]
    types = ["address", "address", "uint256[]", "uint256[]", "bytes"]
    v1_batch = pm._selector(f"safeBatchTransferFrom({','.join(types)})") + abi_encode(
        types, [pm.V2_SAFE, dw, v1_ids, [5000000] * len(v1_ids), b""]
    )
    v2_open = (pm.POSITION_MANAGER, int(pm.V2_OPEN["token_id"]))
    expected = pm._ledger(dw, *rows)
    expected[(v2_open[0], dw, v2_open[1])] += drift
    with pm._safe_world(*rows) as conn:
        conn.balances[(v2_open[0], pm.V2_SAFE, v2_open[1])] += drift
        batches = _top_up(tmp_path, conn)
    v1_batches = [bytes(HexBytes(b.data)) for b in batches if b.to == CTF]
    assert v1_batches == ([v1_batch] if v1_rows else [])
    assert pm._held(conn.balances) == expected


# 10**4 base units is the 0.01-share dust floor
@pytest.mark.parametrize("size,balance", [(10.0, 0), (10.0, 10**4), (0.005, 10**6)])
def test_v2_top_up_dust_floor_on_exact_balance(tmp_path, size, balance) -> None:  # type: ignore[no-untyped-def]
    """A V2 row moves by its exact balance: not at all when that is dust, whatever its rounded size."""
    v2, dw = {**pm.V2_OPEN, "current_size": size}, to_checksum_address(DW)
    token = int(v2["token_id"])
    with pm._safe_world(v2, pm.V1_OPEN) as conn:
        conn.balances[(pm.POSITION_MANAGER, pm.V2_SAFE, token)] = balance
        _top_up(tmp_path, conn)
    holder = dw if balance > 10**4 else pm.V2_SAFE
    expected = {
        **pm._ledger(dw, pm.V1_OPEN),
        (pm.POSITION_MANAGER, holder, token): balance,
    }
    assert pm._held(conn.balances) == pm._held(expected)


def test_v2_position_withdrawal_by_position_id(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """V2 positions move to the DW, the sell loop passes each row's asset ID, and the unsold return to the Safe."""
    sells = []  # the sell is stubbed

    def sell(token_id, amount, **_):  # type: ignore[no-untyped-def]
        sells.append((token_id, amount))
        return {"status": "unmatched", "filled_shares": 0.0}, None

    with pm._safe_world(pm.V2_OPEN, pm.V1_OPEN) as conn:
        _top_up(tmp_path, conn)
        conn.pages[to_checksum_address(DW)] = conn.pages.pop(pm.V2_SAFE)
        list(_make_sell_step(tmp_path, conn, sell).async_act())
    for (dw, _, txs), _ in conn.relayer_proxy.exec_wallet_batch.call_args_list:
        for tx in txs:
            pm._apply_transfer(conn.balances, dw, tx["target"], tx["data"])
    assert sells == [(pm.V2_OPEN["token_id"], 10.0), (pm.V1_OPEN["token_id"], 5.0)]
    assert pm._held(conn.balances) == pm._ledger(pm.V2_SAFE, pm.V2_OPEN, pm.V1_OPEN)


def test_v2_unknown_module_retries_top_up(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """A Safe row that could be V2 with an unknown module fails the read, so the top-up retries instead of finishing."""
    behaviour = _make_behaviour(tmp_path)
    behaviour.context.params.configure_mock(**pm.V2_PARAMS)
    with pm._safe_world(pm.V2_OPEN) as conn:
        conn.tokens_down = True
        pm._wire(behaviour, conn)
        with patch.object(
            PolymarketWithdrawTopUpBehaviour,
            "synchronized_data",
            PropertyMock(return_value=_synced(DW)),
        ):
            behaviour.synchronized_data.safe_contract_address = pm.V2_SAFE
            assert _drive(behaviour).event == Event.NONE.value
    assert behaviour.multisend_batches == []


_FILL = {"token_id": "9", "shares_sold": 1.0, "fill_price": 0.5}
_ERROR = {"token_id": "8", "shares_remaining": 1.0, "reason": "stuck"}
_POSITION = {"asset": "123", "size": 2.0}


def _order(order_id="0xo", token_id="8", shares=2.0, age=0, since=None):  # type: ignore[no-untyped-def]
    """Return an order sent ``age`` seconds ago, by default at the sell-off's start."""
    placed_at = int(time.time()) - age
    return UnresolvedOrder(token_id, shares, since or placed_at, placed_at, order_id)


def _trade(size, timestamp, price=0.4, **changes):  # type: ignore[no-untyped-def]
    """Return a trade that sold ``size`` shares of token 8."""
    trade = {"asset": "8", "side": "SELL", "size": size, "price": price}
    return {**trade, "timestamp": timestamp, **changes}


@pytest.mark.parametrize("wallet", [pm.V2_SAFE, to_checksum_address(DW)])
@pytest.mark.parametrize("row", [pm.V1_OPEN, pm.V2_OPEN])
def test_sold_position_still_listed_keeps_the_result(tmp_path, row, wallet) -> None:  # type: ignore[no-untyped-def]
    """A sale, then a check where the index still lists the sold position."""
    path = tmp_path / CHATUI_PARAM_STORE
    dw = to_checksum_address(DW)
    with pm._safe_world(row) as conn:
        _top_up(tmp_path, conn)
        conn.pages[dw] = conn.pages.pop(pm.V2_SAFE)

        def sell(token_id, amount, **_):  # type: ignore[no-untyped-def]
            conn.balances.clear()
            return {"filled_shares": amount, "filled_usdc": amount / 2}, None

        withdraw = _make_sell_step(tmp_path, conn, sell)
        withdraw.context.state.withdrawal_unsold_positions = frozenset(
            {row["token_id"]}
        )
        list(withdraw.async_act())
        sold = json.loads(path.read_text())
        assert sold["withdrawal_state"] == "complete"
        assert [fill["token_id"] for fill in sold["withdrawal_fills"]] == [
            row["token_id"]
        ]

        conn.pages.update({pm.V2_SAFE: [], dw: [], wallet: [row]})
        check = _make_behaviour(tmp_path)
        check.context.params.configure_mock(**pm.V2_PARAMS)
        pm._wire(check, conn)
        with patch.object(
            PolymarketWithdrawTopUpBehaviour,
            "synchronized_data",
            PropertyMock(return_value=_synced(DW)),
        ):
            assert _drive(check).event == Event.WITHDRAWAL_DONE.value
        list(withdraw.async_act())  # nor does the sell step try to sell it
    assert check.multisend_batches == []
    assert "still in the DepositWallet" not in str(check.context.logger.mock_calls)
    assert json.loads(path.read_text()) == sold


class TestWithdrawalResult:
    """What a check that runs before the sell step does to the withdrawal's result."""

    @staticmethod
    def _check(  # type: ignore[no-untyped-def]
        tmp_path,
        *,
        safe=(),
        dw=(),
        moved=False,
        unsold=(),
        orders=None,
        order_reply=None,
        trades=None,
        with_dw=True,
        had_unreadable=False,
        **store,
    ):
        """Run one check; ``safe`` and ``dw`` are each wallet's read, None if it fails."""
        path = tmp_path / CHATUI_PARAM_STORE
        if store:
            path.write_text(json.dumps(store))
        behaviour = _make_behaviour(tmp_path, with_dw)
        behaviour.context.state.polymarket_unresolved_orders = orders or []
        behaviour.context.state.position_move_submitted = moved
        behaviour.context.state.withdrawal_has_unreadable_position = had_unreadable
        behaviour.context.state.withdrawal_unsold_positions = frozenset(unsold)
        behaviour._record_feed_event = MagicMock()  # type: ignore[method-assign]
        behaviour._build_multisend_data = lambda: _ok()  # type: ignore[method-assign]
        behaviour._build_multisend_safe_tx_hash = lambda: _ok()  # type: ignore[method-assign]

        def send(request_type, params):  # type: ignore[no-untyped-def]
            yield
            if request_type == RequestType.FETCH_ALL_TRADES:
                assert params == {"address": DW}
                return trades
            assert params["onchain"] is True
            positions = dw if params.get("address") == DW else safe
            return None if positions is None else list(positions)

        def send_order_lookup(_payload):  # type: ignore[no-untyped-def]
            yield
            return order_reply

        behaviour._send_polymarket_request = send  # type: ignore[method-assign]
        behaviour.send_polymarket_connection_request = send_order_lookup  # type: ignore[method-assign]
        with patch.multiple(
            PolymarketWithdrawTopUpBehaviour,
            synchronized_data=PropertyMock(return_value=_synced(DW)),
            tx_hex=PropertyMock(return_value="0xsafehash"),
        ):
            event = _drive(behaviour).event
        behaviour.context.feed_calls = behaviour._record_feed_event.call_count
        saved = json.loads(path.read_text())
        return event, saved, behaviour.context.state, behaviour.context

    def test_both_wallets_empty_completes(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """Nothing to sell and no recent move finishes the withdrawal, with no fills."""
        event, store, shared, context = self._check(
            tmp_path, unsold={"8"}, withdrawal_state="armed", withdrawal_fills=[]
        )
        assert event == Event.WITHDRAWAL_DONE.value
        assert store["withdrawal_state"] == "complete"
        assert store["withdrawal_fills"] == []
        assert context.feed_calls == 0
        assert shared.withdrawal_unsold_positions == frozenset()

    @pytest.mark.parametrize("moved", [False, True])
    def test_position_left_in_deposit_wallet_is_not_complete(self, tmp_path, moved) -> None:  # type: ignore[no-untyped-def]
        """Positions only in the DepositWallet leave the status as it is."""
        event, store, shared, context = self._check(
            tmp_path,
            dw=[_POSITION],
            unsold={"123"},
            moved=moved,
            withdrawal_state="armed",
        )
        assert shared.position_move_submitted is False
        assert event == Event.WITHDRAWAL_DONE.value
        assert store == {"withdrawal_state": "armed"}
        assert shared.withdrawal_unsold_positions == {"123"}
        logged = str(context.logger.info.call_args)
        assert DW in logged and "123" in logged

    @pytest.mark.parametrize("state", ["armed", "selling", "errored"])
    def test_recent_move_defers_to_the_next_check(self, tmp_path, state) -> None:  # type: ignore[no-untyped-def]
        """Empty reads right after a move decide nothing; the next check does."""
        before = {
            "withdrawal_state": state,
            "withdrawal_fills": [_FILL],
            "withdrawal_errors": [_ERROR],
        }
        event, store, shared, context = self._check(tmp_path, moved=True, **before)
        assert event == Event.WITHDRAWAL_DONE.value
        assert store == before
        assert shared.position_move_submitted is False
        assert "may not be listed yet" in str(context.logger.info.call_args)

        _, store, _, _ = self._check(tmp_path, moved=shared.position_move_submitted)
        assert store == {
            "withdrawal_state": "complete",
            "withdrawal_fills": [_FILL],
            "withdrawal_errors": [],
        }

    @pytest.mark.parametrize("failed", ["safe", "dw"])
    @pytest.mark.parametrize(
        "state,expected", [("armed", Event.NONE), ("complete", Event.WITHDRAWAL_DONE)]
    )
    def test_failed_read_changes_nothing(  # type: ignore[no-untyped-def]
        self, tmp_path, failed, state, expected
    ) -> None:
        """A failed read is retried at once before ``complete`` and next cycle after it."""
        before = {"withdrawal_state": state, "withdrawal_fills": [_FILL]}
        event, store, shared, context = self._check(
            tmp_path, moved=True, **{failed: None}, **before
        )
        assert event == expected.value
        assert store == before
        wallet = {"safe": "Safe", "dw": "DepositWallet"}[failed]
        assert wallet in str(context.logger.warning.call_args)
        # A failed read is no check, so the move still counts for the retry.
        assert shared.position_move_submitted is True

    def test_finished_sale_is_kept(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """A check that finds nothing leaves a completed sale untouched."""
        before = {"withdrawal_state": "complete", "withdrawal_fills": [_FILL]}
        _, store, _, _ = self._check(tmp_path, **before)
        assert store == before

    def test_found_position_starts_selling(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """A sellable position reopens a finished result and counts as a move."""
        event, store, shared, context = self._check(
            tmp_path,
            safe=[_POSITION],
            unsold={"77"},
            withdrawal_state="complete",
            withdrawal_fills=[_FILL],
            withdrawal_errors=[_ERROR],
        )
        assert event == Event.PREPARE_TX.value
        assert store["withdrawal_state"] == "selling"
        assert store["withdrawal_fills"] == [_FILL]
        assert store["withdrawal_errors"] == []
        assert shared.position_move_submitted is True
        assert shared.withdrawal_unsold_positions == {"77", "123"}

    def test_dust_does_not_hold_back_the_result(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """Dust counts as nothing to sell, even in a row without an asset."""
        _, store, _, context = self._check(
            tmp_path,
            safe=[{"asset": "1", "size": 0.001}, {"size": 0.0}, {"size": 0.01}],
            withdrawal_state="armed",
        )
        assert store["withdrawal_state"] == "complete"
        context.logger.warning.assert_not_called()

    @pytest.mark.parametrize("wallet", ["safe", "dw"])
    @pytest.mark.parametrize(
        "row,shares,field",
        [
            ({"asset": "2", "size": "bad"}, 0.0, "size"),
            ({"asset": "2", "size": "nan"}, 0.0, "size"),
            ({"asset": "2", "size": "inf"}, 0.0, "size"),
            ({"asset": "2", "size": None}, 0.0, "size"),
            ({"asset": "2"}, 0.0, "size"),
            ({"asset": "x", "size": 5.0}, 5.0, "asset"),
            ({"asset": None, "size": 5.0}, 5.0, "asset"),
            ({"size": 5.0}, 5.0, "asset"),
        ],
    )
    def test_unreadable_position_is_not_complete(self, tmp_path, wallet, row, shares, field) -> None:  # type: ignore[no-untyped-def]
        """The wallet still holds something, so the check reports an error."""
        event, store, shared, context = self._check(
            tmp_path, **{wallet: [row]}, unsold={"2"}, withdrawal_state="armed"
        )
        assert event == Event.WITHDRAWAL_DONE.value
        assert store["withdrawal_state"] == "errored"
        (error,) = store["withdrawal_errors"]
        assert error["token_id"] == (row.get("asset") or "")
        assert error["shares_remaining"] == shares
        reason = f"malformed position record (missing or non-numeric {field})"
        assert error["reason"] == reason
        warning = context.logger.warning.call_args.args[0]
        assert "Unreadable position" in warning and reason in warning
        assert shared.withdrawal_unsold_positions == {"2"}

    def test_unreadable_position_keeps_a_finished_result(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """As with a failed read, a completed sale stays as it is."""
        before = {"withdrawal_state": "complete", "withdrawal_fills": [_FILL]}
        _, store, _, _ = self._check(tmp_path, safe=[{"size": "bad"}], **before)
        assert store == before

    @pytest.mark.parametrize("safe", [[{"size": "bad"}], None])
    def test_unreadable_state_keeps_the_result(self, tmp_path, safe) -> None:  # type: ignore[no-untyped-def]
        """A failed read of the state doesn't make the withdrawal unfinished."""
        before = {
            "withdrawal_state": "complete",
            "withdrawal_fills": [_FILL],
            "withdrawal_errors": [_ERROR],
        }
        is_complete = WithdrawalStore.is_complete

        def unreadable(store):  # type: ignore[no-untyped-def]
            with patch.object(store, "_load", return_value=None):
                return is_complete(store)

        with patch.object(WithdrawalStore, "is_complete", unreadable):
            event, store, _, context = self._check(tmp_path, safe=safe, **before)
        assert event == Event.WITHDRAWAL_DONE.value
        assert store == before
        assert context.feed_calls == 0

    def test_unreadable_position_beside_a_sellable_one(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """The sellable one is sold, but the sell step can't finish the withdrawal."""
        event, _, shared, _ = self._check(
            tmp_path,
            safe=[_POSITION, {"asset": "2", "size": "bad"}, {"size": "bad"}],
            withdrawal_state="armed",
        )
        assert event == Event.PREPARE_TX.value
        assert shared.withdrawal_unsold_positions == {"123"}
        assert shared.withdrawal_has_unreadable_position is True

        _, _, shared, _ = self._check(tmp_path, safe=[_POSITION], had_unreadable=True)
        assert shared.withdrawal_has_unreadable_position is False

    def test_no_deposit_wallet_and_empty_safe_completes(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """Without a DepositWallet there is no second wallet to check."""
        event, store, _, _ = self._check(
            tmp_path, with_dw=False, dw=None, withdrawal_state="armed"
        )
        assert event == Event.WITHDRAWAL_DONE.value
        assert store["withdrawal_state"] == "complete"

    def test_no_deposit_wallet_defers_a_sale(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """Only the next cycle can deploy the wallet, so the round must not repeat."""
        event, store, _, _ = self._check(
            tmp_path, with_dw=False, safe=[_POSITION], withdrawal_state="armed"
        )
        assert event == Event.WITHDRAWAL_DONE.value
        assert store == {"withdrawal_state": "armed"}

    def test_unusable_deposit_wallet_record_is_not_complete(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """A recorded wallet that can't be resolved may still hold positions."""
        (tmp_path / DEPOSIT_WALLET_STORE).write_text("{")
        event, store, _, _ = self._check(
            tmp_path, with_dw=False, withdrawal_state="armed"
        )
        assert event == Event.WITHDRAWAL_DONE.value
        assert store == {"withdrawal_state": "armed"}

    @pytest.mark.parametrize(
        "reply",
        [
            None,
            {"error": "down"},
            {"status": "ORDER_STATUS_LIVE"},
            {"status": "ORDER_STATUS_MATCHED", "size_matched": "x"},
            {"status": "ORDER_STATUS_MATCHED", "price": "0.4"},
            {"status": "ORDER_STATUS_MATCHED", "size_matched": "1000000"},
            {"status": "ORDER_STATUS_MATCHED", "size_matched": "0", "price": "0.4"},
        ],
    )
    def test_unresolved_order_is_not_complete(self, tmp_path, reply) -> None:  # type: ignore[no-untyped-def]
        """The order may have sold, so the result stays ``errored``."""
        before = {"withdrawal_state": "errored", "withdrawal_errors": [_ERROR]}
        event, store, shared, context = self._check(
            tmp_path, orders=[_order()], order_reply=reply, **before
        )
        assert event == Event.WITHDRAWAL_DONE.value
        assert store == before
        assert [o.order_id for o in shared.polymarket_unresolved_orders] == ["0xo"]
        if reply and reply.get("status") == "ORDER_STATUS_LIVE":
            assert "status: ORDER_STATUS_LIVE" in str(context.logger.mock_calls)

    def test_order_that_sold_completes_with_its_fill(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """The late fill is recorded and reported to the feed."""
        with patch.object(
            PolymarketWithdrawTopUpBehaviour, "_record_positions_sold"
        ) as record:
            _, store, shared, _ = self._check(
                tmp_path,
                orders=[_order()],
                order_reply={
                    "status": "ORDER_STATUS_MATCHED",
                    "size_matched": "2000000",
                    "price": "0.4",
                },
                unsold={"8", "9"},
                safe=None,
                withdrawal_state="errored",
                withdrawal_errors=[_ERROR],
            )
            assert shared.withdrawal_unsold_positions == {"9"}
            assert shared.polymarket_unresolved_orders == []
            _, store, _, _ = self._check(tmp_path)
        assert store["withdrawal_state"] == "complete"
        assert store["withdrawal_errors"] == []
        (fill,) = store["withdrawal_fills"]
        assert (fill["token_id"], fill["shares_sold"], fill["fill_price"]) == (
            "8",
            2.0,
            0.4,
        )
        record.assert_called_once_with([fill], [], True)

    def test_order_that_did_not_sell_is_dropped(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """A canceled order leaves no fill, and its shares are still expected."""
        _, store, shared, _ = self._check(
            tmp_path,
            orders=[_order()],
            order_reply={"status": "ORDER_STATUS_CANCELED", "size_matched": "0"},
            unsold={"8"},
            moved=True,
            withdrawal_state="errored",
        )
        assert store == {"withdrawal_state": "errored"}
        assert shared.polymarket_unresolved_orders == []
        assert shared.withdrawal_unsold_positions == {"8"}

    @pytest.mark.parametrize(
        "matched,left", [("1000000", {"8"}), ("1980000", {"8"}), ("1995000", set())]
    )
    def test_partly_sold_order_leaves_the_rest_expected(  # type: ignore[no-untyped-def]
        self, tmp_path, matched, left
    ) -> None:
        """Only a remainder below the dust threshold counts as sold."""
        with patch.object(PolymarketWithdrawTopUpBehaviour, "_record_positions_sold"):
            _, store, shared, _ = self._check(
                tmp_path,
                orders=[_order()],
                order_reply={
                    "status": "ORDER_STATUS_MATCHED",
                    "size_matched": matched,
                    "price": "0.4",
                },
                unsold={"8"},
                moved=True,
                withdrawal_state="errored",
            )
        assert store["withdrawal_fills"][0]["shares_sold"] == int(matched) / 10**6
        assert shared.withdrawal_unsold_positions == left

    @pytest.mark.parametrize(
        "first",
        [
            {"status": "ORDER_STATUS_LIVE"},
            {"status": "ORDER_STATUS_MATCHED", "size_matched": "x"},
        ],
    )
    def test_each_order_is_looked_up(self, tmp_path, first) -> None:  # type: ignore[no-untyped-def]
        """One order without an outcome does not hold back the next."""
        behaviour = _make_behaviour(tmp_path)
        orders = [_order("0xa"), _order("0xb", token_id="9", shares=1.0)]
        behaviour.context.state.polymarket_unresolved_orders = orders
        replies = iter(
            [
                first,
                {
                    "status": "ORDER_STATUS_MATCHED",
                    "size_matched": "1000000",
                    "price": "0.4",
                },
            ]
        )

        def send(_payload):  # type: ignore[no-untyped-def]
            yield
            return next(replies)

        behaviour.send_polymarket_connection_request = send  # type: ignore[method-assign]
        list(behaviour._settle_unresolved_orders())

        assert [order.order_id for order in orders] == ["0xa"]
        assert [fill["token_id"] for fill in behaviour._store.fills()] == ["9"]
        logged = str(behaviour.context.logger.mock_calls)
        assert "order 0xa for 8 is still unresolved" in logged

    @pytest.mark.parametrize("order_id", [None, "0xo"])
    @pytest.mark.parametrize("sold,left", [(2.0, set()), (0.5, {"8"}), (0.0, {"8"})])
    def test_old_order_is_settled_from_the_trades(  # type: ignore[no-untyped-def]
        self, tmp_path, order_id, sold, left
    ) -> None:
        """With or without an id, the search ends and records what was sold."""
        order = _order(order_id, age=1000)
        since = order.selling_since
        trades = [
            _trade(sold, since),
            _trade(9.0, since - 5),
            _trade(9.0, since + 5, side="BUY"),
            _trade(9.0, since + 5, asset="7"),
        ]
        with patch.object(PolymarketWithdrawTopUpBehaviour, "_record_positions_sold"):
            _, store, shared, _ = self._check(
                tmp_path,
                orders=[order],
                trades=trades,
                unsold={"8"},
                dw=[_POSITION],
                withdrawal_state="errored",
            )
        fills = [
            (fill["shares_sold"], fill["fill_price"], fill["ts"])
            for fill in store.get("withdrawal_fills", [])
        ]
        assert fills == ([(sold, 0.4, since)] if sold else [])
        assert shared.polymarket_unresolved_orders == []
        assert shared.withdrawal_unsold_positions == left

    def test_recorded_fills_are_not_counted_twice(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """Only what the token's fills since the sell-off don't cover is added."""
        first = _order(None, shares=5.0, age=2000)
        second = _order("0xo", shares=3.0, age=1000)
        since = first.selling_since
        trades = [_trade(2.0, since + 5, price=0.5), _trade(3.0, since + 5)]
        fills = [
            {"token_id": "8", "shares_sold": 7.0, "fill_price": 0.1, "ts": since - 1},
            {"token_id": "8", "shares_sold": 2.0, "fill_price": 0.5, "ts": since},
            {"token_id": "7", "shares_sold": 7.0, "fill_price": 0.1, "ts": since + 5},
        ]
        _, store, shared, _ = self._check(
            tmp_path,
            orders=[first, second],
            trades=trades,
            dw=[_POSITION],
            withdrawal_state="errored",
            withdrawal_fills=fills,
        )
        assert store["withdrawal_fills"][:-1] == fills
        new = store["withdrawal_fills"][-1]
        assert (new["shares_sold"], new["fill_price"]) == (3.0, pytest.approx(0.4))
        assert shared.polymarket_unresolved_orders == []

    @pytest.mark.parametrize(
        "ages,trades", [((1000,), None), ((1000,), [{"asset": "8"}]), ((1000, 0), [])]
    )
    def test_trades_that_decide_nothing_yet(self, tmp_path, ages, trades) -> None:  # type: ignore[no-untyped-def]
        """A failed read, or a recent order of the token, leaves its orders open."""
        _, store, shared, context = self._check(
            tmp_path,
            orders=[_order(None, age=age) for age in ages],
            trades=trades,
            withdrawal_state="errored",
        )
        no_answer = "no answer for the DepositWallet's trades"
        logged = context.logger.warning.call_args_list
        assert any(no_answer in str(call.args[0]) for call in logged) is (
            trades is None
        )
        assert store == {"withdrawal_state": "errored"}
        assert len(shared.polymarket_unresolved_orders) == len(ages)

    @pytest.mark.parametrize("age,is_open", [(599, True), (600, False)])
    def test_trades_decide_after_ten_minutes(self, tmp_path, age, is_open) -> None:  # type: ignore[no-untyped-def]
        """Earlier, the trades may not list everything the order sold yet."""
        with patch.object(time, "time", return_value=10_000.0):
            order = _order(None, age=age)
            _, _, shared, _ = self._check(
                tmp_path, orders=[order], trades=[], withdrawal_state="errored"
            )
        assert bool(shared.polymarket_unresolved_orders) is is_open

    @pytest.mark.parametrize("sold,left", [(3.0, {"8"}), (5.0, set())])
    def test_orders_settled_together_cover_the_largest(  # type: ignore[no-untyped-def]
        self, tmp_path, sold, left
    ) -> None:
        """A retry sells what an earlier order left, so the first order sets the total."""
        orders = [
            _order(None, shares=5.0, age=2000),
            _order(None, shares=3.0, age=1000),
        ]
        _, _, shared, _ = self._check(
            tmp_path,
            orders=orders,
            trades=[_trade(sold, orders[1].placed_at)],
            unsold={"8"},
            dw=[_POSITION],
            withdrawal_state="errored",
        )
        assert shared.withdrawal_unsold_positions == left

    @pytest.mark.parametrize("sizes", [[], [1.0]])
    def test_trades_short_of_the_recorded_fills_decide_nothing(  # type: ignore[no-untyped-def]
        self, tmp_path, sizes
    ) -> None:
        """They don't list every sale yet, so the order may have sold too."""
        order = _order(None, age=1000)
        fill = {**_FILL, "token_id": "8", "shares_sold": 2.0, "ts": order.placed_at}
        before = {"withdrawal_state": "errored", "withdrawal_fills": [fill]}
        _, store, shared, _ = self._check(
            tmp_path,
            orders=[order],
            trades=[_trade(size, order.placed_at) for size in sizes],
            **before,
        )
        assert store == before
        assert shared.polymarket_unresolved_orders == [order]

    @pytest.mark.parametrize(
        "listed,is_open,new",
        [
            (1.995, False, []),
            (2.005, False, []),
            (1.98, True, []),
            (2.02, False, [pytest.approx(0.02)]),
        ],
    )
    def test_rounding_difference_is_no_sale(  # type: ignore[no-untyped-def]
        self, tmp_path, listed, is_open, new
    ) -> None:
        """Trades and recorded fills that differ by less than dust are the same sales."""
        order = _order(None, shares=5.0, age=1000)
        fill = {**_FILL, "token_id": "8", "shares_sold": 2.0, "ts": order.placed_at}
        _, store, shared, _ = self._check(
            tmp_path,
            orders=[order],
            trades=[_trade(listed, order.placed_at, price=0.5)],
            withdrawal_state="errored",
            withdrawal_fills=[fill],
            dw=[_POSITION],
        )
        assert bool(shared.polymarket_unresolved_orders) is is_open
        assert [row["shares_sold"] for row in store["withdrawal_fills"][1:]] == new

    def test_sale_between_the_first_and_last_attempt_is_recorded(  # type: ignore[no-untyped-def]
        self, tmp_path
    ) -> None:
        """The trades are searched, and the fill is dated, from the sell-off's start."""
        now = int(time.time())
        order = _order(None, since=now - 1060, age=1000)
        _, store, _, _ = self._check(
            tmp_path,
            orders=[order],
            trades=[_trade(2.0, now - 1030)],
            withdrawal_state="errored",
            dw=[_POSITION],
        )
        (fill,) = store["withdrawal_fills"]
        assert (fill["shares_sold"], fill["ts"]) == (2.0, now - 1060)

    def test_recovered_fill_has_no_negative_price(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """Recorded fills worth more than the trades leave nothing for the rest."""
        order = _order(None, shares=6.0, age=1000)
        fill = {
            "token_id": "8",
            "shares_sold": 5.0,
            "fill_price": 0.6,
            "ts": order.placed_at,
        }
        _, store, _, context = self._check(
            tmp_path,
            orders=[order],
            trades=[
                _trade(5.0, order.placed_at, price=0.5),
                _trade(1.0, order.placed_at, price=0.1),
            ],
            withdrawal_state="errored",
            withdrawal_fills=[fill],
            dw=[_POSITION],
        )
        new = store["withdrawal_fills"][1]
        assert (new["shares_sold"], new["fill_price"]) == (1.0, 0.0)
        assert "get the price 0" in str(context.logger.warning.call_args_list)

    @pytest.mark.parametrize(
        "token_id,age,is_open",
        [("8", 599, True), ("8", 600, False), ("7", 599, False)],
    )
    def test_recent_fill_keeps_an_older_order_open(self, tmp_path, token_id, age, is_open) -> None:  # type: ignore[no-untyped-def]
        """The listed trade may be the old order's, and the token's fill not listed yet."""
        with patch.object(time, "time", return_value=10_000.0):
            order = _order(None, shares=10.0, age=1000)
            fill = {
                **_FILL,
                "token_id": token_id,
                "shares_sold": 5.0,
                "ts": 10_000 - age,
            }
            _, _, shared, _ = self._check(
                tmp_path,
                orders=[order],
                trades=[_trade(5.0, order.placed_at)],
                withdrawal_state="errored",
                withdrawal_fills=[fill],
                dw=[_POSITION],
            )
        assert bool(shared.polymarket_unresolved_orders) is is_open

    @pytest.mark.parametrize("bad", [{"size": "NaN"}, {"price": "inf"}])
    def test_non_finite_trade_leaves_the_order_open(self, tmp_path, bad) -> None:  # type: ignore[no-untyped-def]
        """It can't be compared with the recorded fills."""
        order = _order(None, age=1000)
        _, store, shared, context = self._check(
            tmp_path,
            orders=[order],
            trades=[{**_trade(1.0, order.placed_at), **bad}],
            withdrawal_state="errored",
        )
        assert store == {"withdrawal_state": "errored"}
        assert shared.polymarket_unresolved_orders == [order]
        assert "non-finite" in str(context.logger.warning.call_args)

    def test_orders_of_two_tokens_are_not_settled_together(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """The mistake fails before any order is forgotten."""
        behaviour = _make_behaviour(tmp_path)
        orders = [_order("0xa"), _order("0xb", token_id="9")]
        behaviour.context.state.polymarket_unresolved_orders = list(orders)
        with pytest.raises(ValueError):
            behaviour._settle(orders, 1.0, 0.5)
        assert behaviour.context.state.polymarket_unresolved_orders == orders

    def test_unreadable_fills_leave_the_order_open(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """Without the recorded fills, a sale could be saved twice."""
        behaviour = _make_behaviour(tmp_path)
        (tmp_path / CHATUI_PARAM_STORE).write_text("{")
        order = _order(None, age=1000)
        behaviour.context.state.polymarket_unresolved_orders = [order]

        def send(*_):  # type: ignore[no-untyped-def]
            yield
            return [_trade(2.0, order.placed_at)]

        behaviour._send_polymarket_request = send  # type: ignore[method-assign]
        with patch.object(behaviour, "_resolve_deposit_wallet", return_value=DW):
            list(behaviour._settle_unresolved_orders())
        assert behaviour.context.state.polymarket_unresolved_orders == [order]
        assert behaviour.context.state.withdrawal_unsaved_records == {}

    def test_no_deposit_wallet_leaves_the_order_open(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """Without the wallet's address its trades can't be read."""
        _, _, shared, context = self._check(
            tmp_path,
            with_dw=False,
            orders=[_order(None, age=1000)],
            trades=[],
            withdrawal_state="errored",
        )
        assert len(shared.polymarket_unresolved_orders) == 1
        assert "address unknown" in str(context.logger.warning.call_args_list)

    def test_unsaved_fill_is_shared_with_the_sell_step(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """The sell step saves a fill that this check could not."""
        behaviour = _make_behaviour(tmp_path)
        with patch.object(behaviour._store, "_write", return_value=False):
            behaviour._record_fill("8", 2.0, 0.4)

        sell_step = _make_behaviour(tmp_path)
        sell_step.context.state = behaviour.context.state
        assert [fill["token_id"] for fill in sell_step._store.fills()] == ["8"]

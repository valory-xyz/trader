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

"""Tests for the withdrawal rounds and behaviours in decision_maker_abci."""

import json
from dataclasses import replace
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    Generator,
    List,
    Literal,
    Optional,
    Sequence,
)
from unittest.mock import MagicMock, PropertyMock, patch

import pytest

from packages.valory.connections.polymarket_client.request_types import RequestType
from packages.valory.connections.polymarket_client.tests import test_connection as pm
from packages.valory.protocols.contract_api import ContractApiMessage
from packages.valory.skills.abstract_round_abci.base import (
    BaseTxPayload,
    CollectSameUntilThresholdRound,
    DegenerateRound,
)
from packages.valory.skills.chatui_abci.models import (
    ChatuiConfig,
    WITHDRAWAL_STATE_COMPLETE,
    WITHDRAWAL_STATE_ERRORED,
    WITHDRAWAL_STATE_SELLING,
)
from packages.valory.skills.decision_maker_abci.behaviours.omen_withdraw import (
    OmenWithdrawBehaviour,
)
from packages.valory.skills.decision_maker_abci.behaviours.omen_withdrawal_base import (
    EXECUTION_FAILURE_TOPIC0,
)
from packages.valory.skills.decision_maker_abci.behaviours.omen_withdrawal_store import (
    OmenWithdrawalStore,
)
from packages.valory.skills.decision_maker_abci.behaviours.polymarket_withdraw import (
    PolymarketWithdrawBehaviour,
)
from packages.valory.skills.decision_maker_abci.behaviours.polymarket_withdrawal_base import (
    DUST_EPSILON,
    TERMINAL_STATUS_MAP,
)
from packages.valory.skills.decision_maker_abci.behaviours.post_omen_withdraw import (
    PostOmenWithdrawBehaviour,
)
from packages.valory.skills.decision_maker_abci.behaviours.round_behaviour import (
    AgentDecisionMakerRoundBehaviour,
)
from packages.valory.skills.decision_maker_abci.models import UnresolvedOrder
from packages.valory.skills.decision_maker_abci.payloads import (
    OmenWithdrawalPayload,
    WithdrawalPayload,
)
from packages.valory.skills.decision_maker_abci.rounds import DecisionMakerAbciApp
from packages.valory.skills.decision_maker_abci.states.base import Event
from packages.valory.skills.decision_maker_abci.states.omen_withdraw import (
    OmenWithdrawRound,
)
from packages.valory.skills.decision_maker_abci.states.polymarket_withdraw import (
    PolymarketWithdrawRound,
)
from packages.valory.skills.decision_maker_abci.states.withdrawal_idle import (
    WithdrawalIdleRound,
)
from packages.valory.skills.market_manager_abci.graph_tooling.utils import (
    WithdrawablePosition,
)

# ---------------------------------------------------------------------------
# Round structural tests
# ---------------------------------------------------------------------------


class TestRoundClasses:
    """The new round classes must inherit from the right framework types."""

    def test_polymarket_withdraw_inherits_collect_same_until_threshold(self) -> None:
        """Verify PolymarketWithdrawRound subclasses CollectSameUntilThresholdRound."""
        assert issubclass(PolymarketWithdrawRound, CollectSameUntilThresholdRound)

    def test_omen_withdraw_inherits_collect_same_until_threshold(self) -> None:
        """Verify OmenWithdrawRound subclasses CollectSameUntilThresholdRound."""
        assert issubclass(OmenWithdrawRound, CollectSameUntilThresholdRound)

    def test_withdrawal_idle_is_degenerate(self) -> None:
        """Verify WithdrawalIdleRound subclasses DegenerateRound (terminal halt)."""
        assert issubclass(WithdrawalIdleRound, DegenerateRound)

    def test_polymarket_withdraw_uses_withdrawal_payload(self) -> None:
        """Verify PolymarketWithdrawRound posts WithdrawalPayload values."""
        assert PolymarketWithdrawRound.payload_class is WithdrawalPayload

    def test_omen_withdraw_uses_omen_withdrawal_payload(self) -> None:
        """Verify OmenWithdrawRound (Safe-multisend submitter) posts ``OmenWithdrawalPayload``."""
        assert OmenWithdrawRound.payload_class is OmenWithdrawalPayload

    def test_polymarket_withdraw_done_event(self) -> None:
        """Verify PolymarketWithdrawRound emits WITHDRAWAL_DONE on consensus."""
        assert PolymarketWithdrawRound.done_event == Event.WITHDRAWAL_DONE

    def test_omen_withdraw_none_event_is_withdrawal_done(self) -> None:
        """The ``none_event`` is the short-circuit terminal — no-op safe halt."""
        assert OmenWithdrawRound.none_event == Event.WITHDRAWAL_DONE


class TestOmenWithdrawRoundEventSwitch:
    """``OmenWithdrawRound.end_block`` reads the payload's ``event`` field.

    The framework's ``TxPreparationRound`` would emit ``Event.DONE`` on
    consensus, but withdrawal needs to dispatch between two branches:
      - PREPARE_TX (tx_hash set, route to tx settlement)
      - WITHDRAWAL_DONE (short-circuit, no tx settles)

    Verified here by stubbing the framework parts ``super().end_block``
    needs (synchronized_data, payload_values_count) so we can exercise
    the override branches directly without spinning up an FSM.
    """

    @staticmethod
    def _build_round(payload_values: tuple) -> OmenWithdrawRound:
        """Construct an ``OmenWithdrawRound`` instance with stubbed framework state."""
        round_ = object.__new__(OmenWithdrawRound)
        sync = MagicMock()
        # `most_voted_payload_values` reads `consensus_threshold` as an int.
        sync.consensus_threshold = 1
        round_._synchronized_data = sync
        round_._previous_round_payload_class = OmenWithdrawalPayload  # noqa: SLF001
        round_._allow_rejoin_payloads = False  # noqa: SLF001
        fake_payload = MagicMock()
        fake_payload.values = payload_values
        round_.collection = {"agent_0": fake_payload}
        round_.block_confirmations = 0
        return round_

    @staticmethod
    def _patch_super_end_block(monkeypatch: Any, event_to_return: Any) -> None:
        """Force ``CollectSameUntilThresholdRound.end_block`` to a fixed return."""

        def fake_end_block(self: Any) -> Any:
            return (self._synchronized_data, event_to_return)  # noqa: SLF001

        monkeypatch.setattr(CollectSameUntilThresholdRound, "end_block", fake_end_block)

    def test_payload_event_prepare_tx_emits_prepare_tx(self, monkeypatch: Any) -> None:
        """Payload `event=PREPARE_TX` -> emits Event.PREPARE_TX (route to settlement)."""
        round_ = self._build_round(
            payload_values=(
                "OmenWithdrawRound",
                "0x" + "ab" * 32,
                False,
                Event.PREPARE_TX.value,
            )
        )
        self._patch_super_end_block(monkeypatch, Event.DONE)

        result = round_.end_block()

        assert result is not None
        _, emitted = result
        assert emitted == Event.PREPARE_TX

    def test_payload_event_withdrawal_done_emits_withdrawal_done(
        self, monkeypatch: Any
    ) -> None:
        """Payload `event=WITHDRAWAL_DONE` -> short-circuits straight to idle."""
        round_ = self._build_round(
            payload_values=(None, None, None, Event.WITHDRAWAL_DONE.value)
        )
        self._patch_super_end_block(monkeypatch, Event.DONE)

        result = round_.end_block()

        assert result is not None
        _, emitted = result
        assert emitted == Event.WITHDRAWAL_DONE

    def test_no_majority_passes_through_untouched(self, monkeypatch: Any) -> None:
        """On NO_MAJORITY the override returns the super result unchanged."""
        round_ = self._build_round(payload_values=(None, None, None, None))
        self._patch_super_end_block(monkeypatch, Event.NO_MAJORITY)

        result = round_.end_block()

        assert result is not None
        _, emitted = result
        assert emitted == Event.NO_MAJORITY

    def test_super_none_short_circuits(self, monkeypatch: Any) -> None:
        """If super().end_block returns None, the override returns None."""
        round_ = self._build_round(payload_values=(None, None, None, None))

        def fake_end_block(self: Any) -> Any:
            return None

        monkeypatch.setattr(CollectSameUntilThresholdRound, "end_block", fake_end_block)

        assert round_.end_block() is None


# ---------------------------------------------------------------------------
# AbciApp wiring
# ---------------------------------------------------------------------------


class TestAbciAppWithdrawalWiring:
    """The DecisionMakerAbciApp must wire the new rounds correctly."""

    def test_polymarket_withdraw_routes_to_idle_on_done(self) -> None:
        """WITHDRAWAL_DONE from PolymarketWithdrawRound enters WithdrawalIdleRound."""
        tx = DecisionMakerAbciApp.transition_function
        assert tx[PolymarketWithdrawRound][Event.WITHDRAWAL_DONE] is WithdrawalIdleRound

    def test_polymarket_withdraw_routes_to_idle_on_round_timeout(self) -> None:
        """WITHDRAWAL_ROUND_TIMEOUT from PolymarketWithdrawRound → WithdrawalIdleRound."""
        tx = DecisionMakerAbciApp.transition_function
        assert (
            tx[PolymarketWithdrawRound][Event.WITHDRAWAL_ROUND_TIMEOUT]
            is WithdrawalIdleRound
        )

    def test_omen_withdraw_routes_to_idle_on_done(self) -> None:
        """WITHDRAWAL_DONE from OmenWithdrawRound enters WithdrawalIdleRound."""
        tx = DecisionMakerAbciApp.transition_function
        assert tx[OmenWithdrawRound][Event.WITHDRAWAL_DONE] is WithdrawalIdleRound

    def test_omen_withdraw_routes_to_idle_on_round_timeout(self) -> None:
        """WITHDRAWAL_ROUND_TIMEOUT from OmenWithdrawRound → WithdrawalIdleRound."""
        tx = DecisionMakerAbciApp.transition_function
        assert (
            tx[OmenWithdrawRound][Event.WITHDRAWAL_ROUND_TIMEOUT] is WithdrawalIdleRound
        )

    def test_post_omen_withdraw_routes_to_idle_on_round_timeout(self) -> None:
        """WITHDRAWAL_ROUND_TIMEOUT from PostOmenWithdrawRound → WithdrawalIdleRound.

        Receipt parsing is deterministic — retrying won't unblock a real
        bug. Mirror the upstream OmenWithdrawRound escape so a persistent
        receipt-side timeout doesn't strand the agent in the round.
        """
        from packages.valory.skills.decision_maker_abci.states.post_omen_withdraw import (
            PostOmenWithdrawRound,
        )

        tx = DecisionMakerAbciApp.transition_function
        assert (
            tx[PostOmenWithdrawRound][Event.WITHDRAWAL_ROUND_TIMEOUT]
            is WithdrawalIdleRound
        )

    def test_withdraw_rounds_use_dedicated_timeout_event(self) -> None:
        """Withdraw rounds emit WITHDRAWAL_ROUND_TIMEOUT, not the generic 30s ROUND_TIMEOUT.

        Sharing ROUND_TIMEOUT would mean the global 30s timer applies to a
        sweep that may legitimately take minutes; the dedicated event lets
        operators tune `withdrawal_round_timeout` independently.
        """
        tx = DecisionMakerAbciApp.transition_function
        assert Event.ROUND_TIMEOUT not in tx[PolymarketWithdrawRound]
        assert Event.ROUND_TIMEOUT not in tx[OmenWithdrawRound]

    def test_withdrawal_round_timeout_default_in_event_to_timeout(self) -> None:
        """The new event has a default seconds value in the AbciApp's timeout map."""
        assert Event.WITHDRAWAL_ROUND_TIMEOUT in DecisionMakerAbciApp.event_to_timeout
        assert DecisionMakerAbciApp.event_to_timeout[Event.WITHDRAWAL_ROUND_TIMEOUT] > 0

    def test_idle_round_has_no_outgoing_transitions(self) -> None:
        """Verify WithdrawalIdleRound is terminal — empty transition map."""
        tx = DecisionMakerAbciApp.transition_function
        assert tx[WithdrawalIdleRound] == {}

    def test_idle_round_in_final_states(self) -> None:
        """Verify WithdrawalIdleRound is registered as a final state of the AbciApp."""
        assert WithdrawalIdleRound in DecisionMakerAbciApp.final_states

    def test_withdraw_rounds_in_initial_states(self) -> None:
        """Both withdraw rounds are initial states (entered cross-skill from the gate)."""
        assert PolymarketWithdrawRound in DecisionMakerAbciApp.initial_states
        assert OmenWithdrawRound in DecisionMakerAbciApp.initial_states

    def test_withdraw_rounds_have_empty_db_pre_conditions(self) -> None:
        """Cross-skill entry needs no pre-existing DB keys for either withdraw round."""
        pre = DecisionMakerAbciApp.db_pre_conditions
        assert pre[PolymarketWithdrawRound] == set()
        assert pre[OmenWithdrawRound] == set()

    def test_idle_round_has_empty_db_post_conditions(self) -> None:
        """Verify WithdrawalIdleRound is terminal with no DB-key post-conditions."""
        post = DecisionMakerAbciApp.db_post_conditions
        assert WithdrawalIdleRound in post
        assert post[WithdrawalIdleRound] == set()


# ---------------------------------------------------------------------------
# Round behaviour registration
# ---------------------------------------------------------------------------


class TestRoundBehaviourRegistration:
    """The new behaviours must be registered with the round behaviour."""

    def test_polymarket_withdraw_behaviour_registered(self) -> None:
        """Ensure PolymarketWithdrawBehaviour is in the registered behaviour set."""
        assert (
            PolymarketWithdrawBehaviour in AgentDecisionMakerRoundBehaviour.behaviours
        )

    def test_omen_withdraw_behaviour_registered(self) -> None:
        """Ensure OmenWithdrawBehaviour is in the registered behaviour set."""
        assert OmenWithdrawBehaviour in AgentDecisionMakerRoundBehaviour.behaviours

    def test_polymarket_withdraw_behaviour_matches_polymarket_withdraw_round(
        self,
    ) -> None:
        """PolymarketWithdrawBehaviour.matching_round is PolymarketWithdrawRound."""
        assert PolymarketWithdrawBehaviour.matching_round is PolymarketWithdrawRound

    def test_omen_withdraw_behaviour_matches_omen_withdraw_round(self) -> None:
        """OmenWithdrawBehaviour.matching_round is OmenWithdrawRound."""
        assert OmenWithdrawBehaviour.matching_round is OmenWithdrawRound


# ---------------------------------------------------------------------------
# Behaviour async_act stubs
# ---------------------------------------------------------------------------


class _TestablePolymarketWithdraw(PolymarketWithdrawBehaviour):
    """Shadows read-only AEA properties for testing."""

    context: Any = None  # type: ignore[assignment]


class _TestableOmenWithdraw(OmenWithdrawBehaviour):
    """Shadows read-only AEA properties for testing."""

    context: Any = None  # type: ignore[assignment]


class _TestablePostOmenWithdraw(PostOmenWithdrawBehaviour):
    """Shadows read-only AEA properties for testing."""

    context: Any = None  # type: ignore[assignment]


CHATUI_PARAM_STORE = "chatui_param_store.json"

# Distinct fixtures for the per-position retry-loop tests.
TOK_A = "161"
TOK_B = "178"
TOK_C = "195"


def _returns(value: Any) -> Generator[None, None, Any]:
    """Return ``value`` from a one-step generator."""
    yield
    return value


def _drive(generator: "Generator[Any, Any, Any]") -> Any:
    """Run a generator to its end and return its value."""
    try:
        while True:
            next(generator)
    except StopIteration as stop:
        return stop.value


def _open_orders(behaviour: Any) -> List[Any]:
    """Return the id, token and shares of each order without an outcome."""
    orders = behaviour.context.state.polymarket_unresolved_orders
    return [(order.order_id, order.token_id, order.shares) for order in orders]


def _seed_store(store_path: Path, **overrides: Any) -> Path:
    """Drop a chatui_param_store.json into ``store_path`` with minimal fields."""
    base = {
        "withdrawal_mode": True,
        "withdrawal_state": "armed",
        "withdrawal_fills": [],
        "withdrawal_errors": [],
    }
    base.update(overrides)
    f = store_path / CHATUI_PARAM_STORE
    f.write_text(json.dumps(base))
    return f


def _read_store(store_path: Path) -> Dict[str, Any]:
    """Load the JSON store at ``store_path/CHATUI_PARAM_STORE``."""
    with open(store_path / CHATUI_PARAM_STORE, "r") as fh:
        return json.load(fh)


def _make_position(
    token_id: str = TOK_A,
    size: float = 100.0,
    redeemable: bool = False,
    neg_risk: bool = False,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Mimic the Polymarket data-API positions schema."""
    p = {
        "asset": token_id,
        "size": size,
        "redeemable": redeemable,
        "negativeRisk": neg_risk,
        "conditionId": f"cond_{token_id}",
    }
    if extra:
        p.update(extra)
    return p


def _make_behaviour(
    tmp_path: Path,
    backoff: Optional[List[int]] = None,
    max_attempts: Optional[int] = None,
) -> "_TestablePolymarketWithdraw":
    """Build a behaviour with mocked context / params and a tmp store path.

    The schedule contract is ``len(backoff) == max_attempts - 1`` (one sleep
    per inter-attempt gap). When ``max_attempts`` is omitted it's derived as
    ``len(backoff) + 1``, matching the production validation.

    :param tmp_path: pytest-supplied tmp directory used as the store path.
    :param backoff: inter-attempt sleep schedule.
    :param max_attempts: total FAK attempts; defaults to ``len(backoff) + 1``.
    :return: a fresh testable behaviour instance.
    """
    if backoff is None:
        backoff = [10, 30]
    if max_attempts is None:
        max_attempts = len(backoff) + 1
    behaviour = object.__new__(_TestablePolymarketWithdraw)
    behaviour.context = MagicMock()  # type: ignore[assignment]
    behaviour.context.agent_address = "agent_x"
    behaviour.context.params.store_path = tmp_path
    behaviour.context.params.withdrawal_max_fak_attempts = max_attempts
    behaviour.context.params.withdrawal_fak_backoff_s = backoff
    behaviour.context.state.positions_sold_recorded = False
    behaviour.context.state.withdrawal_unsold_positions = frozenset()
    behaviour.context.state.withdrawal_has_unreadable_position = False
    behaviour.context.state.withdrawal_unsaved_records = {}
    behaviour.context.state.polymarket_unresolved_orders = []
    behaviour.context.state.polymarket_unanswered_sells = {}
    return behaviour


def _wire_helpers(
    behaviour: "_TestablePolymarketWithdraw",
    captured_payload: Dict[str, Any],
    captured_sleep: List[int],
) -> None:
    """Stub finish_behaviour + sleep so async_act can be exhausted in-process.

    :param behaviour: the testable behaviour instance to patch in place.
    :param captured_payload: mutable dict the fake finish writes the payload into.
    :param captured_sleep: mutable list the fake sleep appends backoff seconds to.
    """

    def fake_finish(payload: BaseTxPayload) -> Generator[Any, None, None]:
        captured_payload["payload"] = payload
        yield

    def fake_sleep(s: float) -> Generator[Any, None, None]:
        captured_sleep.append(int(s))
        yield

    behaviour.finish_behaviour = fake_finish  # type: ignore[method-assign,assignment]
    behaviour.sleep = fake_sleep  # type: ignore[method-assign,assignment]


def _make_request_router(
    *,
    fetch_responses: Optional[List[Any]] = None,
    sell_responses: Optional[List[Any]] = None,
    get_order_responses: Optional[List[Any]] = None,
) -> "tuple[Callable[[Dict[str, Any]], Generator[None, None, Any]], List[Dict[str, Any]]]":  # noqa: E501
    """Build a fake send_polymarket_connection_request that pops by request_type.

    Each kw list is a queue: the request handler pops the head per call. ``None``
    in a queue means "the connection returned None" (timeout / dispatch failure).

    :param fetch_responses: queue of FETCH_ALL_POSITIONS responses.
    :param sell_responses: queue of SELL_POSITION responses.
    :param get_order_responses: queue of GET_ORDER responses (for cooperative
        poll loops driven by the behaviour after a ``delayed`` sell response).
    :return: a `(router_fn, sent_payloads_list)` tuple.
    """
    fetch = list(fetch_responses or [])
    sell = list(sell_responses or [])
    get_order = list(get_order_responses or [])
    sent_payloads: List[Dict[str, Any]] = []

    def _router(payload: Dict[str, Any]) -> Any:
        sent_payloads.append(payload)
        rt = payload.get("request_type")
        if rt == RequestType.FETCH_ALL_POSITIONS.value:
            return fetch.pop(0) if fetch else None
        if rt == RequestType.SELL_POSITION.value:
            return sell.pop(0) if sell else None
        if rt == RequestType.GET_ORDER.value:
            return get_order.pop(0) if get_order else None
        raise AssertionError(f"unexpected request_type: {rt}")

    def gen_router(payload: Dict[str, Any]) -> Generator[None, None, Any]:
        yield
        return _router(payload)

    return gen_router, sent_payloads


class TestPolymarketWithdrawBehaviourSellLoop:
    """Phase-3 tests for the real PolymarketWithdrawBehaviour."""

    def test_empty_positions_completes_without_records(self, tmp_path: Path) -> None:
        """Refresh OK + zero unredeemable positions → state goes complete, no records."""
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path)
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        router, _ = _make_request_router(
            fetch_responses=[[]],  # empty list of positions
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == WITHDRAWAL_STATE_COMPLETE
        assert store["withdrawal_fills"] == []
        assert store["withdrawal_errors"] == []
        assert isinstance(captured_payload["payload"], WithdrawalPayload)
        # No backoffs needed.
        assert captured_sleep == []

    def test_pre_existing_errors_dont_taint_clean_sweep(self, tmp_path: Path) -> None:
        """Stale errors from a prior sweep must not flip a clean sweep; its fills stay.

        :param tmp_path: pytest-supplied tmp directory used as the store path.
        """
        # Seed with pre-existing errors and fills from a "prior" sweep.
        _seed_store(
            tmp_path,
            withdrawal_fills=[
                {
                    "token_id": "old-x",
                    "shares_sold": 1.0,
                    "fill_price": 0.5,
                    "ts": 1,
                }  # nosec B105
            ],
            withdrawal_errors=[
                {
                    "token_id": "old-y",
                    "shares_remaining": 2.0,
                    "reason": "old",
                    "ts": 2,
                }  # nosec B105
            ],
        )
        behaviour = _make_behaviour(tmp_path)
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        # This sweep: one position, fills cleanly, no errors added.
        positions = [_make_position(TOK_A, size=10.0)]
        sell_resp = {
            "order_id": "o-1",
            "status": "matched",
            "filled_shares": 10.0,
            "filled_usdc": 4.0,
            "fill_price": 0.4,
            "raw": {},
        }
        router, _ = _make_request_router(
            fetch_responses=[positions],
            sell_responses=[sell_resp],
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        store = _read_store(tmp_path)
        # Final state reflects THIS sweep — no errors → complete.
        assert store["withdrawal_state"] == WITHDRAWAL_STATE_COMPLETE
        fills = [f["token_id"] for f in store["withdrawal_fills"]]
        assert fills == ["old-x", TOK_A]
        assert store["withdrawal_errors"] == []

    @pytest.mark.parametrize(
        "size,expected_outcome",
        [
            (0.009, "filtered"),  # below DUST_EPSILON=0.01 → drop
            (0.01, "filtered"),  # exactly at boundary, `<=` includes
            (0.011, "kept"),  # just above boundary → sell
        ],
    )
    def test_filter_sellable_dust_boundary(
        self, tmp_path: Path, size: float, expected_outcome: str
    ) -> None:
        """``DUST_EPSILON=0.01`` boundary check on the position filter.

        Falsifiable against a flipped comparator (`<` vs `<=`) or a moved
        threshold value: the ``0.01`` case would change buckets.

        :param tmp_path: pytest-supplied tmp directory used as the store path.
        :param size: the position size to filter.
        :param expected_outcome: ``"filtered"`` or ``"kept"``.
        """
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path)
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        positions = [_make_position(TOK_A, size=size)]
        # The sell response is only consumed if the position passes the filter.
        sell_resp = {
            "order_id": "o-1",
            "status": "matched",
            "filled_shares": size,
            "filled_usdc": size * 0.5,
            "fill_price": 0.5,
            "raw": {},
        }
        router, sent = _make_request_router(
            fetch_responses=[positions],
            sell_responses=[sell_resp],
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        sell_payloads = [p for p in sent if p["request_type"] == "sell_position"]
        if expected_outcome == "filtered":
            assert len(sell_payloads) == 0
        else:
            assert len(sell_payloads) == 1

    @pytest.mark.parametrize(
        "residual_after_partial,expected_outcome",
        [
            (0.005, "success"),  # well below dust → success path
            (0.015, "retry"),  # well above dust → continue to next attempt
        ],
    )
    def test_residual_dust_boundary(
        self,
        tmp_path: Path,
        residual_after_partial: float,
        expected_outcome: str,
    ) -> None:
        """``DUST_EPSILON=0.01`` boundary check on the per-position success path.

        The first sell fills `(size - residual_after_partial)` shares; the
        success-path check ``residual <= DUST_EPSILON`` decides whether to
        record the fill or continue to a second FAK attempt. Tested with
        values clearly above and below the threshold rather than exactly
        at it, since ``size - filled`` is subject to float drift (e.g.
        ``1.0 - 0.99 = 0.010000000000000009``) which makes the exact-0.01
        boundary case unreliable to reproduce in a black-box behaviour test.
        Falsifiable against a flipped comparator at obviously-above /
        obviously-below values.

        :param tmp_path: pytest-supplied tmp directory used as the store path.
        :param residual_after_partial: the residual the test contrives.
        :param expected_outcome: ``"success"`` or ``"retry"``.
        """
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path, backoff=[1])
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        size = 1.0
        partial_filled = size - residual_after_partial
        partial_resp = {
            "order_id": "o-1",
            "status": "matched",
            "filled_shares": partial_filled,
            "filled_usdc": partial_filled * 0.5,
            "fill_price": 0.5,
            "raw": {},
        }
        # Second response only consumed on retry path.
        no_match = {
            "order_id": "o-2",
            "status": "unmatched",
            "filled_shares": 0.0,
            "filled_usdc": 0.0,
            "fill_price": 0.0,
            "raw": {},
        }
        positions = [_make_position(TOK_A, size=size)]
        router, sent = _make_request_router(
            fetch_responses=[positions],
            sell_responses=[partial_resp, no_match],
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        sell_payloads = [p for p in sent if p["request_type"] == "sell_position"]
        if expected_outcome == "success":
            # Success path → only one SELL, no retry.
            assert len(sell_payloads) == 1
            store = _read_store(tmp_path)
            assert len(store["withdrawal_fills"]) == 1
        else:
            # Retry path → two SELLs (initial + retry).
            assert len(sell_payloads) == 2

    def test_filters_out_redeemable_and_zero_size(self, tmp_path: Path) -> None:
        """Redeemable positions and dust (<=0) are dropped; only the real ones sell."""
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path)
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        positions = [
            _make_position(TOK_A, size=100.0, redeemable=False),
            _make_position(TOK_B, size=50.0, redeemable=True),  # dropped
            _make_position(TOK_C, size=0.0, redeemable=False),  # dropped (dust)
        ]
        sell_resp = {
            "order_id": "o-1",
            "status": "matched",
            "filled_shares": 100.0,
            "filled_usdc": 43.0,
            "fill_price": 0.43,
            "raw": {},
            "signed_order_json": None,
        }
        router, sent = _make_request_router(
            fetch_responses=[positions],
            sell_responses=[sell_resp],
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        # Only one SELL was issued — for TOK_A.
        sell_payloads = [p for p in sent if p["request_type"] == "sell_position"]
        assert len(sell_payloads) == 1
        assert sell_payloads[0]["params"]["token_id"] == TOK_A

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == WITHDRAWAL_STATE_COMPLETE
        assert len(store["withdrawal_fills"]) == 1
        assert store["withdrawal_fills"][0]["token_id"] == TOK_A
        assert store["withdrawal_fills"][0]["shares_sold"] == 100.0
        assert store["withdrawal_errors"] == []

    def test_drops_position_missing_asset(self, tmp_path: Path) -> None:
        """A position without an ``asset`` field cannot be sold; record an error."""
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path)
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        positions = [
            _make_position(TOK_A, size=100.0),
            {"size": 50.0, "redeemable": False},  # missing asset
        ]
        sell_resp = {
            "order_id": "o-1",
            "status": "matched",
            "filled_shares": 100.0,
            "filled_usdc": 43.0,
            "fill_price": 0.43,
            "raw": {},
            "signed_order_json": None,
        }
        router, sent = _make_request_router(
            fetch_responses=[positions],
            sell_responses=[sell_resp],
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        store = _read_store(tmp_path)
        # The malformed entry got recorded as an error; the well-formed one filled.
        assert len(store["withdrawal_fills"]) == 1
        assert len(store["withdrawal_errors"]) == 1
        assert "malformed" in store["withdrawal_errors"][0]["reason"].lower()
        # Final state is errored because there's at least one error record.
        assert store["withdrawal_state"] == WITHDRAWAL_STATE_ERRORED
        assert behaviour.context.state.withdrawal_unsold_positions == frozenset()

    def test_single_position_full_fill_first_attempt(self, tmp_path: Path) -> None:
        """One position, one FAK call, one fill record, state complete."""
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path)
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        positions = [_make_position(TOK_A, size=100.0)]
        sell_resp = {
            "order_id": "o-1",
            "status": "matched",
            "filled_shares": 100.0,
            "filled_usdc": 43.0,
            "fill_price": 0.43,
            "raw": {},
            "signed_order_json": "abc",
        }
        router, sent = _make_request_router(
            fetch_responses=[positions],
            sell_responses=[sell_resp],
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        # Only one sell was needed.
        sell_payloads = [p for p in sent if p["request_type"] == "sell_position"]
        assert len(sell_payloads) == 1
        # No backoff was ever invoked.
        assert captured_sleep == []

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == WITHDRAWAL_STATE_COMPLETE
        assert len(store["withdrawal_fills"]) == 1
        fill = store["withdrawal_fills"][0]
        assert fill["token_id"] == TOK_A
        assert fill["shares_sold"] == 100.0
        assert fill["fill_price"] == pytest.approx(0.43)
        assert store["withdrawal_errors"] == []

    def test_sub_one_percent_residual_treated_as_dust(self, tmp_path: Path) -> None:
        """Tiny float residuals from a near-full FAK match → recorded as complete.

        Verified against a live partial fill on Polygon mainnet: a 9.6956
        position filled at 9.69 (residual 0.0056) made the next FAK attempt
        round its maker/taker amounts to zero, which the CLOB rejects with
        ``invalid amounts, maker and taker amount must be higher than 0``.
        At <0.01 shares of any realistic CTF price the residual is sub-cent
        of stuck value; treat the position as fully sold and record one fill.

        :param tmp_path: pytest-supplied tmp directory used as the store path.
        """
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path, backoff=[1, 1])
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        positions = [_make_position(TOK_A, size=9.6956)]
        # First attempt fills 9.69; residual = 0.0056 (well under 1% but
        # well over the previous 1e-6 dust epsilon).
        first_attempt: Dict[str, Any] = {
            "order_id": "o-1",
            "status": "matched",
            "filled_shares": 9.69,
            "filled_usdc": 0.39729,
            "fill_price": 0.041,
            "raw": {},
            "signed_order_json": "s",
        }
        router, sent = _make_request_router(
            fetch_responses=[positions],
            sell_responses=[first_attempt],  # NO second attempt should occur
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        # Only one SELL was issued — the dust residual short-circuited the loop.
        sell_payloads = [p for p in sent if p["request_type"] == "sell_position"]
        assert len(sell_payloads) == 1

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == WITHDRAWAL_STATE_COMPLETE
        assert len(store["withdrawal_fills"]) == 1
        assert store["withdrawal_errors"] == []
        fill = store["withdrawal_fills"][0]
        assert fill["shares_sold"] == 9.69
        assert fill["fill_price"] == pytest.approx(0.041)

    def test_each_partial_fill_is_recorded(self, tmp_path: Path) -> None:
        """Each attempt's fill is saved on its own, so a timeout can't lose it."""
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path, backoff=[1, 1])
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        positions = [_make_position(TOK_A, size=100.0)]
        sell_responses = [
            {
                "order_id": "o-1",
                "status": "matched",
                "filled_shares": 60.0,
                "filled_usdc": 24.0,
                "fill_price": 0.40,
                "raw": {},
                "signed_order_json": "s1",
            },
            {
                "order_id": "o-2",
                "status": "matched",
                "filled_shares": 30.0,
                "filled_usdc": 15.0,
                "fill_price": 0.50,
                "raw": {},
                "signed_order_json": "s2",
            },
            {
                "order_id": "o-3",
                "status": "matched",
                "filled_shares": 10.0,
                "filled_usdc": 6.0,
                "fill_price": 0.60,
                "raw": {},
                "signed_order_json": "s3",
            },
        ]
        router, sent = _make_request_router(
            fetch_responses=[positions],
            sell_responses=sell_responses,
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        # Three sells, each with the residual amount.
        sell_payloads = [p for p in sent if p["request_type"] == "sell_position"]
        assert [p["params"]["amount"] for p in sell_payloads] == [100.0, 40.0, 10.0]

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == WITHDRAWAL_STATE_COMPLETE
        fills = [
            (fill["shares_sold"], fill["fill_price"])
            for fill in store["withdrawal_fills"]
        ]
        assert fills == [(60.0, 0.4), (30.0, 0.5), (10.0, 0.6)]
        assert store["withdrawal_errors"] == []

    def test_no_cached_signed_order_is_ever_forwarded(self, tmp_path: Path) -> None:
        """No SELL_POSITION request carries a ``cached_signed_order_json`` param.

        The behaviour deliberately re-signs every retry: the CLOB rejects
        resubmissions of an already-acknowledged signed order with
        ``order ... is invalid. Duplicated.``, so caching is actively
        harmful for FAK kills.

        :param tmp_path: pytest-supplied tmp directory used as the store path.
        """
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path, backoff=[1, 1])
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        positions = [_make_position(TOK_A, size=100.0)]
        # Three error responses force three sell attempts.
        err_responses: List[Optional[Dict[str, Any]]] = [
            {"error": "transient 1"},
            {"error": "transient 2"},
            {"error": "transient 3"},
        ]
        router, sent = _make_request_router(
            fetch_responses=[positions],
            sell_responses=err_responses,
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        sell_payloads = [p for p in sent if p["request_type"] == "sell_position"]
        assert len(sell_payloads) == 3
        for payload in sell_payloads:
            assert "cached_signed_order_json" not in payload["params"]

    def test_residual_after_max_attempts_records_error(self, tmp_path: Path) -> None:
        """Three failed FAKs (no fill) → one error record with full residual."""
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path, backoff=[1, 1])
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        positions = [_make_position(TOK_A, size=100.0)]
        # Three tries, all return zero-filled (status "live", not an SDK error).
        zero_resp = {
            "order_id": "live-1",
            "status": "live",
            "filled_shares": 0.0,
            "filled_usdc": 0.0,
            "fill_price": 0.0,
            "raw": {},
            "signed_order_json": "s",
        }
        router, _ = _make_request_router(
            fetch_responses=[positions],
            sell_responses=[zero_resp, zero_resp, zero_resp],
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == WITHDRAWAL_STATE_ERRORED
        assert store["withdrawal_fills"] == []
        assert len(store["withdrawal_errors"]) == 1
        err = store["withdrawal_errors"][0]
        assert err["token_id"] == TOK_A
        assert err["shares_remaining"] == 100.0
        assert "no liquidity" in err["reason"].lower()
        # Two backoff sleeps between three attempts.
        assert captured_sleep == [1, 1]

    def test_partial_then_stuck_records_fill_and_residual_error(
        self, tmp_path: Path
    ) -> None:
        """Partial filled then stuck — one fill row AND one residual error row.

        :param tmp_path: pytest-supplied tmp directory used as the store path.
        """
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path, backoff=[1, 1])
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        positions = [_make_position(TOK_A, size=100.0)]
        sell_responses = [
            {
                "order_id": "o-1",
                "status": "matched",
                "filled_shares": 40.0,
                "filled_usdc": 16.0,
                "fill_price": 0.40,
                "raw": {},
                "signed_order_json": "s1",
            },
            {
                "order_id": "live-2",
                "status": "live",
                "filled_shares": 0.0,
                "filled_usdc": 0.0,
                "fill_price": 0.0,
                "raw": {},
                "signed_order_json": "s2",
            },
            {
                "order_id": "live-3",
                "status": "live",
                "filled_shares": 0.0,
                "filled_usdc": 0.0,
                "fill_price": 0.0,
                "raw": {},
                "signed_order_json": "s3",
            },
        ]
        router, _ = _make_request_router(
            fetch_responses=[positions],
            sell_responses=sell_responses,
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == WITHDRAWAL_STATE_ERRORED
        # Both rows present: 40-share fill, 60-share residual error.
        assert len(store["withdrawal_fills"]) == 1
        fill = store["withdrawal_fills"][0]
        assert fill["token_id"] == TOK_A
        assert fill["shares_sold"] == pytest.approx(40.0)
        assert fill["fill_price"] == pytest.approx(0.40)
        assert len(store["withdrawal_errors"]) == 1
        err = store["withdrawal_errors"][0]
        assert err["token_id"] == TOK_A
        # Residual = 100 - 40 = 60.
        assert err["shares_remaining"] == 60.0

    def test_top_level_positions_failure_records_top_level_error(
        self, tmp_path: Path
    ) -> None:
        """Refresh OK but positions API fails 3x → one top-level error, state errored."""
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path, backoff=[1, 1])
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        # ``_finish`` re-fetches positions for the locked-funds snapshot —
        # stub it out so the FETCH_ALL_POSITIONS count isolates the retry
        # helper rather than mixing in the post-sweep snapshot fetch.
        def fake_snapshot() -> Generator[Any, None, None]:
            yield

        behaviour._snapshot_locked_funds = fake_snapshot  # type: ignore[method-assign,assignment]

        # All three fetch attempts return an error dict.
        err = {"error": "502 bad gateway"}
        router, sent = _make_request_router(
            fetch_responses=[err, err, err],
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == WITHDRAWAL_STATE_ERRORED
        assert store["withdrawal_fills"] == []
        assert len(store["withdrawal_errors"]) == 1
        rec = store["withdrawal_errors"][0]
        assert rec["token_id"] == ""  # top-level error sentinel
        assert "fetch_positions" in rec["reason"].lower()
        # The top-level retry must run ``max_attempts`` attempts (== 3 with
        # the default backoff=[1, 1]) and sleep once per inter-attempt gap
        # (== 2 sleeps). Pinned to catch a regression to ``enumerate(backoff)``
        # which silently drops one attempt.
        sent_fetches = [
            p
            for p in sent
            if p.get("request_type") == RequestType.FETCH_ALL_POSITIONS.value
        ]
        assert len(sent_fetches) == 3
        assert captured_sleep == [1, 1]

    @pytest.mark.parametrize("max_attempts", [2, 3, 4])
    def test_top_level_retry_attempts_match_max_attempts(
        self, tmp_path: Path, max_attempts: int
    ) -> None:
        """Top-level retry must run exactly ``max_attempts`` attempts.

        Mirrors the per-position retry's contract — same
        ``withdrawal_max_fak_attempts`` knob, same call count. Falsifiable:
        reverting the loop to ``enumerate(backoff)`` drops one attempt and
        fails every parametrized case.

        :param tmp_path: pytest-supplied tmp directory used as the store path.
        :param max_attempts: total FAK attempts to drive through the helper.
        """
        _seed_store(tmp_path)
        backoff = [1] * (max_attempts - 1)
        behaviour = _make_behaviour(
            tmp_path, backoff=backoff, max_attempts=max_attempts
        )
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        def fake_snapshot() -> Generator[Any, None, None]:
            yield

        behaviour._snapshot_locked_funds = fake_snapshot  # type: ignore[method-assign,assignment]

        err = {"error": "boom"}
        router, sent = _make_request_router(
            fetch_responses=[err] * max_attempts,
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        sent_fetches = [
            p
            for p in sent
            if p.get("request_type") == RequestType.FETCH_ALL_POSITIONS.value
        ]
        assert len(sent_fetches) == max_attempts
        assert len(captured_sleep) == max_attempts - 1

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == WITHDRAWAL_STATE_ERRORED
        assert len(store["withdrawal_errors"]) == 1
        assert store["withdrawal_errors"][0]["token_id"] == ""

    @pytest.mark.parametrize(
        "row,token_id,shares",
        [
            ({"size": 50.0}, "", 50.0),
            ({"size": "bad"}, "", 0.0),
            ({"asset": "x", "size": 5.0}, "x", 5.0),
        ],
    )
    def test_only_malformed_positions_yields_errored_state(
        self, tmp_path: Path, row: Dict[str, Any], token_id: str, shares: float
    ) -> None:
        """All input positions malformed → no sellables, errors recorded, state errored."""
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path)
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        router, sent = _make_request_router(
            fetch_responses=[[{**row, "redeemable": False}]],
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        assert "sell_position" not in {request["request_type"] for request in sent}
        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == WITHDRAWAL_STATE_ERRORED
        assert store["withdrawal_fills"] == []
        (error,) = store["withdrawal_errors"]
        assert (error["token_id"], error["shares_remaining"]) == (token_id, shares)

    def test_filter_drops_position_with_non_numeric_size(self, tmp_path: Path) -> None:
        """Position with a non-numeric ``size`` field is recorded as a malformed error."""
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path)
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        positions = [
            {"asset": TOK_A, "size": "not-a-number", "redeemable": False},
        ]
        router, _ = _make_request_router(
            fetch_responses=[positions],
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == WITHDRAWAL_STATE_ERRORED
        assert any(
            "non-numeric size" in e["reason"] for e in store["withdrawal_errors"]
        )

    def test_fetch_positions_none_response_treated_as_error(
        self, tmp_path: Path
    ) -> None:
        """Connection returning ``None`` from FETCH_ALL_POSITIONS → top-level error."""
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path, backoff=[1, 1])
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        router, _ = _make_request_router(
            fetch_responses=[None, None, None],
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == WITHDRAWAL_STATE_ERRORED
        assert any(
            "fetch_positions" in e["reason"].lower() for e in store["withdrawal_errors"]
        )

    def test_sell_none_response_treated_as_error(self, tmp_path: Path) -> None:
        """Connection returning ``None`` from SELL_POSITION → per-position error.

        :param tmp_path: pytest-supplied tmp directory used as the store path.
        """
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path, backoff=[1, 1])
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        positions = [_make_position(TOK_A, size=100.0)]
        router, _ = _make_request_router(
            fetch_responses=[positions],
            sell_responses=[None, None, None],
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == WITHDRAWAL_STATE_ERRORED
        assert any(
            e["token_id"] == TOK_A and "no response" in e["reason"]
            for e in store["withdrawal_errors"]
        )

    def test_stuck_reason_distinguishes_sdk_error(self, tmp_path: Path) -> None:
        """When the last attempt errored, the stuck reason quotes the SDK message."""
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path, backoff=[1, 1])
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        positions = [_make_position(TOK_A, size=100.0)]
        # All three attempts return errors — final SDK error message dominates.
        err_responses: List[Optional[Dict[str, Any]]] = [
            {"error": "rate limited"},
            {"error": "rate limited"},
            {"error": "circuit broken"},
        ]
        router, _ = _make_request_router(
            fetch_responses=[positions],
            sell_responses=err_responses,
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        store = _read_store(tmp_path)
        err = store["withdrawal_errors"][0]
        assert "sdk error" in err["reason"].lower()
        assert "circuit broken" in err["reason"]

    def test_unsaved_error_still_ends_errored(self, tmp_path: Path) -> None:
        """A sell error that could not be saved is not taken for a success."""
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path, backoff=[])
        _wire_helpers(behaviour, {}, [])
        router, _ = _make_request_router(
            fetch_responses=[[_make_position(TOK_A)]], sell_responses=[None]
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]
        record_error = behaviour._record_error

        def failing_disk(*args: Any) -> None:
            with patch.object(behaviour._store, "_write", return_value=False):
                record_error(*args)

        behaviour._record_error = failing_disk  # type: ignore[method-assign,assignment]
        list(behaviour.async_act())

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == WITHDRAWAL_STATE_ERRORED
        assert [e["token_id"] for e in store["withdrawal_errors"]] == [TOK_A]

    def test_unreadable_store_is_left_alone(self, tmp_path: Path) -> None:
        """A sweep never writes over a settings file it can't read."""
        path = tmp_path / CHATUI_PARAM_STORE
        path.write_text('{"trading_strategy": "ris')
        behaviour = _make_behaviour(tmp_path)
        _wire_helpers(behaviour, {}, [])
        router, _ = _make_request_router(fetch_responses=[[]])
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        assert path.read_text() == '{"trading_strategy": "ris'
        assert "state ->" not in str(behaviour.context.logger.info.call_args_list)

    def test_state_transitions_to_selling_at_entry(self, tmp_path: Path) -> None:
        """Behaviour must persist ``selling`` to disk before doing any work."""
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path)
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        observed_states: List[str] = []

        def gen_router(payload: Dict[str, Any]) -> Generator[None, None, Any]:
            yield
            # Snapshot the on-disk state at the moment of the first request.
            observed_states.append(_read_store(tmp_path)["withdrawal_state"])
            if payload["request_type"] == RequestType.FETCH_ALL_POSITIONS.value:
                return []  # empty positions → behaviour completes cleanly
            raise AssertionError(f"unexpected request_type: {payload['request_type']}")

        behaviour.send_polymarket_connection_request = gen_router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        assert observed_states[0] == WITHDRAWAL_STATE_SELLING

    def test_in_flight_response_defers_no_fill_records_deferred_error(
        self, tmp_path: Path
    ) -> None:
        """Cooperative poll exhaustion records in-flight error; no FAK retry.

        Connection returns ``delayed`` immediately on post_order; behaviour
        drives the cooperative GET_ORDER poll loop. When every poll returns
        a non-terminal LIVE status the loop exhausts and records a deferred
        in-flight error. The behaviour must NOT FAK-retry within this sweep
        — retrying with the full residual would race the in-flight match.

        :param tmp_path: pytest-supplied tmp directory used as the store path.
        """
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path, backoff=[1, 1])
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        positions = [_make_position(TOK_A, size=2.4381)]
        delayed_resp = {
            "order_id": "0xpending",
            "status": "delayed",
            "filled_shares": 0.0,
            "filled_usdc": 0.0,
            "fill_price": 0.0,
            "raw": {},
        }
        # Provide three sell responses but only one should be consumed:
        # the cooperative poll exhausts → in-flight error → no FAK retry.
        live_get_order = {
            "id": "0xpending",
            "status": "ORDER_STATUS_LIVE",
            "size_matched": "0",
            "original_size": "2438100",
            "price": "0.043",
        }
        # The poll schedule has 6 backoffs; every one returns LIVE.
        router, sent_payloads = _make_request_router(
            fetch_responses=[positions],
            sell_responses=[delayed_resp, delayed_resp, delayed_resp],
            get_order_responses=[live_get_order] * 6,
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        # Only one sell request — no FAK retry triggered.
        sell_payloads = [
            p
            for p in sent_payloads
            if p.get("request_type") == RequestType.SELL_POSITION.value
        ]
        assert len(sell_payloads) == 1

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == WITHDRAWAL_STATE_ERRORED
        assert store["withdrawal_fills"] == []
        assert len(store["withdrawal_errors"]) == 1
        err = store["withdrawal_errors"][0]
        assert err["token_id"] == TOK_A
        assert err["shares_remaining"] == 2.4381
        assert "in-flight" in err["reason"].lower()
        # No FAK inter-attempt sleep — the only sleeps were the cooperative
        # poll schedule (6 entries summing to 122s).
        assert captured_sleep == [2, 5, 10, 15, 30, 60]
        assert _open_orders(behaviour) == [("0xpending", TOK_A, 2.4381)]

    def test_in_flight_position_does_not_block_other_positions(
        self, tmp_path: Path
    ) -> None:
        """In-flight on one position must not abort the sweep for the rest.

        Three positions in order: A (matched), B (delayed-then-poll-exhausts),
        C (matched). Expected: two fills (A, C) + one deferred error (B),
        state errored.

        :param tmp_path: pytest-supplied tmp directory used as the store path.
        """
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path, backoff=[1, 1])
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        positions = [
            _make_position(TOK_A, size=10.0),
            _make_position(TOK_B, size=5.0),
            _make_position(TOK_C, size=2.0),
        ]
        sell_responses = [
            {
                "order_id": "o-A",
                "status": "matched",
                "filled_shares": 10.0,
                "filled_usdc": 4.0,
                "fill_price": 0.40,
                "raw": {},
            },
            {
                "order_id": "0xpending-B",
                "status": "delayed",
                "filled_shares": 0.0,
                "filled_usdc": 0.0,
                "fill_price": 0.0,
                "raw": {},
            },
            {
                "order_id": "o-C",
                "status": "matched",
                "filled_shares": 2.0,
                "filled_usdc": 1.6,
                "fill_price": 0.80,
                "raw": {},
            },
        ]
        live_get_order = {
            "id": "0xpending-B",
            "status": "ORDER_STATUS_LIVE",
            "size_matched": "0",
            "original_size": "5000000",
            "price": "0.50",
        }
        # Position B's delayed sell triggers 6 GET_ORDER calls (all LIVE).
        router, _ = _make_request_router(
            fetch_responses=[positions],
            sell_responses=sell_responses,
            get_order_responses=[live_get_order] * 6,
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == WITHDRAWAL_STATE_ERRORED
        fill_token_ids = {f["token_id"] for f in store["withdrawal_fills"]}
        assert fill_token_ids == {TOK_A, TOK_C}
        assert len(store["withdrawal_errors"]) == 1
        assert store["withdrawal_errors"][0]["token_id"] == TOK_B
        assert "in-flight" in store["withdrawal_errors"][0]["reason"].lower()

    def test_sweep_with_only_in_flight_ends_errored(self, tmp_path: Path) -> None:
        """A sweep where every position ends in-flight is still ``errored``.

        ``errored`` is the conservative end-state: it prevents the boot-time
        auto-clear from firing on operator restart, so the agent stays in
        withdrawal mode until the next cycle resolves the in-flight orders.

        :param tmp_path: pytest-supplied tmp directory used as the store path.
        """
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path, backoff=[1, 1])
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        positions = [_make_position(TOK_A, size=3.0)]
        delayed_resp = {
            "order_id": "0xpending",
            "status": "delayed",
            "filled_shares": 0.0,
            "filled_usdc": 0.0,
            "fill_price": 0.0,
            "raw": {},
        }
        live_get_order = {
            "id": "0xpending",
            "status": "ORDER_STATUS_LIVE",
            "size_matched": "0",
            "original_size": "3000000",
            "price": "0.50",
        }
        router, _ = _make_request_router(
            fetch_responses=[positions],
            sell_responses=[delayed_resp],
            get_order_responses=[live_get_order] * 6,
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == WITHDRAWAL_STATE_ERRORED
        assert store["withdrawal_fills"] == []
        assert len(store["withdrawal_errors"]) == 1

    @pytest.mark.parametrize(
        "raw_status,expected_norm",
        [
            ("ORDER_STATUS_MATCHED", "matched"),
            ("ORDER_STATUS_CANCELED", "canceled"),
            ("ORDER_STATUS_INVALID", "invalid"),
            ("ORDER_STATUS_CANCELED_MARKET_RESOLVED", "market_resolved"),
        ],
    )
    def test_fill_from_terminal_maps_known_statuses(
        self, tmp_path: Path, raw_status: str, expected_norm: str
    ) -> None:
        """Each known terminal ``ORDER_STATUS_*`` maps to its normalized name.

        :param tmp_path: pytest-supplied tmp directory used as the store path.
        :param raw_status: raw ``ORDER_STATUS_*`` value from get_order.
        :param expected_norm: the expected normalized ``status`` field value.
        """
        behaviour = _make_behaviour(tmp_path, backoff=[1, 1])
        order = {
            "id": "0xpending",
            "status": raw_status,
            "size_matched": "20400000",
            "original_size": "20400000",
            "price": "0.043",
        }

        result = behaviour._fill_from_terminal_get_order(order, "0xpending")

        assert result["status"] == expected_norm

    def test_fill_from_terminal_unknown_status_falls_back_to_unmatched(
        self, tmp_path: Path
    ) -> None:
        """An unmapped ``ORDER_STATUS_*`` falls back to ``unmatched`` + warning.

        Defensive against SDK contract changes: a new terminal status
        introduced upstream gets the retryable-bucket treatment without
        crashing the sweep, and a warning is logged so the new value can
        be added to the map deliberately.

        :param tmp_path: pytest-supplied tmp directory used as the store path.
        """
        behaviour = _make_behaviour(tmp_path, backoff=[1, 1])
        order = {
            "id": "0xpending",
            "status": "ORDER_STATUS_FUTURE_NEW_VALUE",
            "size_matched": "0",
            "original_size": "20400000",
            "price": "0.043",
        }

        result = behaviour._fill_from_terminal_get_order(order, "0xpending")

        assert result["status"] == "unmatched"
        # Warning logged about the unknown status.
        warnings = [
            str(call.args[0])
            for call in behaviour.context.logger.warning.call_args_list
        ]
        assert any(
            "ORDER_STATUS_FUTURE_NEW_VALUE" in w and "unrecognized" in w.lower()
            for w in warnings
        )

    @pytest.mark.parametrize(
        "raw_status",
        ["ORDER_STATUS_INVALID", "ORDER_STATUS_CANCELED_MARKET_RESOLVED"],
    )
    def test_permanent_failure_short_circuits_retry_loop(
        self, tmp_path: Path, raw_status: str
    ) -> None:
        """``invalid`` and ``market_resolved`` terminal statuses bail the FAK loop.

        Retrying these is mathematically guaranteed to fail (signer mismatch
        will reproduce; market_resolved means liquidity is permanently gone).
        After exactly one SELL_POSITION attempt the loop must short-circuit
        with a deferred error and skip remaining FAK retries.

        :param tmp_path: pytest-supplied tmp directory used as the store path.
        :param raw_status: the permanent-failure raw status to mock.
        """
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path, backoff=[1, 1])
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        positions = [_make_position(TOK_A, size=5.0)]
        delayed_resp = {
            "order_id": "0xpending",
            "status": "delayed",
            "filled_shares": 0.0,
            "filled_usdc": 0.0,
            "fill_price": 0.0,
            "raw": {},
        }
        terminal_resp = {
            "id": "0xpending",
            "status": raw_status,
            "size_matched": "0",
            "original_size": "5000000",
            "price": "0.50",
        }
        # Provide three sell responses but only the first should be consumed.
        router, sent_payloads = _make_request_router(
            fetch_responses=[positions],
            sell_responses=[delayed_resp, delayed_resp, delayed_resp],
            get_order_responses=[terminal_resp],
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        # Exactly one SELL_POSITION — short-circuit prevented further retries.
        sell_payloads = [
            p
            for p in sent_payloads
            if p.get("request_type") == RequestType.SELL_POSITION.value
        ]
        assert len(sell_payloads) == 1

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == WITHDRAWAL_STATE_ERRORED
        assert store["withdrawal_fills"] == []
        assert len(store["withdrawal_errors"]) == 1
        err = store["withdrawal_errors"][0]
        assert err["token_id"] == TOK_A
        assert err["shares_remaining"] == 5.0
        # Reason text cites the permanent terminal status.
        expected_norm = TERMINAL_STATUS_MAP[raw_status]
        assert expected_norm in err["reason"]

    def test_empty_post_order_response_is_an_unknown_outcome(
        self, tmp_path: Path
    ) -> None:
        """An empty post_order reply is an unknown outcome, not missing liquidity."""
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path, backoff=[1])
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        positions = [_make_position(TOK_A, size=10.0)]
        error_envelope = {
            "error": "post_order returned empty response",
            "outcome_unknown": True,
        }
        router, _ = _make_request_router(
            fetch_responses=[positions],
            sell_responses=[error_envelope, error_envelope],
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == WITHDRAWAL_STATE_ERRORED
        assert len(store["withdrawal_errors"]) == 1
        reason = store["withdrawal_errors"][0]["reason"]
        assert reason == "order outcome unknown: post_order returned empty response"

    def test_poll_all_errors_records_api_unreachable_reason(
        self, tmp_path: Path
    ) -> None:
        """Every GET_ORDER errors → distinct "API unreachable" error reason.

        Distinguishes a sustained polymarket API outage from a genuine
        in-flight match. Without this, the operator can't tell from the
        error trail whether to wait for the in-flight match to resolve
        (transient deferral) or escalate (API actually down).

        :param tmp_path: pytest-supplied tmp directory used as the store path.
        """
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path, backoff=[1, 1])
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        positions = [_make_position(TOK_A, size=10.0)]
        delayed_resp = {
            "order_id": "0xpending",
            "status": "delayed",
            "filled_shares": 0.0,
            "filled_usdc": 0.0,
            "fill_price": 0.0,
            "raw": {},
        }
        # Every poll returns an error envelope (connection-layer error).
        error_envelope = {"error": "Unauthorized"}
        router, _ = _make_request_router(
            fetch_responses=[positions],
            sell_responses=[delayed_resp],
            get_order_responses=[error_envelope] * 6,
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == WITHDRAWAL_STATE_ERRORED
        assert len(store["withdrawal_errors"]) == 1
        reason = store["withdrawal_errors"][0]["reason"].lower()
        # Distinct from in_flight reason: cites API unreachable.
        assert "polymarket api unreachable" in reason
        assert "in-flight" not in reason
        assert _open_orders(behaviour) == [("0xpending", TOK_A, 10.0)]

    def test_poll_partial_errors_then_terminal_records_fill(
        self, tmp_path: Path
    ) -> None:
        """Mixed errors + a successful terminal poll → fill recorded normally.

        Regression guard against the temptation to early-bail on a few
        consecutive errors. A 4th poll that matches must record the fill,
        not get short-circuited.

        :param tmp_path: pytest-supplied tmp directory used as the store path.
        """
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path, backoff=[1])
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        positions = [_make_position(TOK_A, size=20.4)]
        delayed_resp = {
            "order_id": "0xpending",
            "status": "delayed",
            "filled_shares": 0.0,
            "filled_usdc": 0.0,
            "fill_price": 0.0,
            "raw": {},
        }
        error_envelope = {"error": "transient"}
        terminal_match = {
            "id": "0xpending",
            "status": "ORDER_STATUS_MATCHED",
            "size_matched": "20400000",
            "original_size": "20400000",
            "price": "0.043",
        }
        # 3 errors then a terminal match. Loop must NOT short-circuit
        # before the success poll.
        router, _ = _make_request_router(
            fetch_responses=[positions],
            sell_responses=[delayed_resp],
            get_order_responses=[
                error_envelope,
                error_envelope,
                error_envelope,
                terminal_match,
            ],
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == WITHDRAWAL_STATE_COMPLETE
        assert len(store["withdrawal_fills"]) == 1
        assert store["withdrawal_fills"][0]["shares_sold"] == pytest.approx(20.4)
        assert store["withdrawal_errors"] == []

    def test_poll_partial_errors_then_exhaustion_returns_in_flight(
        self, tmp_path: Path
    ) -> None:
        """Some polls error, others LIVE → exhaustion → in-flight reason.

        Regression guard: the "all errored" reason must only fire when
        EVERY poll erred. A single successful poll (LIVE or otherwise)
        means the connection is reachable; exhaustion-with-LIVE is the
        in-flight defer path.

        :param tmp_path: pytest-supplied tmp directory used as the store path.
        """
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path, backoff=[1])
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        positions = [_make_position(TOK_A, size=10.0)]
        delayed_resp = {
            "order_id": "0xpending",
            "status": "delayed",
            "filled_shares": 0.0,
            "filled_usdc": 0.0,
            "fill_price": 0.0,
            "raw": {},
        }
        error_envelope = {"error": "transient"}
        live_get_order = {
            "id": "0xpending",
            "status": "ORDER_STATUS_LIVE",
            "size_matched": "0",
            "original_size": "10000000",
            "price": "0.50",
        }
        # 2 errors, 4 LIVE — never reaches terminal but at least one poll
        # succeeded. Must surface as in-flight defer, not API unreachable.
        router, _ = _make_request_router(
            fetch_responses=[positions],
            sell_responses=[delayed_resp],
            get_order_responses=[
                error_envelope,
                error_envelope,
                live_get_order,
                live_get_order,
                live_get_order,
                live_get_order,
            ],
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == WITHDRAWAL_STATE_ERRORED
        assert len(store["withdrawal_errors"]) == 1
        reason = store["withdrawal_errors"][0]["reason"].lower()
        assert "in-flight" in reason
        assert "polymarket api unreachable" not in reason

    def test_poll_empty_then_terminal_keeps_polling(self, tmp_path: Path) -> None:
        """Falsy GET_ORDER body (not-yet-indexed) must not short-circuit.

        Shortly after ``post_order`` the data API can return an empty
        body before the order is indexed. The poll loop must treat that
        as "keep polling" — not as an error, not as a terminal status —
        so a subsequent terminal match still records the fill.

        :param tmp_path: pytest-supplied tmp directory used as the store path.
        """
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path, backoff=[1, 1])
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        positions = [_make_position(TOK_A, size=10.0)]
        delayed_resp = {
            "order_id": "0xpending",
            "status": "delayed",
            "filled_shares": 0.0,
            "filled_usdc": 0.0,
            "fill_price": 0.0,
            "raw": {},
        }
        terminal_match = {
            "id": "0xpending",
            "status": "ORDER_STATUS_MATCHED",
            "size_matched": "10000000",
            "original_size": "10000000",
            "price": "0.50",
        }
        # First GET_ORDER returns an empty (falsy) body — not yet indexed;
        # second poll returns terminal match. Loop must reach the match.
        router, _ = _make_request_router(
            fetch_responses=[positions],
            sell_responses=[delayed_resp],
            get_order_responses=[{}, terminal_match],
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == WITHDRAWAL_STATE_COMPLETE
        assert len(store["withdrawal_fills"]) == 1
        assert store["withdrawal_fills"][0]["shares_sold"] == pytest.approx(10.0)
        assert store["withdrawal_errors"] == []

    def test_in_flight_after_partial_emits_fill_then_error(
        self, tmp_path: Path
    ) -> None:
        """Partial fill followed by in-flight defer must emit BOTH rows.

        Concrete scenario: 100-share position; attempt 1 fills 60
        synchronously (residual=40); attempt 2 returns delayed → poll
        exhausts → in_flight defer for the 40-share residual. The 60-share
        partial must appear in ``withdrawal_fills`` (not silently dropped),
        and the 40-share residual must appear in ``withdrawal_errors``.

        :param tmp_path: pytest-supplied tmp directory used as the store path.
        """
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path, backoff=[1, 1])
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        positions = [_make_position(TOK_A, size=100.0)]
        partial_fill = {
            "order_id": "o-1",
            "status": "matched",
            "filled_shares": 60.0,
            "filled_usdc": 24.0,
            "fill_price": 0.40,
            "raw": {},
        }
        delayed_resp = {
            "order_id": "0xpending",
            "status": "delayed",
            "filled_shares": 0.0,
            "filled_usdc": 0.0,
            "fill_price": 0.0,
            "raw": {},
        }
        live_get_order = {
            "id": "0xpending",
            "status": "ORDER_STATUS_LIVE",
            "size_matched": "0",
            "original_size": "40000000",
            "price": "0.40",
        }
        router, _ = _make_request_router(
            fetch_responses=[positions],
            sell_responses=[partial_fill, delayed_resp],
            get_order_responses=[live_get_order] * 6,
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        store = _read_store(tmp_path)
        # Both rows must exist for this position.
        fills_for_a = [f for f in store["withdrawal_fills"] if f["token_id"] == TOK_A]
        errors_for_a = [e for e in store["withdrawal_errors"] if e["token_id"] == TOK_A]
        assert len(fills_for_a) == 1
        assert fills_for_a[0]["shares_sold"] == pytest.approx(60.0)
        assert fills_for_a[0]["fill_price"] == pytest.approx(0.40)
        assert len(errors_for_a) == 1
        assert errors_for_a[0]["shares_remaining"] == pytest.approx(40.0)
        assert "in-flight" in errors_for_a[0]["reason"].lower()
        assert store["withdrawal_state"] == WITHDRAWAL_STATE_ERRORED

    def test_retry_exhaustion_after_partial_emits_fill_then_error(
        self, tmp_path: Path
    ) -> None:
        """Partial fill followed by exhausted retries must also emit BOTH rows.

        :param tmp_path: pytest-supplied tmp directory used as the store path.
        """
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path, backoff=[1])
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        positions = [_make_position(TOK_A, size=100.0)]
        partial_fill = {
            "order_id": "o-1",
            "status": "matched",
            "filled_shares": 60.0,
            "filled_usdc": 24.0,
            "fill_price": 0.40,
            "raw": {},
        }
        no_match = {
            "order_id": "o-2",
            "status": "unmatched",
            "filled_shares": 0.0,
            "filled_usdc": 0.0,
            "fill_price": 0.0,
            "raw": {},
        }
        # 2 attempts: first partial, second no-match → exhaustion.
        router, _ = _make_request_router(
            fetch_responses=[positions],
            sell_responses=[partial_fill, no_match],
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        store = _read_store(tmp_path)
        fills_for_a = [f for f in store["withdrawal_fills"] if f["token_id"] == TOK_A]
        errors_for_a = [e for e in store["withdrawal_errors"] if e["token_id"] == TOK_A]
        assert len(fills_for_a) == 1
        assert fills_for_a[0]["shares_sold"] == pytest.approx(60.0)
        assert len(errors_for_a) == 1
        assert errors_for_a[0]["shares_remaining"] == pytest.approx(40.0)

    def test_in_flight_with_zero_prior_fills_records_error_only(
        self, tmp_path: Path
    ) -> None:
        """No spurious empty-fill rows when in-flight fires with no prior fill.

        :param tmp_path: pytest-supplied tmp directory used as the store path.
        """
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path, backoff=[1])
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        positions = [_make_position(TOK_A, size=10.0)]
        delayed_resp = {
            "order_id": "0xpending",
            "status": "delayed",
            "filled_shares": 0.0,
            "filled_usdc": 0.0,
            "fill_price": 0.0,
            "raw": {},
        }
        live_get_order = {
            "id": "0xpending",
            "status": "ORDER_STATUS_LIVE",
            "size_matched": "0",
            "original_size": "10000000",
            "price": "0.50",
        }
        router, _ = _make_request_router(
            fetch_responses=[positions],
            sell_responses=[delayed_resp],
            get_order_responses=[live_get_order] * 6,
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        store = _read_store(tmp_path)
        # Exactly one error row, NO fill rows.
        assert store["withdrawal_fills"] == []
        assert len(store["withdrawal_errors"]) == 1

    def test_size_matched_valid_int_string_parses_correctly(
        self, tmp_path: Path
    ) -> None:
        """Regression: a valid 6-decimal fixed-point integer string parses cleanly.

        :param tmp_path: pytest-supplied tmp directory used as the store path.
        """
        behaviour = _make_behaviour(tmp_path, backoff=[1, 1])
        order = {
            "id": "0xpending",
            "status": "ORDER_STATUS_MATCHED",
            "size_matched": "20400000",
            "original_size": "20400000",
            "price": "0.043",
        }

        result = behaviour._fill_from_terminal_get_order(order, "0xpending")

        assert "error" not in result
        assert result["filled_shares"] == pytest.approx(20.4)
        assert result["fill_price"] == pytest.approx(0.043)

    @pytest.mark.parametrize(
        "size_matched_value,reason_token",
        [
            ("20.4", "size_matched"),
            ("garbage", "size_matched"),
            ("12.0e3", "size_matched"),
        ],
    )
    def test_size_matched_unparseable_records_sdk_error(
        self,
        tmp_path: Path,
        size_matched_value: str,
        reason_token: str,
    ) -> None:
        """Non-conforming ``size_matched`` records SDK error; sweep continues.

        Without the parse-safety wrap, a single SDK contract change would
        ``ValueError`` out of the sweep generator and skip every remaining
        position. The fix records the parse failure as an error row and
        the sweep continues to the next position.

        :param tmp_path: pytest-supplied tmp directory used as the store path.
        :param size_matched_value: the malformed size_matched string to inject.
        :param reason_token: substring that must appear in the recorded reason.
        """
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path, backoff=[1])
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        # Two positions so we can verify the second is reached after the
        # first hits the parse failure.
        positions = [
            _make_position(TOK_A, size=10.0),
            _make_position(TOK_B, size=5.0),
        ]
        delayed_resp = {
            "order_id": "0xpending-A",
            "status": "delayed",
            "filled_shares": 0.0,
            "filled_usdc": 0.0,
            "fill_price": 0.0,
            "raw": {},
        }
        malformed_terminal = {
            "id": "0xpending-A",
            "status": "ORDER_STATUS_MATCHED",
            "size_matched": size_matched_value,
            "original_size": "10000000",
            "price": "0.5",
        }
        sync_match_b = {
            "order_id": "o-B",
            "status": "matched",
            "filled_shares": 5.0,
            "filled_usdc": 2.5,
            "fill_price": 0.5,
            "raw": {},
        }
        router, _ = _make_request_router(
            fetch_responses=[positions],
            sell_responses=[delayed_resp, sync_match_b],
            get_order_responses=[malformed_terminal],
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        store = _read_store(tmp_path)
        # Position A errored due to parse failure; position B succeeded.
        assert store["withdrawal_state"] == WITHDRAWAL_STATE_ERRORED
        fill_token_ids = {f["token_id"] for f in store["withdrawal_fills"]}
        assert fill_token_ids == {TOK_B}
        error_rows = [e for e in store["withdrawal_errors"] if e["token_id"] == TOK_A]
        assert len(error_rows) == 1
        assert reason_token in error_rows[0]["reason"]
        assert "sdk error" in error_rows[0]["reason"].lower()

    def test_price_unparseable_records_sdk_error(self, tmp_path: Path) -> None:
        """Non-conforming ``price`` records SDK error without crashing the sweep.

        :param tmp_path: pytest-supplied tmp directory used as the store path.
        """
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path, backoff=[1])
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        positions = [_make_position(TOK_A, size=10.0)]
        delayed_resp = {
            "order_id": "0xpending",
            "status": "delayed",
            "filled_shares": 0.0,
            "filled_usdc": 0.0,
            "fill_price": 0.0,
            "raw": {},
        }
        malformed_terminal = {
            "id": "0xpending",
            "status": "ORDER_STATUS_MATCHED",
            "size_matched": "10000000",
            "original_size": "10000000",
            "price": "abc",
        }
        router, _ = _make_request_router(
            fetch_responses=[positions],
            sell_responses=[delayed_resp],
            get_order_responses=[malformed_terminal],
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == WITHDRAWAL_STATE_ERRORED
        assert len(store["withdrawal_errors"]) == 1
        assert "price" in store["withdrawal_errors"][0]["reason"]
        assert behaviour.context.state.polymarket_unresolved_orders

    def test_canceled_status_does_not_short_circuit(self, tmp_path: Path) -> None:
        """``ORDER_STATUS_CANCELED`` stays in the retryable bucket.

        Without production data we cannot distinguish FAK kills from
        external cancels; treating it as retryable matches today's behaviour
        and avoids regressions on FAK-kill recovery paths.

        :param tmp_path: pytest-supplied tmp directory used as the store path.
        """
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path, backoff=[1])
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        positions = [_make_position(TOK_A, size=5.0)]
        delayed_resp = {
            "order_id": "0xpending",
            "status": "delayed",
            "filled_shares": 0.0,
            "filled_usdc": 0.0,
            "fill_price": 0.0,
            "raw": {},
        }
        canceled_terminal = {
            "id": "0xpending",
            "status": "ORDER_STATUS_CANCELED",
            "size_matched": "0",
            "original_size": "5000000",
            "price": "0",
        }
        # Two attempts: first delayed→canceled (retryable), second also
        # delayed→canceled. Loop runs to exhaustion.
        router, sent_payloads = _make_request_router(
            fetch_responses=[positions],
            sell_responses=[delayed_resp, delayed_resp],
            get_order_responses=[canceled_terminal, canceled_terminal],
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        sell_payloads = [
            p
            for p in sent_payloads
            if p.get("request_type") == RequestType.SELL_POSITION.value
        ]
        # Both attempts ran — no short-circuit.
        assert len(sell_payloads) == 2

    def test_delayed_response_drives_cooperative_poll_loop_to_match(
        self, tmp_path: Path
    ) -> None:
        """``status=delayed`` triggers behaviour-side cooperative poll until matched.

        Position posts ``delayed``; the behaviour issues GET_ORDER calls with
        cooperative sleeps. After two LIVE polls the third returns
        ``ORDER_STATUS_MATCHED``; the resulting fill is recorded as if the
        sell had been synchronous.

        :param tmp_path: pytest-supplied tmp directory used as the store path.
        """
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path, backoff=[1, 1])
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        positions = [_make_position(TOK_A, size=20.4)]
        delayed_resp = {
            "order_id": "0xpending",
            "status": "delayed",
            "filled_shares": 0.0,
            "filled_usdc": 0.0,
            "fill_price": 0.0,
            "raw": {},
        }
        live_get_order = {
            "id": "0xpending",
            "status": "ORDER_STATUS_LIVE",
            "size_matched": "0",
            "original_size": "20400000",
            "price": "0.043",
        }
        terminal_get_order = {
            "id": "0xpending",
            "status": "ORDER_STATUS_MATCHED",
            "size_matched": "20400000",
            "original_size": "20400000",
            "price": "0.043",
        }
        router, sent_payloads = _make_request_router(
            fetch_responses=[positions],
            sell_responses=[delayed_resp],
            get_order_responses=[live_get_order, live_get_order, terminal_get_order],
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        # Three GET_ORDER requests issued; SELL_POSITION called exactly once.
        get_order_payloads = [
            p
            for p in sent_payloads
            if p.get("request_type") == RequestType.GET_ORDER.value
        ]
        sell_payloads = [
            p
            for p in sent_payloads
            if p.get("request_type") == RequestType.SELL_POSITION.value
        ]
        assert len(get_order_payloads) == 3
        assert len(sell_payloads) == 1

        # Cooperative sleeps from the poll schedule were observed.
        # First three entries of DELAYED_ORDER_POLL_BACKOFFS_S = (2, 5, 10).
        assert captured_sleep[:3] == [2, 5, 10]

        # Fill recorded; sweep ends complete (no errors).
        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == WITHDRAWAL_STATE_COMPLETE
        assert len(store["withdrawal_fills"]) == 1
        fill = store["withdrawal_fills"][0]
        assert fill["token_id"] == TOK_A
        assert fill["shares_sold"] == pytest.approx(20.4)
        assert fill["fill_price"] == pytest.approx(0.043)
        assert store["withdrawal_errors"] == []

    # --- locked-funds snapshot ----------------------------------------------

    def test_finish_snapshots_locked_funds_on_clean_complete(
        self, tmp_path: Path
    ) -> None:
        """Clean sweep terminal state triggers a fresh locked-funds snapshot.

        Sweep sells one position cleanly, then ``_finish()`` re-fetches
        positions (returning two unredeemable leftovers) and sums
        ``initialValue`` (cost basis) across them to update
        ``funds_locked_in_markets``. Cost basis matches the formula
        used by the normal performance-summary round, avoiding a
        non-monotonic jump on the FE when the next normal round
        overwrites this value.

        :param tmp_path: pytest-supplied tmp directory used as the store path.
        """
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path, backoff=[1])
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        positions_initial = [_make_position(TOK_A, size=10.0)]
        sell_resp = {
            "order_id": "o-1",
            "status": "matched",
            "filled_shares": 10.0,
            "filled_usdc": 4.0,
            "fill_price": 0.40,
            "raw": {},
        }
        # Post-sweep snapshot: two locked positions remain.
        positions_post_sweep = [
            {
                "asset": TOK_B,
                "size": 20.0,
                "initialValue": "10.0",
                "redeemable": False,
            },
            {
                "asset": TOK_C,
                "size": 5.0,
                "initialValue": "4.0",
                "redeemable": False,
            },
        ]
        router, _ = _make_request_router(
            fetch_responses=[positions_initial, positions_post_sweep],
            sell_responses=[sell_resp],
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        # initialValue 10.0 + 4.0 = 14.0
        behaviour.context.state.update_funds_locked_in_markets.assert_called_once_with(
            14.0
        )

    def test_finish_snapshot_excludes_redeemable_positions(
        self, tmp_path: Path
    ) -> None:
        """Redeemable positions don't contribute to locked-value sum.

        Redeemable positions are settled and waiting for redemption —
        their value isn't ``locked``. Only unredeemable positions count.

        :param tmp_path: pytest-supplied tmp directory used as the store path.
        """
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path, backoff=[1])
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        positions_initial = [_make_position(TOK_A, size=10.0)]
        sell_resp = {
            "order_id": "o-1",
            "status": "matched",
            "filled_shares": 10.0,
            "filled_usdc": 4.0,
            "fill_price": 0.40,
            "raw": {},
        }
        positions_post_sweep = [
            {  # included
                "asset": TOK_B,
                "size": 20.0,
                "initialValue": "10.0",
                "redeemable": False,
            },
            {  # excluded — redeemable
                "asset": TOK_C,
                "size": 100.0,
                "initialValue": "100.0",
                "redeemable": True,
            },
        ]
        router, _ = _make_request_router(
            fetch_responses=[positions_initial, positions_post_sweep],
            sell_responses=[sell_resp],
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        # Only TOK_B contributes: 10.0. TOK_C is redeemable.
        behaviour.context.state.update_funds_locked_in_markets.assert_called_once_with(
            10.0
        )

    def test_finish_snapshot_handles_missing_initial_value(
        self, tmp_path: Path
    ) -> None:
        """A missing or null ``initialValue`` contributes 0 to the sum.

        Defensive against partial position records returned by the data
        API; the snapshot must not crash on missing cost-basis data.

        :param tmp_path: pytest-supplied tmp directory used as the store path.
        """
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path, backoff=[1])
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        positions_initial = [_make_position(TOK_A, size=10.0)]
        sell_resp = {
            "order_id": "o-1",
            "status": "matched",
            "filled_shares": 10.0,
            "filled_usdc": 4.0,
            "fill_price": 0.40,
            "raw": {},
        }
        positions_post_sweep = [
            {
                "asset": TOK_B,
                "size": 20.0,
                "initialValue": "10.0",
                "redeemable": False,
            },
            {  # missing initialValue
                "asset": TOK_C,
                "size": 100.0,
                "redeemable": False,
            },
            {  # null initialValue
                "asset": "209",
                "size": 50.0,
                "initialValue": None,
                "redeemable": False,
            },
        ]
        router, _ = _make_request_router(
            fetch_responses=[positions_initial, positions_post_sweep],
            sell_responses=[sell_resp],
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        # Only TOK_B contributes a known cost basis: 10.0.
        behaviour.context.state.update_funds_locked_in_markets.assert_called_once_with(
            10.0
        )

    def test_finish_snapshot_handles_unparseable_value(self, tmp_path: Path) -> None:
        """Unparseable ``initialValue`` skips the snapshot without stalling FSM.

        ``float("N/A")`` raises ``ValueError`` mid-sum. Without the
        broad except in ``_snapshot_locked_funds`` this would escape
        ``_finish`` and block ``finish_behaviour(payload)`` from
        emitting → FSM stall. The fix is best-effort: log + skip,
        then continue to payload emission.

        Falsifiable against a regression that drops the broad except.

        :param tmp_path: pytest-supplied tmp directory used as the store path.
        """
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path, backoff=[1])
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        positions_initial = [_make_position(TOK_A, size=10.0)]
        sell_resp = {
            "order_id": "o-1",
            "status": "matched",
            "filled_shares": 10.0,
            "filled_usdc": 4.0,
            "fill_price": 0.40,
            "raw": {},
        }
        positions_post_sweep = [
            {
                "asset": TOK_B,
                "size": 20.0,
                "initialValue": "N/A",  # unparseable
                "redeemable": False,
            },
        ]
        router, _ = _make_request_router(
            fetch_responses=[positions_initial, positions_post_sweep],
            sell_responses=[sell_resp],
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        # Update was NOT called (whole compute skipped on unparseable value).
        behaviour.context.state.update_funds_locked_in_markets.assert_not_called()
        # Compute/write warning was logged.
        warnings = [
            str(call.args[0])
            for call in behaviour.context.logger.warning.call_args_list
        ]
        assert any(
            "compute/write failed" in w for w in warnings
        ), f"expected 'compute/write failed' warning; got: {warnings}"
        # Critically: payload still emitted — FSM did not stall.
        assert "payload" in captured_payload

    def test_finish_snapshot_zero_positions_records_zero(self, tmp_path: Path) -> None:
        """Empty post-sweep positions list records ``funds_locked_in_markets=0.0``.

        After a clean sweep that closed every unredeemable position,
        the operator should see locked funds drop to zero immediately.

        :param tmp_path: pytest-supplied tmp directory used as the store path.
        """
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path, backoff=[1])
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        positions_initial = [_make_position(TOK_A, size=10.0)]
        sell_resp = {
            "order_id": "o-1",
            "status": "matched",
            "filled_shares": 10.0,
            "filled_usdc": 4.0,
            "fill_price": 0.40,
            "raw": {},
        }
        # Post-sweep: nothing left.
        router, _ = _make_request_router(
            fetch_responses=[positions_initial, []],
            sell_responses=[sell_resp],
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        behaviour.context.state.update_funds_locked_in_markets.assert_called_once_with(
            0.0
        )

    def test_finish_snapshot_on_fetch_failure_logs_and_skips(
        self, tmp_path: Path
    ) -> None:
        """Post-sweep fetch failure logs warning, doesn't update perf summary.

        The snapshot is best-effort: a transient API issue must NOT
        propagate out of ``_finish()`` (which would prevent payload
        emission and stall the FSM). Instead, log + skip; performance
        summary keeps its previous value, refreshed on next normal round.

        Falsifiable against a regression that propagates the fetch
        error and crashes ``_finish()``.

        :param tmp_path: pytest-supplied tmp directory used as the store path.
        """
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path, backoff=[1])
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        positions_initial = [_make_position(TOK_A, size=10.0)]
        sell_resp = {
            "order_id": "o-1",
            "status": "matched",
            "filled_shares": 10.0,
            "filled_usdc": 4.0,
            "fill_price": 0.40,
            "raw": {},
        }
        # Post-sweep fetch returns the connection-error envelope.
        fetch_error = {"error": "Polymarket API timeout"}
        router, _ = _make_request_router(
            fetch_responses=[positions_initial, fetch_error],
            sell_responses=[sell_resp],
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        # Update was NOT called.
        behaviour.context.state.update_funds_locked_in_markets.assert_not_called()
        # Warning was logged.
        warnings = [
            str(call.args[0])
            for call in behaviour.context.logger.warning.call_args_list
        ]
        assert any(
            "skipping locked-funds snapshot" in w for w in warnings
        ), f"expected 'skipping locked-funds snapshot' warning; got: {warnings}"

    def test_finish_snapshot_on_initial_fetch_failure_path(
        self, tmp_path: Path
    ) -> None:
        """Top-level fetch failure path also runs the snapshot, also skips cleanly.

        The very first ``_request_fetch_positions`` (at the top of
        ``async_act``) fails with retries exhausted → the behaviour
        records a top-level error and routes to ``_finish()``. The
        snapshot's own fetch is also likely to fail in this scenario,
        so it must skip cleanly without crashing the consensus payload.

        :param tmp_path: pytest-supplied tmp directory used as the store path.
        """
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path, backoff=[1])
        captured_payload: Dict[str, Any] = {}
        captured_sleep: List[int] = []
        _wire_helpers(behaviour, captured_payload, captured_sleep)

        # Both fetches return an error (top-level + snapshot).
        # The first fetch retry loop runs (max_attempts=2); the snapshot
        # is one more fetch on top of that.
        fetch_error = {"error": "Polymarket API timeout"}
        router, _ = _make_request_router(
            fetch_responses=[fetch_error, fetch_error, fetch_error],
            sell_responses=[],
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]

        list(behaviour.async_act())

        # Snapshot's own fetch fails → update NOT called, no crash.
        behaviour.context.state.update_funds_locked_in_markets.assert_not_called()
        # Sweep ended ``errored`` because positions fetch failed.
        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == WITHDRAWAL_STATE_ERRORED
        # Consensus payload was still emitted via the regular finish flow.
        assert "payload" in captured_payload


class TestOmenWithdrawBehaviourSurface:
    """Surface tests for the real Omen sweep behaviour.

    Heavier end-to-end coverage of ``async_act`` lives next to the
    contract / subgraph / round wiring tests; this class only sanity-checks
    that the stub has been replaced with the multi-step pipeline and that
    the module-level helpers behave per spec §6.3.
    """

    def test_module_exports_inflate_for_slippage(self) -> None:
        """``inflate_for_slippage`` (§6.3 ceiling-direction helper) is exposed."""
        from packages.valory.skills.decision_maker_abci.behaviours.omen_withdraw import (
            inflate_for_slippage,
        )

        # Round-up invariant: even tiny slippage strictly exceeds N_estimate
        # (the ``+1`` guards against integer floor under-shoot).
        assert inflate_for_slippage(100, 0.01) == 102
        # Zero amount with non-zero slippage still rounds up via the +1.
        assert inflate_for_slippage(0, 0.5) == 1
        # Asymmetry vs the buy-side helper: inflation strictly exceeds the
        # input, while the buy-side ``remove_fraction_wei`` strictly shrinks.
        assert inflate_for_slippage(1_000_000, 0.05) > 1_000_000

    def test_inflate_for_slippage_rejects_out_of_range(self) -> None:
        """Verify slippage must live in [0, 1] (closed interval)."""
        from packages.valory.skills.decision_maker_abci.behaviours.omen_withdraw import (
            inflate_for_slippage,
        )

        with pytest.raises(ValueError):
            inflate_for_slippage(100, -0.01)
        with pytest.raises(ValueError):
            inflate_for_slippage(100, 1.01)

    def test_size_and_build_skips_approval_when_requested(self) -> None:
        """``include_approval=False`` omits the ``setApprovalForAll`` batch.

        ``setApprovalForAll`` is per-(safe, operator), not per-position.
        A safe holding two outcomes on the same FPMM doesn't need a
        second approval, so the second call to
        ``_size_and_build_position`` for that FPMM passes
        ``include_approval=False`` and gets a single-element list back.
        """
        from packages.valory.skills.decision_maker_abci.behaviours.omen_withdraw import (
            OmenWithdrawBehaviour,
        )
        from packages.valory.skills.market_manager_abci.graph_tooling.utils import (
            WithdrawablePosition,
        )

        behaviour = object.__new__(OmenWithdrawBehaviour)
        mock_context = MagicMock()
        mock_context.logger = MagicMock()
        mock_context.params.withdrawal_slippage = 0.01
        mock_context.params.withdrawal_return_buffer = 0.05
        mock_context.params.dust_epsilon_wxdai = 0
        behaviour._context = mock_context  # type: ignore[attr-defined]
        behaviour._store_cache = MagicMock()  # type: ignore[attr-defined]

        # Stub the per-position dependencies so the sizing loop converges.
        def fake_pool(_p: Any) -> Generator[None, None, Optional[List[int]]]:
            return [10**20, 10**20]
            yield  # pragma: no cover

        def fake_calc(
            _fpmm: str, return_amount: int, _outcome: int
        ) -> Generator[None, None, Optional[int]]:
            return return_amount * 2  # always under headroom cap
            yield  # pragma: no cover

        def fake_approval(_fpmm: str) -> Generator[None, None, Any]:
            return MagicMock(name="approval_batch")
            yield  # pragma: no cover

        def fake_sell(*_a: Any, **_kw: Any) -> Generator[None, None, Any]:
            return MagicMock(name="sell_batch")
            yield  # pragma: no cover

        behaviour._read_pool_balances = fake_pool  # type: ignore[assignment]
        behaviour._calc_sell_amount_static = fake_calc  # type: ignore[assignment]
        behaviour._build_set_approval_batch = fake_approval  # type: ignore[assignment]
        behaviour._build_sell_batch = fake_sell  # type: ignore[assignment]

        position = WithdrawablePosition(
            fpmm_address="0xfpmm",
            outcome_index=0,
            balance=10**18,
            condition_id="0x" + "a1" * 32,
            index_set=1,
            token_id="1",
        )

        with_approval = _drive(
            behaviour._size_and_build_position(position, include_approval=True)
        )
        assert with_approval is not None and len(with_approval) == 2

        without_approval = _drive(
            behaviour._size_and_build_position(position, include_approval=False)
        )
        assert without_approval is not None and len(without_approval) == 1

    def test_inflate_for_slippage_int_math_at_wei_scale(self) -> None:
        """Ceiling holds for wei-scale amounts past 2^53.

        Pre-fix the helper did ``int(amount * (1 + slippage)) + 1`` —
        float multiplication on wei amounts beyond ~9e15 (~0.009 wxDAI)
        loses precision. With integer math, the ceiling invariant
        ``result > amount * (1 + slippage)`` holds exactly for any
        Python-int amount.
        """
        from packages.valory.skills.decision_maker_abci.behaviours.omen_withdraw import (
            inflate_for_slippage,
        )

        # 1000 wxDAI position = 1e21 wei. Well past float53.
        big_amount = 10**21
        out = inflate_for_slippage(big_amount, 0.01)
        # Integer-exact lower bound. With slippage_num scaled to a 1e9
        # denominator the slippage portion is 1e19 wei (1% of 1e21).
        # The trailing +1 is the round-up safety. Verify the exact
        # integer result so float drift can never silently sneak back in.
        assert out == big_amount + 10**19 + 1
        # Must strictly exceed amount.
        assert out > big_amount


# ---------------------------------------------------------------------------
# Cross-skill composition
# ---------------------------------------------------------------------------


class TestComposition:
    """The trader_abci composition must wire the gate to the new rounds."""

    def test_withdrawal_polymarket_routes_to_polymarket_withdraw_round(
        self,
    ) -> None:
        """The FinishedWithWithdrawalPolymarketRound enters the CTF top-up first.

        CLOB v2: the withdrawal moves all sellable CTF positions Safe→DW
        (settled) before the DW-funded sell-loop runs, so the entry round is
        ``PolymarketWithdrawTopUpRound``.
        """
        from packages.valory.skills.check_stop_trading_abci.rounds import (
            FinishedWithWithdrawalPolymarketRound,
        )
        from packages.valory.skills.decision_maker_abci.states.polymarket_withdraw_top_up import (
            PolymarketWithdrawTopUpRound,
        )
        from packages.valory.skills.trader_abci.composition import (
            abci_app_transition_mapping,
        )

        assert (
            abci_app_transition_mapping[FinishedWithWithdrawalPolymarketRound]
            is PolymarketWithdrawTopUpRound
        )

    def test_withdrawal_omen_routes_to_omen_withdraw_round(self) -> None:
        """Verify FinishedWithWithdrawalOmenRound enters OmenWithdrawRound."""
        from packages.valory.skills.check_stop_trading_abci.rounds import (
            FinishedWithWithdrawalOmenRound,
        )
        from packages.valory.skills.trader_abci.composition import (
            abci_app_transition_mapping,
        )

        assert (
            abci_app_transition_mapping[FinishedWithWithdrawalOmenRound]
            is OmenWithdrawRound
        )

    def test_withdrawal_idle_routes_to_reset_and_pause(self) -> None:
        """Verify WithdrawalIdleRound exits to ResetAndPauseRound.

        DegenerateRound terminals MUST be mapped to an entry round of another
        sub-app in a composed AbciApp; otherwise the framework calls
        ``end_block`` on the bare base class and crashes the agent. Mapping
        to ResetAndPauseRound matches the pattern used by other halt-like
        terminals (``FinishedStakingRound``, ``RefillRequiredRound``,
        ``BenchmarkingDoneRound``).

        After the pause, ``FinishedResetAndPauseRound`` cycles back through
        FetchPerformanceDataRound → ... → CheckStopTradingRound, where the
        withdrawal gate decides whether to re-divert (errored: yes; complete
        or unflagged: no).
        """
        from packages.valory.skills.reset_pause_abci.rounds import ResetAndPauseRound
        from packages.valory.skills.trader_abci.composition import (
            abci_app_transition_mapping,
        )

        assert abci_app_transition_mapping[WithdrawalIdleRound] is ResetAndPauseRound


# ---------------------------------------------------------------------------
# PostOmenWithdrawBehaviour._snapshot_funds_locked (cross-skill hook)
# ---------------------------------------------------------------------------


class TestOmenWithdrawSizingLoopDiagnostics:
    """Verify each sizing-loop failure mode emits its own distinct error.

    The sizing loop has three distinct failure modes that pre-fix all
    surfaced as ``returnAmount could not be sized...``. The split
    ensures each failure mode self-attributes with an
    operator-actionable reason, and that the halve-to-zero path
    doesn't depend on the post-loop guard (which would silently drop
    if a future refactor removed that guard).
    """

    fpmm = "0x9371158c040dc04AdeC99E03f82CDa9C0D804af7"
    condition = "0x" + "a1" * 32

    def _make_behaviour(self) -> Any:
        """Build a bare OmenWithdrawBehaviour with stubbed context + store."""
        from packages.valory.skills.decision_maker_abci.behaviours.omen_withdraw import (
            OmenWithdrawBehaviour,
        )

        behaviour = object.__new__(OmenWithdrawBehaviour)
        mock_context = MagicMock()
        mock_context.logger = MagicMock()
        mock_context.params.withdrawal_slippage = 0.01
        mock_context.params.withdrawal_return_buffer = 0.05
        mock_context.params.dust_epsilon_wxdai = 10**15
        behaviour._context = mock_context  # type: ignore[attr-defined]
        store = MagicMock()
        behaviour._store_cache = store  # type: ignore[attr-defined]
        return behaviour

    def _position(self) -> Any:
        """Build a representative WithdrawablePosition."""
        from packages.valory.skills.market_manager_abci.graph_tooling.utils import (
            WithdrawablePosition,
        )

        return WithdrawablePosition(
            fpmm_address=self.fpmm,
            outcome_index=0,
            balance=10**18,
            condition_id=self.condition,
            index_set=1,
            token_id="123",
        )

    @staticmethod
    def _stub_pool_balances(behaviour: Any, balances: List[int]) -> None:
        """Stub ``_read_pool_balances`` to return the given balances."""

        def fake_read(_position: Any) -> Generator[None, None, Optional[List[int]]]:
            return list(balances)
            yield  # pragma: no cover

        behaviour._read_pool_balances = fake_read  # type: ignore[assignment]

    @staticmethod
    def _stub_calc_sell_amount(behaviour: Any, side_effect: Callable[..., Any]) -> None:
        """Stub ``_calc_sell_amount_static`` with the given side-effect callable."""

        def fake_calc(
            fpmm_address: str, return_amount: int, outcome_index: int
        ) -> Generator[None, None, Optional[int]]:
            return side_effect(return_amount)
            yield  # pragma: no cover

        behaviour._calc_sell_amount_static = fake_calc  # type: ignore[assignment]

    def test_calc_sell_amount_revert_records_distinct_error(self) -> None:
        """``n_estimate is None`` from the first call -> 'calcSellAmount reverted'."""
        behaviour = self._make_behaviour()
        # Pool balanced so notional clears dust threshold.
        self._stub_pool_balances(behaviour, [10**20, 10**20])
        self._stub_calc_sell_amount(behaviour, lambda ra: None)

        result = _drive(behaviour._size_and_build_position(self._position()))

        assert result is None
        recorded = behaviour._store_cache.record_error.call_args_list
        assert len(recorded) == 1
        reason = recorded[0].args[1]
        assert "calcSellAmount reverted" in reason

    def test_halve_to_zero_records_pool_depth_error(self) -> None:
        """``return_amount`` halved to 0 -> distinct 'pool too thin' error.

        The pre-fix path used ``break`` and depended on the post-loop
        guard at L327. With explicit self-record, the failure mode is
        named operator-actionably and the post-loop guard becomes a
        true defensive-only check.

        Forcing halve-to-zero under the production constants requires
        a tiny ``return_amount`` start (so ≤5 halvings reach 0) — set
        ``dust_epsilon_wxdai = 0`` and use a small balance to bypass
        the dust gate.
        """
        from packages.valory.skills.market_manager_abci.graph_tooling.utils import (
            WithdrawablePosition,
        )

        behaviour = self._make_behaviour()
        behaviour.context.params.dust_epsilon_wxdai = 0
        # Tiny balance: notional ≈ 16, return_amount ≈ 15 → halves
        # 15 → 7 → 3 → 1 → 0 (reaches zero at iteration 4).
        position = WithdrawablePosition(
            fpmm_address=self.fpmm,
            outcome_index=0,
            balance=32,
            condition_id=self.condition,
            index_set=1,
            token_id="123",
        )
        self._stub_pool_balances(behaviour, [10**20, 10**20])
        # n_estimate always above headroom_cap → loop keeps halving.
        self._stub_calc_sell_amount(behaviour, lambda ra: 10**30)

        result = _drive(behaviour._size_and_build_position(position))

        assert result is None
        recorded = behaviour._store_cache.record_error.call_args_list
        # One error recorded for the halve-to-zero exit.
        assert len(recorded) == 1
        reason = recorded[0].args[1]
        assert "halved to zero" in reason
        assert "pool too thin" in reason

    def test_max_attempts_exhausted_records_slippage_error(self) -> None:
        """5 iterations with ``n_estimate > headroom`` AND ``return_amount > 0``.

        Triggers the ``for/else`` clause — distinct from halve-to-zero
        — and emits the slippage-actionable diagnostic.
        """
        behaviour = self._make_behaviour()
        self._stub_pool_balances(behaviour, [10**20, 10**20])

        # Stub n_estimate to always be above the headroom cap while
        # keeping return_amount > 0 across the 5 attempts (huge starting
        # balance below means 5 halvings still leave a positive value),
        # so the loop exits via for/else rather than the halve-to-zero
        # self-record path.
        self._stub_calc_sell_amount(behaviour, lambda ra: 10**30)

        # Override balance to give headroom big enough that 5 halvings
        # of return_amount don't reach zero.
        position = self._position()
        from packages.valory.skills.market_manager_abci.graph_tooling.utils import (
            WithdrawablePosition,
        )

        # 5 halvings of ~0.475e18 lands at ~0.0148e18 > 0. With a much
        # larger pool, headroom stays positive — but we need a path where
        # the loop completes naturally without halving to 0. Increase the
        # balance scale so the initial return_amount can survive 5 halves.
        position = WithdrawablePosition(
            fpmm_address=position.fpmm_address,
            outcome_index=position.outcome_index,
            balance=10**24,  # 1e6 wxDAI position
            condition_id=position.condition_id,
            index_set=position.index_set,
            token_id=position.token_id,
        )

        result = _drive(behaviour._size_and_build_position(position))

        assert result is None
        recorded = behaviour._store_cache.record_error.call_args_list
        assert len(recorded) == 1
        reason = recorded[0].args[1]
        assert "attempts exhausted" in reason
        assert "withdrawal_slippage" in reason


class TestPostOmenWithdrawParseSellEventsFilter:
    """Tests for the planned-FPMM allowlist filter in ``_parse_sell_events``.

    Without the filter, an FPMMSell event emitted by a non-target FPMM
    (cross-contract hook, fee distributor, future integration) in the
    same receipt as a real sweep would silently land in the operator
    audit trail. The post-settlement behaviour filters decoded events
    against the planned-FPMM set persisted by ``OmenWithdrawBehaviour``.
    """

    @staticmethod
    def _make_behaviour(planned: Optional[List[str]] = None) -> Any:
        """Build a bare PostOmenWithdrawBehaviour with stubbed store + context."""
        from packages.valory.skills.decision_maker_abci.behaviours.post_omen_withdraw import (
            PostOmenWithdrawBehaviour,
        )

        behaviour = object.__new__(PostOmenWithdrawBehaviour)
        mock_context = MagicMock()
        mock_context.logger = MagicMock()
        behaviour._context = mock_context  # type: ignore[attr-defined]

        store = MagicMock()
        store.planned_fpmms.return_value = list(planned) if planned else []
        behaviour._store_cache = store  # type: ignore[attr-defined]
        return behaviour

    @staticmethod
    def _stub_contract_response(behaviour: Any, events: List[Dict[str, Any]]) -> None:
        """Stub ``get_contract_api_response`` to return the given events."""
        from packages.valory.protocols.contract_api import ContractApiMessage

        response = MagicMock()
        response.performative = ContractApiMessage.Performative.STATE
        response.state.body = {"events": events}

        def fake_call(**_kwargs: Any) -> Generator[None, None, Any]:
            return response
            yield  # pragma: no cover

        behaviour.get_contract_api_response = fake_call  # type: ignore[assignment]
        params_mock = MagicMock()
        params_mock.mech_chain_id = "gnosis"
        synced_mock = MagicMock()
        synced_mock.final_tx_hash = "0xabc"
        # ``params`` and ``synchronized_data`` are read-only properties on
        # the base behaviours — patch via type() so direct assignment works.
        type(behaviour).params = PropertyMock(  # type: ignore[misc]
            return_value=params_mock
        )
        type(behaviour).synchronized_data = PropertyMock(  # type: ignore[misc]
            return_value=synced_mock
        )

    def test_events_from_planned_fpmms_kept(self) -> None:
        """Events whose ``fpmm`` is in the allowlist pass through."""
        good_fpmm = "0xAAA0000000000000000000000000000000000000"
        behaviour = self._make_behaviour(planned=[good_fpmm])
        self._stub_contract_response(
            behaviour,
            [
                {
                    "seller": "0xseller",
                    "fpmm": good_fpmm,
                    "outcome_index": 0,
                    "return_amount": 42,
                    "fee_amount": 0,
                    "outcome_tokens_sold": 100,
                }
            ],
        )

        result = _drive(behaviour._parse_sell_events({"logs": []}))

        assert result is not None and len(result) == 1
        assert result[0]["fpmm"] == good_fpmm

    def test_events_from_unplanned_fpmm_dropped(self) -> None:
        """Events from FPMMs not in the allowlist are filtered out + warned."""
        good_fpmm = "0xAAA0000000000000000000000000000000000000"
        rogue_fpmm = "0xDEAD000000000000000000000000000000000000"
        behaviour = self._make_behaviour(planned=[good_fpmm])
        self._stub_contract_response(
            behaviour,
            [
                {
                    "seller": "0xs1",
                    "fpmm": good_fpmm,
                    "outcome_index": 0,
                    "return_amount": 42,
                    "fee_amount": 0,
                    "outcome_tokens_sold": 100,
                },
                {
                    "seller": "0xs2",
                    "fpmm": rogue_fpmm,
                    "outcome_index": 1,
                    "return_amount": 99,
                    "fee_amount": 0,
                    "outcome_tokens_sold": 50,
                },
            ],
        )

        result = _drive(behaviour._parse_sell_events({"logs": []}))

        assert result is not None and len(result) == 1
        assert result[0]["fpmm"] == good_fpmm
        # The drop fires a warning naming the rogue address.
        warnings = [
            str(call.args) for call in behaviour.context.logger.warning.call_args_list
        ]
        assert any(rogue_fpmm in w for w in warnings), warnings

    def test_filter_is_case_insensitive(self) -> None:
        """Checksum vs lower-case address mismatch does not drop a real fill."""
        # Allowlist stored lower-cased (record_planned_fpmms normalises);
        # event arrives checksum-cased (to_checksum_address output).
        planned_lower = "0xaaa0000000000000000000000000000000000000"
        event_checksum = "0xAAA0000000000000000000000000000000000000"
        behaviour = self._make_behaviour(planned=[planned_lower])
        self._stub_contract_response(
            behaviour,
            [
                {
                    "seller": "0xs",
                    "fpmm": event_checksum,
                    "outcome_index": 0,
                    "return_amount": 1,
                    "fee_amount": 0,
                    "outcome_tokens_sold": 1,
                }
            ],
        )

        result = _drive(behaviour._parse_sell_events({"logs": []}))
        assert result is not None and len(result) == 1

    def test_missing_allowlist_falls_through_with_warning(self) -> None:
        """No persisted allowlist -> events returned unfiltered + warning logged.

        Backwards compatibility: a legacy session that ran before the
        planning step recorded its FPMMs shouldn't lose its fills.
        """
        behaviour = self._make_behaviour(planned=None)
        any_fpmm = "0xAAA0000000000000000000000000000000000000"
        self._stub_contract_response(
            behaviour,
            [
                {
                    "seller": "0xs",
                    "fpmm": any_fpmm,
                    "outcome_index": 0,
                    "return_amount": 1,
                    "fee_amount": 0,
                    "outcome_tokens_sold": 1,
                }
            ],
        )

        result = _drive(behaviour._parse_sell_events({"logs": []}))

        assert result is not None and len(result) == 1
        warnings = [
            str(call.args) for call in behaviour.context.logger.warning.call_args_list
        ]
        assert any("allowlist" in w for w in warnings), warnings


class TestPostOmenWithdrawSnapshotFundsLocked:
    """Tests for the cross-skill funds_locked snapshot hook.

    The hook fetches the bet history, runs the per-position formula, and
    writes the result into the shared agent_performance_summary state.
    Failure is non-fatal — exceptions get caught and logged, leaving the
    next normal perf-summary round to catch up.
    """

    @staticmethod
    def _make_behaviour() -> Any:
        """Build a bare PostOmenWithdrawBehaviour with stubbed context."""
        # Local import — module-level import would pollute the test
        # collection if the omen_withdraw module fails to import.
        from packages.valory.skills.decision_maker_abci.behaviours.post_omen_withdraw import (
            PostOmenWithdrawBehaviour,
        )

        behaviour = object.__new__(PostOmenWithdrawBehaviour)
        mock_context = MagicMock()
        mock_context.logger = MagicMock()
        behaviour._context = mock_context  # type: ignore[attr-defined]
        return behaviour

    def test_writes_snapshot_to_shared_state(self) -> None:
        """A successful fetch + compute writes the rounded value via the setter."""
        behaviour = self._make_behaviour()
        mock_synced = MagicMock()
        mock_synced.safe_contract_address = "0xSAFE"

        # Fixture: one open buy of 2.5 wxDAI; remaining_cost = 2.5.
        condition_id = "0x" + "a1" * 32
        trader_agent = {
            "bets": [
                {
                    "id": "b1",
                    "amount": str(int(2.5 * 10**18)),
                    "outcomeTokenAmount": str(5 * 10**18),
                    "outcomeIndex": 0,
                    "blockTimestamp": "1000",
                    "fixedProductMarketMaker": {
                        "id": "0xa1",
                        "currentAnswer": None,
                        "conditionIds": [condition_id],
                    },
                }
            ]
        }

        def fake_fetch(_safe: str) -> Generator[Any, None, dict]:
            return trader_agent
            yield  # pragma: no cover — generator-shape preservation

        def fake_held(_safe: str) -> Generator[Any, None, set]:
            return {(condition_id.lower(), 0)}
            yield  # pragma: no cover

        with (
            patch.object(
                type(behaviour),
                "synchronized_data",
                new_callable=PropertyMock,
                return_value=mock_synced,
            ),
            patch.object(
                behaviour,
                "_fetch_trader_agent_performance",
                side_effect=fake_fetch,
            ),
            patch.object(
                behaviour,
                "_fetch_ct_held_position_keys",
                side_effect=fake_held,
            ),
        ):
            list(behaviour._snapshot_funds_locked())

        behaviour.context.state.update_funds_locked_in_markets.assert_called_once_with(
            2.5
        )

    def test_empty_trader_agent_skips_write(self) -> None:
        """No bets -> no write; behaviour still completes."""
        behaviour = self._make_behaviour()
        mock_synced = MagicMock()
        mock_synced.safe_contract_address = "0xSAFE"

        def fake_fetch(_safe: str) -> Generator[Any, None, Optional[dict]]:
            return None
            yield  # pragma: no cover

        with (
            patch.object(
                type(behaviour),
                "synchronized_data",
                new_callable=PropertyMock,
                return_value=mock_synced,
            ),
            patch.object(
                behaviour,
                "_fetch_trader_agent_performance",
                side_effect=fake_fetch,
            ),
        ):
            list(behaviour._snapshot_funds_locked())

        behaviour.context.state.update_funds_locked_in_markets.assert_not_called()
        # Defensive warning is logged.
        assert behaviour.context.logger.warning.called

    def test_empty_bets_skips_write_on_indexer_lag(self) -> None:
        """``trader_agent`` returned but ``bets=[]`` -> skip, don't write 0.0.

        ``_snapshot_funds_locked`` only runs after a sweep settled, so
        the safe definitively has on-chain history. An empty ``bets``
        array from a successful fetch is indexer lag — falling through
        to ``compute_funds_locked_from_bets([])`` would write a phantom
        ``0.0`` to ``funds_locked_in_markets``, showing the user "all
        funds recovered" until the next normal perf-summary round.
        """
        behaviour = self._make_behaviour()
        mock_synced = MagicMock()
        mock_synced.safe_contract_address = "0xSAFE"

        def fake_fetch(_safe: str) -> Generator[Any, None, Optional[dict]]:
            return {"bets": [], "totalBets": "0"}
            yield  # pragma: no cover

        with (
            patch.object(
                type(behaviour),
                "synchronized_data",
                new_callable=PropertyMock,
                return_value=mock_synced,
            ),
            patch.object(
                behaviour,
                "_fetch_trader_agent_performance",
                side_effect=fake_fetch,
            ),
        ):
            list(behaviour._snapshot_funds_locked())

        behaviour.context.state.update_funds_locked_in_markets.assert_not_called()
        # Specific warning mentions indexer lag.
        warnings = [
            call.args[0] for call in behaviour.context.logger.warning.call_args_list
        ]
        assert any("indexer lag" in w for w in warnings), warnings

    def test_fetch_failure_caught_and_logged(self) -> None:
        """Subgraph fetch raising is non-fatal — log + continue."""
        behaviour = self._make_behaviour()
        mock_synced = MagicMock()
        mock_synced.safe_contract_address = "0xSAFE"

        def fake_fetch(_safe: str) -> Generator[Any, None, dict]:
            raise RuntimeError("subgraph down")
            yield  # pragma: no cover

        with (
            patch.object(
                type(behaviour),
                "synchronized_data",
                new_callable=PropertyMock,
                return_value=mock_synced,
            ),
            patch.object(
                behaviour,
                "_fetch_trader_agent_performance",
                side_effect=fake_fetch,
            ),
        ):
            # No exception escapes.
            list(behaviour._snapshot_funds_locked())

        behaviour.context.state.update_funds_locked_in_markets.assert_not_called()
        assert behaviour.context.logger.warning.called

    def test_ct_fetch_returns_none_writes_ungated_sum(self) -> None:
        """CT fetcher error -> ``None`` -> snapshot writes the un-gated sum.

        Guards against the regression where the fetcher returned
        ``set()`` on error and a transient CT-subgraph hiccup wrote a
        phantom ``0.0`` to ``funds_locked_in_markets``. With the fix,
        the snapshot falls back to the un-gated FIFO sum (matching the
        pre-Phase-3B behaviour) instead of collapsing every position
        out.
        """
        behaviour = self._make_behaviour()
        mock_synced = MagicMock()
        mock_synced.safe_contract_address = "0xSAFE"

        condition_id = "0x" + "a1" * 32
        trader_agent = {
            "bets": [
                {
                    "id": "b1",
                    "amount": str(int(2.5 * 10**18)),
                    "outcomeTokenAmount": str(5 * 10**18),
                    "outcomeIndex": 0,
                    "blockTimestamp": "1000",
                    "fixedProductMarketMaker": {
                        "id": "0xa1",
                        "currentAnswer": None,
                        "conditionIds": [condition_id],
                    },
                }
            ]
        }

        def fake_fetch(_safe: str) -> Generator[Any, None, dict]:
            return trader_agent
            yield  # pragma: no cover

        def fake_held(_safe: str) -> Generator[Any, None, Optional[set]]:
            return None
            yield  # pragma: no cover

        with (
            patch.object(
                type(behaviour),
                "synchronized_data",
                new_callable=PropertyMock,
                return_value=mock_synced,
            ),
            patch.object(
                behaviour,
                "_fetch_trader_agent_performance",
                side_effect=fake_fetch,
            ),
            patch.object(
                behaviour,
                "_fetch_ct_held_position_keys",
                side_effect=fake_held,
            ),
        ):
            list(behaviour._snapshot_funds_locked())

        behaviour.context.state.update_funds_locked_in_markets.assert_called_once_with(
            2.5
        )


@pytest.mark.parametrize("dw_rows", [[pm.V1_OPEN], []])
def test_v2_position_in_locked_funds_and_summary(tmp_path: Path, dw_rows: list) -> None:
    """The snapshot counts the Safe's open V2 positions next to the DW's, each once."""
    behaviour = _make_behaviour(tmp_path)
    if dw_rows:  # with no DepositWallet the snapshot reads the Safe alone
        (tmp_path / "deposit_wallet.json").write_text(
            json.dumps({"dw_address": pm.V2_DW, "dw_owner": "agent_x"})
        )
    v2_open = {**pm.V2_OPEN, "current_size": 0.5}  # under the API's default limit
    safe = [v2_open, pm.V2_LOSE] + [pm.V1_00] * len(dw_rows)  # Safe V1: uncounted
    holder = pm.V2_DW if dw_rows else pm.V2_SAFE
    balances = pm._ledger(holder, *(dw_rows or safe))
    with pm._v2_world({pm.V2_SAFE: safe, pm.V2_DW: dw_rows}, balances) as conn:
        conn._route_request = MagicMock(wraps=conn._route_request)
        pm._wire(behaviour, conn)
        list(behaviour._snapshot_locked_funds())
    reads = [call.args[0].get("params") for call in conn._route_request.call_args_list]
    safe_read = dict(redeemable=False, onchain=False, size_threshold=DUST_EPSILON)
    assert safe_read in reads  # the Safe's unredeemable positions
    locked = round(sum(row["entry_cost_usdc"] for row in [pm.V2_OPEN, *dw_rows]), 2)
    behaviour.context.state.update_funds_locked_in_markets.assert_called_once_with(
        locked
    )


def test_v2_safe_read_failure_keeps_previous_snapshot(tmp_path: Path) -> None:
    """A failed Safe read writes no understated snapshot and logs a warning."""
    behaviour = _make_behaviour(tmp_path)
    (tmp_path / "deposit_wallet.json").write_text(
        json.dumps({"dw_address": pm.V2_DW, "dw_owner": "agent_x"})
    )
    with pm._v2_world({pm.V2_DW: [pm.V1_00]}, {}) as conn:
        pm._wire(behaviour, conn)
        read = behaviour.send_polymarket_connection_request

        def send(request: Dict[str, Any]) -> Generator[None, None, Any]:
            if "address" in request["params"]:
                return (yield from read(request))
            yield
            return {"error": "Safe read failed"}

        behaviour.send_polymarket_connection_request = send  # type: ignore[method-assign,assignment]
        list(behaviour._snapshot_locked_funds())
    behaviour.context.state.update_funds_locked_in_markets.assert_not_called()
    assert "Safe read failed" in str(behaviour.context.logger.warning.call_args)


# ---------------------------------------------------------------------------
# OmenWithdrawBehaviour: a Safe the positions subgraph has not indexed yet
# ---------------------------------------------------------------------------


_UNKNOWN_USER: Dict[str, Any] = {"user": None}
_NO_ROWS: Dict[str, Any] = {"user": {"userPositions": []}}
_OMEN_CONDITION = "0x" + "c1" * 32
_OMEN_CREATOR_ROW = {
    "id": "0xtrade",
    "fpmm": {
        "id": "0x9371158c040dc04AdeC99E03f82CDa9C0D804af7",
        "condition": {"id": _OMEN_CONDITION},
        "answerFinalizedTimestamp": None,
        "isPendingArbitration": False,
    },
}


def _omen_positions_page(balance: str) -> Dict[str, Any]:
    """Build a positions page holding one row with the given balance."""
    position = {"id": "0x7b", "conditionIds": [_OMEN_CONDITION], "indexSets": ["1"]}
    row = {"id": "0xrow", "balance": balance, "position": position}
    return {"user": {"userPositions": [row]}}


_ONE_POSITION = [_omen_positions_page(str(10**18)), _NO_ROWS]
_NOTHING_LEFT = [_omen_positions_page("0"), _NO_ROWS]
_OMEN_CHAIN = "gnosis"
_SOLD_RECEIPT = {"status": 1, "logs": [{"address": "0xF", "topics": []}]}
_SALE = {
    "fpmm": _OMEN_CREATOR_ROW["fpmm"]["id"],  # type: ignore[index]
    "outcome_index": 0,
    "outcome_tokens_sold": 2 * 10**18,
    "return_amount": 10**18,
    "fee_amount": 0,
}


def _stub_receipt(
    behaviour: Any,
    receipt: Optional[Dict[str, Any]],
    decodes: bool = True,
    sales: Sequence[Dict[str, Any]] = (_SALE,),
) -> None:
    """Answer the receipt read with ``receipt``, and its decoding with ``sales``."""
    behaviour.context.params.mech_chain_id = _OMEN_CHAIN

    def get_receipt(*_: Any, retry_attempts: int, chain_id: str) -> Any:
        assert retry_attempts == 5
        assert chain_id == _OMEN_CHAIN
        yield
        return receipt

    def decode(**kwargs: Any) -> Generator[None, None, MagicMock]:
        assert kwargs["chain_id"] == _OMEN_CHAIN
        yield
        ok, failed = (
            ContractApiMessage.Performative.STATE,
            ContractApiMessage.Performative.ERROR,
        )
        message = MagicMock(performative=ok if decodes else failed)
        message.state.body = {"events": sales}
        return message

    behaviour.get_transaction_receipt = get_receipt
    behaviour.get_contract_api_response = decode


def _omen_settle(
    tmp_path: Path,
    receipt: Optional[Dict[str, Any]],
    unread_sales: Optional[List[str]] = None,
    decodes: bool = True,
    tx_hash: Optional[str] = "0xtx",
    unsaved: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    logger: Optional[MagicMock] = None,
    sales: Sequence[Dict[str, Any]] = (_SALE,),
    unsettled: Optional[Dict[str, Any]] = None,
) -> MagicMock:
    """Run the post-settlement step of a sweep; return the feed mock."""
    behaviour = object.__new__(_TestablePostOmenWithdraw)
    behaviour.context = MagicMock()  # type: ignore[assignment]
    if logger is not None:
        behaviour.context.logger = logger
    behaviour.context.params.store_path = tmp_path
    behaviour.context.state.positions_sold_recorded = False
    behaviour.context.state.withdrawal_unsaved_records = unsaved or {}
    behaviour.context.state.omen_unread_sales = (
        [] if unread_sales is None else unread_sales
    )
    behaviour.context.state.omen_unsettled_positions = (
        {} if unsettled is None else unsettled
    )
    _stub_receipt(behaviour, receipt, decodes, sales)
    behaviour._record_feed_event = MagicMock()  # type: ignore[method-assign]
    synced = MagicMock(final_tx_hash=tx_hash)
    with patch.object(_TestablePostOmenWithdraw, "synchronized_data", synced):
        list(behaviour._parse_receipt_and_persist())
    return behaviour._record_feed_event


def _omen_sweep(
    tmp_path: Path,
    creator_rows: Optional[List[Dict[str, Any]]],
    pages: List[Dict[str, Any]],
    sizing: Literal["ok", "dust", "error"] = "ok",
    unread_sales: Optional[List[str]] = None,
    receipt: Optional[Dict[str, Any]] = None,
    logger: Optional[MagicMock] = None,
    held: Any = 10**18,
    batches: Optional[List[Any]] = None,
    attempts: int = 1,
    unsettled: Optional[Dict[str, Any]] = None,
    lost: Optional[Dict[str, Any]] = None,
    unsized: Sequence[str] = (),
    held_once_built: Optional[int] = None,
) -> Any:
    """Run one Omen sweep against canned subgraph pages.

    The positions fetch, the filter and the on-disk store are real; the other
    reads and the sizing are stubbed.

    :param tmp_path: directory holding the chatui store.
    :param creator_rows: the rows the trades subgraph returns; None if it fails.
    :param pages: the bodies' ``data`` for each positions request.
    :param sizing: how sizing each position ends.
    :param unread_sales: earlier sweeps whose receipt was not read.
    :param receipt: the receipt those sweeps now have.
    :param logger: records the log lines.
    :param held: the Safe's on-chain balance of each position, or a list with one per
        read; None if unreadable.
    :param batches: receives the planned multisend batches.
    :param attempts: how often a failed read is tried.
    :param unsettled: the positions of sweeps not settled, by token id; receives this one's.
    :param lost: the sales already known to be lost, by token id.
    :param unsized: the token ids whose sizing fails, whatever ``sizing`` says.
    :param held_once_built: replaces ``held`` once the transaction is built, if given.
    :return: the payload and the mock recording the feed events.
    """
    behaviour = object.__new__(_TestableOmenWithdraw)
    behaviour.context = MagicMock()  # type: ignore[assignment]
    behaviour.context.agent_address = "agent_x"
    behaviour.context.params.store_path = tmp_path
    behaviour.context.params.withdrawal_max_fak_attempts = attempts
    behaviour.context.params.withdrawal_fak_backoff_s = [0] * (attempts - 1)
    behaviour.sleep = _returns  # type: ignore[method-assign,assignment]
    behaviour.context.state.positions_sold_recorded = False
    behaviour.context.state.withdrawal_unsaved_records = {}
    behaviour.context.state.omen_unread_sales = (
        [] if unread_sales is None else unread_sales
    )
    behaviour.context.state.omen_unsettled_positions = (
        {} if unsettled is None else unsettled
    )
    behaviour.context.state.omen_lost_sales = {} if lost is None else lost
    if logger is not None:
        behaviour.context.logger = logger
    _stub_receipt(behaviour, receipt)
    decode = behaviour.get_contract_api_response

    def contract_call(**kwargs: Any) -> Generator[None, None, Any]:
        if kwargs["contract_callable"] != "get_balance_of":
            return decode(**kwargs)
        assert (kwargs["owner"], kwargs["chain_id"]) == ("0xSafe", _OMEN_CHAIN)
        balance = held.pop(0) if isinstance(held, list) else held
        performatives = ContractApiMessage.Performative
        message = MagicMock(
            performative=performatives.ERROR if balance is None else performatives.STATE
        )
        message.state.body = {"balance": balance}
        return _returns(message)

    behaviour.get_contract_api_response = contract_call  # type: ignore[method-assign,assignment]
    subgraph = behaviour.context.conditional_tokens_subgraph
    subgraph.get_spec.return_value = {}
    subgraph.process_response.side_effect = lambda raw: json.loads(raw.body)["data"][
        "user"
    ]["userPositions"]
    remaining = iter(pages)

    def http_response(**_: Any) -> Generator[None, None, MagicMock]:
        yield
        return MagicMock(body=json.dumps({"data": next(remaining)}))

    def trades(_: str) -> Generator[None, None, Optional[List[Dict[str, Any]]]]:
        yield
        return creator_rows

    def size_position(
        position: Any, include_approval: bool
    ) -> Generator[None, None, Any]:
        yield
        behaviour.context.logger.info(f"sized, approval={include_approval}")
        if sizing == "error" or position.token_id in unsized:
            behaviour._store.record_error(position, "calcSellAmount reverted")
            return None
        return [position] if sizing == "ok" else None

    def build_step(_: Any) -> Generator[None, None, None]:
        nonlocal held
        yield
        if held_once_built is not None:
            held = held_once_built

    behaviour.get_http_response = http_response  # type: ignore[method-assign,assignment]
    behaviour.fetch_withdrawal_creator_fpmms = trades  # type: ignore[method-assign,assignment]
    behaviour._size_and_build_position = size_position  # type: ignore[method-assign,assignment]
    behaviour.wait_for_condition_with_sleep = build_step  # type: ignore[method-assign,assignment]
    behaviour._record_feed_event = MagicMock()  # type: ignore[method-assign]
    synced = MagicMock(safe_contract_address="0xSafe")
    with (
        patch.object(_TestableOmenWithdraw, "synchronized_data", synced),
        patch.object(_TestableOmenWithdraw, "tx_hex", "0xtx"),
        patch.object(_TestableOmenWithdraw, "multisend_batches", create=True),
    ):
        payload = _drive(behaviour._build_payload())
        if batches is not None:
            batches += behaviour.multisend_batches
        return payload, behaviour._record_feed_event


class TestOmenWithdrawUnindexedSafe:
    """A sweep must not report success on positions the subgraph can't see yet."""

    @pytest.mark.parametrize(
        "pages", [[_UNKNOWN_USER], [_NO_ROWS]], ids=["unknown-user", "no-rows"]
    )
    def test_safe_with_trades_and_no_position_rows_errors(
        self, tmp_path: Path, pages: List[Dict[str, Any]]
    ) -> None:
        """Trades without position rows mean the funds' whereabouts are unknown."""
        _seed_store(tmp_path)

        payload, feed = _omen_sweep(tmp_path, [_OMEN_CREATOR_ROW], pages)

        store = _read_store(tmp_path)
        assert payload.event == Event.WITHDRAWAL_DONE.value
        assert store["withdrawal_state"] == "errored"
        assert len(store["withdrawal_errors"]) == 1
        assert store["withdrawal_errors"][0]["token_id"] == ""
        feed.assert_not_called()

    @pytest.mark.parametrize(
        "creator_rows,pages",
        [
            ([], [_UNKNOWN_USER]),
            ([], [_NO_ROWS]),
            ([_OMEN_CREATOR_ROW], _NOTHING_LEFT),
        ],
        ids=["no-trades-unknown-user", "no-trades-no-rows", "fully-exited-safe"],
    )
    def test_safe_with_nothing_to_sell_completes(
        self,
        tmp_path: Path,
        creator_rows: List[Dict[str, Any]],
        pages: List[Dict[str, Any]],
    ) -> None:
        """A Safe that never traded, or has sold everything, still completes."""
        _seed_store(tmp_path)

        payload, feed = _omen_sweep(tmp_path, creator_rows, pages)

        store = _read_store(tmp_path)
        assert payload.event == Event.WITHDRAWAL_DONE.value
        assert store["withdrawal_state"] == "complete"
        assert store["withdrawal_errors"] == []
        feed.assert_called_once()

    def test_finished_store_sells_once_indexed(self, tmp_path: Path) -> None:
        """A finished result outlives an unindexed read, then sells when indexed."""
        _seed_store(tmp_path, withdrawal_state="complete")

        _omen_sweep(tmp_path, [_OMEN_CREATOR_ROW], [_UNKNOWN_USER])
        assert _read_store(tmp_path)["withdrawal_state"] == "complete"

        payload, _ = _omen_sweep(
            tmp_path,
            [_OMEN_CREATOR_ROW],
            [_omen_positions_page(str(10**18)), _NO_ROWS],
        )

        store = _read_store(tmp_path)
        assert payload.event == Event.PREPARE_TX.value
        assert store["withdrawal_state"] == "selling"
        assert store["withdrawal_errors"] == []


_OLD_FILL = {"token_id": "", "fpmm": "0xf", "outcome_index": 0, "shares_sold": 1.0}


class TestOmenWithdrawalResult:
    """What a withdrawal's result becomes when the sweep runs again."""

    @pytest.mark.parametrize(
        "creator_rows,pages,is_failure",
        [
            ([_OMEN_CREATOR_ROW], _NOTHING_LEFT, False),
            ([_OMEN_CREATOR_ROW], [_UNKNOWN_USER], True),
            (None, [_NO_ROWS], True),
        ],
        ids=["nothing-left", "positions-not-indexed", "trades-read-fails"],
    )
    def test_finished_result_is_kept(
        self,
        tmp_path: Path,
        creator_rows: Optional[List[Dict[str, Any]]],
        pages: List[Dict[str, Any]],
        is_failure: bool,
    ) -> None:
        """Finding nothing, or failing to look, changes nothing after ``complete``."""
        _seed_store(tmp_path, withdrawal_state="complete", withdrawal_fills=[_OLD_FILL])
        before = _read_store(tmp_path)
        logger = MagicMock()

        payload, feed = _omen_sweep(tmp_path, creator_rows, pages, logger=logger)

        assert payload.event == Event.WITHDRAWAL_DONE.value
        assert _read_store(tmp_path) == before
        feed.assert_not_called()
        warnings = str(logger.warning.call_args_list)
        assert ("keeping the saved result" in warnings) is is_failure

    def test_sold_position_still_listed_keeps_the_result(self, tmp_path: Path) -> None:
        """After a sale, an outdated subgraph row is not taken for something to sell."""
        _seed_store(tmp_path)
        _omen_sweep(tmp_path, [_OMEN_CREATOR_ROW], _ONE_POSITION)
        _omen_settle(tmp_path, _SOLD_RECEIPT)
        sold = _read_store(tmp_path)
        assert (sold["withdrawal_state"], len(sold["withdrawal_fills"])) == (
            "complete",
            1,
        )

        payload, _ = _omen_sweep(tmp_path, [_OMEN_CREATOR_ROW], _ONE_POSITION, held=0)

        assert payload.event == Event.WITHDRAWAL_DONE.value
        assert _read_store(tmp_path) == sold

    @pytest.mark.parametrize("state", ["complete", "armed"])
    def test_unreadable_balance_is_a_failed_read(
        self, tmp_path: Path, state: str
    ) -> None:
        """It changes nothing after ``complete`` and is an error before it."""
        _seed_store(tmp_path, withdrawal_state=state)
        before = _read_store(tmp_path)

        _omen_sweep(tmp_path, [_OMEN_CREATOR_ROW], _ONE_POSITION, held=None)

        store = _read_store(tmp_path)
        if state == "complete":
            assert store == before
            return
        assert store["withdrawal_state"] == "errored"
        assert "position balances" in store["withdrawal_errors"][0]["reason"]

    def test_on_chain_balance_is_sold(self, tmp_path: Path) -> None:
        """A partly sold position is sold by what is left of it."""
        _seed_store(tmp_path)
        batches: List[Any] = []

        _omen_sweep(
            tmp_path, [_OMEN_CREATOR_ROW], _ONE_POSITION, held=7, batches=batches
        )

        assert [position.balance for position in batches] == [7]

    def test_unreadable_state_keeps_the_result(self, tmp_path: Path) -> None:
        """Neither a failed nor an empty sweep replaces a result it can't read."""
        _seed_store(tmp_path, withdrawal_state="complete", withdrawal_fills=[_OLD_FILL])
        before = _read_store(tmp_path)

        with patch.object(OmenWithdrawalStore, "is_complete", return_value=None):
            for creator_rows, pages in (
                (None, [_NO_ROWS]),
                ([_OMEN_CREATOR_ROW], _NOTHING_LEFT),
            ):
                payload, feed = _omen_sweep(tmp_path, creator_rows, pages)
                assert payload.event == Event.WITHDRAWAL_DONE.value
                assert _read_store(tmp_path) == before
                feed.assert_not_called()

    @pytest.mark.parametrize(
        "held,sizing", [(0, "ok"), (10**18, "dust")], ids=["none-held", "only-dust"]
    )
    @pytest.mark.parametrize("state", ["complete", "errored"])
    def test_unreadable_errors_keep_the_result(
        self, tmp_path: Path, state: str, held: int, sizing: Literal["ok", "dust"]
    ) -> None:
        """One failed read must not turn a finished withdrawal into a failed one."""
        _seed_store(tmp_path, withdrawal_state=state)
        before = _read_store(tmp_path)
        logger = MagicMock()
        with patch.object(OmenWithdrawalStore, "errors", return_value=None):
            payload, _ = _omen_sweep(
                tmp_path,
                [_OMEN_CREATOR_ROW],
                _ONE_POSITION,
                held=held,
                sizing=sizing,
                logger=logger,
            )
        assert payload.event == Event.WITHDRAWAL_DONE.value
        assert _read_store(tmp_path) == before
        assert "result unchanged" in str(logger.warning.call_args)

    def test_sold_position_does_not_hide_the_next(self, tmp_path: Path) -> None:
        """Only the position that is still held is sold."""
        _seed_store(tmp_path)
        position = TestOmenWithdrawContractCalls._POSITION
        batches: List[Any] = []
        with patch(
            f"{OmenWithdrawBehaviour.__module__}.get_withdrawable_positions",
            return_value=[position, replace(position, token_id="8")],  # nosec B106
        ):
            _omen_sweep(
                tmp_path,
                [_OMEN_CREATOR_ROW],
                _ONE_POSITION,
                held=[0, 7],
                batches=batches,
            )
        assert [(sold.token_id, sold.balance) for sold in batches] == [("8", 7)]

    def test_failed_balance_read_is_retried(self, tmp_path: Path) -> None:
        """One failed read does not end the check."""
        _seed_store(tmp_path)
        batches: List[Any] = []
        _omen_sweep(
            tmp_path,
            [_OMEN_CREATOR_ROW],
            _ONE_POSITION,
            held=[None, 7],
            batches=batches,
            attempts=2,
        )
        assert [position.balance for position in batches] == [7]

    def test_every_unread_sale_is_read(self, tmp_path: Path) -> None:
        """Recording one sale does not skip the next."""
        _seed_store(tmp_path, withdrawal_state="errored")
        unread = ["0xa", "0xb"]

        _omen_sweep(
            tmp_path,
            [_OMEN_CREATOR_ROW],
            _NOTHING_LEFT,
            unread_sales=unread,
            receipt=_SOLD_RECEIPT,
        )

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == "complete"
        assert len(store["withdrawal_fills"]) == 2
        assert unread == []

    def test_unreadable_store_keeps_the_sale_unread(self, tmp_path: Path) -> None:
        """Without the planned markets the sale can't be checked, so it waits."""
        _seed_store(tmp_path, withdrawal_state="selling")
        unread: List[str] = []
        with patch.object(OmenWithdrawalStore, "planned_fpmms", return_value=None):
            _omen_settle(tmp_path, _SOLD_RECEIPT, unread)

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == "errored"
        assert store["withdrawal_fills"] == []
        assert unread == ["0xtx"]

    def test_sweep_waits_for_the_earlier_planned_markets(self, tmp_path: Path) -> None:
        """Selling without them would drop the unread sale's fills later."""
        _seed_store(tmp_path, withdrawal_state="errored", planned_fpmms=["0xold"])
        with patch.object(OmenWithdrawalStore, "planned_fpmms", return_value=None):
            payload, _ = _omen_sweep(
                tmp_path, [_OMEN_CREATOR_ROW], _ONE_POSITION, unread_sales=["0xtx"]
            )

        store = _read_store(tmp_path)
        assert payload.event == Event.WITHDRAWAL_DONE.value
        assert store["planned_fpmms"] == ["0xold"]
        assert "could not read the planned markets" in str(store["withdrawal_errors"])

    def test_failed_trades_read_errors_before_complete(self, tmp_path: Path) -> None:
        """An unfinished withdrawal still reports a failed read."""
        _seed_store(tmp_path)

        _omen_sweep(tmp_path, None, [_NO_ROWS])

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == "errored"
        assert "fetch_withdrawal_creator_fpmms" in (
            store["withdrawal_errors"][0]["reason"]
        )

    def test_failed_positions_read_errors_before_complete(self, tmp_path: Path) -> None:
        """A positions read that keeps failing is named in the error."""
        _seed_store(tmp_path)
        with patch.object(
            _TestableOmenWithdraw, "_with_top_level_retry", return_value=iter(())
        ):
            _omen_sweep(tmp_path, [], [])

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == "errored"
        assert "fetch_user_positions" in store["withdrawal_errors"][0]["reason"]

    def test_later_sale_reopens_the_result(self, tmp_path: Path) -> None:
        """A sweep that finds something goes back to ``selling`` and keeps the fills."""
        _seed_store(tmp_path, withdrawal_state="complete", withdrawal_fills=[_OLD_FILL])

        payload, _ = _omen_sweep(tmp_path, [_OMEN_CREATOR_ROW], _ONE_POSITION)

        store = _read_store(tmp_path)
        assert payload.event == Event.PREPARE_TX.value
        assert store["withdrawal_state"] == "selling"
        assert store["withdrawal_fills"] == [_OLD_FILL]
        # Every key a sweep saves must be a setting, or the next boot resets them all.
        assert store["planned_fpmms"]
        ChatuiConfig(**store)

    @pytest.mark.parametrize(
        "state,fills,errors",
        [
            ("complete", [], []),
            ("errored", [_OLD_FILL], [{"token_id": "", "reason": "old"}]),
        ],
        ids=["after-nothing-sold", "after-a-partial-sale"],
    )
    def test_later_sale_completes_with_its_fills(
        self,
        tmp_path: Path,
        state: str,
        fills: List[Dict[str, Any]],
        errors: List[Dict[str, Any]],
    ) -> None:
        """The sweep and its settlement add the new fills and finish."""
        _seed_store(
            tmp_path,
            withdrawal_state=state,
            withdrawal_fills=fills,
            withdrawal_errors=errors,
        )
        _omen_sweep(tmp_path, [_OMEN_CREATOR_ROW], _ONE_POSITION)
        assert _read_store(tmp_path)["withdrawal_state"] == "selling"

        feed = _omen_settle(tmp_path, _SOLD_RECEIPT)

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == "complete"
        assert store["withdrawal_errors"] == []
        assert store["withdrawal_fills"][:-1] == fills
        new = store["withdrawal_fills"][-1]
        assert (new["fpmm"], new["shares_sold"], new["fill_price"]) == (
            _SALE["fpmm"],
            2.0,
            0.5,
        )
        feed.assert_called_once()

    @pytest.mark.parametrize("receipt,decodes", [(None, True), (_SOLD_RECEIPT, False)])
    def test_unread_sale_is_recorded_later(
        self, tmp_path: Path, receipt: Optional[Dict[str, Any]], decodes: bool
    ) -> None:
        """A sale whose receipt can't be read stays ``errored`` until it can."""
        _seed_store(tmp_path, withdrawal_state="selling")
        unread: List[str] = []

        _omen_settle(tmp_path, receipt, unread, decodes)
        assert _read_store(tmp_path)["withdrawal_state"] == "errored"
        assert unread == ["0xtx"]

        _omen_sweep(tmp_path, [_OMEN_CREATOR_ROW], _NOTHING_LEFT, unread_sales=unread)
        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == "errored"
        assert "0xtx" in store["withdrawal_errors"][0]["reason"]

        _, feed = _omen_sweep(
            tmp_path,
            [_OMEN_CREATOR_ROW],
            _NOTHING_LEFT,
            unread_sales=unread,
            receipt=_SOLD_RECEIPT,
        )
        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == "complete"
        assert len(store["withdrawal_fills"]) == 1
        assert store["withdrawal_errors"] == []
        assert unread == []
        feed.assert_called_once()

    @pytest.mark.parametrize("unread,kept", [(["0xtx"], ["0xold"]), ([], [])])
    def test_new_sweep_keeps_only_the_markets_of_an_unread_sale(
        self, tmp_path: Path, unread: List[str], kept: List[str]
    ) -> None:
        """The unread sale must still pass the planned-market filter."""
        _seed_store(tmp_path, withdrawal_state="errored", planned_fpmms=["0xold"])

        payload, _ = _omen_sweep(
            tmp_path, [_OMEN_CREATOR_ROW], _ONE_POSITION, unread_sales=unread
        )

        assert payload.event == Event.PREPARE_TX.value
        planned = _read_store(tmp_path)["planned_fpmms"]
        assert sorted(planned) == sorted([*kept, str(_SALE["fpmm"]).lower()])

    @pytest.mark.parametrize("state", ["complete", "errored"])
    def test_sweep_without_saved_markets_is_not_sent(
        self, tmp_path: Path, state: str
    ) -> None:
        """Its fills would be dropped, so nothing is sold this cycle."""
        _seed_store(tmp_path, withdrawal_state=state, planned_fpmms=["0xold"])
        with patch.object(
            OmenWithdrawalStore, "record_planned_fpmms", return_value=False
        ):
            payload, _ = _omen_sweep(tmp_path, [_OMEN_CREATOR_ROW], _ONE_POSITION)

        store = _read_store(tmp_path)
        assert payload.event == Event.WITHDRAWAL_DONE.value
        assert store["withdrawal_state"] == state
        reasons = [error["reason"] for error in store["withdrawal_errors"]]
        assert reasons == (
            [] if state == "complete" else ["could not save the planned markets"]
        )

    def test_settlement_keeps_the_error_of_a_dropped_position(
        self, tmp_path: Path
    ) -> None:
        """One position sold and one dropped is a partial sale."""
        dropped = {"token_id": "7", "reason": "calcSellAmount reverted"}
        _seed_store(tmp_path, withdrawal_state="selling", withdrawal_errors=[dropped])

        _omen_settle(tmp_path, _SOLD_RECEIPT)

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == "errored"
        assert len(store["withdrawal_fills"]) == 1
        assert store["withdrawal_errors"] == [dropped]

    def test_settlement_with_unreadable_errors_is_not_complete(
        self, tmp_path: Path
    ) -> None:
        """The build step may have saved an error; the log tells why it is ``errored``."""
        _seed_store(tmp_path, withdrawal_state="selling")
        logger = MagicMock()

        with patch.object(OmenWithdrawalStore, "errors", return_value=None):
            feed = _omen_settle(tmp_path, _SOLD_RECEIPT, logger=logger)

        assert _read_store(tmp_path)["withdrawal_state"] == "errored"
        assert "can't read the recorded errors" in str(logger.error.mock_calls)
        feed.assert_not_called()

    def test_unsaved_sweep_error_reaches_the_settlement(self, tmp_path: Path) -> None:
        """The settlement counts an error the sweep could not save."""
        _seed_store(tmp_path, withdrawal_state="selling")
        dropped = {"token_id": "7", "reason": "calcSellAmount reverted"}

        _omen_settle(tmp_path, _SOLD_RECEIPT, unsaved={"withdrawal_errors": [dropped]})

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == "errored"
        assert store["withdrawal_errors"] == [dropped]

    def test_sale_is_noted_before_its_receipt_is_read(self) -> None:
        """A round that times out during the read must not lose the sale."""
        behaviour = object.__new__(_TestablePostOmenWithdraw)
        behaviour.context = MagicMock()
        behaviour.context.state.omen_unread_sales = []
        _stub_receipt(behaviour, _SOLD_RECEIPT)

        reading = behaviour._record_sale("0xtx")
        next(reading)
        reading.close()

        assert behaviour.context.state.omen_unread_sales == ["0xtx"]

    @pytest.mark.parametrize(
        "receipt,reason",
        [
            ({"status": 0}, "reverted"),
            (
                {"status": 1, "logs": [{"topics": [EXECUTION_FAILURE_TOPIC0]}]},
                "ExecutionFailure",
            ),
        ],
    )
    def test_failed_sale_is_not_read_again(
        self, tmp_path: Path, receipt: Dict[str, Any], reason: str
    ) -> None:
        """A sweep tx that failed on-chain sold nothing, so it is dropped."""
        _seed_store(tmp_path, withdrawal_state="selling")
        unread: List[str] = []

        _omen_settle(tmp_path, receipt, unread)

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == "errored"
        assert reason in store["withdrawal_errors"][0]["reason"]
        assert unread == []

        unread, logger = ["0xtx"], MagicMock()
        _omen_sweep(
            tmp_path,
            [_OMEN_CREATOR_ROW],
            _ONE_POSITION,
            unread_sales=unread,
            receipt=receipt,
            logger=logger,
        )
        assert unread == []
        assert reason in str(logger.warning.call_args_list)
        assert _read_store(tmp_path)["withdrawal_errors"] == []

    def test_settlement_without_a_tx_hash_errors(self, tmp_path: Path) -> None:
        """A missing tx hash is reported, and leaves nothing to read again."""
        _seed_store(tmp_path, withdrawal_state="selling")
        unread: List[str] = []

        _omen_settle(tmp_path, None, unread, tx_hash=None)

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == "errored"
        assert store["withdrawal_errors"][0]["reason"] == "missing final_tx_hash"
        assert unread == []

    def test_every_sale_of_a_receipt_is_recorded(self, tmp_path: Path) -> None:
        """One sweep sells several positions."""
        _seed_store(tmp_path, withdrawal_state="selling")
        _omen_settle(
            tmp_path, _SOLD_RECEIPT, sales=[_SALE, {**_SALE, "outcome_index": 1}]
        )
        fills = _read_store(tmp_path)["withdrawal_fills"]
        assert [fill["outcome_index"] for fill in fills] == [0, 1]

    def test_every_planned_market_is_saved(self, tmp_path: Path) -> None:
        """The settlement drops the fills of a market that is not."""
        _seed_store(tmp_path)
        position = TestOmenWithdrawContractCalls._POSITION
        with patch(
            f"{OmenWithdrawBehaviour.__module__}.get_withdrawable_positions",
            return_value=[position, replace(position, fpmm_address="0xother")],
        ):
            _omen_sweep(tmp_path, [_OMEN_CREATOR_ROW], _ONE_POSITION)
        assert _read_store(tmp_path)["planned_fpmms"] == ["0xfpmm", "0xother"]

    def test_mined_sweep_that_never_settled_is_an_error(self, tmp_path: Path) -> None:
        """Its shares are gone without a fill, so no later check is complete either."""
        _seed_store(tmp_path)
        shared: Dict[str, Any] = {"unsettled": {}, "lost": {}}
        rows = [_OMEN_CREATOR_ROW]
        _omen_sweep(tmp_path, rows, _ONE_POSITION, **shared)
        assert list(shared["unsettled"]) == ["123"]

        for _ in range(2):
            payload, _ = _omen_sweep(tmp_path, rows, _NOTHING_LEFT, held=0, **shared)
            store = _read_store(tmp_path)
            assert payload.event == Event.WITHDRAWAL_DONE.value
            assert store["withdrawal_state"] == "errored"
            assert store["withdrawal_fills"] == []
            (error,) = store["withdrawal_errors"]
            assert error["token_id"] == "123" and error["shares_remaining"] == 0.0
            assert error["reason"] == "a sale's outcome is unknown"
        assert shared["unsettled"] == {}

    def test_sweep_that_was_not_mined_is_repeated(self, tmp_path: Path) -> None:
        """An unchanged balance means that nothing was sold."""
        _seed_store(tmp_path)
        shared: Dict[str, Any] = {"unsettled": {}, "lost": {}}
        for _ in range(2):
            payload, _ = _omen_sweep(
                tmp_path, [_OMEN_CREATOR_ROW], _ONE_POSITION, **shared
            )
        store = _read_store(tmp_path)
        assert payload.event == Event.PREPARE_TX.value
        assert store["withdrawal_state"] == "selling"
        assert store["withdrawal_errors"] == []
        assert (len(shared["unsettled"]), shared["lost"]) == (1, {})

    def test_partly_sold_position_is_an_error_and_sold_on(self, tmp_path: Path) -> None:
        """Selling the rest, and settling that, does not hide the lost sale."""
        _seed_store(tmp_path)
        shared: Dict[str, Any] = {"unsettled": {}, "lost": {}}
        rows, batches = [_OMEN_CREATOR_ROW], []  # type: ignore[var-annotated]
        _omen_sweep(tmp_path, rows, _ONE_POSITION, **shared)
        payload, _ = _omen_sweep(
            tmp_path, rows, _ONE_POSITION, held=7, batches=batches, **shared
        )
        assert payload.event == Event.PREPARE_TX.value
        assert [position.balance for position in batches] == [7]

        _omen_settle(tmp_path, _SOLD_RECEIPT, unsettled=shared["unsettled"])
        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == "errored"
        assert len(store["withdrawal_fills"]) == len(store["withdrawal_errors"]) == 1

    def test_pending_sweep_mined_after_a_failed_check(self, tmp_path: Path) -> None:
        """An unchanged balance does not mean that the sweep can't be mined any more."""
        _seed_store(tmp_path)
        shared: Dict[str, Any] = {"unsettled": {}, "lost": {}}
        _omen_sweep(tmp_path, [_OMEN_CREATOR_ROW], _ONE_POSITION, **shared)
        _omen_sweep(tmp_path, [_OMEN_CREATOR_ROW], _ONE_POSITION, "dust", **shared)
        assert list(shared["unsettled"]) == ["123"]

        _omen_sweep(tmp_path, [_OMEN_CREATOR_ROW], _NOTHING_LEFT, held=0, **shared)
        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == "errored"
        assert [error["token_id"] for error in store["withdrawal_errors"]] == ["123"]

    @pytest.mark.parametrize(
        "held,reasons,left",
        [
            # The first read is of the listed position, which is gone by now. It is
            # read again after a lost sale.
            ([0, 0, 10**18, 0], ["7"], ["8"]),
            ([0, 10**18, 0, 0], ["8"], ["7"]),
            ([0, 0, None], ["7", ""], ["8"]),
            ([0, None, 0], ["8", ""], ["7"]),
            ([0, 2 * 10**18, 10**18], [], ["7", "8"]),
        ],
        ids=["first", "second", "second-unread", "first-unread", "grown"],
    )
    def test_each_unsettled_position_is_checked(
        self, tmp_path: Path, held: List[Any], reasons: List[str], left: List[str]
    ) -> None:
        """Only a lower balance is a lost sale, whatever the other reads give."""
        _seed_store(tmp_path, withdrawal_state="selling")
        position = TestOmenWithdrawContractCalls._POSITION
        unsettled = {
            "7": position,
            "8": replace(position, token_id="8"),  # nosec B106
        }
        _omen_sweep(
            tmp_path,
            [_OMEN_CREATOR_ROW],
            _ONE_POSITION,
            held=held,
            unsettled=unsettled,
        )
        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == ("errored" if reasons else "complete")
        errors = store["withdrawal_errors"]
        assert [error["token_id"] for error in errors] == reasons
        assert list(unsettled) == left

    def test_sweep_mined_during_the_check_is_not_complete(self, tmp_path: Path) -> None:
        """The later of the two balance reads sees every sale the earlier one saw."""
        _seed_store(tmp_path, withdrawal_state="selling")
        position = TestOmenWithdrawContractCalls._POSITION
        balances = {"123": 10**18}

        def read(_: Any, __: str, token_id: str) -> Any:
            balance = balances[token_id]
            balances[token_id] = 0
            return _returns(balance)

        with patch.object(_TestableOmenWithdraw, "_read_balance", read):
            _omen_sweep(
                tmp_path,
                [_OMEN_CREATOR_ROW],
                _ONE_POSITION,
                "dust",
                unsettled={"123": replace(position, token_id="123")},  # nosec B106
            )
        assert _read_store(tmp_path)["withdrawal_state"] == "errored"

    def _sweep_two(self, tmp_path: Path, listed: str = "78", **kwargs: Any) -> str:
        """Run a sweep of the listed ones of two positions; return its event."""
        first = TestOmenWithdrawContractCalls._POSITION
        market = str(_SALE["fpmm"])  # so that the settlement records its sale
        second = replace(first, token_id="8", fpmm_address=market)  # nosec B106
        rows = [row for row in (first, second) if row.token_id in listed]
        with patch(
            f"{OmenWithdrawBehaviour.__module__}.get_withdrawable_positions",
            return_value=rows,
        ):
            payload, _ = _omen_sweep(
                tmp_path, [_OMEN_CREATOR_ROW], _ONE_POSITION, **kwargs
            )
        return payload.event

    def test_later_sweep_keeps_the_notes_of_an_earlier_one(
        self, tmp_path: Path
    ) -> None:
        """The earlier one may still be mined, whatever the later one sells."""
        _seed_store(tmp_path)
        unsettled: Dict[str, Any] = {}
        self._sweep_two(tmp_path, unsettled=unsettled)
        self._sweep_two(tmp_path, listed="7", unsettled=unsettled)
        assert set(unsettled) == {"7", "8"}

    def test_only_the_positions_of_the_sweep_are_noted(self, tmp_path: Path) -> None:
        """One whose sizing failed is not sold, so its balance falls only by a redeem."""
        _seed_store(tmp_path)
        unsettled: Dict[str, Any] = {}
        self._sweep_two(tmp_path, unsized=["8"], unsettled=unsettled)
        assert list(unsettled) == ["7"]
        assert _read_store(tmp_path)["planned_fpmms"] == ["0xfpmm"]

    def test_sweep_mined_while_the_next_is_built(self, tmp_path: Path) -> None:
        """The next one is not sent, and the lost sale is reported once from then on."""
        _seed_store(tmp_path)
        shared: Dict[str, Any] = {"unsettled": {}, "lost": {}}
        self._sweep_two(tmp_path, listed="7", **shared)
        event = self._sweep_two(tmp_path, held_once_built=0, **shared)
        assert event == Event.WITHDRAWAL_DONE.value
        assert _read_store(tmp_path)["withdrawal_state"] == "errored"
        assert (shared["unsettled"], list(shared["lost"])) == ({}, ["7"])

        event = self._sweep_two(tmp_path, held=[0, 10**18], **shared)
        assert event == Event.PREPARE_TX.value
        _omen_settle(tmp_path, _SOLD_RECEIPT, unsettled=shared["unsettled"])
        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == "errored"
        assert len(store["withdrawal_fills"]) == 1
        (error,) = store["withdrawal_errors"]
        assert (error["token_id"], error["reason"]) == (
            "7",
            "a sale's outcome is unknown",
        )

    @pytest.mark.parametrize(
        "reread,event,sold,reason",
        [
            ([0, 10**18], Event.PREPARE_TX, ["8"], "a sale's outcome is unknown"),
            ([None], Event.WITHDRAWAL_DONE, [], "position balances: retries exhausted"),
        ],
        ids=["read", "unread"],
    )
    def test_sweep_mined_after_the_balances_is_not_sold_again(
        self,
        tmp_path: Path,
        reread: List[Any],
        event: Event,
        sold: List[str],
        reason: str,
    ) -> None:
        """The balances are read again once a sweep is found mined."""
        _seed_store(tmp_path)
        shared: Dict[str, Any] = {"unsettled": {}, "lost": {}}
        self._sweep_two(tmp_path, listed="7", **shared)
        batches: List[Any] = []
        held = [10**18, 10**18, 0, *reread]
        assert (
            self._sweep_two(tmp_path, held=held, batches=batches, **shared)
            == event.value
        )
        assert held == []
        assert [position.token_id for position in batches] == sold
        assert list(shared["unsettled"]) == sold
        errors = _read_store(tmp_path)["withdrawal_errors"]
        assert errors[-1]["reason"] == reason
        assert [error["token_id"] for error in errors][0] == "7"

    def test_position_lost_twice_is_reported_once(self, tmp_path: Path) -> None:
        """The sweep of what an unsettled one left can end unsettled too."""
        _seed_store(tmp_path)
        shared: Dict[str, Any] = {"unsettled": {}, "lost": {}}
        logger = MagicMock()
        for held in (10**18, 7, 0):
            self._sweep_two(tmp_path, listed="7", held=held, logger=logger, **shared)
            errors = _read_store(tmp_path)["withdrawal_errors"]
            assert len(errors) == (held != 10**18)
        assert shared["unsettled"] == {}
        lines = [call.args[0] for call in logger.warning.call_args_list]
        assert [line for line in lines if "never settled" in line] == [
            f"omen withdrawal: the balance of 7 fell from {before} to {after} "
            "in a sweep that never settled"
            for before, after in ((10**18, 7), (7, 0))
        ]

    def test_unread_balance_once_built_stops_the_sweep(self, tmp_path: Path) -> None:
        """Settling it could clear the note of a sweep mined since."""
        _seed_store(tmp_path)
        shared: Dict[str, Any] = {"unsettled": {}, "lost": {}}
        self._sweep_two(tmp_path, listed="7", **shared)
        held = [10**18, 10**18, 10**18, None]
        event = self._sweep_two(tmp_path, held=held, **shared)
        assert event == Event.WITHDRAWAL_DONE.value
        assert _read_store(tmp_path)["withdrawal_state"] == "errored"
        assert (list(shared["unsettled"]), shared["lost"]) == (["7"], {})

    @pytest.mark.parametrize("tx_hash,left", [("0xtx", 0), (None, 1)])
    def test_settlement_takes_over_the_sweep(
        self, tmp_path: Path, tx_hash: Optional[str], left: int
    ) -> None:
        """It does so before it waits for the receipt, unless there is no tx hash."""
        _seed_store(tmp_path, withdrawal_state="selling")
        unsettled = {"7": TestOmenWithdrawContractCalls._POSITION}
        noted: List[int] = []

        def record_sale(*_: Any) -> Any:
            noted.append(len(unsettled))
            return _returns(None)

        with patch.object(_TestablePostOmenWithdraw, "_record_sale", record_sale):
            _omen_settle(tmp_path, _SOLD_RECEIPT, tx_hash=tx_hash, unsettled=unsettled)
        assert noted == ([0] if tx_hash else [])
        assert len(unsettled) == left

    def test_settlement_without_sales_is_read_again(self, tmp_path: Path) -> None:
        """Every sweep holds a sell, so a receipt without one is incomplete."""
        _seed_store(tmp_path, withdrawal_state="selling")
        unread: List[str] = []
        with patch.object(
            _TestablePostOmenWithdraw, "_parse_sell_events", return_value=_returns([])
        ):
            _omen_settle(tmp_path, _SOLD_RECEIPT, unread)

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == "errored"
        assert "no sales found in 0xtx" in store["withdrawal_errors"][0]["reason"]
        assert unread == ["0xtx"]

    def test_unsellable_position_after_a_sale_errors(self, tmp_path: Path) -> None:
        """A found position that can't be sold ends ``errored`` with the earlier fills."""
        _seed_store(tmp_path, withdrawal_state="complete", withdrawal_fills=[_OLD_FILL])

        _omen_sweep(tmp_path, [_OMEN_CREATOR_ROW], _ONE_POSITION, sizing="error")

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == "errored"
        assert store["withdrawal_fills"] == [_OLD_FILL]
        assert len(store["withdrawal_errors"]) == 1

    def test_dust_only_completes_without_selling(self, tmp_path: Path) -> None:
        """Positions too small to sell finish without going through ``selling``."""
        _seed_store(tmp_path)
        states: List[str] = []
        with patch.object(
            OmenWithdrawalStore, "set_state", lambda _, state: states.append(state)
        ):
            _omen_sweep(tmp_path, [_OMEN_CREATOR_ROW], _ONE_POSITION, sizing="dust")

        assert states == ["complete"]

    def test_retry_drops_the_previous_errors(self, tmp_path: Path) -> None:
        """An errored withdrawal with nothing left ends ``complete`` without errors."""
        _seed_store(
            tmp_path,
            withdrawal_state="errored",
            withdrawal_fills=[_OLD_FILL],
            withdrawal_errors=[{"token_id": "", "reason": "old"}],
        )

        _omen_sweep(tmp_path, [_OMEN_CREATOR_ROW], _NOTHING_LEFT)

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == "complete"
        assert store["withdrawal_errors"] == []
        assert store["withdrawal_fills"] == [_OLD_FILL]


class TestPolymarketUnlistedPositions:
    """Positions moved for selling that the DepositWallet does not list yet."""

    @staticmethod
    def _sell(
        tmp_path: Path,
        moved: List[str],
        listed: List[str],
        filled: float = 10.0,
        dust: Optional[List[str]] = None,
        unresolved: Optional[List[UnresolvedOrder]] = None,
        has_unreadable: bool = False,
    ) -> Any:
        """Run the sell step after ``moved`` left the Safe and ``listed`` arrived."""
        behaviour = _make_behaviour(tmp_path, backoff=[])
        behaviour.context.state.withdrawal_unsold_positions = frozenset(moved)
        behaviour.context.state.withdrawal_has_unreadable_position = has_unreadable
        behaviour._record_feed_event = MagicMock()  # type: ignore[method-assign]
        _wire_helpers(behaviour, {}, [])
        behaviour.context.state.polymarket_unresolved_orders = unresolved or []
        positions = [_make_position(token, size=10.0) for token in listed]
        positions += [_make_position(token, size=0.001) for token in dust or []]
        sale = {"status": "matched", "filled_shares": filled, "filled_usdc": 4.0}
        router, _ = _make_request_router(
            fetch_responses=[positions, []], sell_responses=[sale] * len(listed)
        )
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]
        list(behaviour.async_act())
        return behaviour

    @pytest.mark.parametrize("fills", [[], [{"token_id": TOK_B, "shares_sold": 1.0}]])
    def test_nothing_listed_keeps_selling(
        self, tmp_path: Path, fills: List[Dict[str, Any]]
    ) -> None:
        """No error and no feed card until a check really sells, whatever sold before."""
        _seed_store(tmp_path, withdrawal_state="selling", withdrawal_fills=fills)

        behaviour = self._sell(tmp_path, moved=[TOK_A], listed=[])

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == "selling"
        assert store["withdrawal_errors"] == []
        behaviour._record_feed_event.assert_not_called()
        assert f"['{TOK_A}'] not listed" in str(
            behaviour.context.logger.info.mock_calls
        )

        behaviour = self._sell(tmp_path, moved=[TOK_A], listed=[TOK_A])

        assert _read_store(tmp_path)["withdrawal_state"] == "complete"
        behaviour._record_feed_event.assert_called_once()

    def test_unreadable_safe_position_is_not_complete(self, tmp_path: Path) -> None:
        """The rest is sold, but the Safe still holds something."""
        _seed_store(tmp_path, withdrawal_state="selling")

        behaviour = self._sell(
            tmp_path, moved=[TOK_A], listed=[TOK_A], has_unreadable=True
        )

        assert _read_store(tmp_path)["withdrawal_state"] == "selling"
        assert behaviour.context.state.withdrawal_unsold_positions == frozenset()
        behaviour._record_feed_event.assert_called_once()
        logged = str(behaviour.context.logger.info.mock_calls)
        assert "can't be read" in logged and "not listed" not in logged

    def test_partly_listed_is_not_complete(self, tmp_path: Path) -> None:
        """Selling the listed positions does not finish while others are missing."""
        _seed_store(tmp_path, withdrawal_state="selling")

        behaviour = self._sell(tmp_path, moved=[TOK_A, TOK_B], listed=[TOK_A])

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == "selling"
        assert [f["token_id"] for f in store["withdrawal_fills"]] == [TOK_A]
        assert behaviour.context.state.withdrawal_unsold_positions == {TOK_B}
        behaviour._record_feed_event.assert_called_once()

    def test_failed_sale_keeps_the_position_unsold(self, tmp_path: Path) -> None:
        """A position that could not be sold ends ``errored`` and stays expected."""
        _seed_store(tmp_path, withdrawal_state="selling")

        behaviour = self._sell(tmp_path, moved=[TOK_A], listed=[TOK_A], filled=0.0)

        assert _read_store(tmp_path)["withdrawal_state"] == "errored"
        assert behaviour.context.state.withdrawal_unsold_positions == {TOK_A}

    def test_failed_sale_outranks_an_unlisted_position(self, tmp_path: Path) -> None:
        """A failed sale ends ``errored`` even while another position is not listed."""
        _seed_store(tmp_path, withdrawal_state="selling")

        behaviour = self._sell(
            tmp_path, moved=[TOK_A, TOK_B], listed=[TOK_A], filled=0.0
        )

        assert _read_store(tmp_path)["withdrawal_state"] == "errored"
        assert behaviour.context.state.withdrawal_unsold_positions == {TOK_A, TOK_B}

    @pytest.mark.parametrize("listed", [[], [TOK_A]], ids=["alone", "beside-another"])
    def test_moved_position_listed_as_dust_completes(
        self, tmp_path: Path, listed: List[str]
    ) -> None:
        """A moved position that is only dust now is listed, not missing."""
        _seed_store(tmp_path, withdrawal_state="selling")

        behaviour = self._sell(
            tmp_path, moved=[*listed, TOK_B], listed=listed, dust=[TOK_B]
        )

        assert _read_store(tmp_path)["withdrawal_state"] == "complete"
        assert behaviour.context.state.withdrawal_unsold_positions == frozenset()

    def test_failed_sale_after_a_completed_one_is_partial(self, tmp_path: Path) -> None:
        """The earlier check's fill stays beside the new error."""
        earlier = {"token_id": TOK_B, "shares_sold": 1.0, "fill_price": 0.5}
        _seed_store(tmp_path, withdrawal_state="complete", withdrawal_fills=[earlier])

        self._sell(tmp_path, moved=[TOK_A], listed=[TOK_A], filled=0.0)

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == "errored"
        assert store["withdrawal_fills"] == [earlier]
        assert [e["token_id"] for e in store["withdrawal_errors"]] == [TOK_A]

    def test_unresolved_order_keeps_the_result_errored(self, tmp_path: Path) -> None:
        """Selling the rest does not finish while an earlier order is unresolved."""
        _seed_store(tmp_path, withdrawal_state="errored")

        order = UnresolvedOrder(TOK_B, 3.0, "0xo", 3.0)
        behaviour = self._sell(
            tmp_path, moved=[TOK_A], listed=[TOK_A], unresolved=[order]
        )

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == "errored"
        (error,) = store["withdrawal_errors"]
        assert "0xo" in error["reason"]
        assert (error["token_id"], error["shares_remaining"]) == (TOK_B, 3.0)
        assert [f["token_id"] for f in store["withdrawal_fills"]] == [TOK_A]
        assert behaviour.context.state.withdrawal_unsold_positions == {TOK_B}


class TestOmenWithdrawContractCalls:
    """The contract reads and encodings behind sizing a sell."""

    _POSITION = WithdrawablePosition(
        fpmm_address="0xfpmm",
        outcome_index=1,
        balance=10**18,
        condition_id="0xc",
        index_set=2,
        token_id="7",
    )

    @staticmethod
    def _call(method: str, *args: Any, ok: bool = True, **body: Any) -> Any:
        """Call a helper against one contract response; return its result and request."""
        behaviour = object.__new__(_TestableOmenWithdraw)
        behaviour.context = MagicMock()  # type: ignore[assignment]
        behaviour.context.params.conditional_tokens_address = "0xct"
        requests: List[Dict[str, Any]] = []

        def respond(**kwargs: Any) -> Generator[None, None, MagicMock]:
            requests.append(kwargs)
            is_raw = kwargs["contract_callable"] == "calc_sell_amount"
            performatives = ContractApiMessage.Performative
            success = performatives.RAW_TRANSACTION if is_raw else performatives.STATE
            message = MagicMock(performative=success if ok else performatives.ERROR)
            message.state.body = message.raw_transaction.body = body
            yield
            return message

        behaviour.get_contract_api_response = respond  # type: ignore[method-assign,assignment]
        return _drive(getattr(behaviour, method)(*args)), requests[0]

    _CALLS = [
        ("_read_balance", ("0xSafe", "7")),
        ("_read_pool_balances", (_POSITION,)),
        ("_calc_sell_amount_static", ("0xfpmm", 5, 1)),
        ("_build_set_approval_batch", ("0xfpmm",)),
        ("_build_sell_batch", (_POSITION, 5, 9)),
    ]

    @pytest.mark.parametrize("ok", [True, False], ids=["empty-body", "error"])
    @pytest.mark.parametrize("method,args", _CALLS)
    def test_unusable_response_gives_none(
        self, method: str, args: Any, ok: bool
    ) -> None:
        """An error, or a response without the value, reads as nothing."""
        assert self._call(method, *args, ok=ok)[0] is None

    def test_balance(self) -> None:
        """The balance is the Safe's, of this position."""
        result, request = self._call("_read_balance", "0xSafe", "7", balance="3")
        assert result == 3
        assert (request["contract_address"], request["owner"]) == ("0xct", "0xSafe")
        assert request["position_id"] == 7

    def test_pool_balances(self) -> None:
        """The reserves come back as integers."""
        result, request = self._call(
            "_read_pool_balances", self._POSITION, balances=["3", 4]
        )
        assert result == [3, 4]
        assert request["condition_id"] == "0xc"

    def test_calc_sell_amount(self) -> None:
        """The estimate is for the given return amount and outcome."""
        result, request = self._call(
            "_calc_sell_amount_static", "0xfpmm", 5, 1, amount="8"
        )
        assert result == 8
        assert (request["return_amount"], request["outcome_index"]) == (5, 1)

    def test_approval_batch(self) -> None:
        """The approval goes to the conditional tokens, for the market."""
        batch, request = self._call("_build_set_approval_batch", "0xfpmm", data="0x01")
        assert (batch.to, bytes(batch.data)) == ("0xct", b"\x01")
        assert request["operator"] == "0xfpmm"

    def test_sell_batch(self) -> None:
        """The sell goes to the market, with the slippage cap."""
        batch, request = self._call(
            "_build_sell_batch", self._POSITION, 5, 9, data="0x02"
        )
        assert (batch.to, bytes(batch.data)) == ("0xfpmm", b"\x02")
        assert request["max_outcome_tokens_to_sell"] == 9


class TestOmenWithdrawPositionSizing:
    """What sizing one position returns, and what it records when it can't."""

    _POSITION = TestOmenWithdrawContractCalls._POSITION

    def _size(self, tmp_path: Path, **results: Any) -> Any:
        """Size the position with the given contract results; return batches, errors."""
        behaviour = object.__new__(_TestableOmenWithdraw)
        behaviour.context = MagicMock()  # type: ignore[assignment]
        params = behaviour.context.params
        params.store_path = tmp_path
        params.withdrawal_slippage = 0.02
        params.withdrawal_return_buffer = 0.01
        params.dust_epsilon_wxdai = 10**15
        behaviour.context.state.withdrawal_unsaved_records = {}
        helpers = {
            "_read_pool_balances": [10**18, 10**18],
            "_calc_sell_amount_static": 10**17,
            "_build_set_approval_batch": "approval",
            "_build_sell_batch": "sell",
            **results,
        }
        self.calls: Dict[str, Any] = {}

        def answer(name: str, value: Any) -> Callable[..., Any]:
            def run(*args: Any) -> Generator[None, None, Any]:
                self.calls[name] = args
                return _returns(value)

            return run

        for name, value in helpers.items():
            setattr(behaviour, name, answer(name, value))
        batches = _drive(behaviour._size_and_build_position(self._POSITION))
        errors = behaviour._store.errors() or []
        return batches, [error["reason"] for error in errors]

    def test_sized_position_gives_both_batches(self, tmp_path: Path) -> None:
        """The approval comes before the sell."""
        assert self._size(tmp_path) == (["approval", "sell"], [])
        # Half of 1e18 shares' price, less the 1% buffer; the estimate plus 2%.
        returned, max_tokens = 495 * 10**15, 102 * 10**15 + 1
        assert self.calls["_calc_sell_amount_static"] == ("0xfpmm", returned, 1)
        assert self.calls["_build_sell_batch"] == (self._POSITION, returned, max_tokens)

    def test_dust_is_dropped_without_an_error(self, tmp_path: Path) -> None:
        """A position worth less than the threshold is not a failure."""
        pool = [1, 10**18]
        assert self._size(tmp_path, _read_pool_balances=pool) == (None, [])

    @pytest.mark.parametrize(
        "results,reason",
        [
            ({"_read_pool_balances": None}, "pool_balances unavailable"),
            ({"_read_pool_balances": [0, 0]}, "pool_balances unavailable"),
            ({"_calc_sell_amount_static": None}, "calcSellAmount reverted"),
            ({"_calc_sell_amount_static": 0}, "non-positive estimate"),
            ({"_build_set_approval_batch": None}, "encode setApprovalForAll"),
            ({"_build_sell_batch": None}, "encode sell calldata"),
        ],
    )
    def test_failure_drops_the_position_with_its_reason(
        self, tmp_path: Path, results: Dict[str, Any], reason: str
    ) -> None:
        """Each failed step records exactly one error naming it."""
        batches, errors = self._size(tmp_path, **results)
        assert batches is None
        assert len(errors) == 1 and reason in errors[0]


class TestOmenWithdrawalFlow:
    """How the Omen withdrawal behaviours run their steps."""

    @pytest.mark.parametrize("cls", [_TestableOmenWithdraw, _TestablePostOmenWithdraw])
    def test_act_sends_its_payload_and_finishes(self, cls: Any) -> None:
        """Every step runs once, then the payload goes out and the round ends."""
        behaviour = object.__new__(cls)
        behaviour.context = MagicMock()
        behaviour.context.agent_address = "agent_x"
        steps: List[str] = []

        def step(name: str, value: Any = None) -> Callable[..., Any]:
            def run(*_: Any) -> Generator[None, None, Any]:
                steps.append(name)
                yield
                return value

            return run

        sent: List[Any] = []
        behaviour._build_payload = step("build", "payload")
        behaviour._parse_receipt_and_persist = step("parse")
        behaviour._snapshot_funds_locked = step("snapshot")
        behaviour.wait_until_round_end = step("wait")
        behaviour.send_a2a_transaction = lambda payload: iter([sent.append(payload)])  # type: ignore[func-returns-value]
        behaviour.set_done = MagicMock()

        list(behaviour.async_act())

        behaviour.set_done.assert_called_once_with()
        if cls is _TestableOmenWithdraw:
            assert (steps, sent) == (["build", "wait"], ["payload"])
        else:
            assert steps == ["parse", "snapshot", "wait"]
            assert (sent[0].sender, sent[0].vote) == ("agent_x", True)

    def test_top_level_retry_waits_between_attempts(self) -> None:
        """A failed read is retried after the configured backoff."""
        behaviour = object.__new__(_TestableOmenWithdraw)
        behaviour.context = MagicMock()  # type: ignore[assignment]
        behaviour.context.params.withdrawal_max_fak_attempts = 3
        behaviour.context.params.withdrawal_fak_backoff_s = [4, 5]
        slept: List[float] = []
        behaviour.sleep = lambda s: iter([slept.append(s)])  # type: ignore
        results = iter([None, None, "rows"])
        rows = _drive(
            behaviour._with_top_level_retry("read", lambda: _returns(next(results)))
        )
        assert rows == "rows"
        assert slept == [4, 5]

    def test_market_is_approved_once(self, tmp_path: Path) -> None:
        """Selling both outcomes of a market plans both but approves it once."""
        _seed_store(tmp_path)
        position = TestOmenWithdrawContractCalls._POSITION
        with patch(
            f"{OmenWithdrawBehaviour.__module__}.get_withdrawable_positions",
            return_value=[position, replace(position, outcome_index=0)],
        ):
            logger = MagicMock()
            batches: List[Any] = []
            payload, _ = _omen_sweep(
                tmp_path,
                [_OMEN_CREATOR_ROW],
                _ONE_POSITION,
                logger=logger,
                batches=batches,
            )
        assert payload.event == Event.PREPARE_TX.value
        assert [batch.outcome_index for batch in batches] == [0, 1]
        logged = [call.args[0] for call in logger.info.call_args_list]
        assert [line for line in logged if line.startswith("sized")] == [
            "sized, approval=True",
            "sized, approval=False",
        ]

    def test_sales_are_decoded_without_an_emitter_address(self) -> None:
        """The zero address is called, and a reply without events gives no sales."""
        behaviour = object.__new__(_TestablePostOmenWithdraw)
        behaviour.context = MagicMock()
        requests: List[Dict[str, Any]] = []

        def respond(**kwargs: Any) -> Generator[None, None, MagicMock]:
            requests.append(kwargs)
            message = MagicMock(performative=ContractApiMessage.Performative.STATE)
            message.state.body = {}
            return _returns(message)

        behaviour.get_contract_api_response = respond  # type: ignore
        sales = _drive(behaviour._parse_sell_events({"logs": [{"topics": []}]}))
        assert sales == []
        assert int(requests[0]["contract_address"], 16) == 0


class TestPolymarketOrderWithoutOutcome:
    """What the sell loop keeps of an order it could not follow to the end."""

    @staticmethod
    def _wired(
        tmp_path: Path, backoff: Optional[List[int]] = None, **responses: Any
    ) -> Any:
        """Return a behaviour with these connection replies, and the requests it sends."""
        _seed_store(tmp_path)
        behaviour = _make_behaviour(tmp_path, backoff=backoff)
        _wire_helpers(behaviour, {}, [])
        router, sent = _make_request_router(**responses)
        behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]
        return behaviour, sent

    def _start(self, tmp_path: Path, sells: List[Any], orders: Any = ()) -> Any:
        """Return a behaviour with these replies and its sale of 10 shares."""
        behaviour, sent = self._wired(
            tmp_path, sell_responses=sells, get_order_responses=list(orders)
        )
        sale = behaviour._sell_one_position_with_retry(_make_position(TOK_A, size=10.0))
        return behaviour, sale, sent

    _DELAYED = {"status": "delayed", "order_id": "0xo"}
    _SOLD_6 = {"status": "matched", "filled_shares": 6.0, "filled_usdc": 3.0}

    @staticmethod
    def _ended(sold: int, status: str = "ORDER_STATUS_MATCHED") -> Dict[str, str]:
        """Return the lookup reply of an order that ended after selling these shares."""
        return {
            "status": status,
            "size_matched": str(sold * 10**6),
            "price": "0.5",
        }

    def test_only_the_shares_of_the_open_order_are_kept(self, tmp_path: Path) -> None:
        """An earlier partial fill is not part of the order that stays open."""
        behaviour, sale, _ = self._start(
            tmp_path,
            [{"filled_shares": 4.0, "filled_usdc": 2.0}, self._DELAYED],
            [{"status": "ORDER_STATUS_LIVE"}] * 10,
        )
        list(sale)
        assert _open_orders(behaviour) == [("0xo", TOK_A, 6.0)]

    @pytest.mark.parametrize(
        "reply,order_id",
        [
            ({"status": "matched", "filled_shares": 0.0, "order_id": "0xo"}, "0xo"),
            ({"status": "matched", "filled_shares": 0.0, "order_id": ""}, None),
            ({"status": "delayed", "filled_shares": 0.0, "order_id": ""}, None),
            ({"status": "matched", "filled_shares": 9.0, "filled_usdc": 0.0}, None),
            ({"status": "matched", "filled_shares": 0.0, "filled_usdc": 5.0}, None),
        ],
    )
    def test_contradictory_reply_is_not_a_failed_sell(
        self, tmp_path: Path, reply: Any, order_id: Optional[str]
    ) -> None:
        """The order may have sold, so the position is not offered again; an id allows a lookup."""
        behaviour, sale, sent = self._start(tmp_path, [reply] * 3)
        list(sale)
        assert len(sent) == 1
        kept = [(order_id, TOK_A, 10.0)] if order_id else []
        assert _open_orders(behaviour) == kept
        (error,) = _read_store(tmp_path)["withdrawal_errors"]
        assert error["reason"] == (
            f"order outcome unknown: contradictory '{reply['status']}' reply"
        )
        assert repr(reply) in str(behaviour.context.logger.error.call_args.args[0])

    def test_delayed_order_matched_without_a_fill_stays_open(
        self, tmp_path: Path
    ) -> None:
        """The lookup contradicts itself, so the shares are not offered again."""
        ended = self._ended(0)
        behaviour, sale, sent = self._start(tmp_path, [self._DELAYED] * 3, [ended])
        list(sale)
        sells = [
            payload
            for payload in sent
            if payload["request_type"] == RequestType.SELL_POSITION.value
        ]
        assert len(sells) == 1
        assert _open_orders(behaviour) == [("0xo", TOK_A, 10.0)]
        (error,) = _read_store(tmp_path)["withdrawal_errors"]
        assert "nothing was filled" in error["reason"]

    def test_fill_beside_an_error_is_saved(self, tmp_path: Path) -> None:
        """Only what is left of the position is offered again."""
        reply = {
            "status": "matched",
            "filled_shares": 4.0,
            "filled_usdc": 2.0,
            "error": "partly refused",
        }
        _, sale, sent = self._start(tmp_path, [reply, self._SOLD_6])
        list(sale)
        assert [payload["params"]["amount"] for payload in sent] == [10.0, 6.0]
        fills = _read_store(tmp_path)["withdrawal_fills"]
        assert [fill["shares_sold"] for fill in fills] == [4.0, 6.0]

    def test_unmatched_sell_is_retried(self, tmp_path: Path) -> None:
        """A zero fill with a status that explains it leaves nothing open."""
        reply = {"status": "unmatched", "filled_shares": 0.0, "order_id": "0xo"}
        behaviour, sale, sent = self._start(tmp_path, [reply] * 3)
        list(sale)
        assert len(sent) == 3
        assert _open_orders(behaviour) == []

    def test_reason_is_that_of_the_last_attempt(self, tmp_path: Path) -> None:
        """An earlier refusal does not explain why the last one sold nothing."""
        refused, unmatched = {"error": "no match"}, {"status": "unmatched"}
        _, sale, _ = self._start(tmp_path, [refused, refused, unmatched])
        list(sale)
        (error,) = _read_store(tmp_path)["withdrawal_errors"]
        assert error["reason"] == "no liquidity after FAK attempts"

    def test_unknown_outcome_stops_without_a_reason(self, tmp_path: Path) -> None:
        """The shares are never offered again while the order is open."""
        behaviour, sale, sent = self._start(tmp_path, [self._DELAYED] * 3)
        unknown = MagicMock(side_effect=lambda *_: _returns((None, None)))
        with patch.object(behaviour, "_resolve_delayed_order", unknown):
            list(sale)
        assert len(sent) == 1
        (error,) = _read_store(tmp_path)["withdrawal_errors"]
        assert error["reason"] == "order outcome unknown"

    def test_open_order_is_an_error_of_the_next_sell_off(self, tmp_path: Path) -> None:
        """Its error names the order."""
        behaviour, _ = self._wired(tmp_path, fetch_responses=[[]])
        order = UnresolvedOrder(TOK_A, 10.0, "0xo", 10.0)
        behaviour.context.state.polymarket_unresolved_orders = [order]
        list(behaviour.async_act())
        (error,) = _read_store(tmp_path)["withdrawal_errors"]
        assert error["reason"] == "order 0xo is still unresolved"

    @pytest.mark.parametrize(
        "steps,kept", [(1, []), (2, [("0xo", TOK_A, 10.0)])], ids=["sell", "poll"]
    )
    def test_order_is_kept_while_it_is_polled(
        self, tmp_path: Path, steps: int, kept: List[Any]
    ) -> None:
        """A round that times out loses only an order that has no id yet."""
        behaviour, sale, _ = self._start(tmp_path, [self._DELAYED])
        for _ in range(steps):
            next(sale)
        sale.close()
        assert _open_orders(behaviour) == kept

    @pytest.mark.parametrize(
        "reply", [None, {"error": "lost", "outcome_unknown": True}]
    )
    def test_sell_without_an_answer_is_not_repeated(
        self, tmp_path: Path, reply: Any
    ) -> None:
        """It may have sold, so it ends as an error; without an id it can't be looked up."""
        behaviour, sale, sent = self._start(tmp_path, [reply])
        list(sale)
        assert len(sent) == 1
        assert _open_orders(behaviour) == []
        (error,) = _read_store(tmp_path)["withdrawal_errors"]
        assert error["shares_remaining"] == 10.0

    @pytest.mark.parametrize("status", ["matched", "live", "unmatched"])
    def test_unknown_outcome_with_an_id_is_kept_for_a_lookup(
        self, tmp_path: Path, status: str
    ) -> None:
        """Whatever the status, the shares are not offered again."""
        reply = {
            "order_id": "0xo",
            "status": status,
            "error": "unreadable amounts",
            "outcome_unknown": True,
        }
        behaviour, sale, sent = self._start(tmp_path, [reply] * 3)
        list(sale)
        assert len(sent) == 1
        assert _open_orders(behaviour) == [("0xo", TOK_A, 10.0)]
        (error,) = _read_store(tmp_path)["withdrawal_errors"]
        assert error["reason"] == "order outcome unknown: unreadable amounts"

    @pytest.mark.parametrize(
        "reply,unanswered",
        [
            (None, {TOK_A: 10.0}),
            ({"error": "lost", "outcome_unknown": True}, {TOK_A: 10.0}),
            ({"status": "delayed"}, {TOK_A: 10.0}),
            ({"error": "lost", "outcome_unknown": True, "order_id": "0xo"}, {}),
            ({"error": "no match"}, {}),
            ({"status": "matched", "filled_shares": 9.0, "filled_usdc": 4.0}, {}),
        ],
    )
    def test_sell_is_noted_until_it_is_answered(
        self, tmp_path: Path, reply: Any, unanswered: Dict[str, float]
    ) -> None:
        """Before it is sent, and after it only if nothing can tell what it sold."""
        behaviour, sale, _ = self._start(tmp_path, [reply])
        shared = behaviour.context.state
        next(sale)
        assert shared.polymarket_unanswered_sells == {TOK_A: 10.0}
        next(sale, None)
        assert shared.polymarket_unanswered_sells == unanswered

    def test_retry_without_an_answer_is_noted(self, tmp_path: Path) -> None:
        """Not only the first attempt can be the one that sold."""
        behaviour, sale, sent = self._start(tmp_path, [{"status": "unmatched"}, None])
        list(sale)
        assert len(sent) == 2
        assert behaviour.context.state.polymarket_unanswered_sells == {TOK_A: 10.0}

    def test_dust_is_not_noted(self, tmp_path: Path) -> None:
        """The limit itself still counts as dust."""
        behaviour, _, _ = self._start(tmp_path, [])
        behaviour._note_unanswered(TOK_A, DUST_EPSILON)
        assert behaviour.context.state.polymarket_unanswered_sells == {}

    @pytest.mark.parametrize(
        "sizes,replies,sold,state,unanswered",
        [
            # The order sold 5; the sell of the other 5 got no answer.
            ([10.0, 5.0], [_DELAYED, None], 5, "errored", {TOK_A: 5.0}),
            # The unanswered sell sold nothing, and the order sold its shares.
            ([10.0, 10.0], [None, _DELAYED], 10, "complete", {}),
            ([10.0, 10.0], [None, _DELAYED], 4, "errored", {TOK_A: 6.0}),
            # The order sold only after the same shares were offered again.
            ([10.0, 10.0], [_DELAYED, None], 10, "complete", {}),
            ([10.0, 10.0, 6.0], [_DELAYED, None, _SOLD_6], 4, "complete", {}),
            # A recorded fill between the two sells leaves only 4 shares open.
            ([10.0, 10.0, 4.0], [_DELAYED, _SOLD_6, None], 4, "complete", {}),
            # Without an unanswered sell, what the order did not sell is no concern.
            ([10.0], [_DELAYED], 4, "complete", {}),
            ([10.0, 10.0], [_DELAYED, {"error": "no match"}], 4, "complete", {}),
        ],
    )
    def test_late_fill_of_an_order_beside_an_unanswered_sell(
        self,
        tmp_path: Path,
        sizes: List[float],
        replies: List[Any],
        sold: int,
        state: str,
        unanswered: Dict[str, float],
    ) -> None:
        """The order's lookup fails during its own sell-off and succeeds later."""
        fetches: List[Any] = []
        for size in sizes:
            fetches += [[_make_position(TOK_A, size=size)], []]
        behaviour, _ = self._wired(
            tmp_path,
            backoff=[],
            fetch_responses=fetches,
            sell_responses=replies,
            get_order_responses=[None] * 6 + [self._ended(sold)],
        )
        for _ in sizes:
            list(behaviour.async_act())
        behaviour._store.clear_errors()
        list(behaviour._settle_unresolved_orders())
        behaviour._finish_withdrawal(complete=True)

        store = _read_store(tmp_path)
        fills = [fill["shares_sold"] for fill in store["withdrawal_fills"]]
        assert fills == [6.0] * replies.count(self._SOLD_6) + [sold]
        assert store["withdrawal_state"] == state
        assert behaviour.context.state.polymarket_unanswered_sells == unanswered

    def test_timeout_keeps_the_shares_of_open_orders(self, tmp_path: Path) -> None:
        """They are noted before the sell is sent; orders can cover the same shares."""
        behaviour, sale, _ = self._start(tmp_path, [])
        behaviour.context.state.polymarket_unresolved_orders = [
            UnresolvedOrder(TOK_A, 10.0, "0xo", 10.0),
            UnresolvedOrder(TOK_A, 12.0, "0xp", 12.0),
        ]
        next(sale)
        sale.close()
        assert behaviour.context.state.polymarket_unanswered_sells == {TOK_A: 12.0}

    def test_fill_of_one_order_does_not_account_for_another(
        self, tmp_path: Path
    ) -> None:
        """Two orders sell 5 and 3 of 10 shares, and the last 2 get no answer."""
        other = UnresolvedOrder(TOK_B, 90.0, "0xb", 90.0)
        behaviour, _ = self._wired(
            tmp_path,
            backoff=[],
            sell_responses=[
                self._DELAYED,
                {"status": "delayed", "order_id": "0xp"},
                None,
            ],
            get_order_responses=[None] * 13
            + [self._ended(5), None, None, self._ended(3)],
        )
        behaviour.context.state.polymarket_unresolved_orders = [other]
        for size in (10.0, 5.0):
            position = _make_position(TOK_A, size=size)
            list(behaviour._sell_one_position_with_retry(position))
        list(behaviour._settle_unresolved_orders())
        assert _open_orders(behaviour) == [("0xb", TOK_B, 90.0), ("0xp", TOK_A, 5.0)]
        position = _make_position(TOK_A, size=2.0)
        list(behaviour._sell_one_position_with_retry(position))
        list(behaviour._settle_unresolved_orders())

        assert behaviour.context.state.polymarket_unanswered_sells == {TOK_A: 2.0}
        assert other.unrecorded == 90.0

    def test_other_sales_do_not_hide_an_unanswered_sell(self, tmp_path: Path) -> None:
        """Selling the rest does not make the withdrawal complete."""
        behaviour, _ = self._wired(
            tmp_path,
            backoff=[],
            fetch_responses=[[_make_position(TOK_B, size=10.0)], []],
            sell_responses=[
                {"status": "matched", "filled_shares": 10.0, "filled_usdc": 4.0}
            ],
        )
        behaviour.context.state.polymarket_unanswered_sells = {TOK_A: 10.0}
        list(behaviour.async_act())

        store = _read_store(tmp_path)
        assert store["withdrawal_state"] == "errored"
        assert [fill["token_id"] for fill in store["withdrawal_fills"]] == [TOK_B]
        (error,) = store["withdrawal_errors"]
        assert (error["token_id"], error["reason"]) == (
            TOK_A,
            "a sale's outcome is unknown",
        )

    @pytest.mark.parametrize(
        "left,replies,amounts,state,unanswered",
        [
            # The first sell sold nothing, and later fills account for every share.
            ([10.0], [10.0], [10.0], "complete", {}),
            ([10.0, 7.0], [3.0, 7.0], [10.0, 7.0], "complete", {}),
            # It sold 4 shares, or all of them just after the next check's read.
            ([6.0], [6.0], [6.0], "errored", {TOK_A: 4.0}),
            ([10.0, 0.0], [None], [10.0], "errored", {TOK_A: 10.0}),
            # What is left is dust.
            ([10.0], [9.995], [10.0], "complete", {}),
            # A second unanswered sell offers shares of the first again.
            ([6.0, 6.0], ["lost", 6.0], [6.0, 6.0], "errored", {TOK_A: 4.0}),
            ([10.0, 10.0], ["lost", 10.0], [10.0, 10.0], "complete", {}),
        ],
    )
    def test_only_fills_account_for_an_unanswered_sell(
        self,
        tmp_path: Path,
        left: List[float],
        replies: List[Any],
        amounts: List[float],
        state: str,
        unanswered: Dict[str, float],
    ) -> None:
        """Later sell-offs offer what is still held; ``None`` is a refusal, "lost" no answer."""
        fetches: List[Any] = []
        for size in [10.0, *left]:
            fetches += [[_make_position(TOK_A, size=size)], []]
        special: Dict[Any, Any] = {None: {"error": "not enough balance"}, "lost": None}
        answers = [
            (
                special[filled]
                if filled in special
                else {
                    "status": "matched",
                    "filled_shares": filled,
                    "filled_usdc": filled / 2,
                }
            )
            for filled in replies
        ]
        behaviour, sent = self._wired(
            tmp_path,
            backoff=[],
            fetch_responses=fetches,
            sell_responses=[None, *answers],
        )
        list(behaviour.async_act())
        assert _read_store(tmp_path)["withdrawal_state"] == "errored"
        for _ in left:
            list(behaviour.async_act())

        offered = [
            payload["params"]["amount"]
            for payload in sent
            if payload["request_type"] == RequestType.SELL_POSITION.value
        ]
        store = _read_store(tmp_path)
        assert offered == [10.0, *amounts]
        assert store["withdrawal_state"] == state
        assert behaviour.context.state.polymarket_unanswered_sells == unanswered
        assert [error["reason"] for error in store["withdrawal_errors"]] == [
            "a sale's outcome is unknown" for _ in unanswered
        ]

    def test_refused_sell_leaves_nothing_to_look_up(self, tmp_path: Path) -> None:
        """A definite refusal is retried and then forgotten."""
        behaviour, sale, sent = self._start(tmp_path, [{"error": "no match"}] * 3)
        list(sale)
        assert len(sent) == 3
        assert _open_orders(behaviour) == []

    @pytest.mark.parametrize(
        "status,matched,left",
        [
            ("ORDER_STATUS_CANCELED_MARKET_RESOLVED", 3, [7.0]),
            ("ORDER_STATUS_CANCELED_MARKET_RESOLVED", 10, []),
            ("ORDER_STATUS_CANCELED", 3, []),
        ],
    )
    def test_partial_fill_is_saved_with_the_outcome(
        self, tmp_path: Path, status: str, matched: int, left: List[float]
    ) -> None:
        """A permanent status, or a timeout before the retry, keeps what was sold."""
        ended = self._ended(matched, status)
        behaviour, sale, _ = self._start(tmp_path, [self._DELAYED], [ended])
        for _ in range(4):  # sell, first poll's sleep and lookup, then the outcome
            next(sale, None)
        sale.close()

        store = _read_store(tmp_path)
        (fill,) = store["withdrawal_fills"]
        assert (fill["shares_sold"], fill["fill_price"]) == (matched, 0.5)
        remaining = [error["shares_remaining"] for error in store["withdrawal_errors"]]
        assert remaining == left
        assert _open_orders(behaviour) == []


def test_unreadable_errors_do_not_complete_the_sell_off(tmp_path: Path) -> None:
    """The file may hold an error, so a failed read is not a clean result."""
    _seed_store(tmp_path, withdrawal_state="selling")
    behaviour = _make_behaviour(tmp_path)
    behaviour.context.state.withdrawal_unsold_positions = frozenset({TOK_A})
    with (
        patch.object(behaviour._store, "errors", return_value=None),
        patch.object(behaviour, "_record_positions_sold") as record,
    ):
        behaviour._set_result([_make_position(TOK_A)], [])
    assert _read_store(tmp_path)["withdrawal_state"] == "errored"
    assert behaviour.context.state.withdrawal_unsold_positions == {TOK_A}
    record.assert_not_called()
    logged = str(behaviour.context.logger.error.mock_calls)
    assert "can't read the recorded errors" in logged and "feed card" in logged


@pytest.mark.parametrize("unreadable", ["fills", "errors"])
def test_unreadable_rows_give_no_feed_card(tmp_path: Path, unreadable: str) -> None:
    """The log tells why the finished withdrawal has no card."""
    _seed_store(tmp_path, withdrawal_fills=[{"token_id": TOK_A, "shares_sold": 1.0}])
    behaviour = _make_behaviour(tmp_path)
    with (
        patch.object(behaviour._store, unreadable, return_value=None),
        patch.object(behaviour, "_record_positions_sold") as record,
    ):
        behaviour._finish_withdrawal(complete=False)
    assert _read_store(tmp_path)["withdrawal_state"] == "errored"
    record.assert_not_called()
    assert "feed card" in str(behaviour.context.logger.error.call_args)


def test_unreadable_earlier_fills_leave_the_feed_card(tmp_path: Path) -> None:
    """Old fills can't be told from new ones, so they don't use up the card."""
    _seed_store(tmp_path, withdrawal_fills=[{"token_id": TOK_A, "shares_sold": 1.0}])
    behaviour = _make_behaviour(tmp_path)
    _wire_helpers(behaviour, {}, [])
    behaviour.context.state.withdrawal_unsold_positions = frozenset({TOK_B})
    router, _ = _make_request_router(fetch_responses=[[]])
    behaviour.send_polymarket_connection_request = router  # type: ignore[method-assign,assignment]
    store = behaviour._store
    with (
        patch.object(store, "fills", side_effect=[None, store.fills()]),
        patch.object(behaviour, "_record_positions_sold") as record,
    ):
        list(behaviour.async_act())
    record.assert_not_called()

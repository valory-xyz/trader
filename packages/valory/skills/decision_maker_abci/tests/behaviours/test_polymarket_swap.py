# -*- coding: utf-8 -*-
# ------------------------------------------------------------------------------
#
#   Copyright 2023-2026 Valory AG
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

"""Tests for PolymarketSwapUsdcBehaviour."""

import json
from typing import Optional
from unittest.mock import MagicMock, PropertyMock, patch

import pytest

from packages.valory.protocols.contract_api import ContractApiMessage
from packages.valory.skills.agent_topup_abci.tests.helpers import (
    AGENT,
    ETHER,
    funds_status,
)
from packages.valory.skills.agent_topup_abci.utils import TOPUP_REFILLING_KEY
from packages.valory.skills.decision_maker_abci.behaviours.polymarket_swap import (
    ETHER_VALUE,
    HTTP_OK,
    INTEGRATOR,
    LIFI_QUOTE_URL,
    POLYGON_CHAIN_ID,
    PolymarketSwapUsdcBehaviour,
    SAFE_TX_GAS,
)
from packages.valory.skills.decision_maker_abci.payloads import PolymarketSwapPayload
from packages.valory.skills.funds_manager.behaviours import (
    GET_FUNDS_STATUS_METHOD_NAME,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _noop_gen():  # type: ignore[no-untyped-def]
    """A no-op generator that yields once."""
    yield  # type: ignore[no-untyped-def]


def _return_gen(value):  # type: ignore[no-untyped-def]
    """A generator that yields once and returns a value."""
    yield  # type: ignore[no-untyped-def]
    return value


def _make_behaviour(signer_deficit: Optional[int] = 0):  # type: ignore[no-untyped-def]
    """Return a PolymarketSwapUsdcBehaviour with mocked dependencies."""
    behaviour = object.__new__(PolymarketSwapUsdcBehaviour)  # type: ignore[no-untyped-def]

    context = MagicMock()
    context.agent_address = "test_agent"
    behaviour.__dict__["_context"] = context
    behaviour._get_signer_native_need = lambda: signer_deficit  # type: ignore[method-assign]

    return behaviour


def _run_get_tx_hash(behaviour, threshold: int):  # type: ignore[no-untyped-def]
    """Run get_tx_hash with a Safe address and a swap threshold, and return its result."""
    with patch.object(
        type(behaviour), "synchronized_data", new_callable=PropertyMock
    ) as mock_sd:
        mock_sd.return_value = MagicMock(safe_contract_address="0xsafe")
        with patch.object(
            type(behaviour), "params", new_callable=PropertyMock
        ) as mock_params:
            mock_params.return_value = MagicMock(pol_threshold_for_swap=threshold)
            gen = behaviour.get_tx_hash()
            try:
                while True:
                    next(gen)
            except StopIteration as e:
                return e.value


class TestPolymarketSwapConstants:
    """Tests for module-level constants."""

    def test_safe_tx_gas(self) -> None:
        """SAFE_TX_GAS should be 0."""
        assert SAFE_TX_GAS == 0

    def test_ether_value(self) -> None:
        """ETHER_VALUE should be 0."""
        assert ETHER_VALUE == 0

    def test_polygon_chain_id(self) -> None:
        """POLYGON_CHAIN_ID should be 137."""
        assert POLYGON_CHAIN_ID == 137

    def test_lifi_quote_url(self) -> None:
        """LIFI_QUOTE_URL should be the LiFi API endpoint."""
        assert "li.quest" in LIFI_QUOTE_URL

    def test_http_ok(self) -> None:
        """HTTP_OK should contain 200."""
        assert 200 in HTTP_OK

    def test_integrator(self) -> None:
        """INTEGRATOR should be 'valory'."""
        assert INTEGRATOR == "valory"


class TestPolymarketSwapUsdcBehaviour:
    """Tests for PolymarketSwapUsdcBehaviour."""

    def test_async_act_not_on_polymarket(self) -> None:
        """When not running on Polymarket, should skip swap."""
        behaviour = _make_behaviour()

        payloads_sent = []

        behaviour.send_a2a_transaction = lambda payload: (  # type: ignore[method-assign]
            payloads_sent.append(payload) or (yield)  # type: ignore[func-returns-value]
        )
        behaviour.set_done = MagicMock()  # type: ignore[func-returns-value, method-assign]

        with patch.object(
            type(behaviour), "params", new_callable=PropertyMock
        ) as mock_params:
            mock_params.return_value = MagicMock(is_running_on_polymarket=False)

            gen = behaviour.async_act()
            try:
                while True:
                    next(gen)
            except StopIteration:
                pass

        assert len(payloads_sent) == 1
        payload = payloads_sent[0]
        assert isinstance(payload, PolymarketSwapPayload)
        assert payload.should_swap is False
        assert payload.tx_hash is None

    def test_swap_paper_skips_swap(self) -> None:
        """In paper mode the Safe's POL is never swapped, whatever its balance."""
        behaviour = _make_behaviour()
        payloads_sent = []
        behaviour.get_tx_hash = MagicMock()  # type: ignore[method-assign]
        behaviour.send_a2a_transaction = lambda payload: (  # type: ignore[method-assign]
            payloads_sent.append(payload) or (yield)  # type: ignore[func-returns-value]
        )
        behaviour.set_done = MagicMock()  # type: ignore[method-assign]

        with patch.object(
            type(behaviour), "params", new_callable=PropertyMock
        ) as mock_params:
            mock_params.return_value = MagicMock(
                is_running_on_polymarket=True, paper_trading=True
            )
            for _ in behaviour.async_act():
                pass

        behaviour.get_tx_hash.assert_not_called()
        assert len(payloads_sent) == 1
        assert payloads_sent[0].should_swap is False
        assert payloads_sent[0].tx_hash is None

    def test_async_act_on_polymarket_tx_hash_success(self) -> None:
        """When running on Polymarket and get_tx_hash succeeds, should send swap payload."""
        behaviour = _make_behaviour()

        payloads_sent = []

        behaviour.get_tx_hash = lambda: _return_gen("0xfinalhash")  # type: ignore[method-assign]
        behaviour.send_a2a_transaction = lambda payload: (  # type: ignore[method-assign]
            payloads_sent.append(payload) or (yield)  # type: ignore[func-returns-value]
        )
        behaviour.wait_until_round_end = lambda: (yield)  # type: ignore[func-returns-value, method-assign]
        behaviour.set_done = MagicMock()  # type: ignore[method-assign]

        with patch.object(
            type(behaviour), "params", new_callable=PropertyMock
        ) as mock_params:
            mock_params.return_value = MagicMock(is_running_on_polymarket=True)

            gen = behaviour.async_act()
            try:
                while True:
                    next(gen)
            except StopIteration:
                pass

        assert len(payloads_sent) == 1
        payload = payloads_sent[0]
        assert isinstance(payload, PolymarketSwapPayload)
        assert payload.should_swap is True
        assert payload.tx_hash == "0xfinalhash"
        behaviour.set_done.assert_called_once()

    def test_async_act_on_polymarket_tx_hash_none(self) -> None:
        """When running on Polymarket and get_tx_hash returns None, should send no-swap payload."""
        behaviour = _make_behaviour()

        payloads_sent = []

        behaviour.get_tx_hash = lambda: _return_gen(None)  # type: ignore[method-assign]
        behaviour.send_a2a_transaction = lambda payload: (  # type: ignore[method-assign]
            payloads_sent.append(payload) or (yield)  # type: ignore[func-returns-value]
        )
        behaviour.wait_until_round_end = lambda: (yield)  # type: ignore[func-returns-value, method-assign]
        behaviour.set_done = MagicMock()  # type: ignore[method-assign]

        with patch.object(
            type(behaviour), "params", new_callable=PropertyMock
        ) as mock_params:
            mock_params.return_value = MagicMock(is_running_on_polymarket=True)

            gen = behaviour.async_act()
            try:
                while True:
                    next(gen)
            except StopIteration:
                pass

        assert len(payloads_sent) == 1
        payload = payloads_sent[0]
        assert payload.should_swap is False
        assert payload.tx_submitter is None

    def test_get_balance_success(self) -> None:
        """_get_balance should return balance on success."""
        from packages.valory.protocols.ledger_api import LedgerApiMessage

        behaviour = _make_behaviour()

        response = MagicMock()
        response.performative = LedgerApiMessage.Performative.STATE
        response.state.body = {"get_balance_result": 5000}

        behaviour.get_ledger_api_response = lambda **kwargs: _return_gen(response)  # type: ignore[method-assign]

        gen = behaviour._get_balance("0xsafe")
        result = None
        try:
            while True:
                next(gen)
        except StopIteration as e:
            result = e.value

        assert result == 5000

    def test_get_balance_failure(self) -> None:
        """_get_balance should return None on failure."""
        from packages.valory.protocols.ledger_api import LedgerApiMessage

        behaviour = _make_behaviour()

        response = MagicMock()
        response.performative = LedgerApiMessage.Performative.ERROR

        behaviour.get_ledger_api_response = lambda **kwargs: _return_gen(response)  # type: ignore[method-assign]

        gen = behaviour._get_balance("0xsafe")
        result = None
        try:
            while True:
                next(gen)
        except StopIteration as e:
            result = e.value

        assert result is None

    def test_get_safe_tx_hash_success(self) -> None:
        """_get_safe_tx_hash should return tx hash on success."""
        behaviour = _make_behaviour()

        response = MagicMock()
        response.performative = ContractApiMessage.Performative.STATE
        response.state.body = {"tx_hash": "0xdeadbeef1234"}

        behaviour.get_contract_api_response = lambda **kwargs: _return_gen(response)  # type: ignore[method-assign]

        with patch.object(
            type(behaviour), "synchronized_data", new_callable=PropertyMock
        ) as mock_sd:
            mock_sd.return_value = MagicMock(safe_contract_address="0xsafe")

            gen = behaviour._get_safe_tx_hash(to_address="0xto", data=b"\x00", value=0)
            result = None
            try:
                while True:
                    next(gen)
            except StopIteration as e:
                result = e.value

        # Should strip 0x prefix
        assert result == "deadbeef1234"

    def test_get_safe_tx_hash_failure(self) -> None:
        """_get_safe_tx_hash should return None on failure."""
        behaviour = _make_behaviour()

        response = MagicMock()
        response.performative = ContractApiMessage.Performative.ERROR

        behaviour.get_contract_api_response = lambda **kwargs: _return_gen(response)  # type: ignore[method-assign]

        with patch.object(
            type(behaviour), "synchronized_data", new_callable=PropertyMock
        ) as mock_sd:
            mock_sd.return_value = MagicMock(safe_contract_address="0xsafe")

            gen = behaviour._get_safe_tx_hash(to_address="0xto", data=b"\x00", value=0)
            result = None
            try:
                while True:
                    next(gen)
            except StopIteration as e:
                result = e.value

        assert result is None

    def test_get_tx_hash_balance_none(self) -> None:
        """get_tx_hash should return None when balance is None."""
        behaviour = _make_behaviour()

        behaviour._get_balance = lambda addr: _return_gen(None)  # type: ignore[method-assign]

        with patch.object(
            type(behaviour), "synchronized_data", new_callable=PropertyMock
        ) as mock_sd:
            mock_sd.return_value = MagicMock(safe_contract_address="0xsafe")

            gen = behaviour.get_tx_hash()
            result = None
            try:
                while True:
                    next(gen)
            except StopIteration as e:
                result = e.value

        assert result is None

    def test_get_tx_hash_below_threshold(self) -> None:
        """get_tx_hash should return None when balance is below threshold."""
        behaviour = _make_behaviour()

        behaviour._get_balance = lambda addr: _return_gen(100)  # type: ignore[method-assign]

        with patch.object(
            type(behaviour), "synchronized_data", new_callable=PropertyMock
        ) as mock_sd:
            mock_sd.return_value = MagicMock(safe_contract_address="0xsafe")
            with patch.object(
                type(behaviour), "params", new_callable=PropertyMock
            ) as mock_params:
                mock_params.return_value = MagicMock(pol_threshold_for_swap=200)

                gen = behaviour.get_tx_hash()
                result = None
                try:
                    while True:
                        next(gen)
                except StopIteration as e:
                    result = e.value

        assert result is None

    def test_get_tx_hash_full_success(self) -> None:
        """get_tx_hash should return tx payload data on full success."""
        behaviour = _make_behaviour()

        behaviour._get_balance = lambda addr: _return_gen(1000)  # type: ignore[method-assign]

        lifi_quote = {
            "transactionRequest": {
                "to": "0x1234567890123456789012345678901234567890",
                "data": "0xdeadbeef",
                "value": "0x64",
            }
        }
        behaviour._get_lifi_quote = lambda addr, amount: _return_gen(lifi_quote)  # type: ignore[method-assign]
        # safe_tx_hash must be exactly 64 hex chars (32 bytes)
        safe_hash = "a" * 64
        behaviour._get_safe_tx_hash = (  # type: ignore[method-assign]
            lambda to_address, data, value, safe_tx_gas, operation: _return_gen(
                safe_hash
            )
        )

        with patch.object(
            type(behaviour), "synchronized_data", new_callable=PropertyMock
        ) as mock_sd:
            mock_sd.return_value = MagicMock(safe_contract_address="0xsafe")
            with patch.object(
                type(behaviour), "params", new_callable=PropertyMock
            ) as mock_params:
                mock_params.return_value = MagicMock(pol_threshold_for_swap=100)

                gen = behaviour.get_tx_hash()
                result = None
                try:
                    while True:
                        next(gen)
                except StopIteration as e:
                    result = e.value

        assert result is not None

    def test_get_tx_hash_lifi_quote_none(self) -> None:
        """get_tx_hash should return None when LiFi quote fails."""
        behaviour = _make_behaviour()

        behaviour._get_balance = lambda addr: _return_gen(1000)  # type: ignore[method-assign]
        behaviour._get_lifi_quote = lambda addr, amount: _return_gen(None)  # type: ignore[method-assign]

        with patch.object(
            type(behaviour), "synchronized_data", new_callable=PropertyMock
        ) as mock_sd:
            mock_sd.return_value = MagicMock(safe_contract_address="0xsafe")
            with patch.object(
                type(behaviour), "params", new_callable=PropertyMock
            ) as mock_params:
                mock_params.return_value = MagicMock(pol_threshold_for_swap=100)

                gen = behaviour.get_tx_hash()
                result = None
                try:
                    while True:
                        next(gen)
                except StopIteration as e:
                    result = e.value

        assert result is None

    def test_get_tx_hash_no_transaction_request(self) -> None:
        """get_tx_hash should return None when quote has no transactionRequest."""
        behaviour = _make_behaviour()

        behaviour._get_balance = lambda addr: _return_gen(1000)  # type: ignore[method-assign]
        behaviour._get_lifi_quote = lambda addr, amount: _return_gen({})  # type: ignore[method-assign]

        with patch.object(
            type(behaviour), "synchronized_data", new_callable=PropertyMock
        ) as mock_sd:
            mock_sd.return_value = MagicMock(safe_contract_address="0xsafe")
            with patch.object(
                type(behaviour), "params", new_callable=PropertyMock
            ) as mock_params:
                mock_params.return_value = MagicMock(pol_threshold_for_swap=100)

                gen = behaviour.get_tx_hash()
                result = None
                try:
                    while True:
                        next(gen)
                except StopIteration as e:
                    result = e.value

        assert result is None

    def test_get_tx_hash_missing_lifi_fields(self) -> None:
        """get_tx_hash should return None when transactionRequest lacks required fields."""
        behaviour = _make_behaviour()

        behaviour._get_balance = lambda addr: _return_gen(1000)  # type: ignore[method-assign]
        lifi_quote = {"transactionRequest": {"to": None, "data": None}}
        behaviour._get_lifi_quote = lambda addr, amount: _return_gen(lifi_quote)  # type: ignore[method-assign]

        with patch.object(
            type(behaviour), "synchronized_data", new_callable=PropertyMock
        ) as mock_sd:
            mock_sd.return_value = MagicMock(safe_contract_address="0xsafe")
            with patch.object(
                type(behaviour), "params", new_callable=PropertyMock
            ) as mock_params:
                mock_params.return_value = MagicMock(pol_threshold_for_swap=100)

                gen = behaviour.get_tx_hash()
                result = None
                try:
                    while True:
                        next(gen)
                except StopIteration as e:
                    result = e.value

        assert result is None

    def test_get_tx_hash_invalid_hex_data(self) -> None:
        """get_tx_hash should return None when transaction data is not valid hex."""
        behaviour = _make_behaviour()

        behaviour._get_balance = lambda addr: _return_gen(1000)  # type: ignore[method-assign]
        lifi_quote = {
            "transactionRequest": {
                "to": "0x1234567890123456789012345678901234567890",
                "data": "not_valid_hex_zzz",
                "value": 100,
            }
        }
        behaviour._get_lifi_quote = lambda addr, amount: _return_gen(lifi_quote)  # type: ignore[method-assign]

        with patch.object(
            type(behaviour), "synchronized_data", new_callable=PropertyMock
        ) as mock_sd:
            mock_sd.return_value = MagicMock(safe_contract_address="0xsafe")
            with patch.object(
                type(behaviour), "params", new_callable=PropertyMock
            ) as mock_params:
                mock_params.return_value = MagicMock(pol_threshold_for_swap=100)

                gen = behaviour.get_tx_hash()
                result = None
                try:
                    while True:
                        next(gen)
                except StopIteration as e:
                    result = e.value

        assert result is None

    def test_get_tx_hash_safe_tx_hash_none(self) -> None:
        """get_tx_hash should return None when _get_safe_tx_hash returns None."""
        behaviour = _make_behaviour()

        behaviour._get_balance = lambda addr: _return_gen(1000)  # type: ignore[method-assign]
        lifi_quote = {
            "transactionRequest": {
                "to": "0x1234567890123456789012345678901234567890",
                "data": "0xdeadbeef",
                "value": 100,
            }
        }
        behaviour._get_lifi_quote = lambda addr, amount: _return_gen(lifi_quote)  # type: ignore[method-assign]
        behaviour._get_safe_tx_hash = (  # type: ignore[method-assign]
            lambda to_address, data, value, safe_tx_gas, operation: _return_gen(None)
        )

        with patch.object(
            type(behaviour), "synchronized_data", new_callable=PropertyMock
        ) as mock_sd:
            mock_sd.return_value = MagicMock(safe_contract_address="0xsafe")
            with patch.object(
                type(behaviour), "params", new_callable=PropertyMock
            ) as mock_params:
                mock_params.return_value = MagicMock(pol_threshold_for_swap=100)

                gen = behaviour.get_tx_hash()
                result = None
                try:
                    while True:
                        next(gen)
                except StopIteration as e:
                    result = e.value

        assert result is None

    def test_get_tx_hash_value_as_int(self) -> None:
        """get_tx_hash should handle value as integer (not string)."""
        behaviour = _make_behaviour()

        behaviour._get_balance = lambda addr: _return_gen(1000)  # type: ignore[method-assign]
        lifi_quote = {
            "transactionRequest": {
                "to": "0x1234567890123456789012345678901234567890",
                "data": "0xdeadbeef",
                "value": 100,
            }
        }
        behaviour._get_lifi_quote = lambda addr, amount: _return_gen(lifi_quote)  # type: ignore[method-assign]
        # safe_tx_hash must be exactly 64 hex chars (32 bytes)
        safe_hash_2 = "b" * 64
        behaviour._get_safe_tx_hash = (  # type: ignore[method-assign]
            lambda to_address, data, value, safe_tx_gas, operation: _return_gen(
                safe_hash_2
            )
        )

        with patch.object(
            type(behaviour), "synchronized_data", new_callable=PropertyMock
        ) as mock_sd:
            mock_sd.return_value = MagicMock(safe_contract_address="0xsafe")
            with patch.object(
                type(behaviour), "params", new_callable=PropertyMock
            ) as mock_params:
                mock_params.return_value = MagicMock(pol_threshold_for_swap=100)

                gen = behaviour.get_tx_hash()
                result = None
                try:
                    while True:
                        next(gen)
                except StopIteration as e:
                    result = e.value

        assert result is not None

    def test_get_lifi_quote_success(self) -> None:
        """_get_lifi_quote should return parsed quote on success."""
        behaviour = _make_behaviour()

        quote_data = {
            "transactionRequest": {
                "to": "0x1234567890123456789012345678901234567890",
                "data": "0xdata",
            }
        }
        response = MagicMock()
        response.status_code = 200
        response.body = json.dumps(quote_data).encode()

        behaviour.get_http_response = lambda **kwargs: _return_gen(response)  # type: ignore[method-assign]

        with patch.object(
            type(behaviour), "params", new_callable=PropertyMock
        ) as mock_params:
            mock_params.return_value = MagicMock(slippages_for_swap={"POL-USDC": 0.01})

            gen = behaviour._get_lifi_quote("0xsafe", 1000)
            result = None
            try:
                while True:
                    next(gen)
            except StopIteration as e:
                result = e.value

        assert result is not None
        assert "transactionRequest" in result

    def test_get_lifi_quote_failure(self) -> None:
        """_get_lifi_quote should return None on failure."""
        behaviour = _make_behaviour()

        response = MagicMock()
        response.status_code = 500
        response.body = b"error"

        behaviour.get_http_response = lambda **kwargs: _return_gen(response)  # type: ignore[method-assign]

        with patch.object(
            type(behaviour), "params", new_callable=PropertyMock
        ) as mock_params:
            mock_params.return_value = MagicMock(slippages_for_swap={"POL-USDC": 0.01})

            gen = behaviour._get_lifi_quote("0xsafe", 1000)
            result = None
            try:
                while True:
                    next(gen)
            except StopIteration as e:
                result = e.value

        assert result is None

    def test_get_lifi_quote_invalid_json(self) -> None:
        """_get_lifi_quote should return None on invalid JSON."""
        behaviour = _make_behaviour()

        response = MagicMock()
        response.status_code = 200
        response.body = b"not json"

        behaviour.get_http_response = lambda **kwargs: _return_gen(response)  # type: ignore[method-assign]

        with patch.object(
            type(behaviour), "params", new_callable=PropertyMock
        ) as mock_params:
            mock_params.return_value = MagicMock(slippages_for_swap={"POL-USDC": 0.01})

            gen = behaviour._get_lifi_quote("0xsafe", 1000)
            result = None
            try:
                while True:
                    next(gen)
            except StopIteration as e:
                result = e.value

        assert result is None


class TestPolymarketSwapSignerReserve:
    """The swap keeps the POL the Agent Signer is owed."""

    @staticmethod
    def _quoted_amounts(behaviour) -> list:  # type: ignore[no-untyped-def]
        """Record the amounts the LiFi quote is asked for; the quote itself fails."""
        amounts: list = []

        def _quote(addr, amount):  # type: ignore[no-untyped-def]
            amounts.append(amount)
            return _return_gen(None)

        behaviour._get_lifi_quote = _quote  # type: ignore[method-assign]
        return amounts

    def test_swaps_only_above_the_threshold_plus_the_signer_deficit(self) -> None:
        """Safe POL above `pol_threshold_for_swap` + Agent Signer deficit is swapped."""
        behaviour = _make_behaviour(signer_deficit=300)
        behaviour._get_balance = lambda addr: _return_gen(1000)  # type: ignore[method-assign]
        amounts = self._quoted_amounts(behaviour)

        _run_get_tx_hash(behaviour, threshold=100)

        assert amounts == [600]

    @pytest.mark.parametrize("balance", [400, 399])
    def test_no_swap_while_the_safe_holds_only_the_reserve(self, balance: int) -> None:
        """A Pearl top-up the Agent Signer still needs is not swapped."""
        behaviour = _make_behaviour(signer_deficit=300)
        behaviour._get_balance = lambda addr: _return_gen(balance)  # type: ignore[method-assign]
        amounts = self._quoted_amounts(behaviour)

        assert _run_get_tx_hash(behaviour, threshold=100) is None
        assert amounts == []

    def test_report_balances_swap_nothing(self) -> None:
        """Safe 29.4868 POL, Agent Signer need 27.4868 POL: 2 + 27.4868 POL kept, nothing swapped."""
        need = 274868 * ETHER // 10000
        behaviour = _make_behaviour(signer_deficit=need)
        behaviour._get_balance = lambda addr: _return_gen(2 * ETHER + need)  # type: ignore[method-assign]
        amounts = self._quoted_amounts(behaviour)

        assert _run_get_tx_hash(behaviour, threshold=2 * ETHER) is None
        assert amounts == []

    def test_unread_signer_deficit_skips_the_swap(self) -> None:
        """Without the Agent Signer need, nothing is swapped that period."""
        behaviour = _make_behaviour(signer_deficit=None)
        behaviour._get_balance = lambda addr: _return_gen(1000)  # type: ignore[method-assign]
        amounts = self._quoted_amounts(behaviour)

        assert _run_get_tx_hash(behaviour, threshold=100) is None
        assert amounts == []


class TestGetSignerNativeNeed:
    """The Agent Signer POL need comes from funds-manager, up to its target while refilling."""

    @staticmethod
    def _behaviour(
        get_funds_status: MagicMock, refilling: bool = False
    ) -> PolymarketSwapUsdcBehaviour:
        """A behaviour reading the given funds-manager status."""
        behaviour = object.__new__(PolymarketSwapUsdcBehaviour)
        context = MagicMock(agent_address=AGENT)
        context.shared_state = {
            GET_FUNDS_STATUS_METHOD_NAME: get_funds_status,
            TOPUP_REFILLING_KEY: refilling,
        }
        behaviour.__dict__["_context"] = context
        return behaviour

    @pytest.mark.parametrize(
        "signer_balance, deficit",
        [(ETHER // 10, 19 * ETHER // 10), (ETHER, 0), (None, None)],
    )
    def test_reads_the_polygon_signer_deficit(
        self, signer_balance: Optional[int], deficit: Optional[int]
    ) -> None:
        """Short, covered and unread Agent Signer balances."""
        status = funds_status("polygon", signer_balance, 10 * ETHER)
        behaviour = self._behaviour(MagicMock(return_value=status))

        assert behaviour._get_signer_native_need() == deficit

    def test_failed_status_read_returns_none(self) -> None:
        """A funds-manager failure reads as an unknown deficit."""
        behaviour = self._behaviour(MagicMock(side_effect=ValueError("rpc down")))

        assert behaviour._get_signer_native_need() is None
        assert "rpc down" in behaviour.context.logger.warning.call_args[0][0]

    @pytest.mark.parametrize(
        "safe_pol, swapped",
        [
            (2 * ETHER + 264868 * ETHER // 10000, []),
            (40 * ETHER, [40 * ETHER - 2 * ETHER - 264868 * ETHER // 10000]),
        ],
    )
    def test_refill_keeps_the_pol_up_to_the_signer_target(
        self, safe_pol: int, swapped: list
    ) -> None:
        """Agent Signer at 3.5132 POL after a 1 POL partial move: 2 + 26.4868 POL is kept."""
        status = funds_status(
            "polygon",
            35132 * ETHER // 10000,
            0,
            signer_topup=30 * ETHER,
            signer_threshold=32 * ETHER // 10,
        )
        behaviour = self._behaviour(MagicMock(return_value=status), refilling=True)
        behaviour._get_balance = lambda addr: _return_gen(safe_pol)  # type: ignore[method-assign,assignment]
        amounts = TestPolymarketSwapSignerReserve._quoted_amounts(behaviour)

        assert _run_get_tx_hash(behaviour, threshold=2 * ETHER) is None
        assert amounts == swapped

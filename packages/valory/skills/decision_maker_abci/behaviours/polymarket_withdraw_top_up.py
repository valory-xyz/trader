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

"""This module contains the Polymarket (CLOB v2) DepositWallet withdrawal top-up behaviour."""

from typing import Any, Dict, Generator, List, Optional, Tuple

from eth_abi import encode
from eth_utils import keccak, to_checksum_address  # type: ignore[import-not-found]
from hexbytes import HexBytes

from packages.valory.connections.polymarket_client.connection import V2_BALANCE_KEY
from packages.valory.connections.polymarket_client.request_types import RequestType
from packages.valory.skills.abstract_round_abci.base import BaseTxPayload
from packages.valory.skills.chatui_abci.models import (
    WITHDRAWAL_STATE_COMPLETE,
    WITHDRAWAL_STATE_SELLING,
)
from packages.valory.skills.decision_maker_abci.behaviours.base import MultisendBatch
from packages.valory.skills.decision_maker_abci.behaviours.polymarket_deposit_wallet import (
    PolymarketDepositWalletBehaviour,
)
from packages.valory.skills.decision_maker_abci.payloads import PolymarketTopUpPayload
from packages.valory.skills.decision_maker_abci.states.base import Event
from packages.valory.skills.decision_maker_abci.states.polymarket_withdraw_top_up import (
    PolymarketWithdrawTopUpRound,
)

# CTF ERC-1155 positions are 6-decimal fixed-point (mirrors USDC/pUSD), so a
# human ``size`` of 1.0 share is 1_000_000 base units.
CTF_DECIMAL_FACTOR = 10**6
# Matches the withdrawal sell-loop's dust floor (polymarket_withdraw.DUST_EPSILON):
# don't move a position Safe→DW that the loop would then refuse to sell, leaving
# it stranded in the DW.
DUST_EPSILON = 1e-2
SAFE_BATCH_TRANSFER_SELECTOR = keccak(
    text="safeBatchTransferFrom(address,address,uint256[],uint256[],bytes)"
)[:4]


class PolymarketWithdrawTopUpBehaviour(PolymarketDepositWalletBehaviour):
    """Moves all sellable positions from the Safe to the DepositWallet.

    Runs once before the withdrawal sell-loop. Fetches the unredeemable
    positions, resolves the DepositWallet, and builds a single Safe multisend
    with one ``safeBatchTransferFrom`` per ledger (V1 on the CTF, V2 on
    PositionManager) moving every sellable position to the DW so the loop's
    DW-funded FAK sells have the shares to sell. When nothing is sellable the
    round short-circuits to ``WITHDRAWAL_DONE``.
    """

    matching_round = PolymarketWithdrawTopUpRound

    def async_act(self) -> Generator:
        """Do the action."""
        with self.context.benchmark_tool.measure(self.behaviour_id).local():
            yield from self._prepare_withdraw_top_up()

        yield from self.finish_behaviour(self.payload)

    def _fetch_sellable(
        self, address: Optional[str] = None
    ) -> Generator[None, None, Optional[List[Tuple[str, int, int]]]]:
        """Fetch unredeemable positions and return ``(ledger, token_id, amount)``.

        :param address: the wallet to read; the Safe by default.
        :yield: framework yields between dispatch and the connection response.
        :return: list of ``(ledger, token_id_int, amount_base_units)`` for sellable
            positions, or ``None`` on error.
        """
        params: Dict[str, Any] = {"redeemable": False}
        if address:
            params["address"] = address
        response = yield from self._send_polymarket_request(
            RequestType.FETCH_ALL_POSITIONS, params
        )
        if response is None or isinstance(response, dict):
            return None

        sellable: List[Tuple[str, int, int]] = []
        for position in response:
            asset = position.get("asset")
            try:
                size = float(position.get("size") or 0.0)
            except (TypeError, ValueError):
                self.context.logger.warning(
                    f"Skipping position {asset!r} with unreadable size "
                    f"{position.get('size')!r}."
                )
                continue
            amount = int(round(size * CTF_DECIMAL_FACTOR))
            ledger = self.params.polymarket_ctf_address
            if V2_BALANCE_KEY in position:  # the exact balance; sizes are rounded
                ledger = self.params.polymarket_position_manager_address
                amount = position[V2_BALANCE_KEY]
                size = amount / CTF_DECIMAL_FACTOR
            if not asset or size <= DUST_EPSILON:
                continue
            sellable.append((ledger, int(asset), amount))
        return sellable

    def _build_safe_batch_transfer_data(
        self,
        safe_address: str,
        dw_address: str,
        token_ids: List[int],
        amounts: List[int],
    ) -> bytes:
        """Encode ERC1155 ``safeBatchTransferFrom(safe, dw, ids, amounts, "")``.

        :param safe_address: the Safe (current position holder / from).
        :param dw_address: the DepositWallet (to).
        :param token_ids: position token ids to move.
        :param amounts: parallel amounts in base units.
        :return: the encoded calldata.
        """
        encoded_args = encode(
            ["address", "address", "uint256[]", "uint256[]", "bytes"],
            [
                to_checksum_address(safe_address),
                to_checksum_address(dw_address),
                token_ids,
                amounts,
                b"",
            ],
        )
        return SAFE_BATCH_TRANSFER_SELECTOR + encoded_args

    def _prepare_withdraw_top_up(self) -> Generator[None, None, None]:
        """Resolve the DW and build the per-ledger batch-transfer multisend.

        Sets ``self.payload`` carrying the FSM event to emit
        (WITHDRAWAL_DONE / PREPARE_TX / NONE).

        :yield: framework yields between the fetch request and tx-hash builds.
        """
        dw_address = self._resolve_deposit_wallet()
        if not dw_address:
            self.context.logger.warning(
                "DepositWallet not yet available; deferring withdrawal top-up."
            )
            self._set_payload(Event.NONE, None)
            return

        sellable = yield from self._fetch_sellable()
        if sellable is None:
            self._handle_failed_read("Safe")
            return
        if not sellable:
            yield from self._finish_without_selling(dw_address)
            return

        self._write_withdrawal_state(WITHDRAWAL_STATE_SELLING, clear_errors=True)
        for ledger in (
            self.params.polymarket_ctf_address,
            self.params.polymarket_position_manager_address,
        ):
            moves = [(t, a) for to, t, a in sellable if to == ledger]
            if not moves:
                continue
            self.multisend_batches.append(
                MultisendBatch(
                    to=ledger,
                    data=HexBytes(
                        self._build_safe_batch_transfer_data(
                            self.synchronized_data.safe_contract_address,
                            dw_address,
                            [t for t, _ in moves],
                            [a for _, a in moves],
                        )
                    ),
                    value=0,
                )
            )
        if not (yield from self._build_multisend_data()):
            self.context.logger.error("Failed to build withdrawal top-up multisend.")
            self._set_payload(Event.NONE, None)
            return
        if not (yield from self._build_multisend_safe_tx_hash()):
            self.context.logger.error("Failed to build withdrawal top-up tx hash.")
            self._set_payload(Event.NONE, None)
            return

        self.shared_state.position_move_submitted = True
        self.shared_state.withdrawal_unsold_positions |= {
            str(token_id) for _, token_id, _ in sellable
        }
        self._set_payload(Event.PREPARE_TX, self.tx_hex)

    def _is_complete(self) -> bool:
        """Return whether an earlier check already finished the withdrawal."""
        return self._read_store().get("withdrawal_state") == WITHDRAWAL_STATE_COMPLETE

    def _handle_failed_read(self, wallet: str) -> None:
        """Retry a failed positions read, or leave a finished withdrawal's to the next cycle.

        :param wallet: the name of the wallet that could not be read.
        """
        is_complete = self._is_complete()
        outcome = "keeping the finished result" if is_complete else "retrying"
        self.context.logger.warning(
            f"Failed to fetch the {wallet}'s positions for withdrawal; {outcome}."
        )
        self._set_payload(Event.WITHDRAWAL_DONE if is_complete else Event.NONE, None)

    def _finish_without_selling(self, dw_address: str) -> Generator[None, None, None]:
        """End a check that found nothing in the Safe, completing the withdrawal if it can.

        :param dw_address: the DepositWallet, which may still hold positions.
        :yield: framework yields between dispatch and the connection response.
        """
        in_deposit_wallet = yield from self._fetch_sellable(dw_address)
        if in_deposit_wallet is None:
            self._handle_failed_read("DepositWallet")
            return

        was_moved = self.shared_state.position_move_submitted
        self.shared_state.position_move_submitted = False
        self._set_payload(Event.WITHDRAWAL_DONE, None)
        if in_deposit_wallet or was_moved:
            self.context.logger.info(
                "No sellable positions in the Safe, but some may be on their way "
                "back from the DepositWallet; checking again next cycle."
            )
            return

        self.shared_state.withdrawal_unsold_positions = frozenset()
        if self._is_complete():
            self.context.logger.info("No new sellable positions; result unchanged.")
            return
        self.context.logger.info("No sellable positions; withdrawal complete.")
        # Written without a feed card: this check sold nothing.
        self._write_withdrawal_state(WITHDRAWAL_STATE_COMPLETE, clear_errors=True)

    def _set_payload(self, event: Event, tx_hash: Optional[str]) -> None:
        """Build the top-up payload carrying the onward event.

        :param event: the FSM event to emit.
        :param tx_hash: the prepared safe tx hash (``None`` when not preparing).
        """
        # PolymarketWithdrawTopUpRound reuses PolymarketTopUpPayload (via its
        # PolymarketTopUpRound base); keep this in sync if the round ever
        # declares a dedicated payload class.
        self.payload = PolymarketTopUpPayload(
            self.context.agent_address,
            self.matching_round.auto_round_id(),
            tx_hash,
            False,
            event.value,
        )

    def finish_behaviour(self, payload: BaseTxPayload) -> Generator:
        """Finish the behaviour."""
        with self.context.benchmark_tool.measure(self.behaviour_id).consensus():
            yield from self.send_a2a_transaction(payload)
            yield from self.wait_until_round_end()

        self.set_done()

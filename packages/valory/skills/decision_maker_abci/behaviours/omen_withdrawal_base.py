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

"""What the Omen withdrawal's sweep and its post-settlement step share."""

from abc import ABC
from pathlib import Path
from typing import Any, Dict, Generator, List, Optional

from hexbytes import HexBytes

from packages.valory.contracts.market_maker.contract import (
    FixedProductMarketMakerContract,
)
from packages.valory.protocols.contract_api import ContractApiMessage
from packages.valory.skills.chatui_abci.models import CHATUI_PARAM_STORE
from packages.valory.skills.decision_maker_abci.behaviours.base import (
    DecisionMakerBaseBehaviour,
)
from packages.valory.skills.decision_maker_abci.behaviours.omen_withdrawal_store import (
    OmenWithdrawalStore,
)

# Safe v1.x event topics — keccak("ExecutionFailure(bytes32,uint256)") /
# ("ExecutionSuccess(bytes32,uint256)"). The outer Safe ``execTransaction``
# returns true (status=1) regardless of whether the inner multisend
# reverted; the only signal of inner failure on a status=1 tx is the
# ``ExecutionFailure`` topic.
EXECUTION_FAILURE_TOPIC0 = HexBytes(
    "0x23428b18acfb3ea64b08dc0c1d296ea9c09702c09083ca5272e64d115b687d23"
)


class OmenWithdrawalBaseBehaviour(DecisionMakerBaseBehaviour, ABC):
    """Holds the withdrawal store and records what a settled sweep sold."""

    @property
    def _store(self) -> OmenWithdrawalStore:
        """Lazily-instantiated chatui JSON-store helper."""
        if getattr(self, "_store_cache", None) is None:
            self._store_cache = OmenWithdrawalStore(
                store_dir=Path(self.context.params.store_path),
                filename=CHATUI_PARAM_STORE,
                logger=self.context.logger,
                on_finished=self._record_positions_sold,
                unsaved=self.shared_state.withdrawal_unsaved_records,
            )
        return self._store_cache

    def _record_sale(self, tx_hash: str) -> Generator[None, None, Optional[str]]:
        """Record the fills of a settled sweep.

        The tx stays in ``omen_unread_sales`` until its outcome is known, so the
        next sweep can read it again.

        :param tx_hash: the settled sweep's tx hash.
        :yield: framework yields between the receipt fetch and parse.
        :return: why nothing was recorded, or ``None`` on success.
        """
        unread = self.shared_state.omen_unread_sales
        if tx_hash not in unread:
            # Before reading: the round can time out while it waits.
            unread.append(tx_hash)

        receipt = yield from self.get_transaction_receipt(
            tx_hash, chain_id=self.params.mech_chain_id
        )
        if not receipt:
            return f"no transaction receipt for {tx_hash}"

        if int(receipt.get("status", 0)) == 0:
            unread.remove(tx_hash)
            return f"Safe tx reverted: {tx_hash}"

        if self._receipt_has_execution_failure(receipt):
            unread.remove(tx_hash)
            return f"Safe ExecutionFailure: {tx_hash}"

        events = yield from self._parse_sell_events(receipt)
        if events is None:
            return f"could not decode the sales of {tx_hash}"

        if not events:
            # Receipt valid but no FPMMSell logs - shouldn't happen on a
            # well-formed sweep, but defensible.
            self.context.logger.warning(
                f"omen withdrawal: tx {tx_hash} status=1 but no FPMMSell logs"
            )
        for event in events:
            self._store.record_fill(event)
        unread.remove(tx_hash)
        self.context.logger.info(
            f"omen withdrawal: recorded {len(events)} fill(s) from {tx_hash}"
        )
        return None

    def _receipt_has_execution_failure(self, receipt: Dict[str, Any]) -> bool:
        """Return True iff the receipt contains a Safe ExecutionFailure log."""
        for log in receipt.get("logs", []) or []:
            topics = log.get("topics") or []
            if topics and HexBytes(topics[0]) == EXECUTION_FAILURE_TOPIC0:
                return True
        return False

    def _parse_sell_events(
        self, receipt: Dict[str, Any]
    ) -> Generator[None, None, Optional[List[Dict[str, Any]]]]:
        """Call ``FixedProductMarketMakerContract.parse_sell_events`` on the receipt.

        Filters the decoded events against the planned-FPMM allowlist
        persisted by :class:`OmenWithdrawBehaviour` so an FPMMSell
        emitted by a non-target FPMM in the same receipt (cross-contract
        hooks, future integrations) doesn't silently land as a fill in
        the operator audit trail. If the allowlist is missing (legacy
        session before the planning step recorded it), the filter is
        skipped with a warning rather than dropping every event.

        :param receipt: the tx receipt dict.
        :yield: framework yields for the contract call.
        :return: decoded events or ``None`` on dispatch error.
        """
        # parse_sell_events doesn't read on-chain state — it decodes the
        # receipt we already have. Use any FPMM address in the receipt for
        # contract dispatch (or the zero address; the method ignores it).
        contract_address = self._first_fpmm_in_receipt(receipt) or (
            "0x0000000000000000000000000000000000000000"
        )
        response_msg = yield from self.get_contract_api_response(
            performative=ContractApiMessage.Performative.GET_STATE,  # type: ignore
            contract_address=contract_address,
            contract_id=str(FixedProductMarketMakerContract.contract_id),
            contract_callable="parse_sell_events",
            receipt=receipt,
            chain_id=self.params.mech_chain_id,
        )
        if response_msg.performative != ContractApiMessage.Performative.STATE:
            self.context.logger.error(
                f"omen withdrawal: parse_sell_events dispatch failed: "
                f"{response_msg}"
            )
            return None
        events = response_msg.state.body.get("events")
        if events is None:
            return []

        decoded = [dict(e) for e in events]
        allowlist = self._store.planned_fpmms()
        if not allowlist:
            self.context.logger.warning(
                "omen withdrawal: no planned-FPMM allowlist persisted; "
                "skipping receipt-side FPMM filter (audit-trail "
                "mis-attribution risk if a non-target FPMM emitted "
                "FPMMSell in this tx)"
            )
            return decoded

        allowlist_set = {addr.lower() for addr in allowlist}
        kept: List[Dict[str, Any]] = []
        for event in decoded:
            fpmm_addr = str(event.get("fpmm") or "").lower()
            if fpmm_addr in allowlist_set:
                kept.append(event)
            else:
                self.context.logger.warning(
                    "omen withdrawal: dropping FPMMSell event from "
                    "unplanned FPMM %s (not in allowlist); txHash=%s",
                    event.get("fpmm"),
                    receipt.get("transactionHash"),
                )
        return kept

    @staticmethod
    def _first_fpmm_in_receipt(receipt: Dict[str, Any]) -> Optional[str]:
        """Return the first non-Safe log's address (best-effort)."""
        for log in receipt.get("logs", []) or []:
            address = log.get("address")
            if address:
                return str(address)
        return None

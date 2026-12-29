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

"""Shared DepositWallet state and relayer helpers for the Polymarket behaviours."""

import json
import os
from abc import ABC
from typing import Any, Dict, Generator, List, Optional, Tuple, cast

from packages.valory.connections.polymarket_client.connection import (
    PUBLIC_ID as POLYMARKET_CLIENT_CONNECTION_PUBLIC_ID,
)
from packages.valory.connections.polymarket_client.request_types import (
    OUTCOME_UNKNOWN,
    RequestType,
)
from packages.valory.protocols.srr.dialogues import SrrDialogues
from packages.valory.protocols.srr.message import SrrMessage
from packages.valory.skills.decision_maker_abci.behaviours.base import (
    DecisionMakerBaseBehaviour,
)
from packages.valory.skills.decision_maker_abci.states.check_benchmarking import (
    DW_APPROVALS_VERSION,
)

DEPOSIT_WALLET_STORE = "deposit_wallet.json"
# Below this, an order's amounts can round to 0 and the CLOB rejects it.
DUST_EPSILON = 1e-2
# ``post_order``'s statuses for an order matched on the spot, or still being matched.
POST_STATUS_MATCHED = "matched"
POST_STATUS_DELAYED = "delayed"
# get_order returns ORDER_STATUS_* enum strings (different vocabulary than
# post_order's lowercase ``matched``/``delayed``/``unmatched``). LIVE is the
# only non-terminal value; everything else means we can stop polling.
ORDER_STATUS_MATCHED = "ORDER_STATUS_MATCHED"
ORDER_STATUS_CANCELED = "ORDER_STATUS_CANCELED"
ORDER_STATUS_INVALID = "ORDER_STATUS_INVALID"
ORDER_STATUS_CANCELED_MARKET_RESOLVED = "ORDER_STATUS_CANCELED_MARKET_RESOLVED"
GET_ORDER_TERMINAL_STATUSES = frozenset(
    {
        ORDER_STATUS_MATCHED,
        ORDER_STATUS_CANCELED,
        ORDER_STATUS_INVALID,
        ORDER_STATUS_CANCELED_MARKET_RESOLVED,
    }
)


class PolymarketDepositWalletBehaviour(DecisionMakerBaseBehaviour, ABC):
    """Shared DepositWallet state + relayer-proxy helpers for the CLOB v2 flows.

    The DepositWallet is provisioned (deploy + trading approvals) once by
    ``PolymarketSetApprovalBehaviour``; the top-up, withdrawal and redeem flows only
    resolve the recorded DW and relay calls through the proxy. The SRR request
    wrapper and the ``deposit_wallet.json`` read/write/invalidate/resolve
    helpers are shared here to avoid duplication across those behaviours.
    """

    def _send_polymarket_request(
        self, request_type: RequestType, params: dict
    ) -> Generator[None, None, Optional[Any]]:
        """Send an SRR request to the Polymarket connection and return its JSON.

        :param request_type: the connection request type.
        :param params: request parameters.
        :yield: framework yields between dispatch and the connection response.
        :return: the parsed response (dict or list), or ``None`` on error.
        """
        srr_dialogues = cast(SrrDialogues, self.context.srr_dialogues)
        srr_message, srr_dialogue = srr_dialogues.create(
            counterparty=str(POLYMARKET_CLIENT_CONNECTION_PUBLIC_ID),
            performative=SrrMessage.Performative.REQUEST,
            payload=json.dumps({"request_type": request_type.value, "params": params}),
        )
        response = yield from self.do_connection_request(srr_message, srr_dialogue)
        if response is None or response.error:
            # ``SrrMessage.error`` is a bool flag; the human-readable detail
            # lives in the payload (the connection sets it to ``{"error": ...}``
            # on failure), so surface that rather than the uninformative ``True``.
            error_msg = (
                self._extract_error_message(response.payload)
                if response
                else "No response from Polymarket client"
            )
            self.context.logger.error(
                f"{request_type.value} request failed: {error_msg}"
            )
            return None
        return json.loads(response.payload)

    @staticmethod
    def _extract_error_message(payload: Optional[str]) -> str:
        """Pull a human-readable error out of a connection error payload.

        :param payload: the raw SRR response payload (JSON string or ``None``).
        :return: the ``error`` field when the payload is an error dict, else the
            raw payload, else a generic fallback.
        """
        if not payload:
            return "unspecified error"
        try:
            decoded = json.loads(payload)
        except (ValueError, TypeError):
            return payload
        if isinstance(decoded, dict) and decoded.get("error"):
            return str(decoded["error"])
        return payload

    def _send_dw_sweep(
        self, dw_address: Optional[str], token_ids: List[int]
    ) -> Generator[None, None, Optional[Any]]:
        """Move the DepositWallet's pUSD and positions to the Safe, and note the move.

        :param dw_address: the DepositWallet.
        :param token_ids: the position token ids to move.
        :yield: framework yields between dispatch and the connection response.
        :return: the connection's response, or ``None`` on error.
        """
        reply = yield from self.send_polymarket_connection_request(
            {
                "request_type": RequestType.SWEEP_DW.value,
                "params": {"dw_address": dw_address, "token_ids": token_ids},
            }
        )
        response, error = self._extract_response_or_error(reply)
        # Without a definite answer the relayer may have accepted the sweep.
        if response is None or response.get(OUTCOME_UNKNOWN) or response.get("swept"):
            self.shared_state.position_move_submitted = True
        if error is not None:
            self.context.logger.error(f"DepositWallet sweep request failed: {error}")
            return None
        return response

    def _position_token_ids(self) -> list:
        """Best-effort integer CTF outcome token ids of the sampled bet.

        Used by the post-buy sweep and the top-up's opportunistic sweep so the
        bought outcome token(s) are moved out of the transient DW alongside the
        pUSD. Returns ``[]`` when no bet is sampled (e.g. an opportunistic
        empty-DW sweep), in which case only pUSD is swept.

        :return: the integer CTF token ids, or ``[]`` when unavailable.
        """
        try:
            token_map = self.sampled_bet.outcome_token_ids or {}
        except Exception:  # noqa: BLE001 - best-effort token id retrieval
            self.context.logger.warning("Failed to retrieve outcome token IDs.")
            return []
        ids = []
        for tid in token_map.values():
            try:
                ids.append(int(tid))
            except (TypeError, ValueError):
                self.context.logger.warning(f"Invalid token ID '{tid}' skipped.")
                continue
        return ids

    def _asset_token_ids(self, positions: List[Dict[str, Any]]) -> List[int]:
        """Integer token ids of the positions a sweep should reclaim.

        :param positions: position records keyed by v1 names.
        :return: the parseable integer ``asset`` ids; unparseable ones skipped.
        """
        token_ids: List[int] = []
        for p in positions:
            try:
                token_ids.append(int(p["asset"]))
            except (KeyError, TypeError, ValueError):
                self.context.logger.warning(
                    f"Invalid token ID {p.get('asset')!r} of condition "
                    f"{p.get('conditionId')!r} skipped."
                )
        return token_ids

    def _read_deposit_wallet_file(self) -> Optional[dict]:
        """Read the persisted DepositWallet state, if any.

        :return: the parsed ``deposit_wallet.json`` dict, or ``None``.
        """
        path = self.params.store_path / DEPOSIT_WALLET_STORE
        try:
            with open(path) as f:
                record = json.load(f)
            if not isinstance(record, dict):
                raise ValueError("not a JSON object")
            return record
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as e:
            self.context.logger.warning(f"Failed to read {path}: {e}")
            return None

    def _write_deposit_wallet_file(
        self, dw_address: str, dw_owner: Optional[str], approvals_done: bool
    ) -> bool:
        """Persist the DepositWallet state for the setup gate / self-heal.

        A confirmed record also carries ``approvals_version``, the version of
        the DepositWallet trading-approval set that was mined.

        :param dw_address: the resolved DepositWallet address.
        :param dw_owner: the DW owner (current agent EOA).
        :param approvals_done: whether the DW trading approvals have been
            confirmed mined; only ``True`` once the relayer tx has settled.
        :return: ``True`` if the record was persisted, ``False`` on error.
        """
        path = self.params.store_path / DEPOSIT_WALLET_STORE
        data: Dict[str, Any] = {
            "dw_address": dw_address,
            "dw_owner": dw_owner,
            "approvals_done": approvals_done,
        }
        if approvals_done:
            data["approvals_version"] = DW_APPROVALS_VERSION
        tmp = f"{path}.tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(data, f, indent=2)
            os.replace(tmp, path)
        except OSError as e:
            self.context.logger.error(f"Failed to write {DEPOSIT_WALLET_STORE}: {e}")
            return False
        return True

    def _invalidate_deposit_wallet_file(self) -> None:
        """Remove the persisted DepositWallet state to force a fresh deploy.

        Called when the on-chain owner no longer matches the agent EOA while
        the persisted state still claims a match (optimistic / stale write):
        deleting the cache routes ``_resolve_or_deploy_dw`` back onto the
        ``DEPLOY_DW`` path on the next setup pass.
        """
        path = self.params.store_path / DEPOSIT_WALLET_STORE
        try:
            path.unlink(missing_ok=True)
        except OSError as e:
            self.context.logger.error(f"Failed to remove {DEPOSIT_WALLET_STORE}: {e}")

    def _resolve_deposit_wallet(self) -> Optional[str]:
        """Resolve the DepositWallet address for the agent EOA.

        Reads the persisted ``deposit_wallet.json`` (owner-checked) written by
        the setup round - the single, durable source of truth for the DW. The
        address is NOT threaded through synchronized data: Polystrat is a
        single-agent (sovereign) deployment, so the local store is authoritative
        and avoids passing the funder through every round's payload. Provisioning
        (deploy + trading approvals) is owned by ``PolymarketSetApprovalBehaviour``
        and guaranteed by the setup gate to have run; this only resolves the
        recorded DW and defers (returns ``None``) when it is not yet available.

        :return: the DepositWallet address, or ``None`` if not yet available.
        """
        return self._check_deposit_wallet_record()[0]

    def _check_deposit_wallet_record(self) -> Tuple[Optional[str], str]:
        """Return the recorded DepositWallet's address, or ``None`` and why it is unusable."""
        record = self._read_deposit_wallet_file()
        if record is None:
            return None, "the record can't be read"
        if not record.get("dw_address"):
            return None, "the record has no address"
        owner = str(record.get("dw_owner") or "")
        if owner.lower() != self.context.agent_address.lower():
            return None, "the record belongs to another agent"
        return record["dw_address"], ""

    @staticmethod
    def _extract_response_or_error(
        response: Any,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Coerce a connection-layer response into ``(payload, error)``.

        The connection returns ``{"error": "..."}`` on failure (preserving
        any extra keys like ``signed_order_json``) and a normal dict on
        success. ``None`` means dispatch / timeout failure.

        :param response: raw response from the polymarket connection layer.
        :return: a normalized ``(payload_dict_or_none, error_or_none)`` tuple.
        """
        if response is None:
            return None, "no response from connection"
        if isinstance(response, dict) and response.get("error"):
            return response, str(response["error"])
        return response, None

    def _request_get_order(
        self,
        order_id: str,
    ) -> Generator[None, None, Tuple[Optional[Dict[str, Any]], Optional[str]]]:
        """Issue a single GET_ORDER lookup against the connection.

        :param order_id: CLOB order id to look up.
        :yield: framework yields between dispatch and response.
        :return: ``(order_payload_or_none, error_or_none)``. The payload is
            the raw ``client.get_order`` response (may be a falsy/None body
            if the data API hasn't indexed the order yet).
        """
        payload = {
            "request_type": RequestType.GET_ORDER.value,
            "params": {"order_id": order_id},
        }
        response = yield from self.send_polymarket_connection_request(payload)
        return self._extract_response_or_error(response)

    def _poll_order_until_terminal_cooperative(
        self,
        order_id: str,
        backoffs_s: Tuple[float, ...],
        log_prefix: str,
    ) -> Generator[None, None, Tuple[Optional[Dict[str, Any]], Optional[str]]]:
        """Poll ``get_order`` until the order reaches a terminal status.

        Uses ``yield from self.sleep(...)`` between polls so the connection's
        worker thread is free to serve other consumers during the wait.

        Three return shapes distinguish the outcome:

        - ``(terminal_payload, None)`` - a terminal status was reached.
        - ``(None, None)`` - the backoffs ran out before a terminal status.
        - ``(None, error_string)`` - every lookup errored.

        :param order_id: CLOB order id to look up.
        :param backoffs_s: seconds to sleep before each lookup.
        :param log_prefix: prefix naming the caller's flow in log lines.
        :yield: framework yields between cooperative sleeps and dispatch.
        :return: tuple of ``(terminal_payload_or_none, error_string_or_none)``.
        """
        error_count = 0
        last_error: Optional[str] = None
        for backoff_s in backoffs_s:
            yield from self.sleep(backoff_s)
            order, error = yield from self._request_get_order(order_id)
            if error is not None:
                error_count += 1
                last_error = error
                self.context.logger.warning(
                    f"{log_prefix}get_order failed for {order_id}: {error}"
                )
                continue
            # The SDK can return ``None`` shortly after ``post_order`` -
            # the data API hasn't indexed the new order yet. Keep polling
            # rather than crash on ``.get()``.
            if not order:
                continue
            status = order.get("status") or ""
            if status in GET_ORDER_TERMINAL_STATUSES:
                return order, None
        # exhausted
        if error_count == len(backoffs_s):
            return None, (
                f"all {error_count} poll attempts errored (last: {last_error})"
            )
        self.context.logger.warning(
            f"{log_prefix}order {order_id} still delayed after poll exhausted"
        )
        return None, None

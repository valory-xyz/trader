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

"""Polymarket withdrawal behaviour — sells unredeemable positions on FAK."""

from typing import Any, Callable, Dict, Generator, List, Optional, Tuple

from packages.valory.connections.polymarket_client.connection import V2_BALANCE_KEY
from packages.valory.connections.polymarket_client.request_types import (
    OUTCOME_UNKNOWN,
    RequestType,
)
from packages.valory.skills.chatui_abci.models import WITHDRAWAL_STATE_SELLING
from packages.valory.skills.decision_maker_abci.behaviours.polymarket_deposit_wallet import (
    POST_STATUS_DELAYED,
    POST_STATUS_MATCHED,
)
from packages.valory.skills.decision_maker_abci.behaviours.polymarket_withdrawal_base import (
    DUST_EPSILON,
    PERMANENT_FAILURE_STATUSES,
    PolymarketWithdrawalBaseBehaviour,
)
from packages.valory.skills.decision_maker_abci.behaviours.withdrawal_store import (
    TOP_LEVEL_ERROR_TOKEN_ID,
)
from packages.valory.skills.decision_maker_abci.models import UnresolvedOrder
from packages.valory.skills.decision_maker_abci.payloads import WithdrawalPayload
from packages.valory.skills.decision_maker_abci.states.polymarket_withdraw import (
    PolymarketWithdrawRound,
)

# Backoffs for polling get_order after a post_order ``delayed`` response.
# CLOB defers async matching for FAK orders; the post reply returns before
# the matching engine resolves. Polling client.get_order(order_id) reads the
# authoritative on-CLOB state. Total wait ≈ 122s before declaring the order
# in-flight. Live trace observed a match completing ~43s after post_order, so
# the cap was bumped from 32s to give ~3× headroom; on genuine exhaustion the
# behaviour signals ``in_flight`` and defers the position to the next sweep
# cycle rather than racing the in-flight match.
DELAYED_ORDER_POLL_BACKOFFS_S: Tuple[float, ...] = (2.0, 5.0, 10.0, 15.0, 30.0, 60.0)


class PolymarketWithdrawBehaviour(PolymarketWithdrawalBaseBehaviour):
    """Sells every unredeemable Polymarket position via market FAK orders.

    Lifecycle (see WITHDRAWAL_POLYMARKET_IMPL_SPEC.md §3.1):

    1. Persist ``selling`` to the JSON store.
    2. Refresh CLOB balance/allowance (top-level retry).
    3. Fetch unredeemable positions (top-level retry).
    4. Filter to sellable shares (size > epsilon, numeric token id).
    5. Per position: FAK sell, retry on partial / SDK errors (per-position retry);
       an order whose outcome is unknown stops the position.
    6. Append fill / error records as they happen.
    7. Persist ``errored`` (any errors), ``complete`` (nothing left), or stay
       ``selling`` while a position is unlisted or unreadable.
    """

    matching_round = PolymarketWithdrawRound

    def async_act(self) -> Generator:
        """Run the sell-off."""
        # Stale errors would end every later sweep ``errored``.
        self._store.clear_errors()
        self._store.set_state(WITHDRAWAL_STATE_SELLING)
        for order in self.shared_state.polymarket_unresolved_orders:
            self._record_error(
                order.token_id,
                order.shares,
                f"order {order.order_id} is still unresolved",
            )
        fills_before = self._store.fills()

        positions = yield from self._with_top_level_retry(
            "fetch_positions",
            self._request_fetch_positions,
        )
        if positions is None:
            self._finish_withdrawal(complete=False)
            yield from self._finish()
            return

        sellable = self._filter_sellable(positions)
        if not sellable:
            self._set_result(positions, fills_before)
            yield from self._finish()
            return

        self.context.logger.info(
            f"withdrawal: discovered {len(sellable)} unredeemable position(s)"
        )

        for position in sellable:
            yield from self._sell_one_position_with_retry(position)

        # CLOB v2: realized pUSD from the sells lands in the DepositWallet.
        # Sweep it back to the Safe before the cycle wraps up (idempotent —
        # a failed/empty sweep is non-fatal; the next top-up reclaims any
        # residual via its opportunistic sweep). Include unsold positions too:
        # there may be no later buy to reclaim them from the DW.
        token_ids = self._asset_token_ids(sellable)
        yield from self._sweep_dw_to_safe(token_ids)

        self._set_result(positions, fills_before)
        yield from self._finish()

    def _set_result(
        self, listed: List[Dict[str, Any]], fills_before: Optional[List[Dict[str, Any]]]
    ) -> None:
        """Persist how the sell-off of the DepositWallet's positions ended.

        :param listed: every position the DepositWallet listed for this sell-off.
        :param fills_before: the withdrawal's fills before it, ``None`` if unreadable.
        """
        errors = self._store.errors()
        if errors is None:
            # Any moved position may be unsold, so all of them stay expected.
            self.context.logger.error(
                "withdrawal: can't read the recorded errors, so the result is not "
                "complete"
            )
            self._finish_withdrawal(complete=False)
            return
        unlisted = self.shared_state.withdrawal_unsold_positions - {
            str(p.get("asset")) for p in listed
        }
        self.shared_state.withdrawal_unsold_positions = unlisted | {
            e["token_id"] for e in errors if e["token_id"]
        }
        if errors:
            self._finish_withdrawal(complete=False)
            return
        has_unreadable = self.shared_state.withdrawal_has_unreadable_position
        if not unlisted and not has_unreadable:
            self._finish_withdrawal(complete=True)
            return
        if unlisted:
            self.context.logger.info(
                f"withdrawal: moved position(s) {sorted(unlisted)} not listed in the "
                "DepositWallet yet; checking again next cycle"
            )
        if has_unreadable:
            self.context.logger.info(
                "withdrawal: the Safe has a position that can't be read; checking "
                "again next cycle"
            )
        fills = self._store.fills()
        if fills and fills_before is not None and len(fills) > len(fills_before):
            self._record_positions_sold(fills, errors, complete=False)

    def _sweep_dw_to_safe(
        self, token_ids: Optional[List[int]] = None
    ) -> Generator[None, None, None]:
        """Sweep the DepositWallet's pUSD (and any unsold shares) back to the Safe.

        :param token_ids: position token ids whose residual DW balance to also sweep;
            ``None`` sweeps only pUSD (the opportunistic post-buy path).
        :yield: framework yields between dispatch and the connection response.
        """
        dw_address = self._resolve_deposit_wallet()
        if not dw_address:
            # No DW means nothing was funded Safe→DW this cycle, so nothing to
            # reclaim. Skip the dispatch (and its misleading "sweep failed"
            # warning) — mirrors the dw_address guards in the fetch/sell paths.
            self.context.logger.warning(
                "withdrawal: DepositWallet address unknown; skipping sweep."
            )
            return
        response = yield from self._send_dw_sweep(dw_address, token_ids or [])
        if response is None:
            self.context.logger.warning(
                "withdrawal: DepositWallet sweep failed; residual reclaimed next cycle."
            )
        else:
            self.context.logger.info(f"withdrawal: DepositWallet sweep: {response}")

    # ------------------------------------------------------------------ #
    # Top-level retry helper                                             #
    # ------------------------------------------------------------------ #

    def _with_top_level_retry(
        self,
        op_name: str,
        request_fn: Callable[[], Generator[None, None, Tuple[Any, Optional[str]]]],
    ) -> Generator[None, None, Optional[Any]]:
        """Run ``request_fn`` with up to ``withdrawal_max_fak_attempts`` retries.

        Returns the result on success; on exhaustion records a top-level
        error and returns ``None``.

        :param op_name: human-readable label written to the error record.
        :param request_fn: generator yielding ``(result, error)`` tuples.
        :yield: framework yields between attempts (sleep + nested generator).
        :return: the result on success; ``None`` once retries are exhausted.
        """
        max_attempts = self.context.params.withdrawal_max_fak_attempts
        backoff = self._retry_schedule()  # length == max_attempts - 1
        last_error: Optional[str] = "unknown"
        for attempt in range(max_attempts):
            result, error = yield from request_fn()
            if error is None:
                return result
            last_error = error
            self.context.logger.warning(
                f"withdrawal: top-level retry {attempt + 1}/{max_attempts} "
                f"on {op_name} reason={last_error!r}"
            )
            # ``backoff[attempt]`` is the gap AFTER attempt ``attempt``. No
            # sleep after the final attempt — the loop is exiting anyway.
            if attempt < max_attempts - 1:
                yield from self.sleep(backoff[attempt])
        self._record_top_level_error(op_name, last_error or "unknown")
        return None

    # ------------------------------------------------------------------ #
    # Connection-side requests                                           #
    # ------------------------------------------------------------------ #

    def _request_fetch_positions(
        self, onchain: bool = True
    ) -> Generator[None, None, Tuple[Optional[List[Dict[str, Any]]], Optional[str]]]:
        """Send FETCH_ALL_POSITIONS with ``redeemable=False`` against the DW.

        The withdrawal top-up round has already moved every sellable
        position Safe→DepositWallet, so the positions now live under the DW —
        querying the Safe (the connection default) would return nothing. Pass
        the DW address so the sell-loop and locked-funds snapshot see the
        shares they are about to sell.

        :param onchain: whether to take the sizes from the chain.
        :yield: framework yields between dispatch and the connection response.
        :return: ``(positions_or_none, error_or_none)``.
        """
        params: Dict[str, Any] = {
            "redeemable": False,
            "onchain": onchain,
            "size_threshold": DUST_EPSILON,
        }
        dw_address = self._resolve_deposit_wallet()
        if dw_address:
            params["address"] = dw_address
        payload = {
            "request_type": RequestType.FETCH_ALL_POSITIONS.value,
            "params": params,
        }
        response = yield from self.send_polymarket_connection_request(payload)
        # The connection returns either a list of positions on success or an
        # error dict on failure — list responses cannot have an "error" key.
        if response is None:
            return None, "no response from connection"
        if isinstance(response, dict) and response.get("error"):
            return None, str(response["error"])
        return response, None

    def _request_sell(
        self,
        token_id: str,
        amount: float,
    ) -> Generator[None, None, Tuple[Optional[Dict[str, Any]], Optional[str]]]:
        """Send SELL_POSITION; return the normalized ``(response, error)`` tuple.

        :param token_id: the position token id to sell.
        :param amount: shares to sell on this attempt (may be the full size or
            a residual after a partial fill).
        :yield: framework yields between dispatch and response.
        :return: normalized ``(payload_dict, error_or_none)``.
        """
        params: Dict[str, Any] = {"token_id": token_id, "amount": amount}
        # CLOB v2: the sell is funded by the DepositWallet (the shares were
        # moved Safe→DW by the withdrawal top-up round). Pass it so the
        # connection signs with signature_type=3 / funder=DW.
        dw_address = self._resolve_deposit_wallet()
        if dw_address:
            params["funder"] = dw_address
        payload = {
            "request_type": RequestType.SELL_POSITION.value,
            "params": params,
        }
        response = yield from self.send_polymarket_connection_request(payload)
        return self._extract_response_or_error(response)

    # ------------------------------------------------------------------ #
    # Position filtering                                                 #
    # ------------------------------------------------------------------ #

    def _filter_sellable(self, positions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Drop redeemable / dust / malformed positions; record drops as errors."""
        sellable: List[Dict[str, Any]] = []
        for p in positions:
            if p.get("redeemable", False):
                continue
            size = self._position_size(p) or 0.0
            reason = self._unreadable_reason(p)
            if reason is not None:
                self.context.logger.warning(
                    f"withdrawal: dropping unreadable position: {p!r}"
                )
                asset = str(p.get("asset") or TOP_LEVEL_ERROR_TOKEN_ID)
                self._record_error(asset, size, reason)
                continue
            if size <= DUST_EPSILON:
                continue
            sellable.append(p)
        return sellable

    # ------------------------------------------------------------------ #
    # Per-position retry loop                                            #
    # ------------------------------------------------------------------ #

    def _sell_one_position_with_retry(self, position: Dict[str, Any]) -> Generator:
        """Retry FAK sells until residual is gone or the schedule is exhausted.

        Each attempt re-signs a fresh order (no signed-order cache); the CLOB
        rejects resubmissions of an already-acknowledged signed order with
        ``order ... is invalid. Duplicated.``, so caching across retries is
        actively harmful for FAK kills.

        :param position: a single Polymarket position record (asset, size, ...).
        :yield: framework yields between FAK attempts and inter-attempt sleeps.
        """
        token_id = position["asset"]
        residual = float(position["size"])
        last_error: Optional[str] = None

        max_attempts = self.context.params.withdrawal_max_fak_attempts
        backoff = self._retry_schedule()  # length == max_attempts - 1
        self.context.logger.info(f"withdrawal: selling {token_id} size={residual}")

        for attempt in range(max_attempts):
            # Noted before each wait, as the round can time out during it.
            unanswered = self.shared_state.polymarket_unanswered_sells.get(
                token_id, 0.0
            )
            # An open order may already have sold shares that are no longer offered.
            open_orders = self._unresolved_orders_of(token_id)
            unrecorded = max(
                unanswered, residual, *(order.unrecorded for order in open_orders)
            )
            self._note_unanswered(token_id, unrecorded)
            response, last_error = yield from self._request_sell(token_id, residual)
            reply = response or {}
            resp: Optional[Dict[str, Any]] = reply
            stop_reason: Optional[str] = None
            status = reply.get("status")
            order_id = reply.get("order_id") or None
            order: Optional[UnresolvedOrder] = None
            needs_lookup = response is None or self._needs_lookup(reply)
            if order_id and needs_lookup:
                order = UnresolvedOrder(token_id, residual, order_id, unrecorded)
                self.shared_state.polymarket_unresolved_orders.append(order)
            if order_id or not needs_lookup:
                self._note_unanswered(token_id, unanswered)
            if response is None or reply.get(OUTCOME_UNKNOWN):
                # It may have sold, so another order could sell the shares twice.
                resp, stop_reason = None, f"order outcome unknown: {last_error}"
            elif status == POST_STATUS_DELAYED and order_id:
                resp, stop_reason = yield from self._resolve_delayed_order(
                    order_id, token_id
                )
            elif needs_lookup:
                self.context.logger.error(
                    f"withdrawal: contradictory sell reply for {token_id}: {response!r}"
                )
                resp, stop_reason = None, (
                    f"order outcome unknown: contradictory {status!r} reply"
                )

            if resp is not None:
                if order is not None:
                    self.shared_state.polymarket_unresolved_orders.remove(order)
                filled = float(resp.get("filled_shares") or 0.0)
                if filled > 0:
                    filled_usdc = float(resp.get("filled_usdc") or 0.0)
                    self._record_fill(token_id, filled, filled_usdc / filled)
                    residual -= filled
                    self.context.logger.info(
                        f"withdrawal: sold {filled} of {token_id} (residual={residual})"
                    )
                if residual <= DUST_EPSILON:
                    return
            if resp is None or stop_reason is not None:
                stop_reason = stop_reason or "order outcome unknown"
                self.context.logger.warning(
                    f"withdrawal: stopped selling {token_id} residual={residual} "
                    f"order={order_id} reason={stop_reason!r}"
                )
                self._record_error(token_id, residual, stop_reason)
                return

            # ``backoff[attempt]`` is the gap AFTER attempt ``attempt``. No
            # sleep after the final attempt — the loop is exiting anyway.
            if attempt < max_attempts - 1:
                self.context.logger.info(
                    f"withdrawal: FAK retry {attempt + 2}/{max_attempts} "
                    f"for {token_id} residual={residual}"
                )
                yield from self.sleep(backoff[attempt])

        reason = self._stuck_reason(last_error)
        self.context.logger.warning(
            f"withdrawal: stuck {residual} of {token_id} reason={reason!r}"
        )
        self._record_error(token_id, residual, reason)

    @staticmethod
    def _needs_lookup(response: Dict[str, Any]) -> bool:
        """Return whether only the order's own status can tell what it sold."""
        status = response.get("status")
        return (
            bool(response.get(OUTCOME_UNKNOWN))
            or status == POST_STATUS_DELAYED
            or (
                status == POST_STATUS_MATCHED
                and not (response.get("filled_shares") and response.get("filled_usdc"))
            )
        )

    def _resolve_delayed_order(
        self, order_id: str, token_id: str
    ) -> Generator[None, None, Tuple[Optional[Dict[str, Any]], Optional[str]]]:
        """Resolve a ``delayed`` FAK order via the cooperative poll loop.

        :param order_id: the CLOB order id to poll.
        :param token_id: the CTF token id being sold (for logging).
        :yield: framework yields between cooperative polls.
        :return: ``(fill, stop_reason)``: the order's fill, or ``None`` while its
            outcome is unknown, and why the position must not be retried, if so.
        """
        terminal, poll_error = yield from self._poll_order_until_terminal_cooperative(
            order_id, DELAYED_ORDER_POLL_BACKOFFS_S, "withdrawal: "
        )
        if poll_error is not None:
            # Every poll attempt errored — distinct from an in-flight defer. The
            # Polymarket API was unreachable for the entire poll window, so
            # retrying the SELL would race whatever the chain settled. Record a
            # distinct reason so the diagnostic doesn't masquerade as a match.
            return None, f"polymarket API unreachable during poll: {poll_error}"
        if terminal is None:
            # Poll exhausted while still LIVE: retrying with the full residual
            # would race the in-flight match and hit ``not enough balance`` once
            # it lands. Defer to the next sweep cycle and record a deferred error
            # so the sweep ends ``errored`` and an operator restart does NOT
            # auto-resume betting before the in-flight order resolves.
            self.context.logger.info(
                f"withdrawal: order {order_id} in-flight after poll exhausted; "
                f"deferring {token_id} to next sweep cycle"
            )
            return None, (
                "in-flight after CLOB delayed-poll exhausted; "
                "will resolve next sweep cycle"
            )
        fill = self._fill_from_terminal_get_order(terminal, order_id)
        # The fill is unknown, so another order could sell the shares twice.
        if fill.get("error"):
            return None, f"sdk error: {fill['error']}"
        # Permanent-failure terminal statuses: retrying is mathematically
        # guaranteed to fail. INVALID = signer mismatch (re-signing yields an
        # identical payload, same rejection). MARKET_RESOLVED = market settled,
        # liquidity gone forever. Short-circuit the FAK retry loop.
        if fill["status"] in PERMANENT_FAILURE_STATUSES:
            self.context.logger.info(
                f"withdrawal: terminal status={fill['status']} for {token_id}; "
                "short-circuiting retry loop"
            )
            return fill, f"permanent terminal status: {fill['status']}"
        return fill, None

    @staticmethod
    def _stuck_reason(last_error: Optional[str]) -> str:
        """Map the last attempt's error into a human-readable reason."""
        if last_error is None:
            return "no liquidity after FAK attempts"
        return f"sdk error: {last_error}"

    # ------------------------------------------------------------------ #
    # Configuration accessors                                            #
    # ------------------------------------------------------------------ #

    def _retry_schedule(self) -> List[float]:
        """Return the FAK backoff schedule from params."""
        return list(self.context.params.withdrawal_fak_backoff_s)

    def _record_top_level_error(self, op_name: str, reason: str) -> None:
        """Record a top-level error (no token_id) e.g. positions API down."""
        self.context.logger.error(
            f"withdrawal: top-level failure on {op_name} reason={reason!r}"
        )
        self._record_error(TOP_LEVEL_ERROR_TOKEN_ID, 0.0, f"{op_name}: {reason}")

    # ------------------------------------------------------------------ #
    # FSM hand-off                                                       #
    # ------------------------------------------------------------------ #

    def _finish(self) -> Generator:
        """Emit the consensus payload and route to the idle round.

        Snapshots the current locked-funds value into the agent
        performance summary so ``GET /api/v1/agent/performance``
        reflects the post-sweep state without waiting for the next
        normal performance refresh round (which could take minutes via
        the subgraph cycle). This is the only code path that knows
        ``I just changed on-chain positions; the cached value is now
        stale``, so the behaviour is the natural trigger.

        :yield: framework yields between snapshot dispatch and the
            consensus payload emission.
        """
        yield from self._snapshot_locked_funds()
        payload = WithdrawalPayload(sender=self.context.agent_address, vote=True)
        yield from self.finish_behaviour(payload)

    def _snapshot_locked_funds(self) -> Generator:
        """Best-effort: fetch current positions and update the perf summary.

        Sums ``initialValue`` (per-position cost basis = current shares
        held at average buy price) across unredeemable positions, then
        rounds to 2dp. This matches the cost-basis formula used by the
        normal performance round
        (``(total_traded - total_traded_settled) / token_divisor``) so
        the FE doesn't see a non-monotonic jump when the next normal
        round overwrites this value.

        Failure to fetch is non-fatal — log a warning and skip; the
        performance summary keeps its previous value, which gets
        overwritten by the next normal performance-summary round. The
        sweep terminal state is still emitted via the regular
        ``finish_behaviour`` payload. Compute / write failures are
        likewise swallowed so a malformed position record or transient
        disk error cannot stall ``_finish``.

        :yield: framework yields between dispatch and response.
        """
        # Shares just swept back to the Safe are still the user's, so no on-chain sizes.
        positions, error = yield from self._request_fetch_positions(onchain=False)
        if error is not None or positions is None:
            self.context.logger.warning(
                f"withdrawal: skipping locked-funds snapshot "
                f"(fetch failed: {error})"
            )
            return
        # V2 positions are held in the Safe, so count its open V2 rows too. With
        # no DepositWallet the read above was already the Safe's.
        if self._resolve_deposit_wallet():
            safe_positions = yield from self.send_polymarket_connection_request(
                {
                    "request_type": RequestType.FETCH_ALL_POSITIONS.value,
                    "params": {"redeemable": False},
                }
            )
            if not isinstance(safe_positions, list):
                self.context.logger.warning(
                    f"withdrawal: skipping locked-funds snapshot "
                    f"(Safe fetch failed: {safe_positions})"
                )
                return
            assets = {p.get("asset") for p in positions}
            positions += [
                p
                for p in safe_positions
                if V2_BALANCE_KEY in p and p.get("asset") not in assets
            ]
        try:
            locked = round(
                sum(
                    float(p.get("initialValue") or 0)
                    for p in positions
                    if not p.get("redeemable", False)
                ),
                2,
            )
            self.context.logger.info(
                f"withdrawal: snapshotting funds_locked_in_markets={locked}"
            )
            self.context.state.update_funds_locked_in_markets(locked)
        except Exception as e:  # noqa: BLE001 — best-effort by design
            self.context.logger.warning(
                f"withdrawal: skipping locked-funds snapshot "
                f"(compute/write failed: {e!r})"
            )

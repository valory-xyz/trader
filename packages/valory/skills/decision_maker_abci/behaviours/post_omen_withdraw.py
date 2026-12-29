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

"""Post-settlement behaviour for the Omen withdrawal sweep.

Runs after ``tx_settlement_multiplexer_abci`` routes the settled sweep
multisend back into ``decision_maker_abci``. Parses the on-chain
receipt, records per-fill / per-error rows to the chatui JSON store,
and snapshots ``funds_locked_in_markets`` on a best-effort basis so
the FE reflects the post-sweep state without waiting for the next
normal perf-summary round.
"""

from typing import Generator, cast

from packages.valory.skills.agent_performance_summary_abci.graph_tooling.predictions_helper import (
    compute_funds_locked_from_bets,
)
from packages.valory.skills.agent_performance_summary_abci.graph_tooling.requests import (
    APTQueryingBehaviour,
)
from packages.valory.skills.agent_performance_summary_abci.models import (
    SharedState as AgentPerformanceSummarySharedState,
)
from packages.valory.skills.chatui_abci.models import (
    WITHDRAWAL_STATE_COMPLETE,
    WITHDRAWAL_STATE_ERRORED,
)
from packages.valory.skills.decision_maker_abci.behaviours.omen_withdrawal_base import (
    OmenWithdrawalBaseBehaviour,
)
from packages.valory.skills.decision_maker_abci.payloads import (
    PostOmenWithdrawalPayload,
)
from packages.valory.skills.decision_maker_abci.states.post_omen_withdraw import (
    PostOmenWithdrawRound,
)


class PostOmenWithdrawBehaviour(OmenWithdrawalBaseBehaviour, APTQueryingBehaviour):
    """Parses the Omen sweep tx receipt; persists fills / errors / snapshot.

    Inherits ``APTQueryingBehaviour`` for the subgraph fetch used by the
    funds-locked snapshot — runs the same trader-agent-performance query
    the normal perf-summary round runs, so both writers see the same data.
    """

    matching_round = PostOmenWithdrawRound

    def async_act(self) -> Generator:
        """Run the receipt-parse pipeline."""
        with self.context.benchmark_tool.measure(self.behaviour_id).local():
            yield from self._parse_receipt_and_persist()
            yield from self._snapshot_funds_locked()
            payload = PostOmenWithdrawalPayload(
                sender=self.context.agent_address,
                vote=True,
            )

        with self.context.benchmark_tool.measure(self.behaviour_id).consensus():
            yield from self.send_a2a_transaction(payload)
            yield from self.wait_until_round_end()
        self.set_done()

    # ------------------------------------------------------------------ #
    # Receipt parse + fill/error persistence                             #
    # ------------------------------------------------------------------ #

    def _parse_receipt_and_persist(self) -> Generator:
        """Record the settled sweep's sale and the withdrawal's result.

        :yield: framework yields between the receipt fetch and parse.
        """
        tx_hash = self.synchronized_data.final_tx_hash
        if not tx_hash:
            self._store.record_top_level_error("missing final_tx_hash")
            self._store.set_state(WITHDRAWAL_STATE_ERRORED)
            return

        # ``omen_unread_sales`` takes over, and an earlier sweep's Safe nonce is now used up.
        self.shared_state.omen_unsettled_positions.clear()
        error = yield from self._record_sale(tx_hash)
        if error is not None:
            self._store.record_top_level_error(error)
        # The build step's per-position errors count too.
        errors = self._store.errors()
        if errors is None:
            self.context.logger.error(
                "omen withdrawal: can't read the recorded errors, so the result is "
                "not complete"
            )
        is_complete = errors == []
        self._store.set_state(
            WITHDRAWAL_STATE_COMPLETE if is_complete else WITHDRAWAL_STATE_ERRORED
        )

    # ------------------------------------------------------------------ #
    # Funds-locked snapshot — best-effort                                #
    # ------------------------------------------------------------------ #

    def _snapshot_funds_locked(self) -> Generator:
        """Best-effort post-sweep refresh of ``funds_locked_in_markets``.

        Fetches the agent's bet history via the same subgraph path the
        normal perf-summary round uses, runs the FIFO-based per-position
        formula, and writes the result into the shared
        ``AgentPerformanceSummarySharedState``. Bridges the indexer-lag
        gap between sweep settlement and the next normal perf-summary
        round.

        Failure is non-fatal — log a warning and skip. The next normal
        perf-summary round overwrites this value anyway, so a transient
        subgraph hiccup just means the FE shows the pre-sweep value for
        a few extra minutes.

        :yield: framework yields for the subgraph fetch.
        """
        try:
            safe_address = self.synchronized_data.safe_contract_address
            trader_agent = yield from self._fetch_trader_agent_performance(
                safe_address.lower()
            )
            if not trader_agent:
                self.context.logger.warning(
                    "omen withdrawal: skipping funds_locked snapshot "
                    "(trader_agent fetch returned no data)"
                )
                return
            bets = trader_agent.get("bets") or []
            if not bets:
                # We only reach this hook after a sweep settled, so the
                # safe definitively has buy history on-chain. An empty
                # ``bets`` array from a successful trader_agent fetch
                # is unambiguously indexer lag (the subgraph indexer
                # hasn't caught up with the post-sweep state yet).
                # Falling through to ``compute_funds_locked_from_bets``
                # would write a phantom ``0.0`` until the next normal
                # perf-summary round corrects it.
                self.context.logger.warning(
                    "omen withdrawal: skipping funds_locked snapshot "
                    "(trader_agent has no bets yet — likely indexer "
                    "lag; FE will refresh on the next normal "
                    "perf-summary round)"
                )
                return
            # Gate by CT-subgraph "still held" set so redeemed positions
            # drop out of the trade-history-FIFO sum. Without this gate
            # an already-redeemed winning position would still be
            # counted as locked (the bet row is immutable and FIFO
            # doesn't see the CT.balanceOf burn from redeemPositions).
            held_keys = yield from self._fetch_ct_held_position_keys(
                safe_address.lower()
            )
            value = compute_funds_locked_from_bets(
                bets,
                self.context,
                self.context.logger,
                held_keys=held_keys,
            )
            shared_state = cast(AgentPerformanceSummarySharedState, self.context.state)
            shared_state.update_funds_locked_in_markets(round(value, 2))
            self.context.logger.info(
                f"omen withdrawal: snapshotted funds_locked_in_markets="
                f"{round(value, 2)}"
            )
        except Exception as exc:  # noqa: BLE001 — best-effort by design
            self.context.logger.warning(
                f"omen withdrawal: funds_locked snapshot failed "
                f"(compute/write failure: {exc!r}); FE will catch up on "
                f"the next normal perf-summary round",
                exc_info=True,
            )

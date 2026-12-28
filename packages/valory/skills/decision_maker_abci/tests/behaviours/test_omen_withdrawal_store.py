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

"""Tests for ``OmenWithdrawalStore`` and the ``WithdrawalStore`` it extends."""

import json
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, patch

import pytest

from packages.valory.skills.chatui_abci.models import RowsKey
from packages.valory.skills.decision_maker_abci.behaviours.omen_withdraw import (
    OmenWithdrawBehaviour,
)
from packages.valory.skills.decision_maker_abci.behaviours.omen_withdrawal_store import (
    OmenWithdrawalStore,
    TOP_LEVEL_ERROR_TOKEN_ID,
)
from packages.valory.skills.decision_maker_abci.behaviours.post_omen_withdraw import (
    PostOmenWithdrawBehaviour,
)
from packages.valory.skills.market_manager_abci.graph_tooling.utils import (
    WithdrawablePosition,
)


def _make_store(
    tmp_path: Path, on_finished: Optional[MagicMock] = None
) -> OmenWithdrawalStore:
    """Build a store backed by ``tmp_path`` with a fresh logger mock."""
    return OmenWithdrawalStore(
        store_dir=tmp_path,
        filename="chatui_param_store.json",
        logger=MagicMock(),
        unsaved={},
        on_finished=on_finished,
    )


def _saved(store: OmenWithdrawalStore) -> Dict[str, Any]:
    """Return what is on disk."""
    return json.loads(store.path().read_text())


class TestStoreIO:
    """Tests for the raw read/write helpers."""

    def test_missing_file_reads_as_empty(self, tmp_path: Path) -> None:
        """A missing file has no rows and no error, unlike an unreadable one."""
        store = _make_store(tmp_path)
        assert store.fills() == []
        assert store.is_complete() is False
        store._logger.error.assert_not_called()  # type: ignore[attr-defined]

    @pytest.mark.parametrize("content", ["not-valid-json{", "[1]"])
    def test_unreadable_file_is_never_written_over(
        self, tmp_path: Path, content: str
    ) -> None:
        """Its rows are unknown, with an error, and every write is skipped."""
        store = _make_store(tmp_path)
        store.path().write_text(content)
        assert store.fills() is None
        store._logger.error.assert_called_once()  # type: ignore[attr-defined]
        assert store.set_state("complete") is False
        store.clear_errors()
        store.record_top_level_error("x")
        store.record_planned_fpmms(["0xa"])
        assert store.path().read_text() == content
        store._logger.info.assert_not_called()  # type: ignore[attr-defined]

    def test_file_that_cannot_be_opened_is_never_written_over(
        self, tmp_path: Path
    ) -> None:
        """A permission or I/O error must not replace the user's settings."""
        store = _make_store(tmp_path)
        store._write({"trading_strategy": "risky"})
        with patch("builtins.open", side_effect=PermissionError("denied")):
            assert store.set_state("complete") is False
            assert store.planned_fpmms() is None
        store._logger.error.assert_called()  # type: ignore[attr-defined]
        assert _saved(store) == {"trading_strategy": "risky"}

    def test_unsaved_rows_go_out_with_the_next_write(self, tmp_path: Path) -> None:
        """A row that could not be saved still counts, for another store too."""
        unsaved: Dict[RowsKey, List[Dict[str, Any]]] = {}
        store = OmenWithdrawalStore(
            tmp_path, "chatui_param_store.json", MagicMock(), unsaved=unsaved
        )
        store._write({"withdrawal_fills": [{"x": 1}]})
        with patch.object(store, "_write", return_value=False):
            store.append("withdrawal_fills", {"x": 2})
            store.record_top_level_error("boom")
        assert _saved(store) == {"withdrawal_fills": [{"x": 1}]}
        assert len(store.errors() or []) == 1

        other = OmenWithdrawalStore(
            tmp_path, "chatui_param_store.json", MagicMock(), unsaved=unsaved
        )
        assert other.set_state("errored") is True
        assert _saved(other)["withdrawal_fills"] == [{"x": 1}, {"x": 2}]
        assert len(_saved(other)["withdrawal_errors"]) == 1
        assert unsaved == {}

    def test_cleared_errors_drop_the_unsaved_ones(self, tmp_path: Path) -> None:
        """An unsaved error of the last sweep goes, an unsaved fill stays."""
        store = _make_store(tmp_path)
        with patch.object(store, "_write", return_value=False):
            store.record_top_level_error("boom")
            store.append("withdrawal_fills", {"x": 1})
        store.clear_errors()
        assert store.errors() == []
        assert _saved(store)["withdrawal_fills"] == [{"x": 1}]

    def test_failed_write_keeps_the_file(self, tmp_path: Path) -> None:
        """A write that fails partway leaves the user's settings as they were."""
        store = _make_store(tmp_path)
        store._write({"trading_strategy": "risky"})
        with patch("json.dump", side_effect=OSError("disk full")):
            assert store._write({"withdrawal_state": "errored"}) is False
        assert _saved(store) == {"trading_strategy": "risky"}

    def test_write_replaces_the_content(self, tmp_path: Path) -> None:
        """The file holds exactly the given fields."""
        store = _make_store(tmp_path)
        payload = {"withdrawal_state": "selling", "withdrawal_fills": []}
        store._write(payload)
        assert _saved(store) == payload

    def test_path_uses_dir_and_filename(self, tmp_path: Path) -> None:
        """``path()`` joins dir + filename."""
        store = _make_store(tmp_path)
        assert store.path() == tmp_path / "chatui_param_store.json"


class TestSetState:
    """Tests for ``set_state``."""

    def test_set_state_writes_and_logs(self, tmp_path: Path) -> None:
        """State is persisted to disk and the logger is called."""
        store = _make_store(tmp_path)
        store.set_state("selling")
        assert _saved(store)["withdrawal_state"] == "selling"
        store._logger.info.assert_called_once()  # type: ignore[attr-defined]

    def test_set_state_preserves_other_fields(self, tmp_path: Path) -> None:
        """Setting state doesn't clobber unrelated keys."""
        store = _make_store(tmp_path)
        store._write({"unrelated": [1, 2, 3]})
        store.set_state("selling")
        data = _saved(store)
        assert data["unrelated"] == [1, 2, 3]
        assert data["withdrawal_state"] == "selling"


class TestClearErrors:
    """Tests for ``clear_errors``."""

    def test_clears_errors_and_keeps_fills(self, tmp_path: Path) -> None:
        """Only the errors are emptied; fills accumulate over the withdrawal."""
        store = _make_store(tmp_path)
        store._write(
            {
                "withdrawal_state": "selling",
                "withdrawal_fills": [{"x": 1}],
                "withdrawal_errors": [{"y": 2}],
            }
        )
        store.clear_errors()
        data = _saved(store)
        assert data["withdrawal_fills"] == [{"x": 1}]
        assert data["withdrawal_errors"] == []
        assert data["withdrawal_state"] == "selling"


class TestRecordFill:
    """Tests for ``record_fill``."""

    def test_appends_decoded_event(self, tmp_path: Path) -> None:
        """Fill record carries shares_sold, fill_price, fpmm, outcome_index."""
        store = _make_store(tmp_path)
        store.record_fill(
            {
                "outcome_tokens_sold": 2 * 10**18,
                "return_amount": 5 * 10**17,  # 0.5 wxDAI
                "fee_amount": 10**15,
                "fpmm": "0xabc",
                "outcome_index": 1,
            }
        )
        fills = _saved(store)["withdrawal_fills"]
        assert len(fills) == 1
        row = fills[0]
        assert row["shares_sold"] == 2.0
        # fill_price = 0.5 / 2.0 = 0.25
        assert row["fill_price"] == 0.25
        assert row["fpmm"] == "0xabc"
        assert row["outcome_index"] == 1
        assert row["return_amount"] == 0.5
        assert row["token_id"] == TOP_LEVEL_ERROR_TOKEN_ID

    def test_zero_shares_gives_zero_fill_price(self, tmp_path: Path) -> None:
        """No shares -> fill_price 0.0 (avoid div-by-zero)."""
        store = _make_store(tmp_path)
        store.record_fill(
            {
                "outcome_tokens_sold": 0,
                "return_amount": 0,
                "fee_amount": 0,
                "fpmm": "0xabc",
                "outcome_index": 0,
            }
        )
        assert _saved(store)["withdrawal_fills"][0]["fill_price"] == 0.0

    def test_multiple_fills_appended_in_order(self, tmp_path: Path) -> None:
        """Repeated calls accumulate; order preserved."""
        store = _make_store(tmp_path)
        for i in range(3):
            store.record_fill(
                {
                    "outcome_tokens_sold": (i + 1) * 10**18,
                    "return_amount": (i + 1) * 10**17,
                    "fee_amount": 0,
                    "fpmm": f"0x{i}",
                    "outcome_index": 0,
                }
            )
        fills = _saved(store)["withdrawal_fills"]
        assert [f["fpmm"] for f in fills] == ["0x0", "0x1", "0x2"]


class TestRecordError:
    """Tests for ``record_error``."""

    def _position(self) -> WithdrawablePosition:
        """Build a representative position."""
        return WithdrawablePosition(
            fpmm_address="0xfpmm",
            outcome_index=1,
            balance=3 * 10**18,
            condition_id="0x" + "ab" * 32,
            index_set=2,
            token_id="42",
        )

    def test_per_position_error_recorded(self, tmp_path: Path) -> None:
        """Error row carries token_id, shares_remaining, reason, fpmm."""
        store = _make_store(tmp_path)
        store.record_error(self._position(), "calcSellAmount reverted")
        errors = _saved(store)["withdrawal_errors"]
        assert len(errors) == 1
        row = errors[0]
        assert row["token_id"] == "42"
        assert row["shares_remaining"] == 3.0
        assert row["reason"] == "calcSellAmount reverted"
        assert row["fpmm"] == "0xfpmm"
        assert row["outcome_index"] == 1
        store._logger.warning.assert_called_once()  # type: ignore[attr-defined]


class TestRecordTopLevelError:
    """Tests for ``record_top_level_error``."""

    def test_top_level_uses_sentinel_token_id(self, tmp_path: Path) -> None:
        """Top-level rows use the empty-string sentinel for token_id."""
        store = _make_store(tmp_path)
        store.record_top_level_error("fetch_user_positions: retries exhausted")
        errors = _saved(store)["withdrawal_errors"]
        assert len(errors) == 1
        assert errors[0]["token_id"] == TOP_LEVEL_ERROR_TOKEN_ID
        assert errors[0]["shares_remaining"] == 0.0
        assert errors[0]["reason"] == "fetch_user_positions: retries exhausted"
        store._logger.error.assert_called_once()  # type: ignore[attr-defined]


class TestErrors:
    """Tests for ``errors``."""

    @pytest.mark.parametrize(
        "content,errors",
        [
            ({}, []),
            ({"withdrawal_errors": []}, []),
            ({"withdrawal_errors": [{"reason": "x"}]}, [{"reason": "x"}]),
        ],
    )
    def test_saved_errors_are_returned(
        self, tmp_path: Path, content: Dict[str, Any], errors: List[Dict[str, Any]]
    ) -> None:
        """A store without the key has no errors."""
        store = _make_store(tmp_path)
        store._write(content)
        assert store.errors() == errors


class TestPlannedFpmms:
    """Tests for the planned-FPMM allowlist roundtrip."""

    def test_roundtrip_lowercases_and_sorts(self, tmp_path: Path) -> None:
        """Stored addresses are lower-cased and sorted (stable comparison)."""
        store = _make_store(tmp_path)
        store.record_planned_fpmms(["0xAaaa", "0xCCCC", "0xbbbb"])
        assert store.planned_fpmms() == ["0xaaaa", "0xbbbb", "0xcccc"]

    def test_missing_returns_empty_list(self, tmp_path: Path) -> None:
        """No persisted allowlist -> empty list (caller falls back to no filter)."""
        store = _make_store(tmp_path)
        assert store.planned_fpmms() == []

    def test_empty_input_persists_empty_list(self, tmp_path: Path) -> None:
        """``record_planned_fpmms([])`` writes an empty list (legit signal)."""
        store = _make_store(tmp_path)
        store.record_planned_fpmms([])
        assert store.planned_fpmms() == []

    def test_dedupes_repeated_addresses(self, tmp_path: Path) -> None:
        """Duplicate addresses (e.g. one FPMM, two outcomeIndices) are deduped."""
        store = _make_store(tmp_path)
        store.record_planned_fpmms(["0xAAA", "0xaaa", "0xbbb"])
        assert store.planned_fpmms() == ["0xaaa", "0xbbb"]

    def test_filters_falsy_entries(self, tmp_path: Path) -> None:
        """Empty / None addresses are dropped, not persisted as ``""``."""
        store = _make_store(tmp_path)
        store.record_planned_fpmms(["", None, "0xAAA"])  # type: ignore[list-item]
        assert store.planned_fpmms() == ["0xaaa"]

    def test_preserves_other_fields(self, tmp_path: Path) -> None:
        """Recording the allowlist doesn't clobber unrelated keys."""
        store = _make_store(tmp_path)
        store._write({"withdrawal_state": "selling"})
        store.record_planned_fpmms(["0xAAA"])
        data = _saved(store)
        assert data["withdrawal_state"] == "selling"
        assert data["planned_fpmms"] == ["0xaaa"]


class TestUnreadableStore:
    """What the reads answer when the file can't be read."""

    def test_unreadable_is_neither_empty_nor_unfinished(self, tmp_path: Path) -> None:
        """Each read answers ``None``, also with an unsaved row."""
        store = _make_store(tmp_path)
        store._write({"withdrawal_state": "complete"})
        assert store.is_complete() is True
        with patch.object(store, "_load", return_value=None):
            store.append("withdrawal_errors", {"token_id": "1", "reason": "stuck"})
            assert store.is_complete() is None
            assert store.errors() is None
            assert store.fills() is None

    @pytest.mark.parametrize("unreadable", ["fills", "errors"])
    def test_unreadable_rows_give_no_feed_card(
        self, tmp_path: Path, unreadable: str
    ) -> None:
        """The card would claim that nothing was sold, or that nothing was left."""
        on_finished = MagicMock()
        store = OmenWithdrawalStore(
            tmp_path, "chatui.json", MagicMock(), {}, on_finished=on_finished
        )
        store._write({"withdrawal_fills": [{}], "withdrawal_errors": [{}]})
        with patch.object(store, unreadable, return_value=None):
            assert store.set_state("errored") is True
        on_finished.assert_not_called()
        assert "feed card" in str(store._logger.error.call_args)  # type: ignore[attr-defined]


class TestWriteFailureLogsAndContinues:
    """Tests for write resilience."""

    def test_write_failure_logged_not_raised(self, tmp_path: Path) -> None:
        """An OSError on write is logged via ``error``, not raised."""
        # Point to a path inside a missing directory; open will OSError.
        store = OmenWithdrawalStore(
            store_dir=tmp_path / "does-not-exist",
            filename="chatui.json",
            logger=MagicMock(),
            unsaved={},
        )
        # Should not raise.
        store._write({"x": 1})
        store._logger.error.assert_called_once()  # type: ignore[attr-defined]


class TestOnFinished:
    """The sweep's result handed to ``on_finished`` when it ends."""

    def test_terminal_state_reports_the_sweep(self, tmp_path: Path) -> None:
        """Complete or errored hands over the sweep's fills and errors."""
        on_finished = MagicMock()
        store = _make_store(tmp_path, on_finished)
        fills = [{"fpmm": "0xa", "outcome_index": 0, "shares_sold": 1.5}]
        errors = [{"token_id": "", "reason": "fetch failed"}]
        store._write({"withdrawal_fills": fills, "withdrawal_errors": errors})

        store.set_state("selling")
        on_finished.assert_not_called()
        store.set_state("errored")
        on_finished.assert_called_once_with(fills, errors, False)

    def test_unsaved_result_is_not_reported(self, tmp_path: Path) -> None:
        """The one feed card is not spent on a result that was not saved."""
        on_finished = MagicMock()
        store = _make_store(tmp_path, on_finished)
        with patch.object(store, "_write", return_value=False):
            assert store.set_state("complete") is False
        on_finished.assert_not_called()

    def test_unreadable_fills_are_not_reported_as_none(self, tmp_path: Path) -> None:
        """The one feed card must not say that nothing was sold."""
        on_finished = MagicMock()
        store = _make_store(tmp_path, on_finished)
        with patch.object(store, "fills", return_value=None):
            assert store.set_state("complete") is True
        on_finished.assert_not_called()
        logged = str(store._logger.error.call_args)  # type: ignore[attr-defined]
        assert "feed card" in logged

    def test_complete_with_nothing_sold(self, tmp_path: Path) -> None:
        """A sweep with nothing to sell still reports, with zeros."""
        on_finished = MagicMock()
        store = _make_store(tmp_path, on_finished)
        store.set_state("complete")
        on_finished.assert_called_once_with([], [], True)


@pytest.mark.parametrize(
    "behaviour_cls", [OmenWithdrawBehaviour, PostOmenWithdrawBehaviour]
)
def test_behaviours_report_the_sweep_to_the_feed(
    behaviour_cls: type, tmp_path: Path
) -> None:
    """Both Omen sweep behaviours hand the sweep's end to the feed writer."""
    behaviour: Any = object.__new__(behaviour_cls)
    context = MagicMock()
    context.params.store_path = str(tmp_path)
    behaviour.__dict__["_context"] = context

    assert behaviour._store._on_finished == behaviour._record_positions_sold

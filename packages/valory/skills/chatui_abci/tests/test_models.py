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

"""Tests for packages/valory/skills/chatui_abci/models.py."""

import json
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any, Dict
from unittest.mock import MagicMock, patch

import pytest

from packages.valory.skills.abstract_round_abci.models import BaseParams
from packages.valory.skills.agent_performance_summary_abci.models import (
    SharedState as BaseSharedState,
)
from packages.valory.skills.chatui_abci.models import (
    APPROVED_MECHS_STORE,
    APPROVED_MECH_PAYMENT_TYPES_STORE,
    CHATUI_PARAM_STORE,
    ChatuiConfig,
    ChatuiParams,
    MAX_MECH_OFFERS,
    Offer,
    SharedState,
    WITHDRAWAL_STATES,
    WITHDRAWAL_STATE_ARMED,
    WITHDRAWAL_STATE_COMPLETE,
    WITHDRAWAL_STATE_ERRORED,
    WITHDRAWAL_STATE_IDLE,
    WITHDRAWAL_STATE_SELLING,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

DEFAULT_TRADING_STRATEGY = "kelly_criterion"
DEFAULT_MAX_BET_SIZE = 2_000_000_000_000_000_000
DEFAULT_MIN_BET_SIZE = 10_000_000_000_000_000


class _TestableSharedState(SharedState):
    """Subclass that exposes a writable context for testing.

    SharedState inherits context as a read-only property from the AEA
    framework; this subclass overrides it with a plain attribute so tests
    can inject a MagicMock without touching the framework.
    """

    context = None  # type: ignore[assignment]  # shadows the parent property


def _make_shared_state(store: Dict[str, Any]) -> _TestableSharedState:
    """Return a _TestableSharedState wired with a mocked context.

    Bypasses the AEA framework by replacing only the attributes that
    _ensure_chatui_store() actually reads.

    :param store: initial JSON store dict to load.
    :return: configured _TestableSharedState instance.
    """
    state = object.__new__(_TestableSharedState)
    state._chatui_config = None  # type: ignore[attr-defined]

    params = MagicMock()
    params.trading_strategy = DEFAULT_TRADING_STRATEGY
    params.strategies_kwargs = {
        "default_max_bet_size": DEFAULT_MAX_BET_SIZE,
        "absolute_min_bet_size": DEFAULT_MIN_BET_SIZE,
    }

    context = MagicMock()
    context.params = params
    state.context = context  # type: ignore[assignment]

    state._get_current_json_store = MagicMock(return_value=dict(store))  # type: ignore[method-assign]
    state._set_json_store = MagicMock()  # type: ignore[method-assign]

    return state


# ---------------------------------------------------------------------------
# Migration tests
# ---------------------------------------------------------------------------


class TestAllowedToolsMigration:
    """Tests for the mech_tool -> allowed_tools migration logic."""

    def test_legacy_mech_tool_migrated_to_single_element_list(self) -> None:
        """A store with only mech_tool must seed allowed_tools as a one-element list."""
        state = _make_shared_state({"mech_tool": "prediction-online"})
        state._ensure_chatui_store()

        assert state._chatui_config is not None
        assert state._chatui_config.allowed_tools == ["prediction-online"]

    def test_legacy_mech_tool_null_yields_none(self) -> None:
        """A store with mech_tool=null must yield allowed_tools=None (not [None])."""
        state = _make_shared_state({"mech_tool": None})
        state._ensure_chatui_store()

        assert state._chatui_config is not None
        assert state._chatui_config.allowed_tools is None

    def test_migration_persists_without_mech_tool_key(self) -> None:
        """After migration, the persisted store must contain allowed_tools and no mech_tool."""
        state = _make_shared_state({"mech_tool": "prediction-online"})
        state._ensure_chatui_store()

        assert state._chatui_config is not None
        persisted: dict = state._set_json_store.call_args[0][0]  # type: ignore[attr-defined]
        assert "allowed_tools" in persisted
        assert "mech_tool" not in persisted
        assert persisted["allowed_tools"] == ["prediction-online"]

    def test_existing_allowed_tools_list_is_respected(self) -> None:
        """A store already containing allowed_tools must not be re-migrated."""
        state = _make_shared_state({"allowed_tools": ["tool-a", "tool-b"]})
        state._ensure_chatui_store()

        assert state._chatui_config is not None
        assert state._chatui_config.allowed_tools == ["tool-a", "tool-b"]

    def test_existing_allowed_tools_null_is_respected(self) -> None:
        """allowed_tools=null (key present) must stay None and not re-seed from mech_tool."""
        state = _make_shared_state({"allowed_tools": None})
        state._ensure_chatui_store()

        assert state._chatui_config is not None
        assert state._chatui_config.allowed_tools is None

    def test_leftover_mech_tool_key_dropped_when_allowed_tools_present(self) -> None:
        """If both keys coexist, mech_tool must be dropped and allowed_tools wins."""
        state = _make_shared_state(
            {"allowed_tools": ["tool-a"], "mech_tool": "old-tool"}
        )
        state._ensure_chatui_store()

        assert state._chatui_config is not None
        assert state._chatui_config.allowed_tools == ["tool-a"]
        persisted: dict = state._set_json_store.call_args[0][0]  # type: ignore[attr-defined]
        assert "mech_tool" not in persisted

    def test_migration_fires_only_once(self) -> None:
        """Calling _ensure_chatui_store twice must not re-read or re-persist the store."""
        state = _make_shared_state({"mech_tool": "prediction-online"})
        state._ensure_chatui_store()
        state._ensure_chatui_store()

        assert state._get_current_json_store.call_count == 1  # type: ignore[attr-defined]
        assert state._set_json_store.call_count == 1  # type: ignore[attr-defined]

    def test_fresh_store_no_tool_keys_gives_none(self) -> None:
        """A completely fresh store with no tool keys must result in allowed_tools=None."""
        state = _make_shared_state({})
        state._ensure_chatui_store()

        assert state._chatui_config is not None
        assert state._chatui_config.allowed_tools is None

    def test_clear_then_reload_does_not_reseed(self) -> None:
        """Simulate the 'remove allowed_tools' -> reload cycle.

        After allowed_tools is cleared (written as null), the next load
        must NOT re-seed from any legacy mech_tool residue.
        """
        # Store already has allowed_tools=null (user cleared it)
        state = _make_shared_state({"allowed_tools": None})
        state._ensure_chatui_store()

        assert state._chatui_config is not None
        assert state._chatui_config.allowed_tools is None


# ---------------------------------------------------------------------------
# Strategy name migration tests
# ---------------------------------------------------------------------------


class TestStrategyNameMigration:
    """Tests for legacy strategy name auto-migration on startup."""

    def test_old_kelly_name_migrated_to_new(self) -> None:
        """Store with kelly_criterion_no_conf resets to YAML default (kelly_criterion)."""
        state = _make_shared_state(
            {
                "trading_strategy": "kelly_criterion_no_conf",
                "initial_trading_strategy": "kelly_criterion_no_conf",
            }
        )
        state._ensure_chatui_store()

        assert state._chatui_config is not None
        # YAML says kelly_criterion, store had kelly_criterion_no_conf
        # Mismatch triggers reset
        assert state._chatui_config.trading_strategy == DEFAULT_TRADING_STRATEGY
        assert state._chatui_config.initial_trading_strategy == DEFAULT_TRADING_STRATEGY

    def test_old_threshold_name_migrated_to_new(self) -> None:
        """Store with bet_amount_per_threshold resets to YAML default."""
        state = _make_shared_state(
            {
                "trading_strategy": "bet_amount_per_threshold",
                "initial_trading_strategy": "bet_amount_per_threshold",
            }
        )
        state._ensure_chatui_store()

        assert state._chatui_config is not None
        assert state._chatui_config.trading_strategy == DEFAULT_TRADING_STRATEGY

    def test_new_name_no_migration(self) -> None:
        """Store with kelly_criterion stays as-is (no mismatch)."""
        state = _make_shared_state(
            {
                "trading_strategy": "kelly_criterion",
                "initial_trading_strategy": "kelly_criterion",
            }
        )
        state._ensure_chatui_store()

        assert state._chatui_config is not None
        assert state._chatui_config.trading_strategy == "kelly_criterion"


# ---------------------------------------------------------------------------
# Default-filling tests
# ---------------------------------------------------------------------------


class TestEnsureChatuiStoreDefaults:
    """Tests for default values filled from params when the store is empty."""

    def test_max_bet_size_filled_from_params_when_missing(self) -> None:
        """Max bet size must be sourced from params when absent from the store."""
        state = _make_shared_state({})
        state._ensure_chatui_store()
        assert state._chatui_config is not None
        assert state._chatui_config.max_bet_size == DEFAULT_MAX_BET_SIZE

    def test_fixed_bet_size_filled_from_params_when_missing(self) -> None:
        """Fixed bet size must be sourced from params when absent from the store."""
        state = _make_shared_state({})
        state._ensure_chatui_store()
        assert state._chatui_config is not None
        assert state._chatui_config.fixed_bet_size == DEFAULT_MIN_BET_SIZE

    def test_trading_strategy_filled_from_yaml_when_missing(self) -> None:
        """Trading strategy must be sourced from YAML params when absent from the store."""
        state = _make_shared_state({})
        state._ensure_chatui_store()
        assert state._chatui_config is not None
        assert state._chatui_config.trading_strategy == DEFAULT_TRADING_STRATEGY

    def test_initial_trading_strategy_filled_from_yaml_when_missing(self) -> None:
        """Initial trading strategy must be sourced from YAML params when absent from the store."""
        state = _make_shared_state({})
        state._ensure_chatui_store()
        assert state._chatui_config is not None
        assert state._chatui_config.initial_trading_strategy == DEFAULT_TRADING_STRATEGY

    def test_trading_strategy_resets_when_yaml_changed(self) -> None:
        """If initial_trading_strategy differs from yaml, both fields must be updated."""
        state = _make_shared_state(
            {
                "trading_strategy": "bet_amount_per_threshold",
                "initial_trading_strategy": "bet_amount_per_threshold",
            }
        )
        state.context.params.trading_strategy = "kelly_criterion_no_conf"  # type: ignore[attr-defined]
        state._ensure_chatui_store()

        assert state._chatui_config is not None
        assert state._chatui_config.trading_strategy == "kelly_criterion_no_conf"
        assert (
            state._chatui_config.initial_trading_strategy == "kelly_criterion_no_conf"
        )

    def test_bad_store_data_resets_to_defaults(self) -> None:
        """A store with unrecognised keys must fall back to a clean ChatuiConfig."""
        state = _make_shared_state({"unknown_key": "garbage"})
        state._ensure_chatui_store()

        assert state._chatui_config is not None
        assert isinstance(state._chatui_config, ChatuiConfig)

    def test_config_persisted_to_json_on_load(self) -> None:
        """After loading, _set_json_store must be called exactly once."""
        state = _make_shared_state({})
        state._ensure_chatui_store()

        state._set_json_store.assert_called_once()  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# ChatuiConfig dataclass tests
# ---------------------------------------------------------------------------


class TestChatuiConfig:
    """Tests for ChatuiConfig dataclass defaults and field assignment."""

    def test_default_values(self) -> None:
        """All fields must default to None."""
        config = ChatuiConfig()
        assert config.trading_strategy is None
        assert config.initial_trading_strategy is None
        assert config.allowed_tools is None
        assert config.fixed_bet_size is None
        assert config.max_bet_size is None

    def test_custom_values(self) -> None:
        """Fields must accept and store custom values."""
        config = ChatuiConfig(
            trading_strategy="kelly_criterion_no_conf",
            initial_trading_strategy="bet_amount_per_threshold",
            allowed_tools=["tool-a", "tool-b"],
            fixed_bet_size=100,
            max_bet_size=999,
        )
        assert config.trading_strategy == "kelly_criterion_no_conf"
        assert config.initial_trading_strategy == "bet_amount_per_threshold"
        assert config.allowed_tools == ["tool-a", "tool-b"]
        assert config.fixed_bet_size == 100
        assert config.max_bet_size == 999

    def test_withdrawal_fields_default_to_idle_off(self) -> None:
        """Withdrawal fields must default to (False, 'idle', [], [])."""
        config = ChatuiConfig()
        assert config.withdrawal_mode is False
        assert config.withdrawal_state == WITHDRAWAL_STATE_IDLE
        assert config.withdrawal_fills == []
        assert config.withdrawal_errors == []

    def test_withdrawal_array_defaults_are_independent_instances(self) -> None:
        """Each ChatuiConfig must get its own list instances (no shared default)."""
        a = ChatuiConfig()
        b = ChatuiConfig()
        a.withdrawal_fills.append({"sentinel": True})
        a.withdrawal_errors.append({"sentinel": True})
        assert b.withdrawal_fills == []
        assert b.withdrawal_errors == []

    def test_withdrawal_fields_accept_custom_values(self) -> None:
        """Withdrawal fields must accept and store custom values."""
        fills = [
            {
                "token_id": "0xabc",
                "shares_sold": 1.0,
                "fill_price": 0.5,
                "ts": 1,
            }  # nosec B105
        ]
        errors = [
            {
                "token_id": "0xdef",
                "shares_remaining": 2.0,
                "reason": "x",
                "ts": 2,
            }  # nosec B105
        ]
        config = ChatuiConfig(
            withdrawal_mode=True,
            withdrawal_state=WITHDRAWAL_STATE_SELLING,
            withdrawal_fills=fills,
            withdrawal_errors=errors,
        )
        assert config.withdrawal_mode is True
        assert config.withdrawal_state == WITHDRAWAL_STATE_SELLING
        assert config.withdrawal_fills == fills
        assert config.withdrawal_errors == errors


# ---------------------------------------------------------------------------
# Withdrawal state constants tests
# ---------------------------------------------------------------------------


class TestWithdrawalStateConstants:
    """Tests for the withdrawal-state constant set."""

    def test_all_five_states_present(self) -> None:
        """WITHDRAWAL_STATES must contain exactly the five legal values."""
        assert WITHDRAWAL_STATES == frozenset(
            {
                WITHDRAWAL_STATE_IDLE,
                WITHDRAWAL_STATE_ARMED,
                WITHDRAWAL_STATE_SELLING,
                WITHDRAWAL_STATE_COMPLETE,
                WITHDRAWAL_STATE_ERRORED,
            }
        )

    def test_state_values_are_canonical_strings(self) -> None:
        """The constant values must be the exact strings persisted on disk."""
        assert WITHDRAWAL_STATE_IDLE == "idle"
        assert WITHDRAWAL_STATE_ARMED == "armed"
        assert WITHDRAWAL_STATE_SELLING == "selling"
        assert WITHDRAWAL_STATE_COMPLETE == "complete"
        assert WITHDRAWAL_STATE_ERRORED == "errored"


# ---------------------------------------------------------------------------
# SharedState.__init__ tests
# ---------------------------------------------------------------------------


class TestSharedStateInit:
    """Tests for SharedState.__init__ (lines 72-74)."""

    def test_init_sets_chatui_config_to_none(self) -> None:
        """SharedState.__init__ must initialise _chatui_config to None."""
        mock_skill_context = MagicMock()
        with patch.object(BaseSharedState, "__init__", return_value=None):
            state = _TestableSharedState(skill_context=mock_skill_context)
        assert state._chatui_config is None

    def test_init_sets_available_prediction_tools_to_none(self) -> None:
        """__init__ must initialise available_prediction_tools to None.

        The ChatUI falls back to the raw available_mech_tools set while this is
        None, so the default must be None (not an empty set, which would read as
        "no tools are selectable") until the decision-maker publishes.
        """
        mock_skill_context = MagicMock()
        with patch.object(BaseSharedState, "__init__", return_value=None):
            state = _TestableSharedState(skill_context=mock_skill_context)
        assert state.available_prediction_tools is None

    def test_init_calls_super(self) -> None:
        """SharedState.__init__ must call BaseSharedState.__init__."""
        mock_skill_context = MagicMock()
        with patch.object(BaseSharedState, "__init__", return_value=None) as mock_super:
            _TestableSharedState(skill_context=mock_skill_context)
        mock_super.assert_called_once()


# ---------------------------------------------------------------------------
# SharedState.chatui_config property tests
# ---------------------------------------------------------------------------


class TestChatuiConfigProperty:
    """Tests for SharedState.chatui_config property (lines 79-83)."""

    def test_property_returns_config_after_ensure(self) -> None:
        """chatui_config must return the config after _ensure_chatui_store sets it."""
        state = _make_shared_state({})
        # Access via property triggers _ensure_chatui_store, which sets _chatui_config
        config = state.chatui_config
        assert isinstance(config, ChatuiConfig)

    def test_property_raises_when_config_is_none_after_ensure(self) -> None:
        """chatui_config must raise ValueError if _chatui_config is still None after _ensure."""
        state = _make_shared_state({})
        # Override _ensure_chatui_store so it does NOT set _chatui_config
        state._ensure_chatui_store = MagicMock()  # type: ignore[method-assign]
        with pytest.raises(ValueError, match="The chat UI config has not been set!"):
            _ = state.chatui_config


# ---------------------------------------------------------------------------
# SharedState._get_current_json_store tests (real file I/O, lines 87-100)
# ---------------------------------------------------------------------------


class TestGetCurrentJsonStore:
    """Tests for SharedState._get_current_json_store with real temp files."""

    def _make_state_with_store_path(self, store_path: Path) -> _TestableSharedState:
        """Create a _TestableSharedState with a real store_path (no mocked I/O).

        :param store_path: directory for the JSON store file.
        :return: configured _TestableSharedState instance.
        """
        state = object.__new__(_TestableSharedState)
        state._chatui_config = None

        params = MagicMock()
        params.store_path = store_path

        context = MagicMock()
        context.params = params
        state.context = context  # type: ignore[assignment]

        return state

    def test_file_not_exists_returns_empty_dict(self, tmp_path: Path) -> None:
        """When the store file does not exist, return {} and log an error."""
        state = self._make_state_with_store_path(tmp_path)
        result = state._get_current_json_store()
        assert result == {}
        state.context.logger.error.assert_called_once()  # type: ignore[attr-defined]

    def test_valid_json_file_returns_dict(self, tmp_path: Path) -> None:
        """When the store file has valid JSON, return its contents."""
        store_file = tmp_path / CHATUI_PARAM_STORE
        expected = {"trading_strategy": "risky", "max_bet_size": 42}
        store_file.write_text(json.dumps(expected))

        state = self._make_state_with_store_path(tmp_path)
        result = state._get_current_json_store()
        assert result == expected

    def test_invalid_json_returns_empty_dict(self, tmp_path: Path) -> None:
        """When the store file has invalid JSON, return {} and log an error."""
        store_file = tmp_path / CHATUI_PARAM_STORE
        store_file.write_text("not-valid-json{{{")

        state = self._make_state_with_store_path(tmp_path)
        result = state._get_current_json_store()
        assert result == {}
        state.context.logger.error.assert_called_once()  # type: ignore[attr-defined]

    def test_non_utf8_file_returns_empty_dict(self, tmp_path: Path) -> None:
        """A store that cannot be decoded resets like invalid JSON instead of raising."""
        (tmp_path / CHATUI_PARAM_STORE).write_bytes(b"\xff\xfe")

        state = self._make_state_with_store_path(tmp_path)
        result = state._get_current_json_store()
        assert result == {}
        state.context.logger.error.assert_called_once()  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# SharedState._set_json_store tests (real file I/O, lines 104-107)
# ---------------------------------------------------------------------------


class TestSetJsonStore:
    """Tests for SharedState._set_json_store with real temp files."""

    def test_write_and_read_back(self, tmp_path: Path) -> None:
        """_set_json_store must write valid JSON that can be read back."""
        state = object.__new__(_TestableSharedState)
        state._chatui_config = None  # type: ignore[attr-defined]

        params = MagicMock()
        params.store_path = tmp_path

        context = MagicMock()
        context.params = params
        state.context = context  # type: ignore[assignment]

        payload = {"trading_strategy": "balanced", "max_bet_size": 100}
        state._set_json_store(payload)

        store_file = tmp_path / CHATUI_PARAM_STORE
        assert store_file.exists()

        with open(store_file) as f:
            written = json.load(f)
        assert written == payload

    def test_failed_write_keeps_the_previous_store(self, tmp_path: Path) -> None:
        """A write that dies part-way leaves the previous store, user goal included."""
        state = object.__new__(_TestableSharedState)
        context = MagicMock()
        context.params.store_path = tmp_path
        state.context = context  # type: ignore[assignment]
        state._set_json_store({"activity_goal": 50})

        with (
            patch(
                "packages.valory.skills.agent_performance_summary_abci.models.json.dump",
                side_effect=OSError("disk full"),
            ),
            pytest.raises(OSError),
        ):
            state._set_json_store({"activity_goal": 8})

        assert json.loads((tmp_path / CHATUI_PARAM_STORE).read_text()) == {
            "activity_goal": 50
        }
        assert [p.name for p in tmp_path.iterdir()] == [CHATUI_PARAM_STORE]


# ---------------------------------------------------------------------------
# ChatuiParams.__init__ tests (lines 177-179)
# ---------------------------------------------------------------------------


class TestChatuiParamsInit:
    """Tests for ChatuiParams.__init__."""

    def test_init_sets_service_endpoint_and_genai_api_key(self) -> None:
        """Test that ChatuiParams init must extract service_endpoint and genai_api_key."""
        mock_skill_context = MagicMock()
        with patch.object(BaseParams, "__init__", return_value=None):
            params = ChatuiParams(
                skill_context=mock_skill_context,
                service_endpoint="https://example.com",
                genai_api_key="dummy",
            )
        assert params.service_endpoint == "https://example.com"
        assert params.genai_api_key == "dummy"

    def test_init_calls_super(self) -> None:
        """Test that ChatuiParams init must call BaseParams.__init__."""
        mock_skill_context = MagicMock()
        with patch.object(BaseParams, "__init__", return_value=None) as mock_super:
            ChatuiParams(
                skill_context=mock_skill_context,
                service_endpoint="https://example.com",
                genai_api_key="dummy",
            )
        mock_super.assert_called_once()

    def test_the_marketplace_api_url_is_left_to_mech_interact(self) -> None:
        """`MechParams` reads it, so the chat params neither require nor consume it."""
        kwargs = {
            "service_endpoint": "https://example.com",
            "genai_api_key": "dummy",
            "marketplace_api_url": "https://marketplace.example/api",
        }
        with patch.object(BaseParams, "__init__", return_value=None) as mock_super:
            params = ChatuiParams(skill_context=MagicMock(), **kwargs)
        assert not hasattr(params, "marketplace_api_url")
        assert mock_super.call_args.kwargs["marketplace_api_url"] == (
            "https://marketplace.example/api"
        )


# ---------------------------------------------------------------------------
# Branch coverage tests
# ---------------------------------------------------------------------------


class TestEnsureChatuiStoreBranches:
    """Tests for branch conditions in _ensure_chatui_store."""

    def test_valid_int_max_bet_size_skips_default(self) -> None:
        """When max_bet_size IS a valid int in store, don't overwrite with param default."""
        custom_max_bet = 5_000_000_000_000_000_000
        state = _make_shared_state({"max_bet_size": custom_max_bet})
        state._ensure_chatui_store()

        assert state._chatui_config is not None
        assert state._chatui_config.max_bet_size == custom_max_bet

    def test_valid_int_fixed_bet_size_skips_default(self) -> None:
        """When fixed_bet_size IS a valid int in store, don't overwrite with param default."""
        custom_fixed_bet = 50_000_000_000_000_000
        state = _make_shared_state({"fixed_bet_size": custom_fixed_bet})
        state._ensure_chatui_store()

        assert state._chatui_config is not None
        assert state._chatui_config.fixed_bet_size == custom_fixed_bet

    def test_initial_trading_strategy_matches_yaml_no_reset(self) -> None:
        """When initial_trading_strategy == YAML value, no reset should happen."""
        state = _make_shared_state(
            {
                "trading_strategy": "custom_strategy",
                "initial_trading_strategy": DEFAULT_TRADING_STRATEGY,
            }
        )
        state._ensure_chatui_store()

        assert state._chatui_config is not None
        # Because initial_trading_strategy matches YAML, it stays as-is
        assert state._chatui_config.initial_trading_strategy == DEFAULT_TRADING_STRATEGY
        # trading_strategy also stays as the store value since no reset is triggered
        assert state._chatui_config.trading_strategy == "custom_strategy"

    def test_non_int_max_bet_size_resets_to_default(self) -> None:
        """When max_bet_size is a non-int string, overwrite with param default."""
        state = _make_shared_state({"max_bet_size": "not_an_int"})
        state._ensure_chatui_store()

        assert state._chatui_config is not None
        assert state._chatui_config.max_bet_size == DEFAULT_MAX_BET_SIZE

    def test_non_int_fixed_bet_size_resets_to_default(self) -> None:
        """When fixed_bet_size is a non-int string, overwrite with param default."""
        state = _make_shared_state({"fixed_bet_size": "not_an_int"})
        state._ensure_chatui_store()

        assert state._chatui_config is not None
        assert state._chatui_config.fixed_bet_size == DEFAULT_MIN_BET_SIZE


class TestActivityGoalStore:
    """Tests for loading the user's activity goal from the store."""

    def test_store_without_key_uses_default(self) -> None:
        """An existing store from before the goal existed loads with no goal set."""
        state = _make_shared_state({"trading_strategy": DEFAULT_TRADING_STRATEGY})
        state._ensure_chatui_store()

        assert state._chatui_config is not None
        assert state._chatui_config.activity_goal is None
        persisted = state._set_json_store.call_args[0][0]  # type: ignore[attr-defined]
        assert persisted["activity_goal"] is None
        state.context.logger.warning.assert_not_called()  # type: ignore[attr-defined]

    @pytest.mark.parametrize("goal", [0, 20, 500])
    def test_store_with_valid_goal_keeps_it(self, goal: int) -> None:
        """A stored goal is loaded as it is."""
        state = _make_shared_state({"activity_goal": goal})
        state._ensure_chatui_store()

        assert state._chatui_config is not None
        assert state._chatui_config.activity_goal == goal

    @pytest.mark.parametrize("goal", [True, 2.5, -1, "8", [8]])
    def test_invalid_stored_goal_reverts_to_default(self, goal: Any) -> None:
        """An invalid stored goal is reset to "use the default"."""
        state = _make_shared_state({"activity_goal": goal})
        state._ensure_chatui_store()

        assert state._chatui_config is not None
        assert state._chatui_config.activity_goal is None
        state.context.logger.warning.assert_called_once()  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Withdrawal-fields migration & validation tests
# ---------------------------------------------------------------------------


class TestWithdrawalFieldsMigration:
    """Tests for loading the withdrawal fields from disk (§20)."""

    def test_legacy_store_without_withdrawal_keys_takes_defaults(self) -> None:
        """An older JSON store without the withdrawal keys must load with safe defaults."""
        state = _make_shared_state(
            {
                "trading_strategy": DEFAULT_TRADING_STRATEGY,
                "initial_trading_strategy": DEFAULT_TRADING_STRATEGY,
                "allowed_tools": ["tool-a"],
                "fixed_bet_size": DEFAULT_MIN_BET_SIZE,
                "max_bet_size": DEFAULT_MAX_BET_SIZE,
            }
        )
        state._ensure_chatui_store()

        assert state._chatui_config is not None
        assert state._chatui_config.withdrawal_mode is False
        assert state._chatui_config.withdrawal_state == WITHDRAWAL_STATE_IDLE
        assert state._chatui_config.withdrawal_fills == []
        assert state._chatui_config.withdrawal_errors == []

    def test_store_with_planned_fpmms_keeps_the_user_settings(self) -> None:
        """The markets an Omen sweep saved must not reset the user's settings."""
        settings = {
            "trading_strategy": "user-strategy",
            "initial_trading_strategy": DEFAULT_TRADING_STRATEGY,
            "allowed_tools": ["tool-a"],
            "fixed_bet_size": DEFAULT_MIN_BET_SIZE + 1,
            "max_bet_size": DEFAULT_MAX_BET_SIZE + 1,
        }
        state = _make_shared_state(
            {
                **settings,
                "withdrawal_mode": True,
                "withdrawal_state": WITHDRAWAL_STATE_COMPLETE,
                "planned_fpmms": ["0xfpmm"],
            }
        )
        with patch.object(BaseSharedState, "setup", return_value=None):
            state.setup()

        persisted: dict = state._set_json_store.call_args[0][0]  # type: ignore[attr-defined]
        assert {key: persisted[key] for key in settings} == settings
        assert persisted["planned_fpmms"] == ["0xfpmm"]
        assert persisted["withdrawal_mode"] is False

    @pytest.mark.parametrize("stored", [{}, {"planned_fpmms": []}])
    @pytest.mark.parametrize("withdrawal_mode", [False, True])
    def test_empty_planned_fpmms_is_not_saved(
        self, withdrawal_mode: bool, stored: Dict[str, Any]
    ) -> None:
        """No boot-time save may add a key that the previous release rejects."""
        state = _make_shared_state({**stored, "withdrawal_mode": withdrawal_mode})
        with patch.object(BaseSharedState, "setup", return_value=None):
            state.setup()

        saves = state._set_json_store.call_args_list  # type: ignore[attr-defined]
        assert len(saves) == (2 if withdrawal_mode else 1)
        assert all("planned_fpmms" not in save[0][0] for save in saves)
        assert state.chatui_config.planned_fpmms == []

    def test_first_persist_writes_withdrawal_keys(self) -> None:
        """After load with no withdrawal keys, the persisted JSON includes them."""
        state = _make_shared_state({})
        state._ensure_chatui_store()

        persisted: dict = state._set_json_store.call_args[0][0]  # type: ignore[attr-defined]
        assert persisted["withdrawal_mode"] is False
        assert persisted["withdrawal_state"] == WITHDRAWAL_STATE_IDLE
        assert persisted["withdrawal_fills"] == []
        assert persisted["withdrawal_errors"] == []

    def test_existing_withdrawal_state_preserved_when_valid(self) -> None:
        """A valid withdrawal_state on disk must be preserved (resume path)."""
        state = _make_shared_state(
            {
                "withdrawal_mode": True,
                "withdrawal_state": WITHDRAWAL_STATE_SELLING,
                "withdrawal_fills": [
                    {
                        "token_id": "0xabc",  # nosec B105
                        "shares_sold": 10.0,
                        "fill_price": 0.4,
                        "ts": 100,
                    }
                ],
                "withdrawal_errors": [],
            }
        )
        state._ensure_chatui_store()

        assert state._chatui_config is not None
        assert state._chatui_config.withdrawal_mode is True
        assert state._chatui_config.withdrawal_state == WITHDRAWAL_STATE_SELLING
        assert state._chatui_config.withdrawal_fills == [
            {
                "token_id": "0xabc",
                "shares_sold": 10.0,
                "fill_price": 0.4,
                "ts": 100,
            }  # nosec B105
        ]
        assert state._chatui_config.withdrawal_errors == []

    @pytest.mark.parametrize(
        "valid_state",
        [
            WITHDRAWAL_STATE_IDLE,
            WITHDRAWAL_STATE_ARMED,
            WITHDRAWAL_STATE_SELLING,
            WITHDRAWAL_STATE_COMPLETE,
            WITHDRAWAL_STATE_ERRORED,
        ],
    )
    def test_each_legal_state_is_preserved(self, valid_state: str) -> None:
        """Every legal withdrawal_state value must round-trip without being reset."""
        state = _make_shared_state(
            {"withdrawal_mode": True, "withdrawal_state": valid_state}
        )
        state._ensure_chatui_store()

        assert state._chatui_config is not None
        assert state._chatui_config.withdrawal_state == valid_state
        assert state._chatui_config.withdrawal_mode is True


class TestWithdrawalStateLoadValidation:
    """Tests for §20 load-time validation of withdrawal_state."""

    def test_invalid_state_resets_to_idle(self) -> None:
        """An invalid withdrawal_state on disk must be reset to 'idle'."""
        state = _make_shared_state(
            {"withdrawal_mode": True, "withdrawal_state": "garbage"}
        )
        state._ensure_chatui_store()

        assert state._chatui_config is not None
        assert state._chatui_config.withdrawal_state == WITHDRAWAL_STATE_IDLE

    def test_invalid_state_also_clears_withdrawal_mode(self) -> None:
        """An invalid state must also force withdrawal_mode=False to avoid (true, idle)."""
        state = _make_shared_state(
            {"withdrawal_mode": True, "withdrawal_state": "typo"}
        )
        state._ensure_chatui_store()

        assert state._chatui_config is not None
        assert state._chatui_config.withdrawal_mode is False

    def test_invalid_state_logs_warning(self) -> None:
        """A warning must be logged when an invalid state is reset."""
        state = _make_shared_state(
            {"withdrawal_mode": True, "withdrawal_state": "garbage"}
        )
        state._ensure_chatui_store()

        state.context.logger.warning.assert_called()  # type: ignore[attr-defined]
        # Sanity: at least one warning call mentions the invalid value or 'withdrawal'.
        warning_msgs = [
            str(call_args)
            for call_args in state.context.logger.warning.call_args_list  # type: ignore[attr-defined]
        ]
        assert any("withdrawal_state" in m or "withdrawal" in m for m in warning_msgs)

    def test_valid_state_does_not_log_warning(self) -> None:
        """A valid state must not trigger the invalid-value warning."""
        state = _make_shared_state(
            {
                "withdrawal_mode": True,
                "withdrawal_state": WITHDRAWAL_STATE_SELLING,
            }
        )
        state._ensure_chatui_store()

        warning_msgs = [
            str(call_args)
            for call_args in state.context.logger.warning.call_args_list  # type: ignore[attr-defined]
        ]
        assert not any("invalid withdrawal_state" in m for m in warning_msgs)


# ---------------------------------------------------------------------------
# Boot auto-clear tests (D19, §8)
# ---------------------------------------------------------------------------


class TestSetupBootAutoClear:
    """Tests for SharedState.setup() boot auto-clear behaviour (D19)."""

    @staticmethod
    def _initial_store(mode: bool, state_value: str) -> Dict[str, Any]:
        """Build a JSON store dict with the given withdrawal flag/state."""
        return {
            "trading_strategy": DEFAULT_TRADING_STRATEGY,
            "initial_trading_strategy": DEFAULT_TRADING_STRATEGY,
            "withdrawal_mode": mode,
            "withdrawal_state": state_value,
            "withdrawal_fills": [],
            "withdrawal_errors": [],
        }

    def test_complete_state_with_flag_clears_flag(self) -> None:
        """Boot with (true, complete) must reset flag to (false, idle)."""
        state = _make_shared_state(self._initial_store(True, WITHDRAWAL_STATE_COMPLETE))
        with patch.object(BaseSharedState, "setup", return_value=None):
            state.setup()

        assert state._chatui_config is not None
        assert state._chatui_config.withdrawal_mode is False
        assert state._chatui_config.withdrawal_state == WITHDRAWAL_STATE_IDLE

    def test_complete_state_with_flag_persists_cleared_state(self) -> None:
        """Boot auto-clear must write the new (false, idle) values to the store."""
        state = _make_shared_state(self._initial_store(True, WITHDRAWAL_STATE_COMPLETE))
        with patch.object(BaseSharedState, "setup", return_value=None):
            state.setup()

        # _set_json_store is called once by _ensure_chatui_store and again by
        # the auto-clear; the final call must reflect the cleared values.
        last_call: dict = state._set_json_store.call_args_list[-1][0][0]  # type: ignore[attr-defined]
        assert last_call["withdrawal_mode"] is False
        assert last_call["withdrawal_state"] == WITHDRAWAL_STATE_IDLE

    @pytest.mark.parametrize(
        "live_state",
        [
            WITHDRAWAL_STATE_ARMED,
            WITHDRAWAL_STATE_SELLING,
            WITHDRAWAL_STATE_ERRORED,
        ],
    )
    def test_non_idle_states_with_flag_clear_on_boot(self, live_state: str) -> None:
        """Boot with (true, armed/selling/errored) must reset to (false, idle).

        Restart is the one and only way out of withdrawal mode; whatever state
        the previous run left behind, boot returns the agent to trading mode.
        Fills/errors arrays are preserved so the FE can still surface the last
        sweep's results until the user re-arms via POST.

        :param live_state: the persisted ``withdrawal_state`` to load on boot.
        """
        fills = [
            {
                "token_id": "0xabc",  # nosec B105
                "shares_sold": 1.0,
                "fill_price": 0.5,
                "ts": 1,
            }
        ]
        errors = [
            {
                "token_id": "0xdef",  # nosec B105
                "shares_remaining": 2.0,
                "reason": "x",
                "ts": 1,
            }
        ]
        store = self._initial_store(True, live_state)
        store["withdrawal_fills"] = fills
        store["withdrawal_errors"] = errors
        state = _make_shared_state(store)
        with patch.object(BaseSharedState, "setup", return_value=None):
            state.setup()

        assert state._chatui_config is not None
        assert state._chatui_config.withdrawal_mode is False
        assert state._chatui_config.withdrawal_state == WITHDRAWAL_STATE_IDLE
        assert state._chatui_config.withdrawal_fills == fills
        assert state._chatui_config.withdrawal_errors == errors

    def test_idle_state_with_flag_off_is_noop(self) -> None:
        """Boot with (false, idle) must leave the flag and state untouched."""
        state = _make_shared_state(self._initial_store(False, WITHDRAWAL_STATE_IDLE))
        with patch.object(BaseSharedState, "setup", return_value=None):
            state.setup()

        assert state._chatui_config is not None
        assert state._chatui_config.withdrawal_mode is False
        assert state._chatui_config.withdrawal_state == WITHDRAWAL_STATE_IDLE

    def test_complete_state_without_flag_is_noop(self) -> None:
        """Boot with (false, complete) must NOT trip the auto-clear (defensive)."""
        # mode=False with state=complete is an inconsistent on-disk shape; the
        # auto-clear guard requires BOTH conditions, so it must not fire here.
        state = _make_shared_state(
            self._initial_store(False, WITHDRAWAL_STATE_COMPLETE)
        )
        with patch.object(BaseSharedState, "setup", return_value=None):
            state.setup()

        assert state._chatui_config is not None
        # state stays as it was — no spurious mutation when mode is already off.
        assert state._chatui_config.withdrawal_state == WITHDRAWAL_STATE_COMPLETE

    def test_setup_calls_super(self) -> None:
        """setup() must call BaseSharedState.setup() before running the auto-clear."""
        state = _make_shared_state(self._initial_store(True, WITHDRAWAL_STATE_COMPLETE))
        with patch.object(BaseSharedState, "setup", return_value=None) as mock_super:
            state.setup()
        mock_super.assert_called_once()

    @pytest.mark.parametrize(
        "live_state",
        [
            WITHDRAWAL_STATE_ARMED,
            WITHDRAWAL_STATE_SELLING,
            WITHDRAWAL_STATE_COMPLETE,
            WITHDRAWAL_STATE_ERRORED,
        ],
    )
    def test_boot_clear_logs_message_with_prior_state(self, live_state: str) -> None:
        """Boot auto-clear must log an INFO message naming the prior state.

        The state name in the log lets operators distinguish a clean exit
        (state=complete) from a crash mid-sweep (state=selling) when
        debugging from container logs.

        :param live_state: the persisted ``withdrawal_state`` to load on boot.
        """
        state = _make_shared_state(self._initial_store(True, live_state))
        with patch.object(BaseSharedState, "setup", return_value=None):
            state.setup()
        state.context.logger.info.assert_called()  # type: ignore[attr-defined]
        info_msgs = [
            str(call_args)
            for call_args in state.context.logger.info.call_args_list  # type: ignore[attr-defined]
        ]
        assert any("withdrawal" in m.lower() and live_state in m for m in info_msgs)


def _offer(address: str, rate: int = 10000) -> Offer:
    """An offer shown for the address."""
    return Offer(address, rate, "0x6406", "0.01 USDC")


def _offer_state() -> _TestableSharedState:
    """A fresh shared state, without the parent's set-up."""
    with patch.object(BaseSharedState, "__init__", return_value=None):
        return _TestableSharedState(skill_context=MagicMock())


class TestMechOffers:
    """The last offer shown per mech, in memory, bounded."""

    def test_an_offer_is_a_frozen_value(self) -> None:
        """Two offers with the same terms are the same offer; neither can be edited."""
        mech = "0x" + "ab" * 20
        assert _offer(mech) == _offer(mech)
        assert _offer(mech) != _offer(mech, 10001)
        with pytest.raises(FrozenInstanceError):
            _offer(mech).rate = 1  # type: ignore[misc]

    def test_a_fresh_state_holds_no_offer(self) -> None:
        """Nothing is carried over from an earlier run."""
        assert _offer_state().mech_offers == {}

    def test_a_newer_offer_replaces_the_one_for_its_address(self) -> None:
        """Only the last terms shown for a mech can be accepted."""
        state = _offer_state()
        mech = "0x" + "ab" * 20
        state.record_mech_offer(_offer(mech, 1))
        state.record_mech_offer(_offer(mech, 2))
        assert state.mech_offers == {mech: _offer(mech, 2)}

    def test_the_oldest_offer_is_dropped_past_the_bound(self) -> None:
        """Re-recording an address makes it the newest, so it outlives older ones."""
        state = _offer_state()
        mechs = [f"0x{index:040x}" for index in range(MAX_MECH_OFFERS + 1)]
        for mech in mechs[:MAX_MECH_OFFERS]:
            state.record_mech_offer(_offer(mech))
        state.record_mech_offer(_offer(mechs[0]))
        state.record_mech_offer(_offer(mechs[MAX_MECH_OFFERS]))
        assert len(state.mech_offers) == MAX_MECH_OFFERS
        assert mechs[1] not in state.mech_offers
        assert mechs[0] in state.mech_offers
        assert list(state.mech_offers)[-1] == mechs[MAX_MECH_OFFERS]

    @pytest.mark.parametrize("newer, kept", [(None, False), (2, True)])
    def test_dropping_an_offer_spares_a_newer_one(self, newer: Any, kept: bool) -> None:
        """An accept settled late must not drop terms shown after it started."""
        state = _offer_state()
        mech = "0x" + "ab" * 20
        state.record_mech_offer(_offer(mech, 1))
        if newer is not None:
            state.record_mech_offer(_offer(mech, newer))
        state.drop_mech_offer(_offer(mech, 1))
        assert (mech in state.mech_offers) is kept

    def test_an_offer_and_a_refusal_replace_each_other(self) -> None:
        """Only the last report about a mech decides what an accept is answered with."""
        state = _offer_state()
        mech = "0x" + "ab" * 20
        state.record_mech_offer(_offer(mech))
        state.record_mech_refusal(mech, "It cannot be approved.")
        assert state.mech_offers == {}
        assert state.mech_refusals == {mech: "It cannot be approved."}
        state.record_mech_offer(_offer(mech))
        assert state.mech_refusals == {}
        assert state.mech_offers == {mech: _offer(mech)}

    def test_the_oldest_refusal_is_dropped_past_the_bound(self) -> None:
        """Refusals are bounded like offers."""
        state = _offer_state()
        mechs = [f"0x{index:040x}" for index in range(MAX_MECH_OFFERS + 1)]
        for mech in mechs:
            state.record_mech_refusal(mech, "no")
        assert len(state.mech_refusals) == MAX_MECH_OFFERS
        assert mechs[0] not in state.mech_refusals

    def test_dropping_an_unknown_offer_does_nothing(self) -> None:
        """No offer, nothing to drop, and no error."""
        state = _offer_state()
        state.drop_mech_offer(_offer("0x" + "ab" * 20))
        assert state.mech_offers == {}


class TestApprovedMechsFile:
    """The approved mechs and their accepted rates live in their own file, apart from the chat config."""

    @staticmethod
    def _state(tmp_path: Path) -> _TestableSharedState:
        state = _make_shared_state({})
        state._approved_mech_rates = None  # type: ignore[attr-defined]
        state._approved_mech_payment_types = None  # type: ignore[attr-defined]
        state.context.params.store_path = tmp_path  # type: ignore[attr-defined]
        return state

    def test_missing_file_means_none_approved(self, tmp_path: Path) -> None:
        """A fresh agent has approved nothing."""
        state = self._state(tmp_path)
        assert state.approved_mechs == []
        assert state.approved_mech_rates == {}

    def test_approving_persists_the_address_and_rate(self, tmp_path: Path) -> None:
        """approve_mech writes approved_mechs.json, never the chat config file."""
        state = self._state(tmp_path)
        mech = "0x" + "ab" * 20
        state.approve_mech(mech.upper().replace("0X", "0x"), 10000)
        assert json.loads((tmp_path / APPROVED_MECHS_STORE).read_text()) == {
            mech: 10000
        }
        assert not (tmp_path / CHATUI_PARAM_STORE).exists()
        assert self._state(tmp_path).approved_mech_rates == {mech: 10000}
        assert self._state(tmp_path).approved_mechs == [mech]

    def test_approving_again_replaces_the_accepted_rate(self, tmp_path: Path) -> None:
        """A re-approval after a price raise records the new price."""
        state = self._state(tmp_path)
        mech = "0x" + "ab" * 20
        state.approve_mech(mech, 10000)
        state.approve_mech(mech, 12000)
        assert self._state(tmp_path).approved_mech_rates == {mech: 12000}

    def test_set_approved_mech_rates_replaces_the_whole_record(
        self, tmp_path: Path
    ) -> None:
        """Removal rewrites the file with what is left."""
        state = self._state(tmp_path)
        kept, gone = "0x" + "ab" * 20, "0x" + "cd" * 20
        state.set_approved_mech_rates({kept: 1, gone: 2})
        state.set_approved_mech_rates({kept: 1})
        assert self._state(tmp_path).approved_mech_rates == {kept: 1}

    def test_an_approval_keeps_its_payment_type_apart(self, tmp_path: Path) -> None:
        """The approvals file keeps its shape; the payment type has its own file."""
        state = self._state(tmp_path)
        mech = "0x" + "ab" * 20
        state.approve_mech(mech, 10000, "native")
        assert json.loads((tmp_path / APPROVED_MECHS_STORE).read_text()) == {
            mech: 10000
        }
        assert self._state(tmp_path).approved_mech_payment_types == {mech: "native"}

    def test_a_removed_approval_drops_its_payment_type(self, tmp_path: Path) -> None:
        """Payment types never outlive their approval."""
        state = self._state(tmp_path)
        kept, gone = "0x" + "ab" * 20, "0x" + "cd" * 20
        state.approve_mech(kept, 1, "native")
        state.approve_mech(gone, 2, "token_usdc")
        state.set_approved_mech_rates({kept: 1})
        assert self._state(tmp_path).approved_mech_payment_types == {kept: "native"}

    def test_an_approval_without_a_payment_type_has_none(self, tmp_path: Path) -> None:
        """Re-approving without one drops a stale payment type."""
        state = self._state(tmp_path)
        mech = "0x" + "ab" * 20
        state.approve_mech(mech, 1, "native")
        state.approve_mech(mech, 2)
        assert self._state(tmp_path).approved_mech_payment_types == {}

    @pytest.mark.parametrize(
        "content", ["not json", json.dumps(["native"]), json.dumps({"0xab": "native"})]
    )
    def test_an_unreadable_payment_types_file_means_none(
        self, tmp_path: Path, content: str
    ) -> None:
        """A corrupt file or a non-object reads as none; a malformed entry is skipped."""
        (tmp_path / APPROVED_MECH_PAYMENT_TYPES_STORE).write_text(content)
        assert self._state(tmp_path).approved_mech_payment_types == {}

    @pytest.mark.parametrize(
        "content",
        ["not json", json.dumps(["0x" + "ab" * 20]), json.dumps(3), b"\xff\xfe"],
    )
    def test_unreadable_or_list_file_means_none_approved(
        self, tmp_path: Path, content: Any
    ) -> None:
        """A corrupt file, or the pre-consent list shape, is logged and read as empty."""
        path = tmp_path / APPROVED_MECHS_STORE
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content)
        state = self._state(tmp_path)
        assert state.approved_mech_rates == {}
        state.context.logger.error.assert_called_once()  # type: ignore[attr-defined]

    def test_entries_without_an_address_and_a_rate_are_dropped(
        self, tmp_path: Path
    ) -> None:
        """Only 20-byte hex addresses with a non-negative integer rate survive a hand-edited file."""
        mech, other = "0x" + "cd" * 20, "0x" + "ef" * 20
        (tmp_path / APPROVED_MECHS_STORE).write_text(
            json.dumps(
                {
                    mech.upper().replace("0X", "0x"): 5,
                    "0x123": 1,
                    "bob.eth": 1,
                    other: "5",
                    "0x" + "aa" * 20: -1,
                    "0x" + "bb" * 20: True,
                }
            )
        )
        assert self._state(tmp_path).approved_mech_rates == {mech: 5}

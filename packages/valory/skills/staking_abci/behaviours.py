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

"""This module contains the behaviours for the staking skill."""

import json
from abc import ABC
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import (
    Any,
    Callable,
    Generator,
    List,
    Optional,
    Set,
    Tuple,
    Type,
    Union,
    cast,
)

from aea.configurations.data_types import PublicId
from aea.contracts.base import Contract

from packages.valory.contracts.gnosis_safe.contract import GnosisSafeContract
from packages.valory.contracts.mech_activity.contract import MechActivityContract
from packages.valory.contracts.service_staking_token.contract import (
    ServiceStakingTokenContract,
)
from packages.valory.contracts.staking_token.contract import StakingTokenContract
from packages.valory.protocols.contract_api import ContractApiMessage
from packages.valory.skills.abstract_round_abci.base import get_name
from packages.valory.skills.abstract_round_abci.behaviour_utils import (
    BaseBehaviour,
    TimeoutException,
)
from packages.valory.skills.abstract_round_abci.behaviours import AbstractRoundBehaviour
from packages.valory.skills.staking_abci.models import StakingParams
from packages.valory.skills.staking_abci.payloads import CallCheckpointPayload
from packages.valory.skills.staking_abci.rounds import (
    CallCheckpointRound,
    StakingAbciApp,
    StakingState,
    SynchronizedData,
)
from packages.valory.skills.transaction_settlement_abci.payload_tools import (
    hash_payload_to_hex,
)
from packages.valory.skills.transaction_settlement_abci.rounds import TX_HASH_LENGTH

WaitableConditionType = Generator[None, None, bool]


# Activity-checker ``VERSION()`` value that marks the decoupled-activity
# (``RequesterActivityCheckerV2``) staking regime. Exact match — a future
# version is deliberately treated as old until the agent learns to recognise it.
NEW_STAKING_CHECKER_VERSION = "0.2.0"

ETH_PRICE = 0
# setting the safe gas to 0 means that all available gas will be used
# which is what we want in most cases
# more info here: https://safe-docs.dev.gnosisdev.com/safe/docs/contracts_tx_execution/
SAFE_GAS = 0


NULL_ADDRESS = "0x0000000000000000000000000000000000000000"
CHECKPOINT_FILENAME = "checkpoint.txt"
READ_MODE = "r"
WRITE_MODE = "w"


def is_rebaseline_pending(
    next_ts: int, ts_checkpoint: int, liveness_period: int
) -> bool:
    """Whether the staking contract signals a pending rebaseline.

    StakingToken v0.4 makes ``getNextRewardCheckpointTimestamp()`` return
    ``block.timestamp`` while a rebaseline is pending, so it then differs from
    ``tsCheckpoint + livenessPeriod``. On older contracts the two are always equal.

    :param next_ts: the staking contract's next reward checkpoint timestamp.
    :param ts_checkpoint: the staking contract's last checkpoint timestamp.
    :param liveness_period: the staking contract's liveness period.
    :return: whether a rebaseline is pending.
    """
    return next_ts != ts_checkpoint + liveness_period


def is_checkpoint_due(
    next_ts: int, ts_checkpoint: int, liveness_period: int, synced_ts: int
) -> bool:
    """Whether a checkpoint is due: a rebaseline is pending or the next checkpoint is reached.

    :param next_ts: the staking contract's next reward checkpoint timestamp.
    :param ts_checkpoint: the staking contract's last checkpoint timestamp.
    :param liveness_period: the staking contract's liveness period.
    :param synced_ts: the timestamp synchronized across the agents.
    :return: whether a checkpoint is due.
    """
    return (
        is_rebaseline_pending(next_ts, ts_checkpoint, liveness_period)
        or next_ts <= synced_ts
    )


def should_send_checkpoint(
    due: bool, rebaseline_signal: bool, available_rewards: int
) -> bool:
    """Whether to send a due checkpoint, skipping it when it would change nothing.

    :param due: whether a checkpoint is due (see ``is_checkpoint_due``).
    :param rebaseline_signal: whether a rebaseline is pending (see ``is_rebaseline_pending``).
    :param available_rewards: the staking contract's available rewards.
    :return: whether to send the checkpoint transaction.
    """
    return due and (available_rewards > 0 or rebaseline_signal)


class StakingInteractBaseBehaviour(BaseBehaviour, ABC):
    """Base behaviour that contains methods to interact with the staking contract."""

    def __init__(self, **kwargs: Any) -> None:
        """Initialize the behaviour."""
        super().__init__(**kwargs)
        self._service_staking_state: StakingState = StakingState.UNSTAKED
        self._checkpoint_ts = 0
        self._available_rewards = 0
        self._agent_ids: str = "[]"
        # Per-instance scratch for the in-flight regime-detection reads only.
        # The *verdict* is cached on shared state (see ``_is_new_staking_regime``),
        # because the round behaviour is re-instantiated on every round entry.
        self._activity_checker_address: Optional[str] = None
        self._checker_version: Optional[str] = None

    @property
    def params(self) -> StakingParams:
        """Return the params."""
        return cast(StakingParams, self.context.params)

    @property
    def use_v2(self) -> bool:
        """Whether to use the v2 staking contract."""
        return self.params.mech_activity_checker_contract != NULL_ADDRESS

    @property
    def synced_timestamp(self) -> int:
        """Return the synchronized timestamp across the agents."""
        try:
            return int(self.round_sequence.last_round_transition_timestamp.timestamp())
        except ValueError as e:
            self.context.logger.warning(
                "No round transition has completed yet, e.g. after a Tendermint "
                f"period reset: {e}. Falling back to the local clock."
            )
            return int(datetime.now(timezone.utc).timestamp())

    @property
    def staking_contract_address(self) -> str:
        """Get the staking contract address."""
        return self.params.staking_contract_address

    @property
    def has_staking_contract(self) -> bool:
        """Whether a staking contract is configured; on ``no_staking`` it is the zero address."""
        return self.staking_contract_address != NULL_ADDRESS

    @property
    def mech_activity_checker_contract(self) -> str:
        """Get the staking contract address."""
        return self.params.mech_activity_checker_contract

    @property
    def service_staking_state(self) -> StakingState:
        """Get the service's staking state."""
        return self._service_staking_state

    @service_staking_state.setter
    def service_staking_state(self, state: Union[StakingState, int]) -> None:
        """Set the service's staking state."""
        if isinstance(state, int):
            state = StakingState(state)
        self._service_staking_state = state

    @property
    def next_checkpoint(self) -> int:
        """Get the next checkpoint."""
        return self._next_checkpoint

    @next_checkpoint.setter
    def next_checkpoint(self, next_checkpoint: int) -> None:
        """Set the next checkpoint."""
        self._next_checkpoint = next_checkpoint

    @property
    def ts_checkpoint(self) -> int:
        """Get the last checkpoint timestamp."""
        return self._checkpoint_ts

    @ts_checkpoint.setter
    def ts_checkpoint(self, checkpoint_ts: int) -> None:
        """Set the last checkpoint timestamp."""
        self._checkpoint_ts = checkpoint_ts

    @property
    def liveness_period(self) -> int:
        """Get the liveness period."""
        return self._liveness_period

    @liveness_period.setter
    def liveness_period(self, liveness_period: int) -> None:
        """Set the liveness period."""
        self._liveness_period = liveness_period

    @property
    def available_rewards(self) -> int:
        """Get the staking contract's available rewards."""
        return self._available_rewards

    @available_rewards.setter
    def available_rewards(self, available_rewards: int) -> None:
        """Set the staking contract's available rewards."""
        self._available_rewards = available_rewards

    @property
    def liveness_ratio(self) -> int:
        """Get the liveness ratio."""
        return self._liveness_ratio

    @liveness_ratio.setter
    def liveness_ratio(self, liveness_ratio: int) -> None:
        """Set the liveness period."""
        self._liveness_ratio = liveness_ratio

    @property
    def service_info(self) -> Tuple[Any, Any, Tuple[Any, Any]]:
        """Get the service info."""
        return self._service_info

    @service_info.setter
    def service_info(self, service_info: Tuple[Any, Any, Tuple[Any, Any]]) -> None:
        """Set the service info."""
        self._service_info = service_info

    @property
    def agent_ids(self) -> str:
        """Get the agent ids."""
        return self._agent_ids

    @agent_ids.setter
    def agent_ids(self, agent_ids: List[int]) -> None:
        """Set the agent ids."""
        self._agent_ids = json.dumps(agent_ids)

    @property
    def activity_checker_address(self) -> Optional[str]:
        """Get the activity checker address read from the staking contract."""
        return self._activity_checker_address

    @activity_checker_address.setter
    def activity_checker_address(self, activity_checker_address: Optional[str]) -> None:
        """Set the activity checker address."""
        self._activity_checker_address = activity_checker_address

    @property
    def checker_version(self) -> Optional[str]:
        """Get the activity checker ``VERSION`` (``None`` if the getter is absent)."""
        return self._checker_version

    @checker_version.setter
    def checker_version(self, checker_version: Optional[str]) -> None:
        """Set the activity checker version."""
        self._checker_version = checker_version

    def wait_for_condition_with_sleep(
        self,
        condition_gen: Callable[[], WaitableConditionType],
        timeout: Optional[float] = None,
    ) -> Generator[None, None, None]:
        """Wait for a condition to happen and sleep in-between checks.

        This is a modified version of the base `wait_for_condition` method which:
            1. accepts a generator that creates the condition instead of a callable
            2. sleeps in-between checks

        :param condition_gen: a generator of the condition to wait for
        :param timeout: the maximum amount of time to wait
        :yield: None
        """

        deadline = (
            datetime.now() + timedelta(0, timeout)
            if timeout is not None
            else datetime.max
        )

        while True:
            condition_satisfied = yield from condition_gen()
            if condition_satisfied:
                break
            if timeout is not None and datetime.now() > deadline:
                raise TimeoutException()
            msg = f"Retrying in {self.params.staking_interaction_sleep_time} seconds."
            self.context.logger.info(msg)
            yield from self.sleep(self.params.staking_interaction_sleep_time)

    def default_error(
        self, contract_id: str, contract_callable: str, response_msg: ContractApiMessage
    ) -> None:
        """Return a default contract interaction error message."""
        self.context.logger.error(
            f"Could not successfully interact with the {contract_id} contract "
            f"using {contract_callable!r}: {response_msg}"
        )

    def contract_interact(
        self,
        contract_address: str,
        contract_public_id: PublicId,
        contract_callable: str,
        data_key: str,
        placeholder: str,
        **kwargs: Any,
    ) -> WaitableConditionType:
        """Interact with a contract."""
        contract_id = str(contract_public_id)

        self.context.logger.info(
            f"Interacting with contract {contract_id} at address {contract_address}\n"
            f"Calling method {contract_callable} with parameters: {kwargs}"
        )

        response_msg = yield from self.get_contract_api_response(
            ContractApiMessage.Performative.GET_RAW_TRANSACTION,  # type: ignore
            contract_address,
            contract_id,
            contract_callable,
            chain_id=self.params.mech_chain_id,
            **kwargs,
        )
        if response_msg.performative != ContractApiMessage.Performative.RAW_TRANSACTION:
            self.default_error(contract_id, contract_callable, response_msg)
            return False

        data = response_msg.raw_transaction.body.get(data_key, None)
        if data is None:
            self.default_error(contract_id, contract_callable, response_msg)
            return False

        setattr(self, placeholder, data)
        return True

    def _staking_contract_interact(
        self,
        contract_callable: str,
        placeholder: str,
        data_key: str = "data",
        **kwargs: Any,
    ) -> WaitableConditionType:
        """Interact with the staking contract."""
        contract_public_id = cast(
            Contract,
            StakingTokenContract if self.use_v2 else ServiceStakingTokenContract,
        )
        status = yield from self.contract_interact(
            contract_address=self.staking_contract_address,
            contract_public_id=contract_public_id.contract_id,
            contract_callable=contract_callable,
            data_key=data_key,
            placeholder=placeholder,
            **kwargs,
        )
        return status

    def _mech_activity_checker_contract_interact(
        self,
        contract_callable: str,
        placeholder: str,
        data_key: str = "data",
        **kwargs: Any,
    ) -> WaitableConditionType:
        """Interact with the staking contract."""
        status = yield from self.contract_interact(
            contract_address=self.mech_activity_checker_contract,
            contract_public_id=MechActivityContract.contract_id,
            contract_callable=contract_callable,
            data_key=data_key,
            placeholder=placeholder,
            **kwargs,
        )
        return status

    def _check_service_staked(self) -> WaitableConditionType:
        """Check whether the service is staked."""
        if not self.has_staking_contract:
            self.context.logger.warning(
                "staking_contract_address is the zero address for service "
                f"{self.params.on_chain_service_id}. Assuming service status "
                "'UNSTAKED' (expected only on no_staking)."
            )
            return True

        service_id = self.params.on_chain_service_id
        if service_id is None:
            self.context.logger.warning(
                "Cannot perform any staking-related operations without a configured on-chain service id. "
                "Assuming service status 'UNSTAKED'."
            )
            return True

        status = yield from self._staking_contract_interact(
            contract_callable="get_service_staking_state",
            placeholder=get_name(CallCheckpointBehaviour.service_staking_state),
            service_id=service_id,
        )

        return status

    def _get_next_checkpoint(self) -> WaitableConditionType:
        """Get the timestamp in which the next checkpoint is reached."""
        status = yield from self._staking_contract_interact(
            contract_callable="get_next_checkpoint_ts",
            placeholder=get_name(CallCheckpointBehaviour.next_checkpoint),
        )
        return status

    def _get_ts_checkpoint(self) -> WaitableConditionType:
        """Get the timestamp in which the next checkpoint is reached."""
        status = yield from self._staking_contract_interact(
            contract_callable="ts_checkpoint",
            placeholder=get_name(CallCheckpointBehaviour.ts_checkpoint),
        )
        return status

    def _get_liveness_period(self) -> WaitableConditionType:
        """Get the liveness period."""
        status = yield from self._staking_contract_interact(
            contract_callable="get_liveness_period",
            placeholder=get_name(CallCheckpointBehaviour.liveness_period),
        )
        return status

    def _get_available_rewards(self) -> WaitableConditionType:
        """Get the staking contract's available rewards."""
        status = yield from self._staking_contract_interact(
            contract_callable="available_rewards",
            placeholder=get_name(CallCheckpointBehaviour.available_rewards),
        )
        return status

    def _get_liveness_ratio(self) -> WaitableConditionType:
        """Get the liveness ratio."""
        contract_interact = (
            self._mech_activity_checker_contract_interact
            if self.use_v2
            else self._staking_contract_interact
        )
        status = yield from contract_interact(
            contract_callable="liveness_ratio",
            placeholder=get_name(CallCheckpointBehaviour.liveness_ratio),
        )
        return status

    def ensure_service_id(self) -> bool:
        """Ensure that the service id is set."""
        service_id = self.params.on_chain_service_id
        if service_id is None:
            self.context.logger.warning(
                "Cannot perform any staking-related operations without a configured on-chain service id. "
                "Assuming service status 'UNSTAKED'."
            )
            return False
        return True

    def _get_service_info(self) -> WaitableConditionType:
        """Get the service info."""
        if not self.ensure_service_id():
            return True

        status = yield from self._staking_contract_interact(
            contract_callable="get_service_info",
            placeholder=get_name(CallCheckpointBehaviour.service_info),
            service_id=self.params.on_chain_service_id,
        )
        return status

    def _get_agent_ids(self) -> WaitableConditionType:
        """Get the service information to retrieve the agent ids."""
        if not self.has_staking_contract or not self.ensure_service_id():
            return True

        status = yield from self._staking_contract_interact(
            contract_callable="get_agent_ids",
            placeholder=get_name(CallCheckpointBehaviour.agent_ids),
        )
        return status

    def _read_optional_contract_value(
        self,
        contract_address: str,
        contract_public_id: PublicId,
        contract_callable: str,
        placeholder: str,
    ) -> WaitableConditionType:
        """Contract read that accepts a *resolved* ``None`` as a valid answer.

        Unlike ``contract_interact`` (which treats ``data is None`` as a failure
        and retries), this distinguishes:

        * a ``RAW_TRANSACTION`` response whose ``data`` may legitimately be
          ``None`` — the wrapper degraded a genuine missing function — which is
          recorded and reported as success; from
        * any other (error) performative, i.e. a transient RPC/connection
          failure, which returns ``False`` so the caller retries instead of
          silently classifying the contract as "old".

        :param contract_address: the contract to call.
        :param contract_public_id: the contract public id.
        :param contract_callable: the contract method to call.
        :param placeholder: the attribute to store the read value on.
        :return: whether the read resolved (regardless of a ``None`` value).
        :yield: the contract-api request step.
        """
        contract_id = str(contract_public_id)
        response_msg = yield from self.get_contract_api_response(
            ContractApiMessage.Performative.GET_RAW_TRANSACTION,  # type: ignore
            contract_address,
            contract_id,
            contract_callable,
            chain_id=self.params.mech_chain_id,
        )
        if response_msg.performative != ContractApiMessage.Performative.RAW_TRANSACTION:
            self.default_error(contract_id, contract_callable, response_msg)
            return False

        setattr(self, placeholder, response_msg.raw_transaction.body.get("data", None))
        return True

    def _get_activity_checker(self) -> WaitableConditionType:
        """Read the staking contract's activity checker address (on-chain).

        Uses the ``mech_activity`` contract package purely for the
        ``activityChecker()`` selector — the call targets the *staking* contract
        address. (The ``staking_token`` package is third-party / not committed in
        this repo, so the read is routed through the tracked ``mech_activity``
        package instead.)

        :return: whether the read resolved.
        :yield: the contract-api request step.
        """
        status = yield from self._read_optional_contract_value(
            contract_address=self.staking_contract_address,
            contract_public_id=MechActivityContract.contract_id,
            contract_callable="get_activity_checker",
            placeholder=get_name(StakingInteractBaseBehaviour.activity_checker_address),
        )
        return status

    def _get_checker_version(self, checker: str) -> WaitableConditionType:
        """Read the activity checker's ``VERSION`` (``None`` ⇒ absent / old)."""
        status = yield from self._read_optional_contract_value(
            contract_address=checker,
            contract_public_id=MechActivityContract.contract_id,
            contract_callable="version",
            placeholder=get_name(StakingInteractBaseBehaviour.checker_version),
        )
        return status

    def _is_new_staking_regime(self) -> Generator[None, None, bool]:
        """Whether staked on a new (decoupled-activity / V2) staking contract.

        Detected via the activity checker's ``VERSION()`` getter:
        ``VERSION() == "0.2.0"`` ⇒ new regime; absent / unexpected value /
        no activity checker ⇒ old (fail-safe). A *transient* RPC error is never
        classified as old — the underlying reads retry instead.

        The verdict is cached on shared state (``context.state``), NOT on the
        behaviour instance: the round behaviour is re-instantiated on every
        round entry, so a ``self.*`` cache would never survive a period. The
        staking contract cannot change without a Pearl restart, so one
        process-lifetime cache on the shared model is correct and cheap. The
        field lives on ``decision_maker_abci.models.SharedState`` — the only
        ``SharedState`` in the composed agent's single live ``context.state``
        instance (see that skill's models for the rationale).

        :return: ``True`` if on a new-regime staking contract, else ``False``.
        :yield: contract-read steps.
        """
        cached = self.context.state.staking_regime_is_new
        if cached is not None:
            return cached

        # 1. activity-checker address, read on-chain (not from a Pearl param)
        yield from self.wait_for_condition_with_sleep(self._get_activity_checker)
        checker = self.activity_checker_address

        if not checker or checker == NULL_ADDRESS:
            # No activity checker on the staking contract ⇒ old-style contract.
            is_new = False
        else:
            # 2. VERSION() on the checker; ``None`` ⇒ genuinely absent ⇒ old.
            #    Transient RPC errors propagate as an error performative and are
            #    retried by ``wait_for_condition_with_sleep`` (never reach here).
            yield from self.wait_for_condition_with_sleep(
                lambda: self._get_checker_version(checker)
            )
            is_new = self.checker_version == NEW_STAKING_CHECKER_VERSION

        self.context.state.staking_regime_is_new = is_new
        self.context.logger.info(
            f"Staking regime: {'NEW' if is_new else 'OLD'} "
            f"(checker={checker}, VERSION={self.checker_version})"
        )
        return is_new


class CallCheckpointBehaviour(
    StakingInteractBaseBehaviour
):  # pylint-disable too-many-ancestors
    """Behaviour that calls the checkpoint contract function if the service is staked and if it is necessary."""

    matching_round = CallCheckpointRound

    def __init__(self, **kwargs: Any) -> None:
        """Initialize the behaviour."""
        super().__init__(**kwargs)
        self._service_staking_state: StakingState = StakingState.UNSTAKED
        self._next_checkpoint: int = 0
        self._checkpoint_data: bytes = b""
        self._safe_tx_hash: str = ""
        self._checkpoint_filepath: Path = self.params.store_path / CHECKPOINT_FILENAME

    @property
    def params(self) -> StakingParams:
        """Return the params."""
        return cast(StakingParams, self.context.params)

    @property
    def synchronized_data(self) -> SynchronizedData:
        """Return the synchronized data."""
        return SynchronizedData(super().synchronized_data.db)

    @property
    def is_first_period(self) -> bool:
        """Return whether it is the first period of the service."""
        return self.synchronized_data.period_count == 0

    @property
    def new_checkpoint_detected(self) -> bool:
        """Whether a new checkpoint has been detected."""
        previous_checkpoint = self.synchronized_data.previous_checkpoint
        return bool(previous_checkpoint) and previous_checkpoint != self.ts_checkpoint

    @property
    def checkpoint_data(self) -> bytes:
        """Get the checkpoint data."""
        return self._checkpoint_data

    @checkpoint_data.setter
    def checkpoint_data(self, data: bytes) -> None:
        """Set the request data."""
        self._checkpoint_data = data

    @property
    def safe_tx_hash(self) -> str:
        """Get the safe_tx_hash."""
        return self._safe_tx_hash

    @safe_tx_hash.setter
    def safe_tx_hash(self, safe_hash: str) -> None:
        """Set the safe_tx_hash."""
        length = len(safe_hash)
        if length != TX_HASH_LENGTH:
            raise ValueError(
                f"Incorrect length {length} != {TX_HASH_LENGTH} detected "
                f"when trying to assign a safe transaction hash: {safe_hash}"
            )
        self._safe_tx_hash = safe_hash[2:]

    def read_stored_timestamp(self) -> Optional[int]:
        """Read the timestamp from the agent's data dir."""
        try:
            with open(self._checkpoint_filepath, READ_MODE) as checkpoint_file:
                try:
                    return int(checkpoint_file.readline())
                except (ValueError, TypeError, StopIteration):
                    err = f"Stored checkpoint timestamp could not be parsed from {self._checkpoint_filepath!r}!"
        except FileNotFoundError:
            err = f"Error opening file {self._checkpoint_filepath!r} in {READ_MODE!r} mode! File not found!"
        except PermissionError:
            err = f"Error opening file {self._checkpoint_filepath!r} in {READ_MODE!r} mode! Permission denied!"
        except OSError:
            err = f"Error opening file {self._checkpoint_filepath!r} in {READ_MODE!r} mode! OS error!"

        self.context.logger.error(err)
        return None

    def store_timestamp(self) -> int:
        """Store the timestamp to the agent's data dir."""
        if self.ts_checkpoint == 0:
            self.context.logger.warning("No checkpoint timestamp to store!")
            return 0

        try:
            with open(self._checkpoint_filepath, WRITE_MODE) as checkpoint_file:
                try:
                    return checkpoint_file.write(str(self.ts_checkpoint))
                except (IOError, OSError):
                    err = f"Error writing to file {self._checkpoint_filepath!r}!"
        except (FileNotFoundError, PermissionError, OSError):
            err = f"Error opening file {self._checkpoint_filepath!r} in {WRITE_MODE!r} mode!"

        self.context.logger.error(err)
        return 0

    def _build_checkpoint_tx(self) -> WaitableConditionType:
        """Get the request tx data encoded."""
        result = yield from self._staking_contract_interact(
            contract_callable="build_checkpoint_tx",
            placeholder=get_name(CallCheckpointBehaviour.checkpoint_data),
        )

        return result

    def _get_safe_tx_hash(self) -> WaitableConditionType:
        """Prepares and returns the safe tx hash."""
        status = yield from self.contract_interact(
            contract_address=self.synchronized_data.safe_contract_address,
            contract_public_id=GnosisSafeContract.contract_id,
            contract_callable="get_raw_safe_transaction_hash",
            data_key="tx_hash",
            placeholder=get_name(CallCheckpointBehaviour.safe_tx_hash),
            to_address=self.params.staking_contract_address,
            value=ETH_PRICE,
            data=self.checkpoint_data,
        )
        return status

    def _prepare_safe_tx(self) -> Generator[None, None, str]:
        """Prepare the safe transaction for calling the checkpoint and return the hex for the tx settlement skill."""
        yield from self.wait_for_condition_with_sleep(self._build_checkpoint_tx)
        yield from self.wait_for_condition_with_sleep(self._get_safe_tx_hash)
        return hash_payload_to_hex(
            self.safe_tx_hash,
            ETH_PRICE,
            SAFE_GAS,
            self.params.staking_contract_address,
            self.checkpoint_data,
        )

    def _should_call_checkpoint(self) -> Generator[None, None, bool]:
        """Whether the checkpoint is due and would change the contract's state."""
        yield from self.wait_for_condition_with_sleep(self._get_ts_checkpoint)
        yield from self.wait_for_condition_with_sleep(self._get_liveness_period)
        yield from self.wait_for_condition_with_sleep(self._get_next_checkpoint)
        rebaseline_signal = is_rebaseline_pending(
            self.next_checkpoint, self.ts_checkpoint, self.liveness_period
        )
        if rebaseline_signal:
            # tsCheckpoint was read before next_checkpoint, so a checkpoint by
            # another party in between looks like a rebaseline. Re-read it.
            yield from self.wait_for_condition_with_sleep(self._get_ts_checkpoint)
            rebaseline_signal = is_rebaseline_pending(
                self.next_checkpoint, self.ts_checkpoint, self.liveness_period
            )

        due = is_checkpoint_due(
            self.next_checkpoint,
            self.ts_checkpoint,
            self.liveness_period,
            self.synced_timestamp,
        )
        # availableRewards only matters when the checkpoint is due by time
        # alone, so it is read only then; otherwise 0 does not change the rule.
        available_rewards = 0
        if due and not rebaseline_signal:
            yield from self.wait_for_condition_with_sleep(self._get_available_rewards)
            available_rewards = self.available_rewards

        should_send = should_send_checkpoint(due, rebaseline_signal, available_rewards)
        if due and not should_send:
            self.context.logger.info(
                "Skipping the checkpoint: the staking contract has no available "
                "rewards and no rebaseline is pending."
            )
        return should_send

    def check_new_epoch(self) -> Generator[None, None, bool]:
        """Check if a new epoch has been reached."""
        if not self.has_staking_contract:
            return False

        yield from self.wait_for_condition_with_sleep(self._get_ts_checkpoint)
        stored_timestamp_invalidated = False

        # if it is the first period of the service,
        #     1. check if the stored timestamp is the same as the current checkpoint
        #     2. if not, update the corresponding flag
        # That way, we protect from the case in which the user stops their service
        # before the next checkpoint is reached and restarts it afterward.
        if self.is_first_period:
            stored_timestamp = self.read_stored_timestamp()
            stored_timestamp_invalidated = stored_timestamp != self.ts_checkpoint

        is_checkpoint_reached = (
            stored_timestamp_invalidated or self.new_checkpoint_detected
        )
        if is_checkpoint_reached:
            self.context.logger.info("An epoch change has been detected.")
            status = self.store_timestamp()
            if status:
                self.context.logger.info(
                    "Successfully updated the stored checkpoint timestamp."
                )

        return is_checkpoint_reached

    def async_act(self) -> Generator:
        """Do the action."""
        with self.context.benchmark_tool.measure(self.behaviour_id).local():
            yield from self.wait_for_condition_with_sleep(self._check_service_staked)
            yield from self.wait_for_condition_with_sleep(self._get_agent_ids)

            checkpoint_tx_hex = None
            if self.service_staking_state == StakingState.STAKED:
                should_call_checkpoint = yield from self._should_call_checkpoint()
                if should_call_checkpoint:
                    checkpoint_tx_hex = yield from self._prepare_safe_tx()

            if self.service_staking_state == StakingState.EVICTED:
                self.context.logger.critical("Service has been evicted!")

            tx_submitter = self.matching_round.auto_round_id()
            is_checkpoint_reached = yield from self.check_new_epoch()
            payload = CallCheckpointPayload(
                self.context.agent_address,
                tx_submitter,
                checkpoint_tx_hex,
                self.service_staking_state.value,
                self.ts_checkpoint,
                is_checkpoint_reached,
                self.agent_ids,
                self.params.on_chain_service_id,
            )

        with self.context.benchmark_tool.measure(self.behaviour_id).consensus():
            yield from self.send_a2a_transaction(payload)
            yield from self.wait_until_round_end()
            self.set_done()


class StakingRoundBehaviour(AbstractRoundBehaviour):
    """This behaviour manages the consensus stages for the staking behaviour."""

    initial_behaviour_cls = CallCheckpointBehaviour
    abci_app_cls = StakingAbciApp
    behaviours: Set[Type[BaseBehaviour]] = {CallCheckpointBehaviour}  # type: ignore

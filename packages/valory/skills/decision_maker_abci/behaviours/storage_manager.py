# -*- coding: utf-8 -*-
# ------------------------------------------------------------------------------
#
#   Copyright 2024-2026 Valory AG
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

"""This module contains a behaviour for managing the storage of the agent."""

import csv
import json
from abc import ABC
from datetime import datetime
from io import StringIO
from typing import Any, Dict, Generator, List, Optional, Set, Tuple

from packages.valory.contracts.agent_registry.contract import AgentRegistryContract
from packages.valory.protocols.contract_api import ContractApiMessage
from packages.valory.skills.abstract_round_abci.base import get_name
from packages.valory.skills.chatui_abci.tool_keys import (
    VALORY_LABEL,
    split_tool_key,
    tool_key,
    tool_names,
)
from packages.valory.skills.decision_maker_abci.behaviours.base import (
    CID_PREFIX,
    DecisionMakerBaseBehaviour,
    WaitableConditionType,
    ZERO_ADDRESS,
)
from packages.valory.skills.decision_maker_abci.models import AgentToolsSpecs
from packages.valory.skills.decision_maker_abci.policy import (
    AccuracyInfo,
    EGreedyPolicy,
)
from packages.valory.skills.decision_maker_abci.utils.tool_suitability import (
    is_prediction_tool,
)
from packages.valory.skills.mech_interact_abci.utils import loads_bounded

POLICY_STORE = "policy_store_multi_bet_failure_adjusting.json"
AVAILABLE_TOOLS_STORE = "available_tools_store.json"
UTILIZED_TOOLS_STORE = "utilized_tools.json"
GET = "GET"
OK_CODE = 200
NO_METADATA_HASH = "0" * 64
# The global accuracy files express accuracy in percent.
GLOBAL_ACCURACY_SCALE = 100


class StorageManagerBehaviour(DecisionMakerBaseBehaviour, ABC):
    """Manages the storage of the policy and the tools."""

    def __init__(self, **kwargs: Any) -> None:
        """Initialize Behaviour."""
        super().__init__(**kwargs)
        self._mech_id: int = 0
        self._mech_hash: str = ""
        self._utilized_tools: Dict[str, str] = {}
        self._mech_tools: Set[str] = set()
        self._remote_accuracy_information: StringIO = StringIO()
        # Tool-suitability classifier cache, populated per boot by
        # `_fetch_mech_manifests`; keyed by policy key, so a manifest only
        # describes the tools of the identities whose mechs publish it.
        self._tool_metadata: Dict[str, Dict[str, Any]] = {}
        self._pending_cid: Optional[str] = None
        self._pending_identities: Set[str] = set()

    @property
    def mech_tools(self) -> Set[str]:
        """Get the policy keys of the available (identity, tool) pairs, see `tool_key`."""
        if not self._mech_tools:
            raise ValueError("The mech's tools have not been set.")
        return self._mech_tools

    @mech_tools.setter
    def mech_tools(self, mech_tools: Set[str]) -> None:
        """Set the mech agent's tools."""
        self._mech_tools = mech_tools

    @property
    def remote_accuracy_information(self) -> StringIO:
        """Get the accuracy information."""
        return self._remote_accuracy_information

    @remote_accuracy_information.setter
    def remote_accuracy_information(self, accuracy_information: StringIO) -> None:
        """Set the accuracy information."""
        self._remote_accuracy_information = accuracy_information

    @property
    def mech_id(self) -> int:
        """Get the mech's id."""
        return self._mech_id

    @mech_id.setter
    def mech_id(self, mech_id: int) -> None:
        """Set the mech's id."""
        self._mech_id = mech_id

    @property
    def mech_hash(self) -> str:
        """Get the hash of the mech agent."""
        return self._mech_hash

    @mech_hash.setter
    def mech_hash(self, mech_hash: str) -> None:
        """Set the hash of the mech agent."""
        self._mech_hash = mech_hash

    @property
    def utilized_tools(self) -> Dict[str, str]:
        """Get the utilized tools."""
        return self._utilized_tools

    @utilized_tools.setter
    def utilized_tools(self, utilized_tools: Dict[str, str]) -> None:
        """Get the utilized tools."""
        self._utilized_tools = utilized_tools

    @property
    def mech_tools_api(self) -> AgentToolsSpecs:
        """Get the mech agent api specs."""
        return self.context.agent_tools

    @property
    def v1_mech_address(self) -> str:
        """Get the address of the single mech the V1 flows request from."""
        if self.params.use_mech_marketplace:
            return self.params.mech_marketplace_config.priority_mech_address or ""
        return self.params.mech_contract_address

    def setup(self) -> None:
        """Set the behaviour up."""
        try:
            self.utilized_tools = self.synchronized_data.utilized_tools
        except Exception:
            self.utilized_tools = self._try_recover_utilized_tools()
        else:
            if self.utilized_tools is None:
                self.utilized_tools = self._try_recover_utilized_tools()

    def set_mech_agent_specs(self) -> None:
        """Set the mech's agent specs."""
        ipfs_link = (
            self.mech_hash
            if self.synchronized_data.is_marketplace_v2
            else self.params.ipfs_address + CID_PREFIX + self.mech_hash
        )

        # The url needs to be dynamically generated as it depends on the ipfs hash
        self.mech_tools_api.__dict__["_frozen"] = False
        self.mech_tools_api.url = ipfs_link
        self.mech_tools_api.__dict__["_frozen"] = True

    def _get_tools_from_benchmark_file(self) -> None:
        """Get the tools from the benchmark dataset."""
        dataset_filepath = (
            self.params.store_path / self.benchmarking_mode.dataset_filename
        )
        with open(dataset_filepath) as read_dataset:
            row = read_dataset.readline()
            if not row:
                # if no headers are in the file, then we finished the benchmarking
                self.context.logger.error("No headers in dataset file.")
                return

        # parse tools from headers
        headers = row.split(self.benchmarking_mode.sep)
        p_yes_part = self.benchmarking_mode.p_yes_field_part
        self.mech_tools = {
            header.replace(p_yes_part, "") for header in headers if p_yes_part in header
        }

    def _get_mech_id(self) -> WaitableConditionType:
        """Get the mech's id."""
        result = yield from self._mech_contract_interact(
            contract_callable="get_mech_id",
            data_key="id",
            placeholder=get_name(StorageManagerBehaviour.mech_id),
        )

        return result

    def _get_mech_hash(self) -> WaitableConditionType:
        """Get the mech's hash."""
        result = yield from self.contract_interact(
            performative=ContractApiMessage.Performative.GET_RAW_TRANSACTION,  # type: ignore
            contract_address=self.params.agent_registry_address,
            contract_public_id=AgentRegistryContract.contract_id,
            contract_callable="get_hash",
            data_key="hash",
            placeholder=get_name(StorageManagerBehaviour.mech_hash),
            agent_id=self.mech_id,
        )
        return result

    def _check_hash(self) -> None:
        """Check the validity of the obtained mech hash."""
        if self.mech_hash.endswith(NO_METADATA_HASH):
            self.context.logger.error(
                f"No metadata hash was found for the mech with address {self.params.mech_contract_address} "
                f"and id {self.mech_id}!"
            )

    def _get_mech_tools(self) -> WaitableConditionType:
        """Get the mech agent's tools from IPFS."""
        self._check_hash()
        self.set_mech_agent_specs()
        specs = self.mech_tools_api.get_spec()
        res_raw = yield from self.get_http_response(**specs)
        res = self.mech_tools_api.process_response(res_raw)

        if self.mech_tools_api.is_retries_exceeded():
            error = "Retries were exceeded while trying to get the mech agent's data."
            self.context.logger.error(error)
            self.mech_tools_api.reset_retries()
            return True

        if res is None:
            url = self.mech_tools_api.url
            msg = f"Could not get the mech agent's tools from {url}."
            self.context.logger.error(msg)
            self.mech_tools_api.increment_retries()
            return False

        self.context.logger.info(f"Retrieved the mech agent's tools: {res}.")
        res = {str(tool).lower() for tool in res}
        identity = self._identity(self.v1_mech_address)

        if len(res) == 0:
            self.context.logger.error("The mech agent's manifest is empty!")
            return False
        # V1-only operator allowlist intersection. The V2 marketplace path
        # branches early in `_get_tools` and never reaches this method; V2
        # sets `mech_tools` from `synchronized_data.mech_tools` and applies
        # the suitability classifier downstream in
        # `tool_selection._fetch_mech_manifests`. The `is_marketplace_v2`
        # guard below mirrors that upstream branch as belt-and-suspenders
        # so a future refactor of `_get_tools` can't accidentally route V2
        # through here and apply this V1-shaped allowlist.
        if (
            self.params.mech_marketplace_v1_suitable_tools
            and not self.synchronized_data.is_marketplace_v2
        ):
            res &= self.params.mech_marketplace_v1_suitable_tools
            if not res:
                self.context.logger.error(
                    "V1 operator allowlist "
                    "`mech_marketplace_v1_suitable_tools` produced an empty "
                    "intersection with the on-chain tool set; check the "
                    "allowlist against the mech's actual tool list. Returning "
                    "False so the retry loop handles the misconfiguration."
                )
                return False
        self.mech_tools = {tool_key(identity, tool) for tool in res}
        self.mech_tools_api.reset_retries()
        return True

    def _identity(self, address: str) -> str:
        """Get the identity a mech's results are recorded under, see `tool_keys`."""
        address = address.lower()
        return VALORY_LABEL if address in self.params.valid_mechs else address

    def _mech_identities(self, tool: Optional[str] = None) -> Dict[str, str]:
        """Map the discovered mechs (only those serving `tool`, if given) to identities."""
        return {
            mech.address.lower(): self._identity(mech.address)
            for mech in self.synchronized_data.mechs_info
            if tool is None or tool in mech.relevant_tools
        }

    def _mechs_by_key(self) -> Dict[str, List[str]]:
        """Map each key of the discovered mechs to their lowercase addresses."""
        mechs: Dict[str, List[str]] = {}
        identities = self._mech_identities()
        for mech in self.synchronized_data.mechs_info:
            address = mech.address.lower()
            for tool in mech.relevant_tools:
                mechs.setdefault(tool_key(identities[address], tool), []).append(
                    address
                )
        return mechs

    @property
    def _v1_mech_lookup_unanswerable(self) -> bool:
        """Whether `_get_tools` would take its V1 lookup against the zero address, which never answers."""
        return (
            not self.benchmarking_mode.enabled
            and not self.synchronized_data.is_marketplace_v2
            and self.params.mech_contract_address == ZERO_ADDRESS
        )

    def _get_tools(
        self,
    ) -> Generator[None, None, None]:
        """Get the Mech's tools."""
        if self.benchmarking_mode.enabled:
            self._get_tools_from_benchmark_file()
            return

        if self.synchronized_data.is_marketplace_v2:
            self.mech_tools = set(self._mechs_by_key())
            return

        for step in (
            self._get_mech_id,
            self._get_mech_hash,
            self._get_mech_tools,
        ):
            yield from self.wait_for_condition_with_sleep(step)

    def _fetch_mech_manifests(self) -> Generator[None, None, None]:
        """Populate `self._tool_metadata` from each unique mech manifest."""
        self._tool_metadata = {}
        if not self.synchronized_data.is_marketplace_v2:
            return
        if self.benchmarking_mode.enabled:
            return

        identities_by_cid: Dict[str, Set[str]] = {}
        for mech in self.synchronized_data.mechs_info:
            metadata_str = (
                mech.service.metadata_str if mech.service is not None else None
            )
            if metadata_str is not None:
                identities_by_cid.setdefault(metadata_str, set()).add(
                    self._identity(mech.address)
                )

        seen_cids = set(identities_by_cid)
        for metadata_str, identities in identities_by_cid.items():
            self._pending_cid = metadata_str
            self._pending_identities = identities
            yield from self.wait_for_condition_with_sleep(self._fetch_one_manifest)

        self._pending_cid = None
        self._pending_identities = set()

        if seen_cids and not self._tool_metadata:
            self.context.logger.warning(
                "Tool-suitability classifier has no metadata for any of "
                f"{len(seen_cids)} mech manifest CIDs; the suitability filter "
                "will be skipped and the round will proceed against the raw "
                "mech_tools set."
            )
        elif seen_cids:
            self.context.logger.info(
                f"Tool-suitability classifier fetched {len(seen_cids)} unique "
                f"mech manifest CID(s); {len(self._tool_metadata)} tool entries "
                "available for classification."
            )

    def _fetch_one_manifest(self) -> WaitableConditionType:
        """Fetch the manifest for `self._pending_cid`, with bounded retries."""
        metadata_str = self._pending_cid
        if metadata_str is None:
            return True

        self.mech_tools_api.__dict__["_frozen"] = False
        try:
            self.mech_tools_api.url = (
                self.params.ipfs_address + CID_PREFIX + metadata_str
            )
        finally:
            # Restore the freeze even if `url` setting raises, so the shared
            # `mech_tools_api` on `self.context` stays consistent for the rest
            # of the round.
            self.mech_tools_api.__dict__["_frozen"] = True

        specs = self.mech_tools_api.get_spec()
        res_raw = yield from self.get_http_response(**specs)
        extracted = self._extract_tool_metadata(res_raw)

        if extracted:
            for identity in self._pending_identities:
                for tool, metadata in extracted.items():
                    self._tool_metadata[tool_key(identity, tool)] = metadata
            self.mech_tools_api.reset_retries()
            return True

        # `AgentToolsSpecs` extends `ApiSpecs` directly and does NOT define
        # `is_permanent_error` (only `MechToolsSpecs` does, on the mech-interact
        # side). Inline a minimal status-code classifier: 2xx is permanent
        # because we already failed `process_response`/extract on a 2xx body
        # (malformed content, not a flake); 4xx is a gateway rejection. 5xx
        # falls through to the transient retry path.
        status = getattr(res_raw, "status_code", None)
        is_permanent = status is not None and (
            200 <= status < 300 or 400 <= status < 500
        )
        if is_permanent:
            self.context.logger.warning(
                f"Tool-suitability classifier could not extract metadata "
                f"for CID {metadata_str!r} "
                f"(status={status}, permanent error); this mech manifest "
                "will not contribute to the suitability filter."
            )
            self.mech_tools_api.reset_retries()
            return True

        self.mech_tools_api.increment_retries()
        if self.mech_tools_api.is_retries_exceeded():
            self.context.logger.warning(
                f"Tool-suitability classifier could not extract metadata "
                f"for CID {metadata_str!r} "
                f"(status={getattr(res_raw, 'status_code', '?')}); "
                "retries exhausted, this mech manifest will not contribute "
                "to the suitability filter."
            )
            self.mech_tools_api.reset_retries()
            return True

        return False

    @staticmethod
    def _extract_tool_metadata(res_raw: Any) -> Dict[str, Dict[str, Any]]:
        """Pull `toolMetadata` from the IPFS body, keyed by lowercased name."""
        try:
            body = loads_bounded(res_raw.body.decode())
        except (
            AttributeError,
            TypeError,
            UnicodeDecodeError,
            ValueError,
            RecursionError,
        ):
            return {}
        raw = body.get("toolMetadata") if isinstance(body, dict) else None
        if not isinstance(raw, dict):
            return {}
        return {
            str(name).lower(): meta
            for name, meta in raw.items()
            if isinstance(meta, dict)
        }

    def _try_recover_policy(self) -> Optional[EGreedyPolicy]:
        """Try to recover the policy from the policy store."""
        try:
            policy_path = self.params.store_path / POLICY_STORE
            with open(policy_path, "r") as f:
                policy_raw = f.read()
                policy = EGreedyPolicy.deserialize(policy_raw)
                # overwrite the configurable parameters
                policy.eps = self.params.epsilon
                policy.consecutive_failures_threshold = self.params.policy_threshold
                policy.quarantine_duration = self.params.tool_quarantine_duration
                return policy
        except Exception as e:
            self.context.logger.warning(f"Could not recover the policy: {e}.")
            return None

    def _get_init_policy(self) -> EGreedyPolicy:
        """Get the initial policy."""
        # try to read the policy from the policy store, and if we cannot recover the policy, we create a new one
        return self._try_recover_policy() or EGreedyPolicy(
            self.params.epsilon,
            self.params.policy_threshold,
            self.params.tool_quarantine_duration,
        )

    def _fetch_accuracy_info(self) -> Generator[None, None, bool]:
        """Fetch the latest accuracy information available."""
        # get the CSV file from IPFS
        self.context.logger.info("Reading accuracy information from IPFS...")
        accuracy_link = self.params.ipfs_address + self.params.tools_accuracy_hash
        response = yield from self.get_http_response(method=GET, url=accuracy_link)
        if response.status_code != OK_CODE:
            self.context.logger.error(
                f"Could not retrieve data from the url {accuracy_link}. "
                f"Received status code {response.status_code}."
            )
            return False

        self.context.logger.info("Parsing accuracy information of the tools...")
        try:
            self.remote_accuracy_information = StringIO(response.body.decode())
        except (ValueError, TypeError) as e:
            self.context.logger.error(
                f"Could not parse response from ipfs server, "
                f"the following error was encountered {type(e).__name__}: {e}"
            )
            return False

        return True

    @staticmethod
    def _rekey_legacy(store: Dict[str, Any]) -> List[str]:
        """Move a store's bare tool keys under `VALORY_LABEL`, returning them; existing entries win."""
        moved = []
        for key in list(store):
            if split_tool_key(key)[0] is None:
                store.setdefault(tool_key(VALORY_LABEL, key), store.pop(key))
                moved.append(key)
        return moved

    def _migrate_legacy_keys(self) -> None:
        """Move records keyed by tool name alone under `VALORY_LABEL`, which served them.

        Percent accuracy (above 1) becomes a fraction. Idempotent; skipped in
        benchmarking, where keys are bare by design.
        """
        if self.benchmarking_mode.enabled:
            return

        policy = self.policy
        moved = self._rekey_legacy(policy.accuracy_store)
        self._rekey_legacy(policy.consecutive_failures)
        legacy_refs = {
            ref: tool_key(VALORY_LABEL, key)
            for ref, key in self.utilized_tools.items()
            if split_tool_key(key)[0] is None
        }
        self.utilized_tools.update(legacy_refs)
        if not moved:
            return
        for key in moved:
            record = policy.accuracy_store[tool_key(VALORY_LABEL, key)]
            if record.accuracy > 1:
                record.accuracy /= GLOBAL_ACCURACY_SCALE
        policy.update_weighted_accuracy()
        self.context.logger.info(
            f"Moved the accuracy records of {sorted(moved)} under {VALORY_LABEL!r}."
        )

    def _prune_accuracy_store_to_current_tools(self) -> None:
        """Drop the records of tools no longer offered that have no requests or pending bets."""
        accuracy_store = self.policy.accuracy_store
        dropped = [
            key
            for key, record in accuracy_store.items()
            if key not in self.mech_tools
            and record.requests == 0
            and record.pending == 0
        ]
        for key in dropped:
            del accuracy_store[key]
        if dropped:
            self.context.logger.info(
                f"Dropped the records of tools no longer offered: {sorted(dropped)}."
            )

    def _global_info_date_to_unix(self, tool_transaction_date: str) -> Optional[int]:
        """Convert the global information date to unix."""
        datetime_format = self.acc_info_fields.datetime_format
        try:
            tool_transaction_datetime = datetime.strptime(
                tool_transaction_date, datetime_format
            )
        except (ValueError, TypeError):
            self.context.logger.warning(
                f"Could not parse the global info date {tool_transaction_date!r} using format {datetime_format!r}!"
            )
            return None

        return int(tool_transaction_datetime.timestamp())

    def _parse_global_info_row(
        self,
        row: Dict[str, str],
        max_transaction_date: int,
        tool_to_global_info: Dict[str, Dict[str, str]],
    ) -> int:
        """Parse a row of the global information.

        The global information was measured on Valory's mechs.

        :param row: the row to parse.
        :param max_transaction_date: the latest transaction date so far.
        :param tool_to_global_info: the rows kept so far, by policy key.
        :return: the latest transaction date, including this row.
        """
        key = tool_key(VALORY_LABEL, row[self.acc_info_fields.tool])
        if key not in self.mech_tools:
            # skip irrelevant tools
            return max_transaction_date

        # store the global information
        tool_to_global_info[key] = row

        # find the latest transaction date
        tool_transaction_date = row[self.acc_info_fields.max]
        tool_transaction_unix = self._global_info_date_to_unix(tool_transaction_date)
        if (
            tool_transaction_unix is not None
            and tool_transaction_unix > max_transaction_date
        ):
            return tool_transaction_unix

        return max_transaction_date

    def _parse_global_info(self) -> Tuple[int, Dict[str, Dict[str, str]]]:
        """Parse the global information of the tools."""
        fields = self.acc_info_fields
        reader: csv.DictReader = csv.DictReader(
            self.remote_accuracy_information, delimiter=fields.sep
        )

        max_transaction_date = 0
        tool_to_global_info: Dict[str, Dict[str, str]] = {}
        columns = reader.fieldnames or []
        expected = (fields.tool, fields.requests, fields.accuracy, fields.max)
        missing = [column for column in expected if column not in columns]
        if missing:
            self.context.logger.error(
                f"The tools accuracy file has no {missing} column(s) (it has "
                f"{columns}); it is not used and the local records are kept."
            )
            return max_transaction_date, tool_to_global_info

        for row in reader:
            max_transaction_date = self._parse_global_info_row(
                row, max_transaction_date, tool_to_global_info
            )

        return max_transaction_date, tool_to_global_info

    def _should_use_global_info(self, global_update_timestamp: int) -> bool:
        """Whether we should use the global information of the tools."""
        local_update_timestamp = self.policy.updated_ts
        local_update_offset = self.params.policy_store_update_offset
        return global_update_timestamp > local_update_timestamp - local_update_offset

    def _overwrite_local_info(
        self, tool_to_global_info: Dict[str, Dict[str, str]]
    ) -> None:
        """Overwrite the local information with the global information."""
        self.context.logger.info(
            "The local policy store will be overwritten with global information."
        )

        accuracy_store = self.policy.accuracy_store
        for tool, row in tool_to_global_info.items():
            try:
                requests = int(row[self.acc_info_fields.requests])
                accuracy = float(row[self.acc_info_fields.accuracy])
            except (TypeError, ValueError):
                self.context.logger.warning(
                    f"Skipping the tools accuracy row of {tool!r}: {row}."
                )
                continue
            accuracy_store[tool] = AccuracyInfo(
                requests,
                # naturally, no global information is available for pending.
                # set it using the local policy if this information exists
                accuracy_store.get(tool, AccuracyInfo()).pending,
                accuracy / GLOBAL_ACCURACY_SCALE,
            )
            self.policy.updated_ts = int(datetime.now().timestamp())

    def _update_accuracy_store(
        self,
        global_update_timestamp: int,
        tool_to_global_info: Dict[str, Dict[str, str]],
    ) -> None:
        """
        Update the accuracy store using the latest accuracy information.

        The current method should only be called at the first period.

        :param global_update_timestamp: the timestamp of the latest global information update
        :param tool_to_global_info: the global information of the tools, by policy key
        """
        if tool_to_global_info and self._should_use_global_info(
            global_update_timestamp
        ):
            self._overwrite_local_info(tool_to_global_info)

        # update the accuracy store by adding tools for which we do not have any global information yet
        for tool in self.mech_tools:
            self.policy.accuracy_store.setdefault(tool, AccuracyInfo())

    def _warn_if_valory_records_unused(self) -> None:
        """Warn when Valory records exist but no offered tool is Valory's, so they go unused."""
        offered = {split_tool_key(key)[0] for key in self.mech_tools}
        stored = {split_tool_key(key)[0] for key in self.policy.accuracy_store}
        if VALORY_LABEL in stored and VALORY_LABEL not in offered:
            self.context.logger.warning(
                f"No offered mech is in `valid_mechs`, so the {VALORY_LABEL!r} accuracy "
                "records and the global seed are not used."
            )

    def _update_policy_tools(self) -> None:
        """Update the policy's tools and their accuracy with the latest information available if `with_global_info`."""
        self.context.logger.info("Updating information of the policy...")
        self._prune_accuracy_store_to_current_tools()
        global_info = self._parse_global_info()
        self._update_accuracy_store(*global_info)
        self.policy.update_weighted_accuracy()
        self._warn_if_valory_records_unused()

    def _set_policy(self) -> Generator:
        """Set the E Greedy Policy."""
        if self.is_first_period or not self.synchronized_data.is_policy_set:
            self.context.logger.debug("Setting initial policy")
            self._policy = self._get_init_policy()
        else:
            self.context.logger.debug(
                "Reading policy information from synchronized data"
            )
            self._policy = self.synchronized_data.policy
        self._migrate_legacy_keys()

        yield from self.wait_for_condition_with_sleep(
            self._fetch_accuracy_info, sleep_time_override=self.params.sleep_time
        )

        if self.is_first_period:
            self._update_policy_tools()
        self._add_offered_tools()

    def _add_offered_tools(self) -> None:
        """Start an empty record for each offered key without one, so it is selectable."""
        accuracy_store = self.policy.accuracy_store
        added = sorted(key for key in self.mech_tools if key not in accuracy_store)
        if not added:
            return
        for key in added:
            accuracy_store[key] = AccuracyInfo()
        self.policy.update_weighted_accuracy()
        self.context.logger.info(f"Started records for newly offered tools: {added}.")

    def _try_recover_utilized_tools(self) -> Dict[str, str]:
        """Try to recover the utilized tools from the tools store."""
        tools_path = self.params.store_path / UTILIZED_TOOLS_STORE
        try:
            with open(tools_path, "r") as tools_file:
                return json.load(tools_file)
        except FileNotFoundError:
            msg = "No file with pending rewards for the policy were found in the local storage."
            self.context.logger.info(msg)
        except Exception as exc:
            msg = f"Could not recover the pending rewards for the policy: {exc}."
            self.context.logger.warning(msg)
        return {}

    def _try_recover_mech_tools(self) -> Optional[List[str]]:
        """Try to recover the available tools from the tools store."""
        try:
            tools_path = self.params.store_path / AVAILABLE_TOOLS_STORE
            with open(tools_path, "r") as f:
                tools = json.load(f)
                return tools
        except Exception as e:
            self.context.logger.warning(f"Could not recover the tools: {e}.")
            return None

    def _maybe_publish_suitable_tools(self) -> Generator[None, None, None]:
        """Publish the suitability-filtered tool set for the ChatUI, once per boot.

        Runs from ``_setup_policy_and_tools``, so under stop-trading -- when
        ``ToolSelectionRound`` never executes -- the redeem path still populates
        ``shared_state.available_prediction_tools`` and the ChatUI shows the
        post-classifier universe instead of the raw ``available_mech_tools``.

        Gated on ``is None`` so ``ToolSelectionRound``'s richer per-round publish
        (with its mech/tool-pin narrowing) wins whenever the agent is actually
        trading; this only fills the stop-trading gap. The ``is None`` gate is
        what makes it re-run once per boot: ``available_prediction_tools`` is
        in-memory shared state, so it is ``None`` again after any restart. (On a
        Tendermint-reset restart ``is_policy_set`` also resets, routing the
        redeem behaviour through ``super()``, or through the Polymarket redeem's
        no-policy branch when trading is disabled, which also calls this on V2;
        on a db-replay restart it does not, which is why the redeem overrides
        also call this from their ``is_policy_set`` short-circuit branch.)

        V2-only (the classifier needs the mech manifest) and skipped in
        benchmarking mode. It now sits on the redeem path, so a persistent IPFS
        outage costs up to ``retries`` x ``rpc_sleep_time`` per manifest CID
        before the redeem behaviour can proceed -- tune ``retries`` if that boot
        stall matters. On a manifest fetch failure or an all-unsuitable verdict
        it leaves the field unpublished (both cases logged), so the ChatUI
        degrades to the raw set rather than hiding every tool.
        ``available_mech_tools`` is never narrowed here, so the e-greedy policy
        keeps learning across all tools.

        :yield: None
        """
        if self.shared_state.available_prediction_tools is not None:
            return
        if not self.synchronized_data.is_marketplace_v2:
            return
        if self.benchmarking_mode.enabled:
            return
        # The redeem short-circuit can call this with an empty tool set; guard
        # before the fetch so the `self.mech_tools` property below never raises.
        if not self._mech_tools:
            return

        yield from self._fetch_mech_manifests()
        if not self._tool_metadata:
            return

        names = tool_names(self.mech_tools)
        suitable = tool_names(
            key
            for key in self.mech_tools
            if is_prediction_tool(self._tool_metadata.get(key))
        )
        if not suitable:
            self.context.logger.warning(
                f"Tool-suitability classifier marked all {len(names)} "
                "tool(s) as unsuitable during setup; the ChatUI will fall back "
                "to the raw mech_tools set."
            )
            return

        self.context.logger.info(
            f"Published {len(suitable)} suitable prediction tool(s) for the "
            "ChatUI from the setup path (e.g. while trading is paused)."
        )
        self.shared_state.available_prediction_tools = frozenset(suitable)

    def _setup_policy_and_tools(self) -> Generator[None, None, bool]:
        """Set up the policy and tools."""
        yield from self._get_tools()
        if not self._mech_tools:
            return False

        yield from self._set_policy()
        yield from self._maybe_publish_suitable_tools()
        return True

    def _store_policy(self) -> None:
        """Store the policy"""
        policy_path = self.params.store_path / POLICY_STORE
        with open(policy_path, "w") as f:
            f.write(self.policy.serialize())

    def _store_available_mech_tools(self) -> None:
        """Store the policy"""
        policy_path = self.params.store_path / AVAILABLE_TOOLS_STORE
        with open(policy_path, "w") as f:
            json.dump(list(self.mech_tools), f)

    def _store_utilized_tools(self) -> None:
        """Store the utilized tools."""
        tools_path = self.params.store_path / UTILIZED_TOOLS_STORE
        with open(tools_path, "w") as f:
            json.dump(self.utilized_tools, f)

    def _store_all(self) -> None:
        """Store the policy, the available tools and the utilized tools."""
        self._store_policy()
        self._store_available_mech_tools()
        self._store_utilized_tools()

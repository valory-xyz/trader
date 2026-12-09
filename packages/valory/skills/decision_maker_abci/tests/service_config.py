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

"""Helpers for tests that read the repo's agent and service configs."""

import json
import re
from pathlib import Path
from typing import Any, Dict, Optional


# An env-var param with a ``dict:<json>`` payload: ``${dict:{...}}`` (agent
# default) or ``${VAR:dict:{...}}`` (service override).
_DICT_RE = re.compile(r"dict:(\{.*\})\}\s*$")


def repo_root() -> Path:
    """Return the repo root, i.e. the directory holding ``packages/packages.json``.

    :return: the repo root.
    """
    for parent in Path(__file__).resolve().parents:
        if (parent / "packages" / "packages.json").is_file():
            return parent
    raise RuntimeError("Could not locate packages/packages.json above this test.")


def parse_env_dict(value: str) -> Optional[Dict[str, Any]]:
    """Return the default mapping of a ``dict``-typed env-var param, else None.

    :param value: the param's raw ``${...}`` string.
    :return: the JSON-decoded default, or None if ``value`` has no dict payload.
    """
    match = _DICT_RE.search(value)
    return None if match is None else json.loads(match.group(1))

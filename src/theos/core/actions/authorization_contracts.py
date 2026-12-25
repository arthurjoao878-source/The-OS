"""Preliminary, authority-free action proposal contract.

This module does not verify grants, approve actions, or dispatch execution.
The only authority-producing system in the future architecture is Phoenix.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from uuid import UUID

from theos.core.actions.contracts import ActionRequest

PROPOSAL_CONTRACT_VERSION = 1
MAX_PROPOSAL_PAYLOAD_BYTES = 16 * 1024
MAX_PROPOSAL_CONTAINER_ITEMS = 64
MAX_PROPOSAL_DEPTH = 6
_ACTION_NAME = re.compile(r"[a-z][a-z0-9_]{0,119}\Z")


def _require_json_value(value: object, *, depth: int) -> None:
    """Fail closed instead of silently coercing unsupported action arguments."""
    if depth > MAX_PROPOSAL_DEPTH:
        raise ValueError("proposal arguments exceed nesting limit")
    if value is None or type(value) in (str, int, bool):
        return
    if type(value) is float:
        # json.dumps(allow_nan=False) rejects NaN and infinities.
        return
    if type(value) is list:
        if len(value) > MAX_PROPOSAL_CONTAINER_ITEMS:
            raise ValueError("proposal array exceeds item limit")
        for item in value:
            _require_json_value(item, depth=depth + 1)
        return
    if type(value) is dict:
        if len(value) > MAX_PROPOSAL_CONTAINER_ITEMS:
            raise ValueError("proposal object exceeds item limit")
        for key, item in value.items():
            if type(key) is not str:
                raise ValueError("proposal object keys must be strings")
            _require_json_value(item, depth=depth + 1)
        return
    raise ValueError("proposal contains unsupported argument type")


@dataclass(frozen=True, slots=True)
class ExecutionProposal:
    """Immutable identification of an untrusted request, never an authorization."""

    request_id: UUID
    action: str
    bound_payload_sha256: str
    payload_bytes: int
    version: int = PROPOSAL_CONTRACT_VERSION

    def __post_init__(self) -> None:
        if type(self.request_id) is not UUID:
            raise TypeError("request_id must be UUID")
        if not _ACTION_NAME.fullmatch(self.action):
            raise ValueError("invalid proposal action")
        if (
            type(self.bound_payload_sha256) is not str
            or len(self.bound_payload_sha256) != 64
            or any(c not in "0123456789abcdef" for c in self.bound_payload_sha256)
        ):
            raise ValueError("invalid proposal digest")
        if type(self.payload_bytes) is not int or not (
            1 <= self.payload_bytes <= MAX_PROPOSAL_PAYLOAD_BYTES
        ):
            raise ValueError("invalid proposal payload length")
        if self.version != PROPOSAL_CONTRACT_VERSION:
            raise ValueError("unsupported proposal contract version")


def build_execution_proposal(request: ActionRequest) -> ExecutionProposal:
    """Create a deterministic fingerprint; never persist or authorize the payload."""
    if not isinstance(request, ActionRequest):
        raise TypeError("request must be ActionRequest")
    if not _ACTION_NAME.fullmatch(request.action):
        raise ValueError("invalid action name")
    _require_json_value(request.arguments, depth=0)
    try:
        canonical = json.dumps(
            [PROPOSAL_CONTRACT_VERSION, str(request.request_id), request.action,
             request.arguments],
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeError) as exc:
        raise ValueError("proposal arguments are not canonical JSON") from exc
    if not 1 <= len(canonical) <= MAX_PROPOSAL_PAYLOAD_BYTES:
        raise ValueError("proposal payload exceeds byte limit")
    return ExecutionProposal(
        request_id=request.request_id,
        action=request.action,
        bound_payload_sha256=hashlib.sha256(canonical).hexdigest(),
        payload_bytes=len(canonical),
    )

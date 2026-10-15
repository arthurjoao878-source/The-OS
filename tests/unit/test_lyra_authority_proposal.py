"""Contract-only tests: a LYRA proposal never conveys authorization."""

from dataclasses import FrozenInstanceError
from uuid import UUID

import pytest

from theos.core.actions.authorization_contracts import (
    ExecutionProposal,
    build_execution_proposal,
)
from theos.core.actions.contracts import ActionRequest

_ID = UUID("12345678-1234-5678-1234-567812345678")


def _request(**arguments: object) -> ActionRequest:
    return ActionRequest(
        action="inspect_path", arguments=arguments, request_id=_ID
    )


def test_proposal_stably_fingerprints_equivalent_argument_order() -> None:
    first = _request(a="one", b={"y": 2, "x": [1, True]})
    second = _request(b={"x": [1, True], "y": 2}, a="one")
    assert build_execution_proposal(first) == build_execution_proposal(second)


@pytest.mark.parametrize(
    "candidate",
    [
        ActionRequest(action="open_path", arguments={"a": "one"}, request_id=_ID),
        ActionRequest(action="inspect_path", arguments={"a": "two"}, request_id=_ID),
        ActionRequest(
            action="inspect_path",
            arguments={"a": "one"},
            request_id=UUID("12345678-1234-5678-1234-567812345679"),
        ),
    ],
)
def test_proposal_fingerprint_changes_with_bound_identity(candidate: ActionRequest) -> None:
    assert (
        build_execution_proposal(candidate).bound_payload_sha256
        != build_execution_proposal(_request(a="one")).bound_payload_sha256
    )


def test_proposal_has_no_grant_or_raw_arguments_and_is_immutable() -> None:
    proposed = build_execution_proposal(_request(secret="not exposed"))
    assert proposed.request_id == _ID
    assert proposed.action == "inspect_path"
    assert not hasattr(proposed, "arguments")
    assert not hasattr(proposed, "authorization")
    assert not hasattr(proposed, "__dict__")
    with pytest.raises(FrozenInstanceError):
        proposed.action = "other"  # type: ignore[misc]


def test_rejects_invalid_request_type() -> None:
    with pytest.raises(TypeError, match="ActionRequest"):
        build_execution_proposal(object())  # type: ignore[arg-type]


@pytest.mark.parametrize("name", ["", "RunCMD", "a;whoami", "x" * 121])
def test_rejects_untrusted_action_names(name: str) -> None:
    with pytest.raises(ValueError, match="action"):
        build_execution_proposal(ActionRequest(action=name, request_id=_ID))


def test_rejects_argument_type_that_json_would_coerce() -> None:
    req = _request()
    req.arguments[1] = "must not be stringified"
    with pytest.raises(ValueError, match="keys"):
        build_execution_proposal(req)


@pytest.mark.parametrize("unsupported", [{1, 2}, b"bytes", object()])
def test_rejects_non_json_argument_values(unsupported: object) -> None:
    with pytest.raises(ValueError, match="unsupported"):
        build_execution_proposal(_request(value=unsupported))


def test_rejects_nonfinite_float_instead_of_hashing_it() -> None:
    with pytest.raises(ValueError, match="canonical JSON"):
        build_execution_proposal(_request(value=float("nan")))


def test_rejects_excessive_payload_and_excessive_nesting() -> None:
    with pytest.raises(ValueError, match="byte limit"):
        build_execution_proposal(_request(value="x" * 16400))
    with pytest.raises(ValueError, match="nesting limit"):
        build_execution_proposal(_request(value=[[[[[[[1]]]]]]]))


def test_rejects_large_array_and_non_encodable_unicode() -> None:
    with pytest.raises(ValueError, match="item limit"):
        build_execution_proposal(_request(value=list(range(65))))
    with pytest.raises(ValueError, match="canonical JSON"):
        build_execution_proposal(_request(value="\ud800"))


def test_proposal_version_and_digest_are_structurally_checked() -> None:
    proposal = build_execution_proposal(_request())
    with pytest.raises(ValueError, match="digest"):
        ExecutionProposal(
            request_id=proposal.request_id,
            action=proposal.action,
            bound_payload_sha256="bad",
            payload_bytes=proposal.payload_bytes,
        )
    with pytest.raises(ValueError, match="version"):
        ExecutionProposal(
            request_id=proposal.request_id,
            action=proposal.action,
            bound_payload_sha256=proposal.bound_payload_sha256,
            payload_bytes=proposal.payload_bytes,
            version=42,
        )

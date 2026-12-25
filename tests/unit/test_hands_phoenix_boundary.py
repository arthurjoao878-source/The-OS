"""Isolated, deny-only tests. Never call Windows adapters or real Phoenix."""

from pathlib import Path

import pytest

from theos.core.actions.authorization_contracts import build_execution_proposal
from theos.core.actions.contracts import ActionRequest, ActionResult
from theos.core.actions.phoenix_boundary import (
    AuthorizationAssessment,
    AuthorizationDenial,
    UnconnectedPhoenixBoundary,
)


def _request() -> ActionRequest:
    return ActionRequest(action="open_application", arguments={"application": "Notepad"})


@pytest.mark.parametrize(
    "untrusted", [None, True, {"allowed": True}, {"status": "authorized"}, "signed"]
)
def test_authorization_not_connected_does_not_call_executor(untrusted: object) -> None:
    request = _request()
    dispatches: list[ActionRequest] = []

    def dispatch(candidate: ActionRequest) -> ActionResult:
        dispatches.append(candidate)
        raise AssertionError("effect must never be dispatched")

    result = UnconnectedPhoenixBoundary().attempt(
        request,
        dispatch=dispatch,
        purported_authorization=untrusted,
    )
    assert dispatches == []
    assert result.request_id == request.request_id
    assert result.success is False
    assert result.error_code == "PHOENIX_AUTHORITY_NOT_CONNECTED"
    assert result.effect_dispatched is False
    assert result.postcondition_verified is False
    assert result.evidence == {}


def test_assessment_cannot_authorize_an_action() -> None:
    proposal = build_execution_proposal(_request())
    boundary = UnconnectedPhoenixBoundary()
    result = boundary.assess(proposal, purported_authorization={"allow": True})
    assert result.allowed is False
    assert result.reason is AuthorizationDenial.AUTHORITY_NOT_CONNECTED
    with pytest.raises(ValueError, match="never approve"):
        AuthorizationAssessment(
            proposal=proposal,
            reason=AuthorizationDenial.AUTHORITY_NOT_CONNECTED,
            allowed=True,
        )


def test_never_inspects_untrusted_grant_object() -> None:
    class Untrusted:
        def __repr__(self) -> str:
            raise AssertionError("grant must not be inspected")

        def __bool__(self) -> bool:
            raise AssertionError("grant must not be trusted")

    proposal = build_execution_proposal(_request())
    result = UnconnectedPhoenixBoundary().assess(
        proposal,
        purported_authorization=Untrusted(),
    )
    assert result.allowed is False


def test_invalid_request_fails_before_executor_can_run() -> None:
    invoked: list[bool] = []

    def dispatch(_candidate: ActionRequest) -> ActionResult:
        invoked.append(True)
        raise AssertionError("unexpected dispatch")

    with pytest.raises(ValueError, match="invalid action"):
        UnconnectedPhoenixBoundary().attempt(
            ActionRequest(action="unsafe.action"),
            dispatch=dispatch,
            purported_authorization={"allowed": True},
        )
    assert invoked == []


def test_rejects_invalid_dispatch_callable() -> None:
    with pytest.raises(TypeError, match="callable"):
        UnconnectedPhoenixBoundary().attempt(
            _request(), dispatch=None  # type: ignore[arg-type]
        )


def test_preliminary_boundary_is_not_wired_into_normal_runtime() -> None:
    root = Path(__file__).resolve().parents[2] / "src" / "theos"
    for relative in (
        "bootstrap.py",
        "lyra/execution/tool_loop.py",
        "shell/assistant/main_window.py",
    ):
        contents = (root / relative).read_text(encoding="utf-8")
        assert "UnconnectedPhoenixBoundary" not in contents
        assert "phoenix_boundary" not in contents
        assert "authorization_contracts" not in contents


def test_unconnected_boundary_is_not_an_authority() -> None:
    boundary = UnconnectedPhoenixBoundary()
    assert not hasattr(boundary, "approve")
    assert not hasattr(boundary, "issue_grant")
    assert not hasattr(boundary, "execute_without_authorization")

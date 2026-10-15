"""An isolated denial-only boundary, not a Phoenix integration.

Until real Phoenix verification is designed, tested and explicitly authorized,
there is deliberately no success path, grant parser, or executing callback.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

from theos.core.actions.authorization_contracts import (
    ExecutionProposal,
    build_execution_proposal,
)
from theos.core.actions.contracts import ActionRequest, ActionResult


class AuthorizationDenial(StrEnum):
    AUTHORITY_NOT_CONNECTED = "PHOENIX_AUTHORITY_NOT_CONNECTED"


@dataclass(frozen=True, slots=True)
class AuthorizationAssessment:
    proposal: ExecutionProposal
    reason: AuthorizationDenial
    allowed: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.proposal, ExecutionProposal):
            raise TypeError("proposal must be ExecutionProposal")
        if self.reason is not AuthorizationDenial.AUTHORITY_NOT_CONNECTED:
            raise ValueError("unsupported denial reason")
        if self.allowed is not False:
            raise ValueError("unconnected boundary may never approve")


class UnconnectedPhoenixBoundary:
    """Prototype used only by isolated tests; never wired into normal runtime."""

    def assess(
        self,
        proposal: ExecutionProposal,
        *,
        purported_authorization: object | None = None,
    ) -> AuthorizationAssessment:
        # A model, user, or fake provider cannot supply trusted Phoenix authority.
        _ = purported_authorization
        return AuthorizationAssessment(
            proposal=proposal,
            reason=AuthorizationDenial.AUTHORITY_NOT_CONNECTED,
        )

    def attempt(
        self,
        request: ActionRequest,
        *,
        dispatch: Callable[[ActionRequest], ActionResult],
        purported_authorization: object | None = None,
    ) -> ActionResult:
        """Reject every attempt without invoking dispatch, even with a fake grant."""
        if not callable(dispatch):
            raise TypeError("dispatch must be callable")
        proposal = build_execution_proposal(request)
        self.assess(proposal, purported_authorization=purported_authorization)
        return ActionResult(
            request_id=request.request_id,
            success=False,
            message="Execução bloqueada: autoridade Phoenix não conectada.",
            evidence={},
            error_code=AuthorizationDenial.AUTHORITY_NOT_CONNECTED.value,
            effect_dispatched=False,
            postcondition_verified=False,
        )
